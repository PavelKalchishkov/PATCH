from django.core.management.base import BaseCommand
from django.db import transaction

from registry.demo_geography import seed_geography


class Command(BaseCommand):
    help = "Load the Ruse demo geography and the six registry damage categories."

    @transaction.atomic
    def handle(self, *args, **options):
        seed_geography()
        self.stdout.write("Ruse demo geography and catalog ready.")
