import json
from io import StringIO

from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from damages.models import DamageCatalog as ProtoCatalog, DamageDetection as ProtoDetection
from registry.models import Zone
from reports.models import RoadReport as ProtoReport


class DamagesSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.superuser_citizen = User.objects.create_user(
            email="super_c@example.test",
            full_name="Super Citizen",
            role=UserRole.CITIZEN,
            is_superuser=True,
            is_staff=True,
        )
        proto_report = ProtoReport.objects.create(user=cls.citizen, latitude=43.84, longitude=25.95)
        proto_cat = ProtoCatalog.objects.first()
        cls.detection = ProtoDetection.objects.create(report=proto_report, catalog=proto_cat, confidence=0.9, raw_bbox={})

    def test_override_priority_requires_post_and_validates_range(self):
        self.client.force_login(self.official)
        url = reverse("damages:override_priority", args=[self.detection.pk])
        self.assertEqual(self.client.get(url).status_code, 405)

        for bad in ("abc", "0", "5", "-1"):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.post(url, {"priority_override": bad}).status_code, 400)

        res = self.client.post(url, {"priority_override": "2"})
        self.assertEqual(res.status_code, 302)
        self.detection.refresh_from_db()
        self.assertEqual(self.detection.priority_override, 2)

        res_clear = self.client.post(url, {"priority_override": ""})
        self.assertEqual(res_clear.status_code, 302)
        self.detection.refresh_from_db()
        self.assertIsNone(self.detection.priority_override)

    def test_superuser_with_non_admin_role_can_purge_zone(self):
        zone = Zone.objects.create(
            code="SUPER_PURGE",
            name_bg="Супер тестова зона",
            boundary_geom=MultiPolygon(Polygon.from_bbox((25.90, 43.80, 25.92, 43.82)), srid=4326),
        )
        self.client.force_login(self.superuser_citizen)
        res = self.client.post(
            reverse("damages:delete_zone", args=[zone.pk]),
            data=json.dumps({"confirm_name": zone.name_bg}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Zone.objects.filter(pk=zone.pk).exists())
