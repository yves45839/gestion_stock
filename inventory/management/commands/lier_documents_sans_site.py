"""Lie les ventes et devis sans site à leur auteur.

L'auteur est l'utilisateur qui a créé le document, d'après l'historique des
versions. Le site du document n'est jamais modifié. Sans option, la commande
affiche seulement ce qu'elle ferait ; avec --appliquer, elle enregistre.
"""

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import transaction

from inventory.models import Sale, Version


class Command(BaseCommand):
    help = "Lie les ventes et devis sans site à leur auteur (le site reste inchangé)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--appliquer",
            action="store_true",
            help="Enregistre les liens (sinon : simple aperçu).",
        )

    def handle(self, *args, **options):
        appliquer = options["appliquer"]
        content_type = ContentType.objects.get_for_model(Sale, for_concrete_model=False)
        lies = deja_lies = sans_auteur = 0

        with transaction.atomic():
            for sale in (
                Sale.objects.filter(site__isnull=True)
                .select_related("created_by")
                .order_by("sale_date", "pk")
            ):
                etiquette = (
                    f"{sale.reference} | {sale.sale_date:%Y-%m-%d} | {sale.get_status_display()} | "
                    f"{sale.customer_name or '-'}"
                )
                if sale.created_by_id:
                    deja_lies += 1
                    self.stdout.write(f"DÉJÀ LIÉ  {etiquette} -> {sale.created_by.get_username()}")
                    continue
                versions = Version.objects.filter(
                    content_type=content_type, object_id=str(sale.pk), user__isnull=False
                ).select_related("user")
                creation = (
                    versions.filter(action=Version.Action.CREATE).order_by("created_at").first()
                    or versions.order_by("created_at").first()
                )
                if creation is None:
                    sans_auteur += 1
                    self.stdout.write(f"IGNORÉ  {etiquette} (auteur introuvable dans l'historique)")
                    continue
                lies += 1
                self.stdout.write(
                    f"{'LIÉ' if appliquer else 'À LIER'}  {etiquette} -> {creation.user.get_username()}"
                )
                if appliquer:
                    Sale.objects.filter(pk=sale.pk).update(created_by=creation.user)

        self.stdout.write(
            f"\n{'Liés' if appliquer else 'À lier'} : {lies} | déjà liés : {deja_lies} | "
            f"auteur introuvable : {sans_auteur}"
        )
        if not appliquer and lies:
            self.stdout.write("Aperçu seulement. Relancer avec --appliquer pour enregistrer.")
