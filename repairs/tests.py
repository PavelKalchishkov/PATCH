from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from registry import workflow
from registry.models import Contract, DamageCatalog
from repairs.models import RepairTask as ProtoRepairTask
from reports.models import RoadReport as ProtoReport


class RepairsSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.worker = User.objects.get(email="contractor@patch.local")
        cls.super_citizen = User.objects.create_user(
            email="super_repairs@example.test",
            full_name="Super Repairs",
            role=UserRole.CITIZEN,
            is_superuser=True,
            is_staff=True,
        )
        proto_report = ProtoReport.objects.create(user=cls.citizen, latitude=43.84, longitude=25.95)
        cls.proto_task = ProtoRepairTask.objects.create(
            title="Legacy task",
            report=proto_report,
            assigned_to=cls.worker,
            created_by=cls.official,
        )

        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        report = workflow.submit(
            cls.citizen.pk, catalog.pk, Point(25.95, 43.84, srid=4326), "https://private.example/repairs-test"
        )
        workflow.moderate(cls.official.pk, report.pk, "verified", "OK")
        contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")
        task = workflow.assign(cls.official.pk, "PATCH-REPAIRS-SEC", contract.pk, [report.pk], timezone.now() + timedelta(days=5))
        workflow.start(cls.worker.pk, task.pk, timezone.localdate(), timezone.localdate() + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        cls.attempt = workflow.submit_proof(cls.worker.pk, item.pk, "https://private.example/repairs-proof")

    def test_prototype_task_detail_blocks_citizens_and_allows_staff_and_assigned_contractor(self):
        url = reverse("repairs:detail", args=[self.proto_task.pk])
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(url).status_code, 403)

        for allowed in (self.official, self.worker):
            with self.subTest(role=allowed.role):
                self.client.force_login(allowed)
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_superuser_with_non_admin_role_can_view_assignments_and_proof_photo(self):
        self.client.force_login(self.super_citizen)
        self.assertEqual(self.client.get(reverse("repairs:assignments")).status_code, 200)
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"proof"), "ContentType": "image/jpeg"}):
            res = self.client.get(reverse("repairs:proof_photo", args=[self.attempt.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(b"".join(res.streaming_content), b"proof")
