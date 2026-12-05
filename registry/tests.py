from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase

from .models import CityDistrict, Street


class StreetRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Synthetic rectangle near Ruse, not an administrative boundary.
        cls.boundary = MultiPolygon(Polygon.from_bbox((25.94, 43.83, 25.96, 43.85)), srid=4326)
        cls.district = CityDistrict.objects.create(
            code="TEST_A", name_bg="Тестов район А", boundary_geom=cls.boundary
        )

    def test_lookup_by_gps(self):
        districts = CityDistrict.objects.filter(boundary_geom__covers=Point(25.95, 43.84, srid=4326))
        self.assertEqual(districts.get(), self.district)
        self.assertFalse(CityDistrict.objects.filter(boundary_geom__covers=Point(25.90, 43.80, srid=4326)).exists())

    def test_street_unique_inside_district(self):
        Street.objects.create(district=self.district, name_bg="Тестова")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Street.objects.create(district=self.district, name_bg="Тестова")
        with self.assertRaises(ProtectedError):
            self.district.delete()

    def test_same_street_name_in_two_districts(self):
        second = CityDistrict.objects.create(
            code="TEST_B", name_bg="Тестов район Б", boundary_geom=self.boundary
        )
        for district in (self.district, second):
            Street.objects.create(district=district, name_bg="Тестова")
        self.assertEqual(Street.objects.filter(name_bg="Тестова").count(), 2)
