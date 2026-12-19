import json
from io import StringIO
from unittest.mock import patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from damages import statistics
from damages.models import DamageCatalog as ProtoCatalog, DamageDetection as ProtoDetection
from registry import workflow
from registry.models import DamageCatalog, Zone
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


class HeatmapAndPostGISStageOneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")

    def setUp(self):
        cache.clear()

    def test_heatmap_uses_materialized_outside_streets_explain_etag_and_cache(self):
        city = {"type": "Polygon", "coordinates": [
            [[25.93, 43.82], [26.0, 43.82], [26.0, 43.90], [25.93, 43.90], [25.93, 43.82]],
        ]}
        roads = [
            {"id": 901, "name": "Near street", "geometry": {"type": "LineString", "coordinates": [[25.965, 43.86], [25.975, 43.86]]}},
            {"id": 902, "name": "Further street", "geometry": {"type": "LineString", "coordinates": [[25.965, 43.8602], [25.975, 43.8602]]}},
        ]
        # Report is ~4.5 m north of 901 and ~17.7 m south of 902.
        report = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.97, 43.86004, srid=4326), "https://private.example/near-inter"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        url = reverse("damages:heatmap_streets")
        with patch("damages.statistics._ruse_road_geometries", return_value=(json.dumps(city), json.dumps(roads))):
            first = self.client.get(url)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["Content-Type"], "application/geo+json")
            self.assertIn("ETag", first.headers)
            self.assertIn("max-age=30", first.headers.get("Cache-Control", ""))
            self.assertIn("Accept-Language", first.headers.get("Vary", ""))
            etag = first.headers["ETag"]

            features = {f["id"]: f["properties"] for f in first.json()["features"]}
            self.assertEqual(features["osm:901:1"]["active"], 1)
            self.assertEqual(features["osm:902:1"]["active"], 0)

            # Verify EXPLAIN does not parse JSONB roads or run ST_Difference/ST_Dump live.
            with connection.cursor() as cursor:
                cursor.execute(
                    "EXPLAIN " + statistics.HEATMAP_QUERY,
                    [statistics.HEATMAP_SIMPLIFY_TOLERANCE, statistics.HEATMAP_SIMPLIFY_TOLERANCE],
                )
                plan = "\n".join(row[0] for row in cursor.fetchall())
            self.assertNotIn("jsonb_to_recordset", plan.lower())
            self.assertNotIn("st_difference", plan.lower())
            self.assertNotIn("st_dump", plan.lower())
            self.assertIn("outside_streets", plan.lower())

            # Matching If-None-Match returns 304 Not Modified without rebuilding payload.
            not_modified = self.client.get(url, headers={"If-None-Match": etag})
            self.assertEqual(not_modified.status_code, 304)
            self.assertEqual(not_modified.headers["ETag"], etag)

            # Second request serves from cache without re-running HEATMAP_QUERY.
            with patch("damages.statistics.refresh_outside_streets") as refresh_mock:
                cached = self.client.get(url)
                self.assertEqual(cached.status_code, 200)
                refresh_mock.assert_not_called()

            # Updating report priority immediately invalidates ETag & cache.
            workflow.prioritize(self.official.pk, report.pk, "critical", "Urgent")
            updated = self.client.get(url)
            self.assertEqual(updated.status_code, 200)
            self.assertNotEqual(updated.headers["ETag"], etag)
            updated_features = {f["id"]: f["properties"] for f in updated.json()["features"]}
            self.assertEqual(updated_features["osm:901:1"]["priority"], "critical")

    def test_zones_geojson_supports_etag_cache_and_invalidation(self):
        url = reverse("damages:zones_geojson")
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["Content-Type"], "application/json")
        self.assertIn("ETag", first.headers)
        self.assertIn("max-age=60", first.headers.get("Cache-Control", ""))
        etag = first.headers["ETag"]

        not_modified = self.client.get(url, headers={"If-None-Match": etag})
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.headers["ETag"], etag)

        zone = Zone.objects.filter(is_active=True).first()
        zone.name_bg = f"{zone.name_bg} (обновена)"
        zone.save(update_fields=["name_bg"])

        refreshed = self.client.get(url)
        self.assertEqual(refreshed.status_code, 200)
        self.assertNotEqual(refreshed.headers["ETag"], etag)
        self.assertIn(zone.name_bg, [f["properties"]["name"] for f in refreshed.json()["features"]])

    def test_patch_heat_cells_ignores_coordinates_outside_utm_35n(self):
        valid = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/ruse-ok"
        )
        outside_reports = [
            workflow.submit(self.citizen.pk, self.pothole.pk, Point(lon, lat, srid=4326), f"https://private.example/o-{i}")
            for i, (lon, lat) in enumerate(((0.0, 0.0), (-122.4194, 37.7749), (179.9, 89.5)))
        ]
        for report in [valid, *outside_reports]:
            workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        with connection.cursor() as cursor:
            cursor.execute("SELECT sum(reports) FROM patch_heat_cells")
            total = cursor.fetchone()[0]
        self.assertGreaterEqual(total, 1)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM patch_public_map WHERE ST_X(geom) NOT BETWEEN 21.0 AND 30.0 OR ST_Y(geom) NOT BETWEEN 40.0 AND 46.0")
            self.assertEqual(cursor.fetchone()[0], 3)
            cursor.execute("SELECT sum(reports) FROM patch_heat_cells")
            in_bounds_count = cursor.fetchone()[0]
            cursor.execute("SELECT count(*) FROM patch_public_map WHERE ST_X(geom) BETWEEN 21.0 AND 30.0 AND ST_Y(geom) BETWEEN 40.0 AND 46.0")
            self.assertEqual(in_bounds_count, cursor.fetchone()[0])


class PerformanceStageThreeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")
        cls.east = Zone.objects.get(code="DEMO_RUSE_EAST")

    def test_home_and_zone_statistics_use_constant_queries(self):
        from django.test import RequestFactory
        from PATCH.views import home

        rf = RequestFactory()
        for i in range(4):
            r = workflow.submit(
                self.citizen.pk, self.pothole.pk, Point(25.95 + i * 0.0002, 43.84, srid=4326),
                f"https://private.example/perf-{i}",
            )
            workflow.moderate(self.official.pk, r.pk, "verified", "OK")

        # Home view executes exactly 2 SQL queries (1 conditional aggregate + 1 latest-6 query).
        with self.assertNumQueries(2):
            res = home(rf.get("/"))
        self.assertEqual(res.status_code, 200)

        # Zone statistics executes exactly 2 SQL queries (1 Zone lookup + 1 combined CTE scan).
        with self.assertNumQueries(2):
            res = statistics.zone(rf.get(f"/damages/statistics/{self.west.pk}/"), self.west.pk)
        self.assertEqual(res.status_code, 200)

    def test_repair_task_name_and_context_processors_avoid_n_plus_one(self):
        from django.test import RequestFactory
        from accounts.context_processors import pending_role_requests, reports_waiting, unread_notifications
        from registry.models import Contract, RepairTask

        contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")
        r = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.9501, 43.84, srid=4326), "https://private.example/name-n1"
        )
        workflow.moderate(self.official.pk, r.pk, "verified", "OK")
        from datetime import timedelta
        from django.utils import timezone
        task = workflow.assign(self.official.pk, "PATCH-NAME-N1", contract.pk, [r.pk], timezone.now() + timedelta(days=5))

        fresh = RepairTask.objects.get(pk=task.pk)
        with self.assertNumQueries(1):
            _ = fresh.name

        prefetched = RepairTask.objects.prefetch_related(
            "repairtaskitem_set__report__catalog",
            "repairtaskitem_set__report__street",
            "repairtaskitem_set__report__zone",
        ).get(pk=task.pk)
        with self.assertNumQueries(0):
            self.assertIn(f"#{task.serial}", prefetched.name)

        req = RequestFactory().get("/")
        req.user = self.admin
        with self.assertNumQueries(1):
            c1 = unread_notifications(req)
            c2 = reports_waiting(req)
            c3 = pending_role_requests(req)
        self.assertIn("unread_notification_count", c1)
        self.assertIn("reports_waiting", c2)
        self.assertIn("pending_role_requests", c3)

    def test_admin_changelists_use_list_select_related(self):
        from django.contrib import admin as django_admin
        from registry.models import Contract, PriceEntry, RepairTask, RoadReport, Street

        for model, expected in (
            (Contract, ("contractor",)),
            (PriceEntry, ("book",)),
            (Zone, ("source_version",)),
            (Street, ("zone", "source_version")),
            (RoadReport, ("catalog", "zone", "street")),
            (RepairTask, ("contract__contractor", "assigned_by_user")),
        ):
            with self.subTest(model=model.__name__):
                ma = django_admin.site._registry[model]
                self.assertEqual(ma.list_select_related, expected)

        self.client.force_login(self.admin)
        for route in ("admin:registry_roadreport_changelist", "admin:registry_repairtask_changelist",
                      "admin:registry_street_changelist", "admin:registry_contract_changelist"):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 200)

    def test_patch_report_progress_counts_duplicates_correctly(self):
        parent = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.9502, 43.84, srid=4326), "https://private.example/prog-p"
        )
        child = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95021, 43.84, srid=4326), "https://private.example/prog-c"
        )
        workflow.merge(self.official.pk, child.pk, parent.pk, "Same pothole")
        workflow.moderate(self.official.pk, parent.pk, "verified", "OK")

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, effective_status, submission_count FROM patch_report_progress WHERE id = ANY(%s)",
                [[parent.pk, child.pk]],
            )
            rows = {row[0]: row[1:] for row in cursor.fetchall()}
        self.assertEqual(rows[parent.pk], ("verified", 2))
        self.assertEqual(rows[child.pk], ("verified", 2))

    def test_pagination_and_map_geojson_bbox_limit(self):
        from damages import views as damages_views

        r_west = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/bb-w"
        )
        r_east = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.97, 43.84, srid=4326), "https://private.example/bb-e"
        )
        workflow.moderate(self.official.pk, r_west.pk, "verified", "OK")
        workflow.moderate(self.official.pk, r_east.pk, "verified", "OK")

        # bbox around east zone excludes west report.
        east_res = self.client.get(reverse("damages:map_geojson"), {"bbox": "25.965,43.83,25.98,43.85"})
        self.assertEqual(east_res.status_code, 200)
        east_ids = {f["properties"]["id"] for f in east_res.json()["features"]}
        self.assertIn(str(r_east.pk), east_ids)
        self.assertNotIn(str(r_west.pk), east_ids)

        # Limit caps returned features.
        with patch.object(damages_views, "MAP_GEOJSON_LIMIT", 1):
            capped = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual(len(capped), 1)

        # Pagination works across register, moderation, and users.
        with patch.object(damages_views, "REGISTER_PAGE_SIZE", 1):
            reg = self.client.get(reverse("damages:register"))
            self.assertEqual(reg.status_code, 200)
            self.assertEqual(len(reg.context["reports"]), 1)
            self.assertTrue(reg.context["page"].has_other_pages())
            self.assertContains(reg, "?page=2")

        self.client.force_login(self.admin)
        with patch("accounts.views.USERS_PAGE_SIZE", 1):
            users_page = self.client.get(reverse("accounts:users"))
            self.assertEqual(users_page.status_code, 200)
            self.assertEqual(len(users_page.context["users"]), 1)
            self.assertContains(users_page, "?page=2")

        p1 = workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.951, 43.84, srid=4326), "https://private.example/m1")
        p2 = workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.952, 43.84, srid=4326), "https://private.example/m2")
        self.assertIsNotNone(p1.pk)
        self.assertIsNotNone(p2.pk)
        with patch("reports.views.MODERATION_PAGE_SIZE", 1):
            mod_page = self.client.get(reverse("reports:moderation"))
            self.assertEqual(mod_page.status_code, 200)
            self.assertEqual(len(mod_page.context["registry_reports"]), 1)
            self.assertContains(mod_page, "?tab=damages&amp;page=2")
