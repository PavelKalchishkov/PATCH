import time
from io import BytesIO, StringIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from accounts.models import User
from registry.models import Zone, DamageCatalog, DamageDetection, RoadReport, Street
from reports.models import SubmissionLog


class RegistrySubmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(email="a@example.test", full_name="Citizen A", role="citizen")
        cls.other = User.objects.create_user(email="b@example.test", full_name="Citizen B", role="citizen")
        cls.official = User.objects.create_user(email="m@example.test", full_name="Official", role="municipal_official")
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")
        cls.east = Zone.objects.get(code="DEMO_RUSE_EAST")
        buffer = BytesIO()
        Image.effect_noise((320, 320), 60).save(buffer, "JPEG")
        cls.photo = buffer.getvalue()

    def setUp(self):
        self.client.force_login(self.citizen)
        storage = patch("reports.views.photos.save", return_value="https://storage.example/original")
        self.save = storage.start()
        self.addCleanup(storage.stop)

    def submit(self, lon="25.95", lat="43.84", **extra):
        data = {"catalog": self.damage.pk, "latitude": lat, "longitude": lon, "location_accuracy": 3,
                "captured_at": int(time.time() * 1000),
                "original_image": SimpleUploadedFile("damage.jpg", self.photo, content_type="image/jpeg")}
        return self.client.post(reverse("reports:submit"), {**data, **extra})

    def test_seed_is_repeatable_and_keeps_catalog_edits(self):
        DamageCatalog.objects.filter(pk=self.damage.pk).update(base_price_per_unit=17)
        call_command("seed_geography", stdout=StringIO())
        self.damage.refresh_from_db()
        self.assertEqual(self.damage.base_price_per_unit, 17)
        self.assertEqual(DamageCatalog.objects.values("category").distinct().count(), 6)
        self.assertEqual((Zone.objects.count(), Street.objects.count()), (2, 2))

    def test_location_choices_checked_before_upload(self):
        result = self.client.get(reverse("reports:geocode"), {"lat": 43.84, "lng": 25.96})
        self.assertEqual({d["id"] for d in result.json()["zones"]}, {self.west.pk, self.east.pk})
        for coords in [{"lon": "25.96"}, {"lon": "25.95", "zone": self.east.pk},
                       {"lon": "181"}, {"catalog": ""}]:
            self.assertEqual(self.submit(**coords).status_code, 400)
        self.save.assert_not_called()
        self.assertFalse(SubmissionLog.objects.exists())
        self.assertEqual(self.submit("25.96", zone=self.east.pk).status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual((report.zone_id, report.street.zone_id), (self.east.pk, self.east.pk))
        # Outside every zone the report is taken, without a zone or street.
        self.assertEqual(self.submit("23.32").status_code, 302)
        self.assertEqual(RoadReport.objects.filter(zone=None, street=None).count(), 1)

    def test_no_street_within_thirty_metres(self):
        self.assertEqual(self.submit(lat="43.845").status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual(report.zone, self.west)
        self.assertIsNone(report.street_id)

    def test_ruse_crossroads_choice_is_validated_and_saved(self):
        call_command("loaddata", "ruse_crossroads_test", verbosity=0)
        lon, lat = "25.9754207", "43.8454665"
        zone = Zone.objects.get(code="PILOT_RODINA_1")
        neighbour = Zone.objects.get(code="PILOT_ZDRAVETS")
        candidates = self.client.get(reverse("reports:geocode"), {"lng": lon, "lat": lat}).json()
        for area in (zone, neighbour):
            self.assertIn(area.pk, [d["id"] for d in candidates["zones"]])
            self.assertEqual({s["name_bg"] for s in candidates["streets"] if s["zone_id"] == area.pk},
                             {"Тича", "Чипровци"})
        selected = Street.objects.get(zone=zone, name_bg="Чипровци")
        wrong_area = Street.objects.get(zone=neighbour, name_bg=selected.name_bg)
        for choice in ({}, {"street": wrong_area.pk}, {"street": selected.pk + 100_000}):
            response = self.submit(lon, lat, zone=zone.pk, **choice)
            self.assertEqual(response.status_code, 400)
            self.assertIn("street", response.context["form"].errors)
        # Both submitted IDs are genuine and belong together, but the fix is too far from the street.
        far = self.submit("25.95", "43.845", zone=self.west.pk, street=Street.objects.get(zone=self.west).pk)
        self.assertIn("street", far.context["form"].errors)
        self.save.assert_not_called()
        response = self.submit(lon, lat, zone=zone.pk, street=selected.pk)
        self.assertEqual(response.status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual((report.street_id, report.zone_id), (selected.pk, zone.pk))
        self.assertEqual(report.geom.coords, (float(lon), float(lat)))
        self.assertContains(self.client.get(response.url), selected.name_bg)

    def test_verify_two_same_named_streets_and_keep_originals_private(self):
        for lon in ["25.95", "25.97"]:
            self.assertEqual(self.submit(lon).status_code, 302)
        west = RoadReport.objects.get(zone=self.west)
        east = RoadReport.objects.get(zone=self.east)
        self.assertNotEqual(west.street_id, east.street_id)
        detail = reverse("reports:registry_detail", args=[west.pk])
        photo = reverse("reports:original", args=[west.pk])
        verify = reverse("reports:registry_verify", args=[west.pk])
        self.assertContains(self.client.get(reverse("reports:mine")), detail)
        self.assertEqual(self.client.post(verify).status_code, 403)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("reports:mine")), detail)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(photo).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(photo).status_code, 302)
        # Waiting reports are on the map, without a way to their photo or page.
        waiting = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual({(f["properties"]["review"], f["properties"]["url"], f["properties"]["photo"])
                          for f in waiting}, {(True, "", "")})
        self.client.force_login(self.official)
        self.assertContains(self.client.get(reverse("reports:moderation")), f"?report={west.pk}")
        self.assertEqual(self.client.get(verify).status_code, 405)
        self.assertEqual(self.client.post(verify).status_code, 400)
        for report in [west, east]:
            url = reverse("reports:registry_verify", args=[report.pk])
            self.assertEqual(self.client.post(url, {"reason": "Checked original"}).status_code, 302)
        self.client.logout()
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual({(f["properties"]["zone"], f["properties"]["street_name"]) for f in features},
                         {(d.name_bg, "Демонстрационна") for d in [self.west, self.east]})
        self.assertNotIn(self.save.return_value, str(features))

    def test_review_and_audit_through_site(self):
        self.submit()
        report = RoadReport.objects.get()
        detail = reverse("reports:registry_detail", args=[report.pk])
        manual = {"status": "pending_manual_review", "reason": "Check the location"}
        self.assertEqual(self.client.post(detail, manual).status_code, 403)
        self.client.force_login(self.official)
        self.assertEqual(self.client.post(detail, {**manual, "reason": "  "}).status_code, 400)
        self.assertEqual(self.client.post(detail, manual).status_code, 302)
        self.assertContains(self.client.get(reverse("reports:moderation")), f"?report={report.pk}")
        self.assertEqual(self.client.post(detail, manual).status_code, 400)
        self.assertEqual(self.client.post(detail, {"priority": "high", "reason": "Traffic risk"}).status_code, 302)
        admin = User.objects.create_user(email="admin@example.test", full_name="Admin", role="admin")
        self.client.force_login(admin)
        self.assertEqual(self.client.post(detail, {"priority": "critical", "reason": "Urgent"}).status_code, 400)
        rejection = {"status": "rejected", "reason": "Outside municipal scope"}
        self.assertEqual(self.client.post(detail, rejection).status_code, 302)
        self.assertEqual(self.client.post(detail, {"status": "verified", "reason": "Retry"}).status_code, 400)
        self.assertNotContains(self.client.get(reverse("reports:moderation")), f"?report={report.pk}")
        entry = report.reporthistory_set.get(new_status="rejected")
        self.assertEqual((entry.old_status, entry.changed_by_user, entry.change_reason),
                         ("pending_manual_review", admin, rejection["reason"]))
        priority = report.reporthistory_set.get(old_priority="medium", new_priority="high")
        self.assertEqual((priority.changed_by_user, priority.change_reason), (self.official, "Traffic risk"))
        self.client.force_login(self.citizen)
        response = self.client.get(detail)
        for value in ["Traffic risk", manual["reason"], rejection["reason"], admin.full_name]:
            self.assertContains(response, value)
        self.assertEqual(self.client.get(reverse("damages:map_geojson")).json()["features"], [])

    def test_confirm_duplicate_and_follow_main_report(self):
        self.submit()
        main = RoadReport.objects.get()
        self.client.force_login(self.other)
        self.submit(lon="25.95006", catalog=DamageCatalog.objects.get(damage_code="CRACK").pk)
        child = RoadReport.objects.get(user=self.other)
        detail = reverse("reports:registry_detail", args=[child.pk])
        main_detail = reverse("reports:registry_detail", args=[main.pk])
        merge = reverse("reports:registry_duplicate", args=[child.pk])
        decision = {"parent": main.pk, "reason": "Same damaged surface"}
        self.assertNotContains(self.client.get(detail), main_detail)
        self.assertEqual(self.client.post(merge, decision).status_code, 403)
        self.client.force_login(self.official)
        self.assertContains(self.client.get(detail), main_detail)
        for report, amount in [(main, 75), (child, 60)]:
            DamageDetection.objects.create(report=report, catalog_id=report.catalog_id, confidence=1,
                                           raw_bbox=[], estimated_repair_cost=amount, is_selected=True)
        self.assertContains(self.client.post(merge, decision, follow=True), decision["reason"])
        child.refresh_from_db()
        self.assertEqual((child.parent_report_id, child.status), (main.pk, "merged_duplicate"))
        self.client.post(merge, decision)
        self.assertEqual(child.reporthistory_set.filter(new_status="merged_duplicate").count(), 1)
        self.assertEqual(self.client.post(main_detail, {"status": "verified", "reason": "Checked"}).status_code, 302)
        main.refresh_from_db()
        for owner, url in [(self.citizen, main_detail), (self.other, detail)]:
            self.client.force_login(owner)
            self.assertContains(self.client.get(url), main.status_label)
            self.assertContains(self.client.get(reverse("reports:mine")), url)
        self.assertEqual(self.client.get(main_detail).status_code, 404)
        self.assertEqual(self.client.get(reverse("reports:original", args=[main.pk])).status_code, 404)
        self.client.logout()
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual([f["properties"]["id"] for f in features], [str(main.pk)])
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_count, estimated_eur FROM patch_street_budget WHERE street_id=%s",
                           [main.street_id])
            self.assertEqual(cursor.fetchall(), [(1, 75)])

    def test_candidates_exclude_other_categories_distant_and_closed_reports(self):
        self.submit()
        child = RoadReport.objects.get()
        self.client.force_login(self.other)
        self.submit(catalog=DamageCatalog.objects.get(damage_code="FALLEN_TREE").pk)
        self.submit(lon="25.951")
        self.submit(lon="25.95003")
        near = RoadReport.objects.latest("created_at")
        detail = reverse("reports:registry_detail", args=[child.pk])
        merge = reverse("reports:registry_duplicate", args=[child.pk])
        self.client.force_login(self.official)
        candidates = self.client.get(detail).context["candidates"]
        self.assertEqual([report.pk for report, _ in candidates], [near.pk])
        self.client.post(reverse("reports:registry_detail", args=[near.pk]), {"status": "rejected", "reason": "Closed"})
        for parent in RoadReport.objects.all():
            self.client.post(merge, {"parent": parent.pk, "reason": "Stale selection"})
        child.refresh_from_db()
        self.assertIsNone(child.parent_report_id)
        self.assertFalse(self.client.get(detail).context["candidates"])

    @patch("reports.views.photos.delete")
    @patch("reports.views.antispam.log_submission", side_effect=RuntimeError("test rollback"))
    def test_failed_submission_removes_original_and_rolls_back(self, log, delete):
        with self.assertLogs("reports.views", level="ERROR"):
            self.assertEqual(self.submit().status_code, 503)
        self.assertFalse(RoadReport.objects.exists())
        delete.assert_called_once_with(self.save.return_value)
