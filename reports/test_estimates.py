from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings, tag
from django.urls import reverse

from accounts.models import User
from registry import patch_cost, universal_cost, workflow
from registry.demo_geography import seed_geography
from registry.models import BOQItem, Contract, DamageCatalog, DamageDetection, PriceBook, RoadReport
from registry.management.commands.import_prices import DEFAULT_FILE, amount as import_amount
from openpyxl import load_workbook


@tag("owner_db")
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
        catalog_url = reverse("damages:catalog")
        first_page = self.client.get(catalog_url)
        self.assertContains(first_page, '<span class="tab-count">34</span>', html=True)
        first_entries = first_page.context["entries"]
        self.assertEqual(first_entries.paginator.count, 34)
        self.assertEqual(len(first_entries), 25)
        self.assertContains(first_page, "№28")
        self.assertContains(first_page, "24,80")

        second_page = self.client.get(catalog_url, {"tab": "prices", "page": 2})
        self.assertContains(second_page, '<span class="tab-count">34</span>', html=True)
        second_entries = second_page.context["entries"]
        self.assertEqual(second_entries.number, 2)
        self.assertEqual(len(second_entries), 9)

    @override_settings(DEBUG=True)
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

    @override_settings(DEBUG=True)
    def test_failed_demo_rolls_back_findings_and_leaves_original_private(self):
        with patch.object(BOQItem.objects, "create", side_effect=RuntimeError("storage failure")):
            with self.assertRaises(RuntimeError):
                self.client.post(self.demo)
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "submitted")
        self.assertFalse(self.source.damagedetection_set.exists())
        self.assertTrue(all(f["properties"]["review"]
                            for f in self.client.get(reverse("damages:map_geojson")).json()["features"]))

    @override_settings(DEBUG=False)
    def test_demo_analysis_returns_404_when_debug_is_false(self):
        response = self.client.post(self.demo)
        self.assertEqual(response.status_code, 404)
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "submitted")
        self.assertFalse(self.source.damagedetection_set.exists())

    def test_universal_quick_estimate_uses_custom_base_and_manual_rates(self):
        lamp = DamageCatalog.objects.get(damage_code="STREETLIGHT_OUT")
        manhole = DamageCatalog.objects.get(damage_code="MANHOLE_ROAD")
        first = workflow.submit(self.citizen.pk, lamp.pk, Point(25.95, 43.84, srid=4326), "https://private.example/lamp1")
        url = reverse("reports:universal_estimate", args=[first.pk])
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.post(url, {"mode": "quick", "quantity": "2"}).status_code, 403)
        self.client.force_login(self.official)
        self.assertContains(self.client.get(reverse("reports:registry_detail", args=[first.pk])), url)
        self.assertEqual(self.client.post(url, {"mode": "quick", "quantity": "2"}).status_code, 400)
        preview = self.client.post(url, {"mode": "quick", "quantity": "2", "unit_rate": "120.50", "action": "preview"})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.context["total"], Decimal("241.00"))
        changed = self.client.post(url, {
            "mode": "quick", "quantity": "3", "unit_rate": "120.50",
            "preview": preview.context["preview"], "action": "confirm",
        })
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.context["total"], Decimal("361.50"))
        self.assertFalse(first.damagedetection_set.exists())
        self.assertRedirects(self.client.post(url, {
            "mode": "quick", "quantity": "3", "unit_rate": "120.50",
            "preview": changed.context["preview"], "action": "confirm",
        }), reverse("reports:registry_detail", args=[first.pk]))
        first.refresh_from_db()
        finding = DamageDetection.objects.get(report=first)
        self.assertEqual((first.status, finding.analysis_source, finding.detected_items_count, finding.estimated_repair_cost),
                         ("verified", "manual_rate_v1", 3, Decimal("361.50")))

        DamageCatalog.objects.filter(pk=lamp.pk).update(custom_price=Decimal("150.00"))
        second = workflow.submit(self.citizen.pk, lamp.pk, Point(25.951, 43.84, srid=4326), "https://private.example/lamp2")
        second_url = reverse("reports:universal_estimate", args=[second.pk])
        p2 = self.client.post(second_url, {"mode": "quick", "quantity": "2", "action": "preview"})
        self.assertEqual(p2.context["total"], Decimal("300.00"))
        self.client.post(second_url, {"mode": "quick", "quantity": "2", "preview": p2.context["preview"], "action": "confirm"})
        self.assertEqual((second.damagedetection_set.get().analysis_source, second.damagedetection_set.get().estimated_repair_cost),
                         ("custom_price_v1", Decimal("300.00")))

        third = workflow.submit(self.citizen.pk, manhole.pk, Point(25.952, 43.84, srid=4326), "https://private.example/manhole")
        third_url = reverse("reports:universal_estimate", args=[third.pk])
        p3 = self.client.post(third_url, {"mode": "quick", "quantity": "2", "action": "preview"})
        self.assertEqual(p3.context["total"], Decimal("187.76"))
        self.client.post(third_url, {"mode": "quick", "quantity": "2", "preview": p3.context["preview"], "action": "confirm"})
        f3 = third.damagedetection_set.get()
        self.assertEqual((f3.analysis_source, f3.detected_items_count, f3.estimated_repair_cost),
                         ("catalog_rate_v1", 2, Decimal("187.76")))
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_count, estimated_eur FROM patch_street_budget")
            self.assertEqual(cursor.fetchall(), [(3, Decimal("849.26"))])

    def test_universal_boq_builder_with_price_entries_and_custom_lines(self):
        call_command("import_prices")
        book = PriceBook.objects.get()
        curb = DamageCatalog.objects.get(damage_code="BROKEN_CURB")
        report = workflow.submit(self.citizen.pk, curb.pk, Point(25.95, 43.84, srid=4326), "https://private.example/curb")
        url = reverse("reports:universal_estimate", args=[report.pk])
        self.assertEqual(self.client.post(url, {"mode": "boq", "price_level": "rate"}).status_code, 400)

        items = {entry.number: entry for entry in book.priceentry_set.filter(number__in=[3, 23, 25])}
        boq_data = {
            "mode": "boq",
            "price_level": "rate",
            "entry_id[]": [str(items[3].pk), str(items[23].pk), str(items[25].pk)],
            "entry_qty[]": ["4", "4", "4"],
            "custom_type[]": ["labor"],
            "custom_name[]": ["Транспорт и товарене"],
            "custom_qty[]": ["1"],
            "custom_unit[]": ["курс"],
            "custom_rate[]": ["30.00"],
            "action": "preview",
        }
        preview = self.client.post(url, boq_data)
        self.assertEqual(preview.status_code, 200)
        # 4 * 6.00 + 4 * 9.41 + 4 * 13.62 + 30.00 = 24.00 + 37.64 + 54.48 + 30.00 = 146.12
        self.assertEqual(preview.context["total"], Decimal("146.12"))

        self.assertRedirects(
            self.client.post(url, {**boq_data, "preview": preview.context["preview"], "action": "confirm"}),
            reverse("reports:registry_detail", args=[report.pk]),
        )
        report.refresh_from_db()
        finding = DamageDetection.objects.get(report=report)
        self.assertEqual((report.status, finding.analysis_source, finding.estimated_repair_cost),
                         ("verified", "boq_builder_v1", Decimal("146.12")))
        self.assertEqual(finding.boqitem_set.count(), 4)
        self.assertEqual(finding.boqitem_set.filter(price_entry__book=book).count(), 3)
        self.assertEqual(finding.boqitem_set.filter(price_entry__isnull=True).count(), 1)
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_count, estimated_eur FROM patch_street_budget")
            self.assertEqual(cursor.fetchall(), [(1, Decimal("146.12"))])

        second = workflow.submit(self.citizen.pk, curb.pk, Point(25.951, 43.84, srid=4326), "https://private.example/curb2")
        second_url = reverse("reports:universal_estimate", args=[second.pk])
        low_preview = self.client.post(second_url, {
            "mode": "boq", "price_level": "low", "entry_id[]": [str(items[3].pk)], "entry_qty[]": ["2"], "action": "preview",
        })
        high_preview = self.client.post(second_url, {
            "mode": "boq", "price_level": "high", "entry_id[]": [str(items[3].pk)], "entry_qty[]": ["2"], "action": "preview",
        })
        self.assertEqual(low_preview.context["total"], Decimal("3.36"))
        self.assertEqual(high_preview.context["total"], Decimal("19.32"))

    def test_universal_estimate_handles_confirm_value_error_without_500(self):
        lamp = DamageCatalog.objects.get(damage_code="STREETLIGHT_OUT")
        report = workflow.submit(self.citizen.pk, lamp.pk, Point(25.955, 43.84, srid=4326), "https://private.example/lamp-race")
        url = reverse("reports:universal_estimate", args=[report.pk])
        self.client.force_login(self.official)
        preview = self.client.post(url, {"mode": "quick", "quantity": "1", "unit_rate": "50.00", "action": "preview"})
        self.assertEqual(preview.status_code, 200)
        with patch("reports.universal_estimate.universal_cost.confirm", side_effect=ValueError("Already confirmed")):
            conflict = self.client.post(url, {
                "mode": "quick",
                "quantity": "1",
                "unit_rate": "50.00",
                "preview": preview.context["preview"],
                "action": "confirm",
            })
        self.assertEqual(conflict.status_code, 400)
        self.assertIn("Already confirmed", conflict.context["errors"])

    def test_universal_cost_guards_overflow_non_finite_and_empty_lines(self):
        lamp = DamageCatalog.objects.get(damage_code="STREETLIGHT_OUT")
        for bad_rate in (Decimal("99999999.999"), Decimal("NaN"), Decimal("Infinity"), Decimal("-1")):
            with self.subTest(bad_rate=bad_rate):
                with self.assertRaises(ValueError):
                    universal_cost.calculate_quick(lamp, Decimal("1"), manual_rate=bad_rate)
        for bad_qty in (Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(bad_qty=bad_qty):
                with self.assertRaises(ValueError):
                    universal_cost.calculate_quick(lamp, bad_qty, manual_rate=Decimal("10.00"))
        with self.assertRaises(ValueError):
            universal_cost.calculate_boq(
                None, "rate", [], [("material", "Test", Decimal("1"), "бр.", Decimal("99999999.999"))]
            )
        with self.assertRaises(ValueError):
            universal_cost.calculate_boq(
                None, "rate", [], [("material", "Test", Decimal("NaN"), "бр.", Decimal("10.00"))]
            )

        report = workflow.submit(self.citizen.pk, lamp.pk, Point(25.956, 43.84, srid=4326), "https://private.example/u-empty")
        with self.assertRaises(ValueError):
            universal_cost.confirm(self.official.pk, report.pk, [], "manual_rate_v1", {}, {"detected_items_count": 1})
        huge_line = patch_cost.CostLine("material", "Huge", Decimal("1"), "бр.", Decimal("100000000.00"))
        with self.assertRaises(ValueError):
            universal_cost.confirm(self.official.pk, report.pk, [huge_line], "manual_rate_v1", {}, {"detected_items_count": 1})

    def test_measured_estimate_comma_decimals_english_filters_depth_and_constraints(self):
        call_command("import_prices")
        book = PriceBook.objects.get()
        pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        report = workflow.submit(self.citizen.pk, pothole.pk, Point(25.957, 43.84, srid=4326), "https://private.example/comma")
        url = reverse("reports:measured_estimate", args=[report.pk])
        self.client.force_login(self.official)
        values = {"area": "2,5", "thickness": "5,5", "density": "2,4", "hours": "1,5", "labor_rate": "18,5"}

        preview = self.client.post(url, {**values, "action": "preview"}, headers={"accept-language": "en"})
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Dense asphalt concrete (material)")
        self.assertContains(preview, "Vibratory roller compaction (labour)")
        self.assertContains(preview, " t</td>")
        self.assertContains(preview, " h</td>")

        confirm = self.client.post(
            url, {**values, "preview": preview.context["preview"], "action": "confirm"},
            headers={"accept-language": "en"},
        )
        self.assertRedirects(confirm, reverse("reports:registry_detail", args=[report.pk]))
        finding = report.damagedetection_set.get()
        self.assertEqual(finding.estimated_area_sqm, Decimal("2.500"))
        self.assertEqual(finding.estimated_depth_cm, Decimal("5.50"))

        with self.assertRaises(ValueError):
            patch_cost.confirm(self.official.pk, report.pk, book, {}, [])

        with self.assertRaises(IntegrityError), transaction.atomic():
            DamageDetection.objects.create(
                report=report, catalog=pothole, confidence=1, raw_bbox=[], estimated_length_m=Decimal("-0.500")
            )

    @override_settings(DEBUG=True)
    def test_secondary_finding_confirm_after_assignment_unit_and_cross_catalog_guard(self):
        from datetime import timedelta
        from django.utils import timezone
        from io import StringIO

        call_command("seed_patch", stdout=StringIO())
        pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        curb = DamageCatalog.objects.get(damage_code="BROKEN_CURB")

        # Cross-catalog unconfirmed finding must block verifying the source report.
        r_cross = workflow.submit(self.citizen.pk, pothole.pk, Point(25.958, 43.84, srid=4326), "https://private.example/cross")
        curb_only = DamageDetection.objects.create(
            report=r_cross, catalog=curb, confidence=Decimal("0.9"), raw_bbox=[], estimated_length_m=Decimal("2")
        )
        BOQItem.objects.create(
            detection=curb_only, item_type="material", material_or_service="Бетонов пътен бордюр 15/25",
            quantity=Decimal("2"), unit="м", unit_rate=Decimal("9.41"),
        )
        self.client.force_login(self.official)
        blocked = self.client.post(
            reverse("reports:registry_detail", args=[r_cross.pk]),
            {"status": "verified", "reason": "Skip estimate"},
        )
        self.assertEqual(blocked.status_code, 400)
        r_cross.refresh_from_db()
        self.assertEqual(r_cross.status, "submitted")

        # Secondary finding can still be confirmed after primary report is assigned_to_task, and uses unit "м".
        self.client.post(reverse("reports:demo_analysis", args=[self.source.pk]))
        pothole_finding = self.source.damagedetection_set.get(catalog=pothole)
        curb_finding = self.source.damagedetection_set.get(catalog=curb)
        self.assertEqual(set(curb_finding.boqitem_set.values_list("unit", flat=True)), {"м"})

        self.client.post(reverse("reports:confirm_estimate", args=[self.source.pk, pothole_finding.pk]))
        contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")
        workflow.assign(
            self.official.pk, "PATCH-S3-SEC", contract.pk, [self.source.pk], timezone.now() + timedelta(days=5)
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "assigned_to_task")

        detail_page = self.client.get(reverse("reports:registry_detail", args=[self.source.pk]))
        confirm_secondary_url = reverse("reports:confirm_estimate", args=[self.source.pk, curb_finding.pk])
        self.assertContains(detail_page, confirm_secondary_url)
        self.assertRedirects(
            self.client.post(confirm_secondary_url),
            reverse("reports:registry_detail", args=[self.source.pk]),
        )
        child = RoadReport.objects.get(source_report=self.source)
        self.assertEqual((child.catalog_id, child.status), (curb.pk, "verified"))

    def test_import_prices_rejects_booleans_and_overflow_and_parses_midpoint_formulas(self):
        for bad_value in (True, False, Decimal("99999999.999"), float("inf"), float("nan")):
            with self.subTest(bad_value=bad_value):
                with self.assertRaises(CommandError):
                    import_amount(bad_value, 5)

        with TemporaryDirectory() as tmp:
            bool_num_path = Path(tmp) / "bool_num.xlsx"
            wb = load_workbook(DEFAULT_FILE)
            wb["Ценоразпис"]["A5"] = True
            wb.save(bool_num_path)
            wb.close()
            with self.assertRaises(CommandError):
                call_command("import_prices", str(bool_num_path))

            bool_price_path = Path(tmp) / "bool_price.xlsx"
            wb = load_workbook(DEFAULT_FILE)
            wb["Ценоразпис"]["E5"] = True
            wb.save(bool_price_path)
            wb.close()
            with self.assertRaises(CommandError):
                call_command("import_prices", str(bool_price_path))

            formula_path = Path(tmp) / "flexible_formulas.xlsx"
            wb = load_workbook(DEFAULT_FILE)
            wb["Ценоразпис"]["F8"] = " =average($e8, $g8) "
            wb["Ценоразпис"]["F9"] = "=(E9+G9)/2"
            wb.save(formula_path)
            wb.close()
            call_command("import_prices", str(formula_path))
            book = PriceBook.objects.get()
            self.assertEqual(book.priceentry_set.count(), 34)
