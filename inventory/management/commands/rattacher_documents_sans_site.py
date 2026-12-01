"""Rattache les ventes et devis sans site au site de leur auteur.

L'auteur est l'utilisateur qui a créé le document, d'après l'historique des
versions. Sans option, la commande affiche seulement ce qu'elle ferait ;
avec --appliquer, elle enregistre les rattachements possibles.
"""

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import transaction

from inventory.models import Sale, SiteAssignment, Version


class Command(BaseCommand):
    help = "Rattache les ventes et devis sans site au site de leur auteur."

    def add_arguments(self, parser):
        parser.add_argument(
            "--appliquer",
            action="store_true",
            help="Enregistre les rattachements (sinon : simple aperçu).",
        )

    def handle(self, *args, **options):
        appliquer = options["appliquer"]
        content_type = ContentType.objects.get_for_model(Sale, for_concrete_model=False)
        sites_par_auteur = {
            a.user_id: a.site for a in SiteAssignment.objects.select_related("site")
        }
        rattaches = sans_auteur = auteur_sans_site = 0

        with transaction.atomic():
            for sale in Sale.objects.filter(site__isnull=True).order_by("sale_date", "pk"):
                versions = Version.objects.filter(
                    content_type=content_type, object_id=str(sale.pk), user__isnull=False
                ).select_related("user")
                creation = (
                    versions.filter(action=Version.Action.CREATE).order_by("created_at").first()
                    or versions.order_by("created_at").first()
                )
                auteur = creation.user if creation else None
                site = sites_par_auteur.get(auteur.pk) if auteur else None
                etiquette = (
                    f"{sale.reference} | {sale.sale_date:%Y-%m-%d} | {sale.get_status_display()} | "
                    f"{sale.customer_name or '-'} | auteur : {auteur.get_username() if auteur else 'inconnu'}"
                )
                if auteur is None:
                    sans_auteur += 1
                    self.stdout.write(f"IGNORÉ  {etiquette} (auteur inconnu)")
                elif site is None:
                    auteur_sans_site += 1
                    self.stdout.write(f"IGNORÉ  {etiquette} (auteur sans site)")
                else:
                    rattaches += 1
                    self.stdout.write(f"{'RATTACHÉ' if appliquer else 'À RATTACHER'}  {etiquette} -> {site.name}")
                    if appliquer:
                        Sale.objects.filter(pk=sale.pk, site__isnull=True).update(site=site)
                        sale.site = site
                        Version.record(sale, Version.Action.UPDATE, None)

        self.stdout.write(
            f"\n{'Rattachés' if appliquer else 'À rattacher'} : {rattaches} | "
            f"auteur sans site : {auteur_sans_site} | auteur inconnu : {sans_auteur}"
        )
        if not appliquer and rattaches:
            self.stdout.write("Aperçu seulement. Relancer avec --appliquer pour enregistrer.")
