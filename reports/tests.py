import time
from io import BytesIO, StringIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from accounts.models import User
from registry.models import CityDistrict, DamageCatalog, RoadReport, Street
from reports.models import SubmissionLog


class RegistrySubmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(email="a@example.test", full_name="Citizen A", role="citizen")
        cls.other = User.objects.create_user(email="b@example.test", full_name="Citizen B", role="citizen")
        cls.official = User.objects.create_user(email="m@example.test", full_name="Official", role="municipal_official")
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = CityDistrict.objects.get(code="DEMO_RUSE")
        cls.east = CityDistrict.objects.get(code="DEMO_RUSE_EAST")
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
        self.assertEqual((CityDistrict.objects.count(), Street.objects.count()), (2, 2))

    def test_location_choices_checked_before_upload(self):
        result = self.client.get(reverse("reports:geocode"), {"lat": 43.84, "lng": 25.96})
        self.assertEqual({d["id"] for d in result.json()["districts"]}, {self.west.pk, self.east.pk})
        for coords in [{"lon": "25.96"}, {"lon": "25.95", "district": self.east.pk},
                       {"lon": "23.32"}, {"lon": "181"}, {"catalog": ""}]:
            self.assertEqual(self.submit(**coords).status_code, 400)
        self.save.assert_not_called()
        self.assertFalse(SubmissionLog.objects.exists())
        self.assertEqual(self.submit("25.96", district=self.east.pk).status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual((report.district_id, report.street.district_id), (self.east.pk, self.east.pk))

    def test_no_street_within_thirty_metres(self):
        self.assertEqual(self.submit(lat="43.845").status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual(report.district, self.west)
        self.assertIsNone(report.street_id)

    def test_verify_two_same_named_streets_and_keep_originals_private(self):
        for lon in ["25.95", "25.97"]:
            self.assertEqual(self.submit(lon).status_code, 302)
        west = RoadReport.objects.get(district=self.west)
        east = RoadReport.objects.get(district=self.east)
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
        self.assertEqual(self.client.get(reverse("damages:map_geojson")).json()["features"], [])
        self.client.force_login(self.official)
        self.assertContains(self.client.get(reverse("reports:moderation")), detail)
        self.assertEqual(self.client.get(verify).status_code, 405)
        for report in [west, east]:
            self.assertEqual(self.client.post(reverse("reports:registry_verify", args=[report.pk])).status_code, 302)
        self.client.logout()
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual({(f["properties"]["district"], f["properties"]["street_name"]) for f in features},
                         {(d.name_bg, "Демонстрационна") for d in [self.west, self.east]})
        self.assertNotIn(self.save.return_value, str(features))

    @patch("reports.views.photos.delete")
    @patch("reports.views.antispam.log_submission", side_effect=RuntimeError("test rollback"))
    def test_failed_submission_removes_original_and_rolls_back(self, log, delete):
        with self.assertLogs("reports.views", level="ERROR"):
            self.assertEqual(self.submit().status_code, 503)
        self.assertFalse(RoadReport.objects.exists())
        delete.assert_called_once_with(self.save.return_value)
