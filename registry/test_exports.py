import csv
import io
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import User, UserRole
from . import workflow as flow
from .models import BOQItem, DamageCatalog, DamageDetection, RepairTask, RoadReport, Street, Zone


class ExportEndpointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.official = User.objects.get(role=UserRole.MUNICIPAL_OFFICIAL)
        cls.worker = User.objects.get(role=UserRole.CONTRACTOR)
        cls.citizen = User.objects.get(role=UserRole.CITIZEN)
        cls.admin = User.objects.filter(role=UserRole.ADMIN).first() or User.objects.create_superuser(
            email="export-admin@patch.local", full_name="Export Admin", password="admin-password-123"
        )
        cls.west = Zone.objects.get(code="DEMO_RUSE")
        cls.east = Zone.objects.get(code="DEMO_RUSE_EAST")
        cls.west_street = cls.west.street_set.get()
        cls.task = RepairTask.objects.get(task_number="DEMO-RUSE-001")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")

        # Add an extra verified report on west street for pagination bypass & filter tests.
        cls.extra_report = flow.submit(
            cls.citizen.pk,
            cls.pothole.pk,
            Point(25.9502, 43.8401, srid=4326),
            "https://private.example/extra-export.jpg",
        )
        flow.moderate(cls.official.pk, cls.extra_report.pk, "verified", "Проверено")
        cls.extra_detection = DamageDetection.objects.create(
            report=cls.extra_report,
            catalog=cls.pothole,
            confidence=Decimal("0.950"),
            raw_bbox=[0.1, 0.1, 0.4, 0.4],
            estimated_area_sqm=Decimal("2.000"),
            estimated_depth_cm=Decimal("5.00"),
            estimated_repair_cost=Decimal("100.00"),
            is_selected=True,
            is_confirmed_by_human=True,
            analysis_source="boq_builder_v1",
        )
        BOQItem.objects.create(
            detection=cls.extra_detection,
            item_type="material",
            material_or_service="Плътен асфалтобетон",
            quantity=Decimal("2.000"),
            unit="м²",
            unit_rate=Decimal("50.00"),
        )

        # Also add a verified report in the east zone so map filter tests can distinguish zones.
        cls.east_report = flow.submit(
            cls.citizen.pk,
            cls.pothole.pk,
            Point(25.97, 43.84, srid=4326),
            "https://private.example/east-export.jpg",
        )
        flow.moderate(cls.official.pk, cls.east_report.pk, "verified", "Проверено")

        # And a report without an assigned street in east zone.
        cls.without_street_report = flow.submit(
            cls.citizen.pk,
            cls.pothole.pk,
            Point(25.97, 43.845, srid=4326),
            "https://private.example/no-street-export.jpg",
        )
        flow.moderate(cls.official.pk, cls.without_street_report.pk, "verified", "Проверено")

    def _export_urls(self):
        return [
            reverse("damages:statistics_export"),
            reverse("damages:stat_zone_export", args=[self.west.pk]),
            reverse("damages:stat_street_export", args=[self.west.pk, self.west_street.pk]),
            reverse("damages:stat_without_street_export", args=[self.east.pk]),
            reverse("damages:stat_outside_export"),
            reverse("damages:register_export"),
            reverse("damages:map_export"),
            reverse("reports:registry_estimate_export", args=[self.extra_report.pk]),
            reverse("repairs:assignments_export"),
            reverse("repairs:assignment_export", args=[self.task.pk]),
        ]

    def _page_urls(self):
        return [
            reverse("damages:statistics"),
            reverse("damages:stat_zone", args=[self.west.pk]),
            reverse("damages:stat_street", args=[self.west.pk, self.west_street.pk]),
            reverse("damages:stat_outside"),
            reverse("damages:register"),
            reverse("damages:map"),
            reverse("reports:registry_detail", args=[self.extra_report.pk]),
            reverse("repairs:assignments"),
            reverse("repairs:assignment", args=[self.task.pk]),
        ]

    def test_permissions_and_ui_visibility(self):
        # Anonymous redirects to login
        for url in self._export_urls():
            resp = self.client.get(f"{url}?format=csv")
            self.assertEqual(resp.status_code, 302, url)

        # Citizen and Contractor get 403 and do not see the export menu
        for user in (self.citizen, self.worker):
            self.client.force_login(user)
            for url in self._export_urls():
                resp = self.client.get(f"{url}?format=csv")
                self.assertEqual(resp.status_code, 403, f"{user.role} -> {url}")
            for page_url in self._page_urls():
                page = self.client.get(page_url)
                if page.status_code == 200:
                    self.assertNotContains(page, 'class="export-menu"')
                    self.assertNotContains(page, 'data-export-format="')

        # Municipal official and Admin get 200 on every endpoint in all 3 formats
        for user in (self.official, self.admin):
            self.client.force_login(user)
            for url in self._export_urls():
                for fmt in ("xlsx", "csv", "pdf"):
                    resp = self.client.get(f"{url}?format={fmt}")
                    self.assertEqual(resp.status_code, 200, f"{user.role} -> {url}?format={fmt}")
                    self.assertIn("attachment;", resp["Content-Disposition"])
                    self.assertIn("no-store", resp["Cache-Control"])
                    if fmt == "pdf":
                        self.assertTrue(resp.content.startswith(b"%PDF-"))
                self.assertEqual(self.client.get(f"{url}?format=xml").status_code, 400)
            for page_url in self._page_urls():
                page = self.client.get(page_url)
                self.assertEqual(page.status_code, 200, page_url)
                self.assertContains(page, 'class="export-menu"')

    @patch("PATCH.pagination.PAGE_SIZE", 1)
    def test_exports_bypass_pagination(self):
        self.client.force_login(self.official)
        resp = self.client.get(reverse("damages:stat_street_export", args=[self.west.pk, self.west_street.pk]), {"format": "csv"})
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        public_reports = RoadReport.objects.filter(
            zone=self.west, street=self.west_street,
            status__in=("verified", "assigned_to_task", "repaired_by_contractor", "awaiting_inspection", "repaired"),
        )
        expected_count = public_reports.count()
        self.assertGreater(expected_count, 1)
        self.assertEqual(len(rows) - 1, expected_count)

        history = self.client.get(reverse("damages:stat_street_export", args=[self.west.pk, self.west_street.pk]),
                                  {"format": "csv", "show": "fixed"})
        history_rows = list(csv.reader(io.StringIO(history.content.decode("utf-8-sig"))))
        repaired_count = public_reports.filter(status="repaired").count()
        self.assertGreater(repaired_count, 1)
        self.assertEqual(len(history_rows) - 1, repaired_count)
        self.assertLess(len(history_rows), len(rows))

    def test_zone_export_respects_segment_filters(self):
        self.client.force_login(self.official)
        empty_street = Street.objects.create(zone=self.west, name_bg="Контролна отсечка")
        url = reverse("damages:stat_zone_export", args=[self.west.pk])
        street_name = f"{self.west_street.street_type} {self.west_street.name_bg}"
        empty_name = f"{empty_street.street_type} {empty_street.name_bg}"
        for show, present, absent in (("fixed", street_name, empty_name), ("empty", empty_name, street_name)):
            with self.subTest(show=show):
                response = self.client.get(url, {"format": "csv", "show": show})
                self.assertEqual(response.status_code, 200)
                rows = csv.reader(io.StringIO(response.content.decode("utf-8-sig")))
                names = {row[0] for row in rows if row}
                self.assertIn(present, names)
                self.assertNotIn(absent, names)

    def test_map_export_respects_zone_and_status_filters(self):
        self.client.force_login(self.official)
        url = reverse("damages:map_export")
        resp = self.client.get(url, {"show": "open", "zone": str(self.east.pk), "format": "csv"})
        self.assertEqual(resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        data_rows = rows[1:]
        self.assertEqual(len(data_rows), 2)
        for row in data_rows:
            self.assertEqual(row[0], self.east.name_bg)

    def test_kss_export_includes_boq_and_vat(self):
        self.client.force_login(self.official)
        url = reverse("reports:registry_estimate_export", args=[self.extra_report.pk])
        xlsx = self.client.get(url, {"format": "xlsx"})
        self.assertEqual(xlsx.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx.content))
        flat = [cell.value for row in wb.worksheets[0].iter_rows() for cell in row if cell.value is not None]
        self.assertIn("Плътен асфалтобетон", flat)
        self.assertIn(100.0, flat)
        self.assertIn(20.0, flat)
        self.assertIn(120.0, flat)

    def test_exports_work_in_english(self):
        self.client.force_login(self.admin)
        self.client.cookies["django_language"] = "en"
        for url in self._export_urls():
            resp = self.client.get(f"{url}?format=pdf")
            self.assertEqual(resp.status_code, 200, url)
            self.assertTrue(resp.content.startswith(b"%PDF-"))
