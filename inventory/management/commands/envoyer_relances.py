"""Lance les relances d'impayés dont l'heure est arrivée (utilisable depuis cron)."""

from django.core.management.base import BaseCommand

from inventory.recovery import run_due_campaigns


class Command(BaseCommand):
    help = "Envoie les relances d'impayés planifiées dont l'heure est arrivée."

    def handle(self, *args, **options):
        self.stdout.write(f"Relances lancées : {run_due_campaigns()}")
