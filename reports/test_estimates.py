from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from registry import workflow
from registry.demo_geography import seed_geography
from registry.models import BOQItem, DamageCatalog, RoadReport
from registry.models import PriceBook
from registry.management.commands.import_prices import DEFAULT_FILE
from openpyxl import load_workbook


class DemoEstimateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed_geography()
        cls.citizen = User.objects.create_user(email="resident@example.test", full_name="Resident", role="citizen")
        cls.official = User.objects.create_user(email="reviewer@example.test", full_name="Reviewer",
                                               role="municipal_official")
        cls.source = workflow.submit(cls.citizen.pk, DamageCatalog.objects.get(damage_code="POTHOLE").pk,
                                     Point(25.95, 43.84, srid=4326), "https://private.example/photo")

    def setUp(self):
        self.client.force_login(self.official)
        self.demo = reverse("reports:demo_analysis", args=[self.source.pk])
        self.detail = reverse("reports:registry_detail", args=[self.source.pk])

    def test_measured_patch_preview_confirm_and_import_new_rates(self):
        url = reverse("reports:measured_estimate", args=[self.source.pk])
        values = {"area": "2", "thickness": "5", "density": "2.4", "hours": "1.5", "labor_rate": "18"}
        self.assertEqual(self.client.post(url, values).status_code, 400)
        call_command("import_prices")
        call_command("import_prices")
        book = PriceBook.objects.get()
        self.assertEqual(book.priceentry_set.count(), 34)
        self.assertTrue(book.priceentry_set.get(number=16).includes_labor_and_materials)
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.post(url, values).status_code, 403)
        self.client.force_login(self.official)
        self.assertEqual(self.client.post(url, {**values, "labor_rate": ""}).status_code, 400)
        small = self.client.post(url, values)
        self.assertEqual(small.context["lines"][0].amount, Decimal("21.12"))
        large_values = {**values, "area": "5", "preview": small.context["preview"], "action": "confirm"}
        large = self.client.post(url, large_values)
        self.assertEqual(large.context["lines"][0].amount, Decimal("52.80"))
        self.assertEqual(large.context["total"], Decimal("127.30"))
        self.assertFalse(self.source.damagedetection_set.exists())
        confirmation = {**large_values, "preview": large.context["preview"]}
        self.assertRedirects(self.client.post(url, confirmation), self.detail)
        self.assertRedirects(self.client.post(url, confirmation), self.detail)
        finding = self.source.damagedetection_set.get()
        self.assertEqual(finding.calculation_inputs["version"], book.sha256)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "updated.xlsx"
            workbook = load_workbook(DEFAULT_FILE)
            workbook["Ценоразпис"]["F14"] = 100
            workbook.save(path)
            workbook.close()
            call_command("import_prices", str(path))
        self.assertEqual(PriceBook.objects.count(), 2)
        line = finding.boqitem_set.get(item_type="material")
        self.assertEqual((line.quantity, line.unit_rate, line.total_line_cost, line.price_entry.book_id),
                         (Decimal("0.600"), Decimal("88"), Decimal("52.80"), book.pk))
        self.assertEqual(finding.estimated_repair_cost, Decimal("127.30"))

    def test_import_prices_syncs_catalog_base_prices_without_overwriting_custom(self):
        pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        marking = DamageCatalog.objects.get(damage_code="ROAD_MARKING")
        DamageCatalog.objects.filter(pk=pothole.pk).update(custom_price=Decimal("41.00"))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "updated_catalog.xlsx"
            workbook = load_workbook(DEFAULT_FILE)
            # Item 16 (row 20): middle price F20 (currently 36.50); Item 28 (row 32): middle price F32 (currently 19.50).
            workbook["Ценоразпис"]["F20"] = 42.25
            workbook["Ценоразпис"]["F32"] = 24.80
            workbook.save(path)
            workbook.close()
            call_command("import_prices", str(path))
        pothole.refresh_from_db()
        marking.refresh_from_db()
        self.assertEqual(pothole.base_price_per_unit, Decimal("42.25"))
        self.assertEqual(pothole.custom_price, Decimal("41.00"))
        self.assertEqual(marking.base_price_per_unit, Decimal("24.80"))
        self.client.force_login(self.official)
        response = self.client.get(reverse("damages:catalog"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["entries"]), 34)
        self.assertContains(response, "№28")
        self.assertContains(response, "24,80")

    def test_two_confirmations_share_photo_and_count_each_estimate_once(self):
        self.assertEqual(self.client.get(self.demo).status_code, 405)
        self.client.post(self.demo)
        self.client.post(self.demo)
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "pending_manual_review")
        self.assertEqual(self.source.damagedetection_set.count(), 2)
        self.assertEqual(self.client.post(self.detail, {"status": "verified", "reason": "skip"}).status_code, 400)
        waiting = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertTrue(all(f["properties"]["review"] for f in waiting))
        for code in ("BROKEN_CURB", "POTHOLE"):
            finding = self.source.damagedetection_set.get(catalog__damage_code=code)
            url = reverse("reports:confirm_estimate", args=[self.source.pk, finding.pk])
            self.client.force_login(self.citizen)
            self.assertEqual(self.client.post(url).status_code, 403)
            self.client.force_login(self.official)
            for attempt in range(2):
                self.assertRedirects(self.client.post(url), self.detail)
        child = RoadReport.objects.get(source_report=self.source)
        self.assertEqual((child.catalog.damage_code, child.user_id, child.status, child.original_image_url),
                         ("BROKEN_CURB", self.citizen.pk, "verified", self.source.original_image_url))
        self.assertIsNone(child.parent_report_id)
        self.client.force_login(self.citizen)
        response = self.client.get(self.detail)
        self.assertEqual(response.context["confirmed_total"], Decimal("129.21"))
        self.assertContains(response, reverse("reports:registry_detail", args=[child.pk]))
        features = self.client.get(reverse("damages:map_geojson"))
        self.assertNotContains(features, self.source.original_image_url)
        self.assertEqual(len(features.json()["features"]), 2)
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_count, estimated_eur FROM patch_street_budget")
            self.assertEqual(cursor.fetchall(), [(2, Decimal("129.21"))])

    def test_failed_demo_rolls_back_findings_and_leaves_original_private(self):
        with patch.object(BOQItem.objects, "create", side_effect=RuntimeError("storage failure")):
            with self.assertRaises(RuntimeError):
                self.client.post(self.demo)
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "submitted")
        self.assertFalse(self.source.damagedetection_set.exists())
        self.assertTrue(all(f["properties"]["review"]
                            for f in self.client.get(reverse("damages:map_geojson")).json()["features"]))
