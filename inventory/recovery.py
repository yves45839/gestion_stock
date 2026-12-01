"""Recouvrement des impayés : préparation, planification et envoi des relances."""

from __future__ import annotations

import datetime
import logging
import re
from decimal import Decimal

import requests
from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.utils import timezone

from .models import Customer, ReminderCampaign, ReminderMessage

logger = logging.getLogger(__name__)

# Variables utilisables dans un message, avec leur explication pour l'écran de rédaction.
MESSAGE_VARIABLES = {
    "{client}": "Nom du client",
    "{solde}": "Montant impayé, par exemple 125 000 FCFA",
    "{lien_paiement}": "Lien de paiement mobile money",
    "{reference}": "Référence du client",
    "{societe}": "Nom de votre société",
}

DEFAULT_MESSAGE = (
    "Bonjour {client},\n\n"
    "Sauf erreur de notre part, votre solde impayé s'élève à {solde}.\n"
    "Vous pouvez le régler par mobile money : {lien_paiement}\n\n"
    "Merci de votre confiance.\n{societe}"
)


def company_name() -> str:
    return getattr(settings, "RECOVERY_COMPANY_NAME", "") or "Label Retail"


def format_amount(amount: Decimal) -> str:
    """125000.00 -> « 125 000 FCFA » (les centimes ne s'affichent que s'il y en a)."""
    amount = Decimal(amount).quantize(Decimal("0.01"))
    whole, cents = divmod(int(amount * 100), 100)
    text = f"{whole:,}".replace(",", " ")
    if cents:
        text += f",{cents:02d}"
    return f"{text} FCFA"


def build_payment_link(template: str, customer: Customer, balance: Decimal) -> str:
    if not template:
        return ""
    amount = Decimal(balance).quantize(Decimal("1"))
    return template.replace("{montant}", str(amount)).replace("{reference}", customer.reference)


def render_message(text: str, customer: Customer, balance: Decimal, payment_link: str) -> str:
    """Remplace les variables connues ; tout autre texte entre accolades est laissé tel quel."""
    values = {
        "{client}": customer.display_name,
        "{solde}": format_amount(balance),
        "{lien_paiement}": payment_link,
        "{reference}": customer.reference,
        "{societe}": company_name(),
    }
    for variable, value in values.items():
        text = text.replace(variable, value)
    return text


def normalize_phone(phone: str) -> str:
    """Numéro au format international : un numéro sans indicatif reçoit +225."""
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return ""
    if (phone or "").strip().startswith("+"):
        return "+" + digits
    if digits.startswith("00"):
        return "+" + digits[2:]
    country = str(getattr(settings, "RECOVERY_PHONE_COUNTRY_CODE", "225")).lstrip("+")
    if digits.startswith(country) and len(digits) > 10:
        return "+" + digits
    return "+" + country + digits


# --- Planification -----------------------------------------------------------


def _at(date: datetime.date, time: datetime.time) -> datetime.datetime:
    return timezone.make_aware(datetime.datetime.combine(date, time), timezone.get_current_timezone())


def compute_next_run(campaign: ReminderCampaign, after: datetime.datetime | None = None):
    """Prochaine date d'envoi strictement après `after`, ou None s'il n'y en a pas."""
    frequency = campaign.Frequency
    if campaign.frequency == frequency.ON_SALE:
        return None
    after = timezone.localtime(after or timezone.now())
    send_time = campaign.send_time

    def first_day_matching(predicate, start: datetime.date) -> datetime.datetime:
        day = start
        for _ in range(400):
            candidate = _at(day, send_time)
            if candidate > after and predicate(day):
                return candidate
            day += datetime.timedelta(days=1)
        raise ValueError("Aucune date d'envoi trouvée.")

    if campaign.frequency == frequency.ONCE:
        if campaign.run_date is None or campaign.last_run_at is not None:
            return None
        candidate = _at(campaign.run_date, send_time)
        return candidate if candidate > after else None
    if campaign.frequency == frequency.DAILY:
        return first_day_matching(lambda day: True, after.date())
    if campaign.frequency == frequency.WEEKLY:
        weekday = campaign.weekday if campaign.weekday is not None else 0
        return first_day_matching(lambda day: day.weekday() == weekday, after.date())
    if campaign.frequency == frequency.MONTHLY:
        day_of_month = campaign.day_of_month or 1
        return first_day_matching(lambda day: day.day == day_of_month, after.date())
    if campaign.frequency == frequency.FORTNIGHTLY:
        if campaign.last_run_at is not None:
            earliest = timezone.localtime(campaign.last_run_at).date() + datetime.timedelta(days=14)
            return first_day_matching(lambda day: True, max(earliest, after.date()))
        if campaign.weekday is not None:
            return first_day_matching(lambda day: day.weekday() == campaign.weekday, after.date())
        return first_day_matching(lambda day: True, after.date())
    return None


def schedule(campaign: ReminderCampaign, after: datetime.datetime | None = None) -> None:
    """Recalcule et enregistre le prochain envoi d'une relance."""
    campaign.next_run_at = compute_next_run(campaign, after) if campaign.is_active else None
    campaign.save(update_fields=["next_run_at", "updated_at"])


# --- Clients concernés -------------------------------------------------------


def eligible_customers(campaign: ReminderCampaign, only_customer: Customer | None = None):
    """Clients de la relance ayant un impayé, avec leur solde : [(client, solde), ...]."""
    customers = Customer.objects.with_credit_invoices()
    if campaign.audience == campaign.Audience.SELECTED:
        customers = customers.filter(pk__in=campaign.customers.values("pk"))
    if only_customer is not None:
        customers = customers.filter(pk=only_customer.pk)
    result = []
    for customer in customers:
        balance = customer.unpaid_invoice_balance()
        if balance > 0 and balance >= campaign.minimum_balance:
            result.append((customer, balance))
    return result


# --- Envoi -------------------------------------------------------------------


def whatsapp_is_automatic() -> bool:
    return bool(getattr(settings, "WHATSAPP_API_TOKEN", "") and getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", ""))


def email_is_configured() -> bool:
    return bool(getattr(settings, "EMAIL_HOST", "")) or settings.EMAIL_BACKEND != (
        "django.core.mail.backends.smtp.EmailBackend"
    )


def _send_whatsapp_api(recipient: str, body: str) -> None:
    """Envoi par l'API WhatsApp Cloud de Meta (message texte)."""
    response = requests.post(
        f"https://graph.facebook.com/v21.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages",
        headers={"Authorization": f"Bearer {settings.WHATSAPP_API_TOKEN}"},
        json={
            "messaging_product": "whatsapp",
            "to": recipient.lstrip("+"),
            "type": "text",
            "text": {"body": body, "preview_url": True},
        },
        timeout=20,
    )
    if response.status_code >= 400:
        try:
            detail = response.json().get("error", {}).get("message", "")
        except ValueError:
            detail = ""
        raise RuntimeError(detail or f"WhatsApp a répondu {response.status_code}.")


def _deliver(message: ReminderMessage) -> None:
    """Tente l'envoi d'un message et enregistre le résultat."""
    status = ReminderMessage.Status
    try:
        if message.channel == ReminderMessage.Channel.EMAIL:
            if not message.recipient:
                raise RuntimeError("Le client n'a pas d'adresse e-mail.")
            if not email_is_configured():
                raise RuntimeError("L'envoi d'e-mails n'est pas configuré sur le serveur.")
            reply_to = getattr(settings, "RECOVERY_REPLY_TO", "")
            EmailMessage(
                subject=message.subject or "Rappel de paiement",
                body=message.body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[message.recipient],
                reply_to=[reply_to] if reply_to else None,
            ).send(fail_silently=False)
            message.status = status.SENT
        else:
            if not message.recipient:
                raise RuntimeError("Le client n'a pas de numéro de téléphone.")
            if whatsapp_is_automatic():
                _send_whatsapp_api(message.recipient, message.body)
                message.status = status.SENT
            else:
                # Sans API WhatsApp, le message est préparé : un clic l'ouvre dans WhatsApp.
                message.status = status.TO_SEND
        message.error = ""
    except Exception as exc:  # l'échec d'un client ne doit pas bloquer les autres
        logger.warning("Relance non envoyée à %s : %s", message.customer_id, exc)
        message.status = status.FAILED
        message.error = str(exc)[:1000]
    if message.status == status.SENT:
        message.sent_at = timezone.now()
    message.save()


def prepare_messages(campaign: ReminderCampaign, customer: Customer, balance: Decimal) -> list[ReminderMessage]:
    """Construit, sans les enregistrer, les messages d'une relance pour un client."""
    payment_link = build_payment_link(campaign.payment_link_template, customer, balance)
    body = render_message(campaign.message, customer, balance, payment_link)
    messages = []
    if campaign.send_whatsapp:
        messages.append(ReminderMessage(
            campaign=campaign, customer=customer, channel=ReminderMessage.Channel.WHATSAPP,
            recipient=normalize_phone(customer.phone), body=body, balance=balance,
            payment_link=payment_link, status=ReminderMessage.Status.TO_SEND,
        ))
    if campaign.send_email:
        subject = render_message(campaign.email_subject, customer, balance, payment_link)
        messages.append(ReminderMessage(
            campaign=campaign, customer=customer, channel=ReminderMessage.Channel.EMAIL,
            recipient=customer.email, subject=subject[:200], body=body, balance=balance,
            payment_link=payment_link, status=ReminderMessage.Status.TO_SEND,
        ))
    return messages


def run_campaign(campaign: ReminderCampaign, only_customer: Customer | None = None) -> dict[str, int]:
    """Envoie la relance à tous ses clients concernés. Retourne le décompte par statut."""
    counts = {"sent": 0, "to_send": 0, "failed": 0, "customers": 0}
    for customer, balance in eligible_customers(campaign, only_customer):
        counts["customers"] += 1
        for message in prepare_messages(campaign, customer, balance):
            _deliver(message)
            counts[message.status] += 1
    return counts


def run_due_campaigns(now: datetime.datetime | None = None) -> int:
    """Lance les relances planifiées dont l'heure est arrivée. Retourne leur nombre."""
    now = now or timezone.now()
    launched = 0
    due_ids = list(
        ReminderCampaign.objects.filter(is_active=True, next_run_at__isnull=False, next_run_at__lte=now)
        .values_list("pk", flat=True)
    )
    for campaign_id in due_ids:
        with transaction.atomic():
            campaign = (
                ReminderCampaign.objects.select_for_update()
                .filter(pk=campaign_id, is_active=True, next_run_at__lte=now)
                .first()
            )
            if campaign is None:  # déjà traitée par un autre processus
                continue
            # La prochaine date est fixée avant l'envoi : une panne ne provoque pas de doublon.
            campaign.last_run_at = now
            campaign.next_run_at = compute_next_run(campaign, now)
            campaign.save(update_fields=["last_run_at", "next_run_at", "updated_at"])
        run_campaign(campaign)
        launched += 1
    return launched


def run_on_sale(sale_id: int) -> int:
    """Relances « à chaque nouvelle vente » pour le client d'une vente confirmée."""
    from .models import Sale

    sale = Sale.objects.select_related("customer").filter(pk=sale_id).first()
    if sale is None or sale.customer is None or sale.status != Sale.Status.CONFIRMED:
        return 0
    launched = 0
    for campaign in ReminderCampaign.objects.filter(
        is_active=True, frequency=ReminderCampaign.Frequency.ON_SALE
    ):
        counts = run_campaign(campaign, only_customer=sale.customer)
        if counts["customers"]:
            campaign.last_run_at = timezone.now()
            campaign.save(update_fields=["last_run_at", "updated_at"])
            launched += 1
    return launched


def trigger_on_sale(sale_id: int) -> None:
    """Appelée après l'enregistrement d'une vente : ne doit jamais faire échouer la vente."""
    if not ReminderCampaign.objects.filter(
        is_active=True, frequency=ReminderCampaign.Frequency.ON_SALE
    ).exists():
        return
    try:
        from .tasks import send_sale_reminders

        send_sale_reminders.delay(sale_id)
    except Exception:
        logger.warning("File de tâches indisponible : relance envoyée directement.", exc_info=True)
        try:
            run_on_sale(sale_id)
        except Exception:
            logger.exception("Relance après vente impossible pour la vente %s", sale_id)
