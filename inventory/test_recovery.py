import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import recovery
from .models import Customer, ReminderCampaign, ReminderMessage, Sale, SaleItem
from .test_references import DocumentFixtures


def aware(year, month, day, hour=0, minute=0):
    return timezone.make_aware(datetime.datetime(year, month, day, hour, minute))


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    WHATSAPP_API_TOKEN="",
    WHATSAPP_PHONE_NUMBER_ID="",
    RECOVERY_COMPANY_NAME="Label Retail",
    RECOVERY_PHONE_COUNTRY_CODE="225",
)
class RecoveryTests(DocumentFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.manager = get_user_model().objects.create_superuser("chef", "chef@example.com", "x")
        self.debtor = Customer.objects.create(
            name="Awa Koné", phone="07 08 09 10 11", email="awa@example.com"
        )
        self.small_debtor = Customer.objects.create(name="Petit solde", phone="+225 0102030405")
        self.paid_up = Customer.objects.create(name="À jour", phone="0500000000", email="ok@example.com")
        self.invoice(self.debtor, "125000")
        self.invoice(self.small_debtor, "2000")
        self.invoice(self.paid_up, "9000", paid="9000")

    def invoice(self, customer, amount, paid="0"):
        sale = Sale.objects.create(
            reference=f"REC-{Sale.objects.count()}", customer=customer,
            status=Sale.Status.CONFIRMED, amount_paid=Decimal(paid),
        )
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, unit_price=Decimal(amount))
        return sale

    def campaign(self, **changes):
        values = {
            "name": "Relance hebdomadaire",
            "frequency": ReminderCampaign.Frequency.WEEKLY,
            "weekday": 0,
            "send_time": datetime.time(9, 0),
            "send_whatsapp": True,
            "send_email": True,
            "email_subject": "Rappel pour {client}",
            "message": "Bonjour {client}, vous devez {solde}. Payez ici : {lien_paiement} ({reference}) — {societe}",
            "payment_link_template": "https://pay.example.com/?amount={montant}&ref={reference}",
        }
        values.update(changes)
        return ReminderCampaign.objects.create(**values)

    # --- Rédaction ---------------------------------------------------------

    def test_message_variables_and_payment_link(self):
        link = recovery.build_payment_link(
            "https://pay.example.com/?amount={montant}&ref={reference}", self.debtor, Decimal("125000.00")
        )
        self.assertEqual(link, f"https://pay.example.com/?amount=125000&ref={self.debtor.reference}")
        text = recovery.render_message(
            "{client} doit {solde} : {lien_paiement} {inconnue} — {societe}", self.debtor, Decimal("125000"), link
        )
        self.assertEqual(text, f"Awa Koné doit 125 000 FCFA : {link} {{inconnue}} — Label Retail")
        self.assertEqual(recovery.format_amount(Decimal("1500.50")), "1 500,50 FCFA")

    def test_phone_numbers_get_the_country_code(self):
        self.assertEqual(recovery.normalize_phone("07 08 09 10 11"), "+2250708091011")
        self.assertEqual(recovery.normalize_phone("+225 0102030405"), "+2250102030405")
        self.assertEqual(recovery.normalize_phone("00225 0102030405"), "+2250102030405")
        self.assertEqual(recovery.normalize_phone("2250102030405"), "+2250102030405")
        self.assertEqual(recovery.normalize_phone("+33 6 12 34 56 78"), "+33612345678")
        self.assertEqual(recovery.normalize_phone(""), "")

    # --- Clients concernés -------------------------------------------------

    def test_audience_all_selected_and_minimum_balance(self):
        everyone = self.campaign()
        self.assertEqual({c.pk for c, _ in recovery.eligible_customers(everyone)},
                         {self.debtor.pk, self.small_debtor.pk})
        threshold = self.campaign(name="Gros soldes", minimum_balance=Decimal("5000"))
        self.assertEqual([(c.pk, b) for c, b in recovery.eligible_customers(threshold)],
                         [(self.debtor.pk, Decimal("125000"))])
        chosen = self.campaign(name="Choisis", audience=ReminderCampaign.Audience.SELECTED)
        chosen.customers.set([self.small_debtor, self.paid_up])
        self.assertEqual([c.pk for c, _ in recovery.eligible_customers(chosen)], [self.small_debtor.pk])

    # --- Planification -----------------------------------------------------

    def test_next_run_for_each_frequency(self):
        frequency = ReminderCampaign.Frequency
        monday_8h = aware(2026, 11, 30, 8)  # un lundi
        monday_10h = aware(2026, 11, 30, 10)
        daily = ReminderCampaign(frequency=frequency.DAILY, send_time=datetime.time(9, 0))
        self.assertEqual(recovery.compute_next_run(daily, monday_8h), aware(2026, 11, 30, 9))
        self.assertEqual(recovery.compute_next_run(daily, monday_10h), aware(2026, 12, 1, 9))
        weekly = ReminderCampaign(frequency=frequency.WEEKLY, weekday=2, send_time=datetime.time(14, 30))
        self.assertEqual(recovery.compute_next_run(weekly, monday_8h), aware(2026, 12, 2, 14, 30))
        monthly = ReminderCampaign(frequency=frequency.MONTHLY, day_of_month=5, send_time=datetime.time(9, 0))
        self.assertEqual(recovery.compute_next_run(monthly, monday_8h), aware(2026, 12, 5, 9))
        fortnight = ReminderCampaign(frequency=frequency.FORTNIGHTLY, send_time=datetime.time(9, 0))
        self.assertEqual(recovery.compute_next_run(fortnight, monday_8h), aware(2026, 11, 30, 9))
        fortnight.last_run_at = aware(2026, 11, 30, 9)
        self.assertEqual(recovery.compute_next_run(fortnight, monday_10h), aware(2026, 12, 14, 9))
        once = ReminderCampaign(frequency=frequency.ONCE, run_date=datetime.date(2026, 12, 24),
                                send_time=datetime.time(16, 0))
        self.assertEqual(recovery.compute_next_run(once, monday_8h), aware(2026, 12, 24, 16))
        once.last_run_at = aware(2026, 12, 24, 16)
        self.assertIsNone(recovery.compute_next_run(once, monday_8h))
        self.assertIsNone(recovery.compute_next_run(
            ReminderCampaign(frequency=frequency.ON_SALE, send_time=datetime.time(9, 0)), monday_8h))

    def test_due_campaigns_run_once_and_are_rescheduled(self):
        campaign = self.campaign(send_whatsapp=False, minimum_balance=Decimal("5000"))
        campaign.next_run_at = aware(2026, 11, 30, 9)
        campaign.save()
        paused = self.campaign(name="En pause", is_active=False, send_whatsapp=False)
        paused.next_run_at = aware(2026, 11, 30, 9)
        paused.save()
        self.assertEqual(recovery.run_due_campaigns(aware(2026, 11, 30, 8, 59)), 0)
        self.assertEqual(recovery.run_due_campaigns(aware(2026, 11, 30, 9, 5)), 1)
        self.assertEqual(len(mail.outbox), 1)
        campaign.refresh_from_db()
        self.assertEqual(campaign.next_run_at, aware(2026, 12, 7, 9))
        # Le planificateur repasse dix minutes plus tard : pas de second envoi.
        self.assertEqual(recovery.run_due_campaigns(aware(2026, 11, 30, 9, 15)), 0)
        self.assertEqual(len(mail.outbox), 1)

    # --- Envoi -------------------------------------------------------------

    def test_email_is_sent_and_whatsapp_is_prepared_with_a_ready_link(self):
        counts = recovery.run_campaign(self.campaign(minimum_balance=Decimal("5000")))
        self.assertEqual(counts, {"sent": 1, "to_send": 1, "failed": 0, "customers": 1})
        email = mail.outbox[0]
        self.assertEqual(email.to, ["awa@example.com"])
        self.assertEqual(email.subject, "Rappel pour Awa Koné")
        self.assertIn("vous devez 125 000 FCFA", email.body)
        self.assertIn(f"https://pay.example.com/?amount=125000&ref={self.debtor.reference}", email.body)
        whatsapp = ReminderMessage.objects.get(channel=ReminderMessage.Channel.WHATSAPP)
        self.assertEqual(whatsapp.status, ReminderMessage.Status.TO_SEND)
        self.assertEqual(whatsapp.recipient, "+2250708091011")
        self.assertTrue(whatsapp.whatsapp_url.startswith("https://wa.me/2250708091011?text=Bonjour%20Awa"))

    def test_missing_contact_details_fail_without_blocking_other_customers(self):
        self.debtor.email = ""
        self.debtor.save(update_fields=["email"])
        counts = recovery.run_campaign(self.campaign(send_whatsapp=False))
        self.assertEqual(counts["failed"], 2)  # aucun des deux débiteurs n'a d'e-mail
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn("adresse e-mail", ReminderMessage.objects.first().error)

    @override_settings(WHATSAPP_API_TOKEN="jeton", WHATSAPP_PHONE_NUMBER_ID="123")
    def test_whatsapp_api_is_used_when_configured(self):
        with mock.patch("inventory.recovery.requests.post") as post:
            post.return_value.status_code = 200
            counts = recovery.run_campaign(self.campaign(send_email=False, minimum_balance=Decimal("5000")))
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(post.call_args.kwargs["json"]["to"], "2250708091011")
        with mock.patch("inventory.recovery.requests.post") as post:
            post.return_value.status_code = 400
            post.return_value.json.return_value = {"error": {"message": "Hors fenêtre de 24 h"}}
            counts = recovery.run_campaign(self.campaign(name="Bis", send_email=False,
                                                         minimum_balance=Decimal("5000")))
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(ReminderMessage.objects.first().error, "Hors fenêtre de 24 h")

    @override_settings(
        EMAIL_BACKEND="inventory.galon_mail.GalonMailBackend", GALON_MAIL_API_KEY="cle-envoi",
        GALON_API_BASE="https://api.galon.ai/v1", DEFAULT_FROM_EMAIL="recouvrement@label-ci.com",
        RECOVERY_REPLY_TO="info@label-ci.com",
    )
    def test_emails_go_through_galon_mail_when_a_key_is_set(self):
        campaign = self.campaign(send_whatsapp=False, minimum_balance=Decimal("5000"))
        with mock.patch("inventory.galon_mail.requests.post") as post:
            post.return_value.status_code = 202
            counts = recovery.run_campaign(campaign)
        self.assertEqual(counts["sent"], 1)
        call = post.call_args
        self.assertEqual(call.args[0], "https://api.galon.ai/v1/emails")
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer cle-envoi")
        self.assertGreaterEqual(len(call.kwargs["headers"]["Idempotency-Key"]), 16)
        self.assertEqual(call.kwargs["json"]["from_email"], "recouvrement@label-ci.com")
        self.assertEqual(call.kwargs["json"]["to"], ["awa@example.com"])
        self.assertEqual(call.kwargs["json"]["reply_to"], "info@label-ci.com")
        self.assertEqual(call.kwargs["json"]["subject"], "Rappel pour Awa Koné")
        self.assertIn("125 000 FCFA", call.kwargs["json"]["text"])
        # Un refus de Galon est enregistré en clair dans l'historique.
        with mock.patch("inventory.galon_mail.requests.post") as post:
            post.return_value.status_code = 409
            post.return_value.json.return_value = {"detail": {"code": "mail_no_verified_domain"}}
            counts = recovery.run_campaign(campaign)
        self.assertEqual(counts["failed"], 1)
        self.assertIn("Aucun domaine d'envoi n'est encore vérifié", ReminderMessage.objects.first().error)

    def test_new_sale_triggers_on_sale_campaigns_for_that_customer_only(self):
        self.campaign(frequency=ReminderCampaign.Frequency.ON_SALE, send_whatsapp=False)
        draft = Sale.objects.create(reference="DEV-RELANCE", customer=self.debtor, sale_date=timezone.now())
        SaleItem.objects.create(sale=draft, product=self.product, quantity=1, unit_price=Decimal("1000"))
        with self.captureOnCommitCallbacks(execute=True):
            draft.confirm(site=self.site)
        self.assertEqual([m.to for m in mail.outbox], [["awa@example.com"]])
        self.assertIn("126 000 FCFA", mail.outbox[0].body)

    # --- Écrans ------------------------------------------------------------

    def test_screens_are_reserved_to_superusers_and_linked_from_the_menu(self):
        url = reverse("inventory:recovery_dashboard")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(reverse("inventory:dashboard")), url)
        self.client.force_login(self.manager)
        response = self.client.get(url)
        self.assertContains(response, "Recouvrement des impayés")
        self.assertContains(response, "Awa Koné")
        self.assertEqual(response.context["debtor_count"], 2)
        self.assertEqual(response.context["debtor_total"], Decimal("127000"))
        self.assertContains(self.client.get(reverse("inventory:dashboard")), url)

    def form_data(self, **changes):
        data = {
            "name": "Relance du lundi", "is_active": "on", "audience": "selected",
            "customers": [self.debtor.pk], "minimum_balance": "0",
            "frequency": "weekly", "weekday": "0", "send_time": "09:00",
            "send_whatsapp": "on", "send_email": "on", "email_subject": "Rappel",
            "message": "Bonjour {client}, solde {solde} : {lien_paiement}",
            "payment_link_template": "https://pay.example.com/{montant}",
        }
        data.update(changes)
        return data

    def test_campaign_is_created_scheduled_run_and_messages_are_closed(self):
        self.client.force_login(self.manager)
        create = reverse("inventory:recovery_campaign_create")
        self.assertContains(self.client.get(create), "{lien_paiement}")
        response = self.client.post(create, self.form_data())
        self.assertRedirects(response, reverse("inventory:recovery_dashboard"))
        campaign = ReminderCampaign.objects.get()
        self.assertEqual(campaign.created_by, self.manager)
        self.assertEqual(list(campaign.customers.all()), [self.debtor])
        self.assertEqual(timezone.localtime(campaign.next_run_at).weekday(), 0)
        self.assertGreater(campaign.next_run_at, timezone.now())
        self.assertContains(self.client.get(reverse("inventory:recovery_campaign_update", args=[campaign.pk])),
                            "Bonjour Awa Koné, solde 125 000 FCFA : https://pay.example.com/125000")

        self.client.post(reverse("inventory:recovery_campaign_run", args=[campaign.pk]))
        self.assertEqual(len(mail.outbox), 1)
        pending = ReminderMessage.objects.get(status=ReminderMessage.Status.TO_SEND)
        self.assertContains(self.client.get(reverse("inventory:recovery_dashboard")), "Ouvrir WhatsApp")
        self.client.post(reverse("inventory:recovery_message_done", args=[pending.pk]))
        pending.refresh_from_db()
        self.assertEqual(pending.status, ReminderMessage.Status.SENT)

        self.client.post(reverse("inventory:recovery_campaign_toggle", args=[campaign.pk]))
        campaign.refresh_from_db()
        self.assertFalse(campaign.is_active)
        self.assertIsNone(campaign.next_run_at)
        self.client.post(reverse("inventory:recovery_campaign_delete", args=[campaign.pk]))
        self.assertFalse(ReminderCampaign.objects.exists())
        self.assertEqual(ReminderMessage.objects.count(), 2)  # l'historique est conservé

    def test_form_refuses_incomplete_settings(self):
        self.client.force_login(self.manager)
        url = reverse("inventory:recovery_campaign_create")
        cases = [
            ({"send_whatsapp": "", "send_email": ""}, "Choisissez au moins un mode"),
            ({"customers": []}, "Cochez au moins un client"),
            ({"weekday": ""}, "jour de la semaine"),
            ({"frequency": "monthly", "day_of_month": ""}, "jour du mois"),
            ({"frequency": "once", "run_date": ""}, "Indiquez la date"),
            ({"payment_link_template": ""}, "indiquez le lien de paiement"),
            ({"payment_link_template": "pay.example.com"}, "commencer par https://"),
        ]
        for changes, expected in cases:
            with self.subTest(expected=expected):
                response = self.client.post(url, self.form_data(**changes))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, expected)
        self.assertFalse(ReminderCampaign.objects.exists())
