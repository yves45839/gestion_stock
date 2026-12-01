"""Écrans du recouvrement des impayés (onglet « Plus »)."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import recovery
from .models import Customer, ReminderCampaign, ReminderMessage


def _require_manager(request) -> None:
    """Le recouvrement touche à la relation client : réservé aux superutilisateurs."""
    if not request.user.is_superuser:
        raise PermissionDenied("Le recouvrement est réservé aux superutilisateurs.")


class ReminderCampaignForm(forms.ModelForm):
    class Meta:
        model = ReminderCampaign
        fields = [
            "name", "is_active", "audience", "customers", "minimum_balance",
            "frequency", "weekday", "day_of_month", "run_date", "send_time",
            "send_whatsapp", "send_email", "email_subject", "message", "payment_link_template",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "audience": forms.RadioSelect,
            "customers": forms.CheckboxSelectMultiple,
            "minimum_balance": forms.NumberInput(attrs={"class": "form-control", "min": 0, "step": "0.01"}),
            "frequency": forms.Select(attrs={"class": "form-control"}),
            "weekday": forms.Select(attrs={"class": "form-control"}),
            "day_of_month": forms.NumberInput(attrs={"class": "form-control", "min": 1, "max": 28}),
            "run_date": forms.DateInput(format="%Y-%m-%d", attrs={"class": "form-control", "type": "date"}),
            "send_time": forms.TimeInput(format="%H:%M", attrs={"class": "form-control", "type": "time"}),
            "email_subject": forms.TextInput(attrs={"class": "form-control"}),
            "message": forms.Textarea(attrs={"class": "form-control", "rows": 9}),
            "payment_link_template": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "https://… ?amount={montant}&ref={reference}",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customers"].queryset = Customer.objects.order_by("name", "company_name")
        self.fields["customers"].label_from_instance = self._customer_label
        self.fields["weekday"].required = False
        if not self.instance.pk and not self.is_bound:
            self.initial.setdefault("message", recovery.DEFAULT_MESSAGE)

    @staticmethod
    def _customer_label(customer: Customer) -> str:
        contact = " · ".join(part for part in (customer.phone, customer.email) if part)
        return f"{customer.display_name} ({contact})" if contact else customer.display_name

    def clean(self):
        cleaned = super().clean()
        frequency = cleaned.get("frequency")
        choices = ReminderCampaign.Frequency
        if not cleaned.get("send_whatsapp") and not cleaned.get("send_email"):
            raise forms.ValidationError("Choisissez au moins un mode d'envoi : WhatsApp ou e-mail.")
        if cleaned.get("audience") == ReminderCampaign.Audience.SELECTED and not cleaned.get("customers"):
            self.add_error("customers", "Cochez au moins un client, ou choisissez tous les clients ayant un impayé.")
        if frequency == choices.WEEKLY and cleaned.get("weekday") is None:
            self.add_error("weekday", "Choisissez le jour de la semaine.")
        if frequency == choices.MONTHLY and not cleaned.get("day_of_month"):
            self.add_error("day_of_month", "Indiquez le jour du mois (1 à 28).")
        if frequency == choices.ONCE:
            if not cleaned.get("run_date"):
                self.add_error("run_date", "Indiquez la date d'envoi.")
            elif cleaned["run_date"] < timezone.localdate() and not (self.instance.pk and self.instance.last_run_at):
                self.add_error("run_date", "Cette date est déjà passée.")
        if cleaned.get("send_email") and not (cleaned.get("email_subject") or "").strip():
            self.add_error("email_subject", "Indiquez l'objet de l'e-mail.")
        link = (cleaned.get("payment_link_template") or "").strip()
        cleaned["payment_link_template"] = link
        if link and not link.lower().startswith(("https://", "http://")):
            self.add_error("payment_link_template", "Le lien doit commencer par https://")
        if "{lien_paiement}" in (cleaned.get("message") or "") and not link:
            self.add_error("payment_link_template",
                           "Le message contient {lien_paiement} : indiquez le lien de paiement.")
        return cleaned


def recovery_dashboard(request):
    _require_manager(request)
    campaigns = list(ReminderCampaign.objects.prefetch_related("customers"))
    for campaign in campaigns:
        campaign.selected_count = (
            len(campaign.customers.all()) if campaign.audience == campaign.Audience.SELECTED else None
        )
    debtors = [
        (customer, customer.unpaid_invoice_balance())
        for customer in Customer.objects.with_credit_invoices()
    ]
    debtors = sorted(((c, b) for c, b in debtors if b > 0), key=lambda row: row[1], reverse=True)
    pending = ReminderMessage.objects.filter(
        status=ReminderMessage.Status.TO_SEND
    ).select_related("customer", "campaign")[:100]
    history = ReminderMessage.objects.exclude(
        status=ReminderMessage.Status.TO_SEND
    ).select_related("customer", "campaign")[:50]
    return render(request, "inventory/recovery_dashboard.html", {
        "campaigns": campaigns,
        "debtor_count": len(debtors),
        "debtor_total": sum((b for _, b in debtors), Decimal("0.00")),
        "top_debtors": debtors[:10],
        "pending_messages": pending,
        "history": history,
        "whatsapp_automatic": recovery.whatsapp_is_automatic(),
        "email_configured": recovery.email_is_configured(),
    })


def _campaign_form(request, campaign: ReminderCampaign | None):
    _require_manager(request)
    form = ReminderCampaignForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        if saved.created_by_id is None:
            saved.created_by = request.user
        saved.save()
        form.save_m2m()
        recovery.schedule(saved)
        messages.success(request, "La relance a été enregistrée.")
        return redirect(reverse("inventory:recovery_dashboard"))
    preview = None
    if campaign is not None:
        eligible = recovery.eligible_customers(campaign)
        if eligible:
            customer, balance = eligible[0]
            preview = {
                "customer": customer,
                "count": len(eligible),
                "messages": recovery.prepare_messages(campaign, customer, balance),
            }
    return render(request, "inventory/recovery_form.html", {
        "form": form,
        "campaign": campaign,
        "preview": preview,
        "variables": recovery.MESSAGE_VARIABLES,
        "title": f"Modifier « {campaign.name} »" if campaign else "Nouvelle relance",
    })


def recovery_campaign_create(request):
    return _campaign_form(request, None)


def recovery_campaign_update(request, pk):
    return _campaign_form(request, get_object_or_404(ReminderCampaign, pk=pk))


def _post_only(request):
    _require_manager(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    return None


def recovery_campaign_run(request, pk):
    if (refused := _post_only(request)) is not None:
        return refused
    campaign = get_object_or_404(ReminderCampaign, pk=pk)
    counts = recovery.run_campaign(campaign)
    campaign.last_run_at = timezone.now()
    campaign.save(update_fields=["last_run_at", "updated_at"])
    if not counts["customers"]:
        messages.warning(request, "Aucun client concerné n'a d'impayé pour le moment : rien n'a été envoyé.")
    else:
        parts = [f"{counts['customers']} client(s) relancé(s)"]
        if counts["sent"]:
            parts.append(f"{counts['sent']} message(s) envoyé(s)")
        if counts["to_send"]:
            parts.append(f"{counts['to_send']} message(s) WhatsApp prêt(s) à envoyer")
        if counts["failed"]:
            parts.append(f"{counts['failed']} échec(s)")
        (messages.warning if counts["failed"] else messages.success)(request, " · ".join(parts) + ".")
    return redirect(reverse("inventory:recovery_dashboard"))


def recovery_campaign_toggle(request, pk):
    if (refused := _post_only(request)) is not None:
        return refused
    campaign = get_object_or_404(ReminderCampaign, pk=pk)
    campaign.is_active = not campaign.is_active
    campaign.save(update_fields=["is_active", "updated_at"])
    recovery.schedule(campaign)
    messages.success(request, f"Relance {'activée' if campaign.is_active else 'mise en pause'}.")
    return redirect(reverse("inventory:recovery_dashboard"))


def recovery_campaign_delete(request, pk):
    if (refused := _post_only(request)) is not None:
        return refused
    campaign = get_object_or_404(ReminderCampaign, pk=pk)
    campaign.delete()
    messages.success(request, "La relance a été supprimée. L'historique de ses messages est conservé.")
    return redirect(reverse("inventory:recovery_dashboard"))


def recovery_message_done(request, pk):
    """Marque un message WhatsApp préparé comme envoyé (ou l'abandonne)."""
    if (refused := _post_only(request)) is not None:
        return refused
    message = get_object_or_404(ReminderMessage, pk=pk, status=ReminderMessage.Status.TO_SEND)
    if request.POST.get("action") == "cancel":
        message.status = ReminderMessage.Status.FAILED
        message.error = "Abandonné par l'utilisateur."
    else:
        message.status = ReminderMessage.Status.SENT
        message.sent_at = timezone.now()
    message.save(update_fields=["status", "error", "sent_at", "updated_at"])
    return redirect(reverse("inventory:recovery_dashboard"))
