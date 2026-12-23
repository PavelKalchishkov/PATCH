from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.models import ContractorProfile, ContractorTeam, User, UserRole
from registry.catalog import sync_catalog
from registry.models import Contract, ContractCategory, Contractor, DamageCatalog


class Command(BaseCommand):
    help = "Load damage catalog and demo accounts for PATCH."

    def add_arguments(self, parser):
        parser.add_argument(
            "--catalog-only",
            action="store_true",
            help="Only load the damage catalog. Use this on a public server: the demo accounts have known passwords.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        sync_catalog()
        if options["catalog_only"]:
            self.stdout.write(self.style.SUCCESS(f"Damage catalog loaded ({DamageCatalog.objects.count()} types)."))
            return
        users = [
            ("admin@patch.local", "PATCH Admin", "admin12345", UserRole.ADMIN, True),
            ("inspector@patch.local", "Nina Inspector", "inspector123", UserRole.MUNICIPAL_OFFICIAL, True),
            ("citizen@patch.local", "Ivan Citizen", "citizen123", UserRole.CITIZEN, False),
            ("contractor@patch.local", "Geo Asphalt", "contractor123", UserRole.CONTRACTOR, False),
        ]
        firm, _ = Contractor.objects.get_or_create(
            eik_bulstat="DEMO-PATCH", defaults={"company_name": "Geo Asphalt Ltd"}
        )
        created_users = {}
        today = timezone.localdate()
        contract, _ = Contract.objects.get_or_create(
            contractor=firm, contract_number="PATCH-DEMO-ROAD",
            defaults={"valid_from": today, "valid_until": today + timedelta(days=365)},
        )
        ContractCategory.objects.get_or_create(contract=contract, category="road_surface")
        for email, name, password, role, staff in users:
            user, made = User.objects.get_or_create(
                email=email,
                defaults={"full_name": name, "role": role, "contractor": firm if role == UserRole.CONTRACTOR else None,
                          "is_staff": staff, "is_superuser": role == UserRole.ADMIN, "email_verified": True},
            )
            if made:
                user.set_password(password)
                user.save()
            created_users[role] = user
        contractor = created_users[UserRole.CONTRACTOR]
        profile, _ = ContractorProfile.objects.get_or_create(
            user=contractor,
            defaults={"license_number": "RD-441", "address": "Sofia"},
        )
        ContractorTeam.objects.get_or_create(contractor=profile, name="Night crew A")
        self.stdout.write(self.style.SUCCESS("Catalog and demo users are ready."))
        self.stdout.write("admin@patch.local / admin12345")
        self.stdout.write("inspector@patch.local / inspector123")
        self.stdout.write("citizen@patch.local / citizen123")
        self.stdout.write("contractor@patch.local / contractor123")
