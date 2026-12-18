from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase, TestCase
from django.utils import translation

from .models import DamageCatalog, RoadReport, Street, Zone
from .templatetags.app_text import app_text


class StreetRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Synthetic rectangle near Ruse, not an administrative boundary.
        cls.boundary = MultiPolygon(Polygon.from_bbox((25.94, 43.83, 25.96, 43.85)), srid=4326)
        cls.zone = Zone.objects.create(
            code="TEST_A", name_bg="Тестова зона А", boundary_geom=cls.boundary
        )

    def test_lookup_by_gps(self):
        zones = Zone.objects.filter(boundary_geom__covers=Point(25.95, 43.84, srid=4326))
        self.assertEqual(zones.get(), self.zone)
        self.assertFalse(Zone.objects.filter(boundary_geom__covers=Point(25.90, 43.80, srid=4326)).exists())

    def test_street_unique_inside_zone(self):
        Street.objects.create(zone=self.zone, name_bg="Тестова")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Street.objects.create(zone=self.zone, name_bg="Тестова")
        with self.assertRaises(ProtectedError):
            self.zone.delete()

    def test_same_street_name_in_two_zones(self):
        second = Zone.objects.create(
            code="TEST_B", name_bg="Тестова зона Б", boundary_geom=self.boundary
        )
        for zone in (self.zone, second):
            Street.objects.create(zone=zone, name_bg="Тестова")
        self.assertEqual(Street.objects.filter(name_bg="Тестова").count(), 2)


class AppTextTests(SimpleTestCase):
    def test_saved_app_phrases_follow_the_language_and_typed_text_stays(self):
        with translation.override("en"):
            self.assertEqual(app_text("Подаване на сигнал"), "Report submitted")
            self.assertEqual(app_text("Дупка пред входа"), "Дупка пред входа")
        with translation.override("bg"):
            self.assertEqual(app_text("Approved after review"), "Одобрен след преглед")


class AnnotatedPhotoConstraintTests(TestCase):
    def test_annotated_image_url_requires_https_when_set(self):
        catalog = DamageCatalog.objects.create(damage_code="TEST_PHOTO", name_bg="Тест", category="road_surface")
        point = Point(25.95, 43.84, srid=4326)
        base = {
            "catalog": catalog,
            "geom": point,
            "original_image_url": "https://storage.example/patch-originals/originals/" + ("a" * 32),
        }
        r_none = RoadReport.objects.create(**base, annotated_image_url=None)
        r_empty = RoadReport.objects.create(**base, annotated_image_url="")
        r_https = RoadReport.objects.create(**base, annotated_image_url="https://storage.example/safe.jpg")
        self.assertIsNone(r_none.annotated_image_url)
        self.assertEqual(r_empty.annotated_image_url, "")
        self.assertTrue(r_https.annotated_image_url.startswith("https://"))

        for bad_url in ("http://storage.example/insecure.jpg", "javascript:alert(1)"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    RoadReport.objects.create(**base, annotated_image_url=bad_url)
