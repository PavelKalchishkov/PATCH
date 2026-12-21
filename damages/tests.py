import json
from io import StringIO
from unittest.mock import patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, tag
from django.urls import reverse

from accounts.models import User, UserRole
from damages import statistics
from registry import workflow
from registry.models import DamageCatalog, Zone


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

    def test_legacy_override_priority_url_returns_404(self):
        from uuid import uuid4

        self.client.force_login(self.official)
        self.assertEqual(self.client.post(f"/damages/{uuid4()}/priority/", {"priority_override": "2"}).status_code, 404)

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

        # Zone statistics uses a constant number of SQL queries regardless of row count (with pagination).
        with self.assertNumQueries(6):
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
        from damages import map_data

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
        with patch.object(map_data, "MAP_GEOJSON_LIMIT", 1):
            capped = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual(len(capped), 1)

        # Shared pagination works across map_reports, register, moderation, and users.
        with patch("PATCH.pagination.PAGE_SIZE", 1):
            list_res = self.client.get(reverse("damages:map_reports"))
            self.assertEqual(list_res.status_code, 200)
            list_json = list_res.json()
            self.assertEqual(len(list_json["features"]), 1)
            self.assertEqual(list_json["pages"], 2)
            self.assertEqual(list_json["counts"]["all"], 2)

            reg = self.client.get(reverse("damages:register"))
            self.assertEqual(reg.status_code, 200)
            self.assertEqual(len(reg.context["reports"]), 1)
            self.assertTrue(reg.context["reports"].has_other_pages())
            self.assertContains(reg, "?page=2")

            self.client.force_login(self.admin)
            users_page = self.client.get(reverse("accounts:users"))
            self.assertEqual(users_page.status_code, 200)
            self.assertEqual(len(users_page.context["users"]), 1)
            self.assertContains(users_page, "?page=2")

            workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.951, 43.84, srid=4326), "https://private.example/m1")
            workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.952, 43.84, srid=4326), "https://private.example/m2")
            mod_page = self.client.get(reverse("reports:moderation"))
            self.assertEqual(mod_page.status_code, 200)
            self.assertEqual(len(mod_page.context["registry_reports"]), 1)
            self.assertContains(mod_page, "?page=2")


class ZonesAndStatisticsStageOneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.worker = User.objects.get(email="contractor@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")
        cls.east = Zone.objects.get(code="DEMO_RUSE_EAST")

    def _rect(self, west, south, east, north):
        return [[west, south], [east, south], [east, north], [west, north]]

    def test_save_zone_blocks_overlap_invalid_name_inactive_and_outside_streets(self):
        self.client.force_login(self.admin)
        url = reverse("damages:save_zone")

        def post_json(body):
            return self.client.post(url, data=json.dumps(body), content_type="application/json")

        # Partial overlap, nested zone, and identical outline are rejected.
        for label, points in (
            ("partial", self._rect(25.95, 43.835, 25.97, 43.845)),
            ("nested", self._rect(25.945, 43.835, 25.955, 43.845)),
            ("identical", self._rect(25.94, 43.83, 25.96, 43.85)),
        ):
            with self.subTest(overlap=label):
                res = post_json({"name": f"Припокриваща {label}", "points": points})
                self.assertEqual(res.status_code, 400)
                self.assertFalse(Zone.objects.filter(name_bg=f"Припокриваща {label}").exists())

        # Adjacent touching zone (shared border, zero overlap area) succeeds.
        adj = post_json({"name": "Съседна зона", "points": self._rect(25.98, 43.83, 26.00, 43.85)})
        self.assertEqual(adj.status_code, 200, adj.content)
        adj_id = adj.json()["zone"]["properties"]["id"]

        # Non-string / null names are rejected instead of becoming "None".
        for bad_name in (None, 123, ["x"], "   "):
            with self.subTest(bad_name=bad_name):
                res = post_json({"id": adj_id, "name": bad_name})
                self.assertEqual(res.status_code, 400)
                self.assertEqual(Zone.objects.get(pk=adj_id).name_bg, "Съседна зона")

        # Inactive zone cannot be edited.
        Zone.objects.filter(pk=adj_id).update(is_active=False)
        self.assertEqual(post_json({"id": adj_id, "name": "Опит за редакция"}).status_code, 400)
        self.assertEqual(Zone.objects.get(pk=adj_id).name_bg, "Съседна зона")

        # Reshaping an active zone to exclude an active street or report is rejected.
        too_small_for_street = self._rect(25.96, 43.83, 25.98, 43.835)
        res_street = post_json({"id": self.east.pk, "name": self.east.name_bg, "points": too_small_for_street})
        self.assertEqual(res_street.status_code, 400)
        self.assertIn("улиц", res_street.json()["error"].lower())

        report = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.965, 43.848, srid=4326), "https://private.example/keep-in"
        )
        self.assertEqual(report.zone_id, self.east.pk)
        # Keep the east street inside, leave the report outside.
        too_small_for_report = self._rect(25.96, 43.83, 25.98, 43.845)
        res_report = post_json({"id": self.east.pk, "name": self.east.name_bg, "points": too_small_for_report})
        self.assertEqual(res_report.status_code, 400)
        self.assertIn("сигнал", res_report.json()["error"].lower())

    def test_closed_zone_blocks_submit_and_derived_report_ignores_deactivated_geodata(self):
        from django.db import DatabaseError, transaction
        from registry import estimates
        from registry.models import RoadReport, Street

        # Close east zone: both explicit zone_id and auto-lookup (zone_id=None) are blocked by DB trigger.
        Zone.objects.filter(pk=self.east.pk).update(is_closed=True)
        for explicit_zone in (self.east.pk, None):
            with self.subTest(explicit_zone=explicit_zone):
                with self.assertRaises(DatabaseError), transaction.atomic():
                    workflow.submit(
                        self.citizen.pk, self.pothole.pk, Point(25.97, 43.84, srid=4326),
                        "https://private.example/closed", zone_id=explicit_zone,
                    )

        # Submit into open west zone, prepare demo findings, then close & deactivate zone and street.
        source = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/source-deact"
        )
        estimates.prepare_demo(self.official.pk, source.pk)
        west_street = Street.objects.get(zone=self.west)
        Zone.objects.filter(pk=self.west.pk).update(is_closed=True, is_active=False)
        Street.objects.filter(pk=west_street.pk).update(is_active=False)

        curb_finding = source.damagedetection_set.get(catalog__damage_code="BROKEN_CURB")
        estimates.confirm_finding(self.official.pk, source.pk, curb_finding.pk)
        derived = RoadReport.objects.get(source_report=source)
        self.assertEqual((derived.zone_id, derived.street_id, derived.status), (source.zone_id, source.street_id, "verified"))

        # Derived report cannot spoof a different location from its source report.
        with self.assertRaises(DatabaseError), transaction.atomic():
            RoadReport.objects.create(
                source_report=source,
                user_id=source.user_id,
                catalog_id=curb_finding.catalog_id,
                original_image_url=source.original_image_url,
                geom=Point(25.97, 43.84, srid=4326),
                zone_id=source.zone_id,
                street_id=source.street_id,
            )

    def test_delete_zone_cleans_unreferenced_s3_and_recalculates_multizone_task(self):
        from datetime import timedelta
        from django.utils import timezone
        from registry.models import Contract, RoadReport

        shared_url = "https://private.example/shared-photo"
        orig_west = "https://private.example/west-orig"
        proof_west = "https://private.example/west-proof"
        control_west = "https://private.example/west-control"
        orig_east = "https://private.example/east-orig"

        r_west = workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), orig_west)
        RoadReport.objects.filter(pk=r_west.pk).update(annotated_image_url=shared_url)
        r_east = workflow.submit(self.citizen.pk, self.pothole.pk, Point(25.97, 43.84, srid=4326), orig_east)
        RoadReport.objects.filter(pk=r_east.pk).update(annotated_image_url=shared_url)
        for report in (r_west, r_east):
            workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")
        task = workflow.assign(
            self.official.pk, "MULTI-ZONE-DEL", contract.pk, [r_west.pk, r_east.pk], timezone.now() + timedelta(days=5)
        )
        workflow.respond(self.worker.pk, task.pk, "accepted", team="Team 1")

        item_east = task.repairtaskitem_set.get(report=r_east)
        att_east = workflow.submit_proof(self.worker.pk, item_east.pk, "https://private.example/east-proof")
        workflow.inspect(self.official.pk, att_east.pk, positive=True, photo="https://private.example/east-control")

        item_west = task.repairtaskitem_set.get(report=r_west)
        att_west = workflow.submit_proof(self.worker.pk, item_west.pk, proof_west)
        workflow.inspect(self.official.pk, att_west.pk, positive=False, photo=control_west, notes="Redo")

        task.refresh_from_db()
        self.assertEqual(task.status, "rework_required")
        self.assertIsNone(task.completed_at)

        self.client.force_login(self.admin)
        with patch("damages.zones.photos.delete") as mock_delete:
            res = self.client.post(
                reverse("damages:delete_zone", args=[self.west.pk]),
                data=json.dumps({"confirm_name": self.west.name_bg}),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 200)
        deleted_urls = {call.args[0] for call in mock_delete.call_args_list}
        self.assertEqual(deleted_urls, {orig_west, proof_west, control_west})
        self.assertNotIn(shared_url, deleted_urls)
        self.assertNotIn(orig_east, deleted_urls)

        self.assertFalse(Zone.objects.filter(pk=self.west.pk).exists())
        task.refresh_from_db()
        self.assertEqual(task.status, "approved")
        self.assertIsNotNone(task.completed_at)
        self.assertEqual(task.repairtaskitem_set.count(), 1)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_statistics_filter_active_zones_streets_and_show_outside_row(self):
        from django.contrib.gis.geos import LineString, MultiLineString
        from registry.models import Street

        # Active street and deactivated street inside west zone.
        west_active = Street.objects.get(zone=self.west)
        west_inactive = Street.objects.create(
            zone=self.west,
            name_bg="Деактивирана улица",
            street_type="ул.",
            line_geom=MultiLineString(LineString((25.94, 43.835), (25.96, 43.835)), srid=4326),
        )
        r_active = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/st-a",
            zone_id=self.west.pk, street_id=west_active.pk,
        )
        r_old_street = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.835, srid=4326), "https://private.example/st-old",
            zone_id=self.west.pk, street_id=west_inactive.pk,
        )
        r_east = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.97, 43.84, srid=4326), "https://private.example/st-e"
        )
        r_outside = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.50, 43.50, srid=4326), "https://private.example/st-out"
        )
        for report in (r_active, r_old_street, r_east, r_outside):
            workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        east_street = Street.objects.get(zone=self.east)
        Zone.objects.filter(pk=self.east.pk).update(is_active=False)
        Street.objects.filter(pk=west_inactive.pk).update(is_active=False)

        # Statistics index shows only active zones + outside row.
        index = self.client.get(reverse("damages:statistics"))
        self.assertEqual(index.status_code, 200)
        self.assertEqual([(z[0], z[2]) for z in index.context["zones"]], [(self.west.pk, 2)])
        self.assertEqual(index.context["outside_count"], 1)
        self.assertContains(index, reverse("damages:stat_outside"))
        self.assertNotContains(index, self.east.name_bg)

        # Outside page lists the outside report cleanly.
        outside_page = self.client.get(reverse("damages:stat_outside"))
        self.assertEqual(outside_page.status_code, 200)
        self.assertEqual([row[0] for row in outside_page.context["reports"]], [r_outside.pk])

        # Inactive zone and its streets return 404.
        self.assertEqual(self.client.get(reverse("damages:stat_zone", args=[self.east.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("damages:stat_street", args=[self.east.pk, east_street.pk])).status_code, 404)

        # Active zone hides deactivated street by name and rolls its historical report into None row.
        west_page = self.client.get(reverse("damages:stat_zone", args=[self.west.pk]))
        self.assertEqual(west_page.status_code, 200)
        self.assertNotContains(west_page, "Деактивирана улица")
        street_rows = {row[0]: row[2] for row in west_page.context["streets"]}
        self.assertEqual(street_rows, {west_active.pk: 1, None: 1})

        # Inactive street page returns 404, while without-street includes the historical report.
        self.assertEqual(self.client.get(reverse("damages:stat_street", args=[self.west.pk, west_inactive.pk])).status_code, 404)
        without_page = self.client.get(reverse("damages:stat_without_street", args=[self.west.pk]))
        self.assertEqual(without_page.status_code, 200)
        self.assertEqual([row[0] for row in without_page.context["reports"]], [r_old_street.pk])


class FrontendAndCatalogStageTwoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.curb = DamageCatalog.objects.get(damage_code="BROKEN_CURB")

    @tag("owner_db")
    def test_price_source_serves_latest_book_and_blocks_missing_or_traversal(self):
        from registry.models import PriceBook

        self.client.force_login(self.official)
        url = reverse("damages:price_source")

        # Without a PriceBook row, falls back to the default reference Excel file.
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertIn("Ceni_Remont_Patishta_BG_2026.xlsx", res["Content-Disposition"])
        b"".join(res.streaming_content)

        # Latest PriceBook pointing to a missing file returns 404.
        PriceBook.objects.create(
            filename="missing_book_2099.xlsx",
            sha256="1" * 64,
            currency="EUR",
            vat_basis="EUR без ДДС",
        )
        self.assertEqual(self.client.get(url).status_code, 404)

        # Path traversal attempt returns 404.
        PriceBook.objects.create(
            filename="../requirements.txt",
            sha256="2" * 64,
            currency="EUR",
            vat_basis="EUR без ДДС",
        )
        self.assertEqual(self.client.get(url).status_code, 404)

        # Latest PriceBook pointing to an existing reference file succeeds.
        PriceBook.objects.create(
            filename="Ceni_Remont_Patishta_BG_2026.xlsx",
            sha256="3" * 64,
            currency="EUR",
            vat_basis="EUR без ДДС",
        )
        ok = self.client.get(url)
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Ceni_Remont_Patishta_BG_2026.xlsx", ok["Content-Disposition"])
        b"".join(ok.streaming_content)

    def test_catalog_save_prices_is_atomic_validates_details_and_logs_audit(self):
        self.client.force_login(self.admin)
        url = reverse("damages:catalog")

        # Valid + invalid in the same POST saves neither.
        res = self.client.post(url, {f"custom-{self.pothole.pk}": "25.00", f"custom-{self.curb.pk}": "12.345"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("2", res.json()["error"])
        self.pothole.refresh_from_db()
        self.curb.refresh_from_db()
        self.assertIsNone(self.pothole.custom_price)
        self.assertIsNone(self.curb.custom_price)

        # Overflow error reports maximum allowed amount.
        overflow = self.client.post(url, {f"custom-{self.pothole.pk}": "999999999.99"})
        self.assertEqual(overflow.status_code, 400)
        self.assertIn(self.pothole.name, overflow.json()["error"])

        # Negative value error reports invalid price for the item.
        neg = self.client.post(url, {f"custom-{self.pothole.pk}": "-5"})
        self.assertEqual(neg.status_code, 400)
        self.assertIn(self.pothole.name, neg.json()["error"])

        # Valid update logs an INFO audit message with old -> new price.
        with self.assertLogs("damages.views", level="INFO") as logs:
            ok = self.client.post(url, {f"custom-{self.pothole.pk}": "42.50"})
        self.assertEqual(ok.status_code, 200)
        self.pothole.refresh_from_db()
        self.assertEqual(str(self.pothole.custom_price), "42.50")
        self.assertTrue(any("POTHOLE: None -> 42.50" in line for line in logs.output))

    def test_submit_map_editor_street_and_register_stage_two_fixes(self):
        from pathlib import Path
        from django.conf import settings
        from reports import photo_quality

        js_dir = Path(settings.BASE_DIR) / "static/js"

        # submit.html exposes server photo quality thresholds and loads external report_submit.js.
        self.client.force_login(self.citizen)
        submit_page = self.client.get(reverse("reports:submit"))
        self.assertEqual(submit_page.status_code, 200)
        self.assertEqual(submit_page.context["photo_quality"], photo_quality.client_thresholds())
        self.assertContains(submit_page, 'id="photo-quality-config"')
        self.assertContains(submit_page, 'id="submit-report-config"')
        submit_js = (js_dir / "report_submit.js").read_text(encoding="utf-8")
        self.assertIn("if (!blob)", submit_js)
        self.assertNotIn("lastFix = null;", submit_js)

        # map.html loads external public_map.js with quote escaping, DocumentFragment, marker clearing, and loadZones retry.
        map_page = self.client.get(reverse("damages:map"))
        self.assertEqual(map_page.status_code, 200)
        self.assertContains(map_page, 'id="public-map-config"')
        map_js = (js_dir / "public_map.js").read_text(encoding="utf-8")
        self.assertIn(".replaceAll('\"', '&quot;')", map_js)
        self.assertIn("document.createDocumentFragment()", map_js)
        self.assertIn("markerLayer.clearLayers();", map_js)
        self.assertIn("() => { queueMarkers(); loadZones(); }", map_js)

        # zone_editor.html exposes JSON editor config with maxPoints and client validation messages.
        self.client.force_login(self.admin)
        editor_page = self.client.get(reverse("damages:zone_editor"))
        self.assertEqual(editor_page.status_code, 200)
        self.assertContains(editor_page, 'id="zone-editor-config"')
        self.assertContains(editor_page, '"maxPoints": 2000')
        self.assertContains(editor_page, '"tooManyPoints":')
        self.assertContains(editor_page, '"selfIntersects":')

        # stat_street.js guards fitBounds with bounds.isValid().
        west = Zone.objects.get(code="DEMO_RUSE")
        street_page = self.client.get(reverse("damages:stat_without_street", args=[west.pk]))
        self.assertEqual(street_page.status_code, 200)
        street_js = (js_dir / "stat_street.js").read_text(encoding="utf-8")
        self.assertIn("if (bounds.isValid()) map.fitBounds(", street_js)

        # register.html marks contractor fields and loads register.js.
        self.client.logout()
        reg_page = self.client.get(reverse("accounts:register"))
        self.assertEqual(reg_page.status_code, 200)
        self.assertContains(reg_page, '<div class="form-field" data-contractor-field>', count=3)
        reg_js = (js_dir / "register.js").read_text(encoding="utf-8")
        self.assertIn("syncContractorFields", reg_js)


class AccessibilityAndMobileStageThreeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")

    def test_skip_link_headings_data_labels_aria_tabs_and_map_labels(self):
        from pathlib import Path
        from django.conf import settings

        report = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/a11y-1"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        # Home: skip link, main landmark, h1 -> h2 (no h3 jump), data-label on table cells.
        home_page = self.client.get(reverse("home"))
        self.assertEqual(home_page.status_code, 200)
        self.assertContains(home_page, 'class="skip-link" href="#main-content"')
        self.assertContains(home_page, '<main class="wrap" id="main-content" tabindex="-1">')
        self.assertContains(home_page, "<h1", count=1)
        self.assertNotContains(home_page, "<h3")
        self.assertContains(home_page, 'data-label="')

        # Public register: h1 + data-label on cells.
        reg_page = self.client.get(reverse("damages:register"))
        self.assertEqual(reg_page.status_code, 200)
        self.assertContains(reg_page, "<h1", count=1)
        self.assertContains(reg_page, 'data-label="', count=6)

        # Public map & report & heatmap & stat_street: h1 + map aria-label.
        map_page = self.client.get(reverse("damages:map"))
        self.assertContains(map_page, "<h1", count=1)
        self.assertNotContains(map_page, "<h3")
        self.assertContains(map_page, 'id="public-map" class="map" role="region" aria-label="')

        report_page = self.client.get(reverse("damages:public_report", args=[report.pk]))
        self.assertContains(report_page, "<h1", count=1)
        self.assertContains(report_page, 'id="mini-map" class="map" style="height:240px;" role="region" aria-label="')

        heat_page = self.client.get(reverse("damages:heatmap"))
        self.assertContains(heat_page, 'id="heat-map" role="region" aria-label="')

        west_street = self.west.street_set.get()
        street_page = self.client.get(reverse("damages:stat_street", args=[self.west.pk, west_street.pk]))
        self.assertContains(street_page, 'id="street-map" class="map street-map" role="region" aria-label="')
        # Photo preview dialog has loading/error states (in Bulgarian by default) and loads external JS.
        self.assertContains(street_page, "street-photo-status")
        self.assertContains(street_page, 'data-loading="Зареждане на снимката…"')
        self.assertContains(street_page, 'data-error="Снимката не можа да бъде заредена."')
        preview_js = (Path(settings.BASE_DIR) / "static/js/street_photo_preview.js").read_text(encoding="utf-8")
        self.assertIn("image.addEventListener('error'", preview_js)

        # Submit page map aria-label.
        self.client.force_login(self.citizen)
        submit_page = self.client.get(reverse("reports:submit"))
        self.assertContains(submit_page, 'id="picker" class="map" role="region" aria-label="')

        # Zone editor: no h1 -> h3 jump + map role/aria-label.
        self.client.force_login(self.admin)
        editor_page = self.client.get(reverse("damages:zone_editor"))
        self.assertContains(editor_page, "<h1", count=1)
        self.assertNotContains(editor_page, "<h3")
        self.assertContains(editor_page, 'id="zone-map" class="map" role="region" aria-label="')

        # Catalog: h1, ARIA tabpanel + keyboard nav via tabs.js, data-label on unit & technique.
        tabs_js = (Path(settings.BASE_DIR) / "static/js/tabs.js").read_text(encoding="utf-8")
        self.assertIn("ArrowRight", tabs_js)
        catalog_page = self.client.get(reverse("damages:catalog"))
        self.assertContains(catalog_page, "<h1", count=1)
        self.assertContains(catalog_page, 'role="tabpanel"', count=2)
        self.assertContains(catalog_page, 'aria-controls="panel-catalog"')
        self.assertContains(catalog_page, 'data-default-tab="catalog"')
        self.assertContains(catalog_page, f"<td>{self.pothole.name}</td>", html=True)

        # Contracts: sr-only h1 + server-side paginated <nav class="tabs"> with aria-current.
        contracts_page = self.client.get(reverse("repairs:contracts"))
        self.assertContains(contracts_page, '<h1 class="sr-only">')
        self.assertContains(contracts_page, '<nav class="tabs card-tabs"')
        self.assertContains(contracts_page, 'aria-current="page"')
        self.assertNotContains(contracts_page, 'role="tablist"')

        # Universal estimate uses <nav class="tabs"> rather than invalid role="tablist" for links.
        est_page = self.client.get(reverse("reports:universal_estimate", args=[report.pk]))
        self.assertContains(est_page, '<nav class="tabs"')
        self.assertNotContains(est_page, 'role="tablist"')

        # CSS checks: WCAG AA --ink-faint, 100dvh, single @media (max-width: 860px) block.
        css = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
        self.assertIn("--ink-faint: #5f6b7a;", css)
        self.assertIn("100dvh", css)
        self.assertIn("66dvh", css)
        self.assertEqual(css.count("@media (max-width: 860px)"), 1)


class FrontendSecurityAndI18nStageFourTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")

    def test_csp_sri_no_inline_scripts_styles_or_query_cache_busting(self):
        import re

        report = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/csp-1"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")
        west_street = self.west.street_set.get()

        leaflet_css_sri = 'integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY="'
        leaflet_js_sri = 'integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo="'
        inline_script_re = re.compile(r"<script(?![^>]*\bsrc=)(?![^>]*type=['\"]application/json['\"])[^>]*>", re.I)

        self.client.force_login(self.admin)
        pages = [
            (reverse("home"), False),
            (reverse("damages:map"), True),
            (reverse("damages:register"), False),
            (reverse("damages:catalog"), False),
            (reverse("damages:zone_editor"), True),
            (reverse("damages:heatmap"), True),
            (reverse("damages:stat_zone", args=[self.west.pk]), False),
            (reverse("damages:stat_street", args=[self.west.pk, west_street.pk]), True),
            (reverse("damages:public_report", args=[report.pk]), True),
            (reverse("repairs:contracts"), False),
            (reverse("accounts:users"), False),
            ("/nonexistent-page-for-csp-check/", False),
        ]
        for url, uses_leaflet in pages:
            with self.subTest(url=url):
                res = self.client.get(url)
                csp = res.headers.get("Content-Security-Policy", "")
                self.assertIn("script-src 'self' https://unpkg.com", csp)
                self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
                html = res.content.decode("utf-8")
                self.assertIsNone(inline_script_re.search(html), f"Found inline script on {url}")
                self.assertNotIn("<style", html.lower())
                self.assertNotIn("onsubmit=", html.lower())
                self.assertNotIn("onclick=", html.lower())
                self.assertNotIn("javascript:", html.lower())
                self.assertNotIn("?v=", html)
                if uses_leaflet:
                    self.assertIn(leaflet_css_sri, html)
                    self.assertIn(leaflet_js_sri, html)
                    self.assertIn('crossorigin=""', html)

        self.client.force_login(self.citizen)
        submit_res = self.client.get(reverse("reports:submit"))
        submit_html = submit_res.content.decode("utf-8")
        self.assertIsNone(inline_script_re.search(submit_html))
        self.assertIn(leaflet_css_sri, submit_html)
        self.assertIn(leaflet_js_sri, submit_html)

    def test_osm_attribution_safe_window_open_locale_and_fill_bg(self):
        import importlib.util
        from pathlib import Path
        from django.conf import settings

        js_dir = Path(settings.BASE_DIR) / "static/js"
        for name in ("public_map.js", "report_mini_map.js", "report_submit.js", "stat_street.js", "heatmap.js", "zone_editor.js"):
            with self.subTest(js=name):
                src = (js_dir / name).read_text(encoding="utf-8")
                self.assertIn("OpenStreetMap contributors", src)

        base_js = (js_dir / "base.js").read_text(encoding="utf-8")
        self.assertIn("'noopener,noreferrer'", base_js)
        self.assertEqual(base_js.count("window.open("), base_js.count("'noopener,noreferrer'"))

        editor_js = (js_dir / "zone_editor.js").read_text(encoding="utf-8")
        self.assertIn("document.documentElement.lang", editor_js)
        self.assertNotIn("localeCompare(b.properties.name, 'bg')", editor_js)

        heatmap_js = (js_dir / "heatmap.js").read_text(encoding="utf-8")
        self.assertIn("€", heatmap_js)
        self.assertNotIn("style: 'currency'", heatmap_js)

        # Verify fill_bg.quote escapes newlines literally instead of emitting raw newlines.
        spec = importlib.util.spec_from_file_location("fill_bg", Path(settings.BASE_DIR) / "locale/fill_bg.py")
        fill_bg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fill_bg)
        self.assertEqual(fill_bg.quote("line1\nline2"), '"line1\\nline2"')

    def test_uniform_eur_suffix_and_translated_brand_tagline(self):
        from decimal import Decimal
        from registry.models import DamageDetection

        report = workflow.submit(
            self.citizen.pk, self.pothole.pk, Point(25.95, 43.84, srid=4326), "https://private.example/eur-1"
        )
        DamageDetection.objects.create(
            report=report, catalog=self.pothole, is_selected=True, confidence=1, raw_bbox=[],
            is_confirmed_by_human=True, estimated_repair_cost=Decimal("12.50"),
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")

        reg_page = self.client.get(reverse("damages:register"))
        self.assertContains(reg_page, "12,50 €")
        self.assertNotContains(reg_page, "€ 12")

        zone_page = self.client.get(reverse("damages:stat_zone", args=[self.west.pk]))
        self.assertContains(zone_page, "12,50 €")

        self.client.cookies["django_language"] = "bg"
        bg_home = self.client.get(reverse("home"))
        self.assertContains(bg_home, "СИСТЕМА ЗА ПЪТНИ СИГНАЛИ")
        self.assertNotContains(bg_home, "computer-vision")

        self.client.cookies["django_language"] = "en"
        en_home = self.client.get(reverse("home"))
        self.assertContains(en_home, "ROAD SIGNAL SYSTEM")
        self.assertNotContains(en_home, "computer-vision")
