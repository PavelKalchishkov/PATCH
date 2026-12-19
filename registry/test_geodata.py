"""Tests for versioned Ruse geodata import, validation, rollback, and active filtering."""
from __future__ import annotations

import gzip
import json
import tempfile
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from accounts.models import User
from registry import workflow as flow
from registry.demo_geography import seed_geography
from registry.geodata_import import GeodataImportError, import_geodata, parse_bulgarian_street_name
from registry.models import DamageCatalog, GeodataVersion, RoadReport, Street, Zone
from reports.forms import ReportSubmitForm


def _poly(minx, miny, maxx, maxy):
    return {
        "type": "Polygon",
        "coordinates": [[[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]],
    }


def _photo_upload():
    from io import BytesIO

    buf = BytesIO()
    Image.effect_noise((320, 320), 60).save(buf, format="JPEG")
    return SimpleUploadedFile("road.jpg", buf.getvalue(), content_type="image/jpeg")


class GeodataImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")

    def _write_snapshot(self, tmp: Path, zones: list[dict], segments: list[dict], name: str = "v1"):
        zones_path = tmp / f"zones_{name}.geojson"
        streets_path = tmp / f"streets_{name}.json.gz"
        zones_path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "source": "OSM test extract",
                    "license": "ODbL 1.0",
                    "osm_timestamp": "2026-12-01T20:58:13Z",
                    "features": zones,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with gzip.open(streets_path, "wt", encoding="utf-8") as f:
            json.dump(
                {
                    "source_sha256": "a" * 64,
                    "osm_timestamp": "2026-12-01T20:58:13Z",
                    "segments": segments,
                },
                f,
                ensure_ascii=False,
            )
        return zones_path, streets_path

    def test_parse_bulgarian_street_name(self):
        self.assertEqual(parse_bulgarian_street_name("бул.   Липник"), ("бул.", "Липник"))
        self.assertEqual(parse_bulgarian_street_name("Булевард България"), ("бул.", "България"))
        self.assertEqual(parse_bulgarian_street_name("ул. Чипровци"), ("ул.", "Чипровци"))
        self.assertEqual(parse_bulgarian_street_name("Тича"), ("ул.", "Тича"))
        self.assertEqual(parse_bulgarian_street_name("пл. Свобода"), ("пл.", "Свобода"))

    def test_dry_run_import_idempotency_and_cross_zone_street(self):
        zones_v1 = [
            {"type": "Feature", "id": "z-west", "properties": {"name": "Западен тест", "code": "T_WEST"},
             "geometry": _poly(25.90, 43.80, 25.92, 43.82)},
            {"type": "Feature", "id": "z-east", "properties": {"name": "Източен тест", "code": "T_EAST"},
             "geometry": _poly(25.92, 43.80, 25.94, 43.82)},
        ]
        segments_v1 = [
            {"id": 101, "group": "street", "kind": "secondary", "bg": "бул. Граничен",
             "geometry": {"type": "LineString", "coordinates": [[25.905, 43.81], [25.935, 43.81]]}},
            {"id": 102, "group": "street", "kind": "residential", "bg": None, "name": None,
             "geometry": {"type": "LineString", "coordinates": [[25.91, 43.805], [25.915, 43.805]]}},
            {"id": 103, "group": "path", "kind": "footway", "bg": "Алея",
             "geometry": {"type": "LineString", "coordinates": [[25.91, 43.81], [25.915, 43.81]]}},
            {"id": 104, "group": "service", "kind": "service", "service": "parking_aisle",
             "geometry": {"type": "LineString", "coordinates": [[25.91, 43.815], [25.915, 43.815]]}},
        ]

        with tempfile.TemporaryDirectory() as td:
            zp, sp = self._write_snapshot(Path(td), zones_v1, segments_v1)

            dry = import_geodata(zp, sp, dry_run=True)
            self.assertTrue(dry.dry_run)
            self.assertEqual((dry.zones_added, dry.streets_added, dry.unnamed_segments), (2, 4, 2))
            self.assertEqual(GeodataVersion.objects.count(), 0)
            self.assertEqual(Zone.objects.count(), 0)

            applied = import_geodata(zp, sp)
            self.assertFalse(applied.dry_run)
            self.assertFalse(applied.already_active)
            self.assertEqual((applied.zones_added, applied.streets_added), (2, 4))
            self.assertEqual(GeodataVersion.objects.filter(is_active=True).count(), 1)

            # One OSM street crossing 2 zones becomes 2 separate active Street rows.
            streets = list(Street.objects.filter(name_bg="Граничен").order_by("zone__code"))
            self.assertEqual(len(streets), 2)
            self.assertEqual([s.street_type for s in streets], ["бул.", "бул."])
            self.assertEqual([s.road_class for s in streets], ["secondary", "secondary"])
            unnamed = Street.objects.get(external_id="osm-way:102")
            self.assertEqual(unnamed.zone.code, "T_WEST")
            self.assertEqual(unnamed.name_bg, "Без име (OSM 102)")
            service = Street.objects.get(external_id="osm-way:104")
            self.assertEqual((service.zone.code, service.street_type, service.road_class),
                             ("T_WEST", "обслужващ път", "service"))
            self.assertFalse(Street.objects.filter(external_id="osm-way:103").exists())

            # Verify submission & geocode work on imported zones and streets.
            self.client.force_login(self.citizen)
            geo = self.client.get(reverse("reports:geocode"), {"lat": "43.81", "lng": "25.91"}).json()
            self.assertEqual(len(geo["zones"]), 1)
            self.assertEqual(geo["zones"][0]["name_bg"], "Западен тест")
            self.assertEqual(geo["streets"][0]["name_bg"], "Граничен")

            form = ReportSubmitForm(
                data={
                    "catalog": self.pothole.pk,
                    "latitude": "43.81",
                    "longitude": "25.91",
                    "location_accuracy": "5",
                    "captured_at": int(time.time() * 1000),
                    "zone": geo["zones"][0]["id"],
                    "street": geo["streets"][0]["id"],
                },
                files={"original_image": _photo_upload()},
            )
            self.assertTrue(form.is_valid(), form.errors)

            # Idempotent re-import makes zero changes and keeps primary keys intact.
            zone_pks = sorted(Zone.objects.values_list("pk", flat=True))
            street_pks = sorted(Street.objects.values_list("pk", flat=True))
            repeat = import_geodata(zp, sp)
            self.assertTrue(repeat.already_active)
            self.assertEqual((repeat.zones_added, repeat.zones_updated, repeat.streets_added, repeat.streets_updated), (0, 0, 0, 0))
            self.assertEqual(sorted(Zone.objects.values_list("pk", flat=True)), zone_pks)
            self.assertEqual(sorted(Street.objects.values_list("pk", flat=True)), street_pks)

    def test_streets_only_fills_missing_lines_in_existing_zone_boundaries(self):
        zones = [{"type": "Feature", "id": "test-zone", "properties": {"name": "Квартал А", "code": "KA"},
                  "geometry": _poly(25.90, 43.80, 25.92, 43.82)}]
        segments = [
            {"id": n, "group": "street", "kind": "residential", "bg": name,
             "geometry": {"type": "LineString", "coordinates": [[25.925, lat], [25.935, lat]]}}
            for n, name, lat in ((1, "Нова", 43.81), (2, "Без линия", 43.812), (3, "Редактирана", 43.814))
        ]
        with tempfile.TemporaryDirectory() as td:
            zones_path, streets_path = self._write_snapshot(Path(td), zones, segments)
            import_geodata(zones_path)
            zone = Zone.objects.get(code="KA")
            source_version = zone.source_version_id
            boundary = GEOSGeometry("MULTIPOLYGON(((25.9 43.8,25.94 43.8,25.94 43.82,25.9 43.82,25.9 43.8)))",
                                    srid=4326)
            Zone.objects.filter(pk=zone.pk).update(boundary_geom=boundary)
            missing = Street.objects.create(zone=zone, name_bg="Без линия")
            edited_line = GEOSGeometry("MULTILINESTRING((25.91 43.81,25.915 43.81))", srid=4326)
            edited = Street.objects.create(zone=zone, name_bg="Редактирана", line_geom=edited_line)
            existing = flow.submit(self.citizen.pk, self.pothole.pk, Point(25.93, 43.81, srid=4326),
                                   "https://example.invalid/pre-import.jpg", zone_id=zone.pk)
            self.assertIsNone(existing.street_id)
            Zone.objects.filter(pk=zone.pk).update(is_closed=True)

            call_command("import_ruse_geodata", "--streets-only", streets=streets_path, dry_run=True, stdout=StringIO())
            self.assertFalse(Street.objects.filter(zone=zone, name_bg="Нова").exists())
            missing.refresh_from_db()
            self.assertIsNone(missing.line_geom)

            call_command("import_ruse_geodata", "--streets-only", streets=streets_path, stdout=StringIO())
            self.assertEqual(Street.objects.filter(zone=zone).count(), 3)
            self.assertIsNotNone(Street.objects.get(zone=zone, name_bg="Нова").line_geom)
            missing.refresh_from_db()
            self.assertIsNotNone(missing.line_geom)
            edited.refresh_from_db()
            self.assertEqual(edited.line_geom, edited_line)
            zone.refresh_from_db()
            self.assertEqual(zone.boundary_geom, boundary)
            self.assertTrue(zone.is_closed)
            self.assertEqual(zone.source_version_id, source_version)
            self.assertEqual(GeodataVersion.objects.get(is_active=True).pk, source_version)
            existing.refresh_from_db()
            self.assertIsNone(existing.street_id)

            before = list(Street.objects.order_by("pk").values_list("pk", flat=True))
            call_command("import_ruse_geodata", "--streets-only", streets=streets_path, stdout=StringIO())
            self.assertEqual(list(Street.objects.order_by("pk").values_list("pk", flat=True)), before)

    def test_import_unnamed_streets_links_only_unambiguous_existing_reports(self):
        zones = [{"type": "Feature", "id": "test-zone", "properties": {"name": "Квартал А", "code": "KA"},
                  "geometry": _poly(25.90, 43.80, 25.94, 43.82)}]
        segments = [
            {"id": way_id, "group": "street", "kind": "residential", "bg": name,
             "geometry": {"type": "LineString", "coordinates": [[25.925, lat], [25.935, lat]]}}
            for way_id, name, lat in ((101, None, 43.81), (102, None, 43.811), (103, "Съседна", 43.81115))
        ]
        with tempfile.TemporaryDirectory() as td:
            zones_path, streets_path = self._write_snapshot(Path(td), zones, segments)
            import_geodata(zones_path)
            reports = [
                flow.submit(self.citizen.pk, self.pothole.pk, Point(lng, lat, srid=4326),
                            "https://example.invalid/pre-import.jpg")
                for lng, lat in ((25.93, 43.81), (25.93, 43.811), (25.945, 43.81))
            ]
            for report in reports:
                flow.moderate(self.official.pk, report.pk, "verified", "Проверено")

            args = ("import_ruse_geodata", "--streets-only", "--link-missing-reports")
            preview = StringIO()
            call_command(*args, streets=streets_path, dry_run=True, stdout=preview)
            self.assertIn("Reports linked to streets: 1", preview.getvalue())
            self.assertFalse(Street.objects.exists())
            self.assertFalse(RoadReport.objects.filter(street__isnull=False).exists())

            call_command(*args, streets=streets_path, stdout=StringIO())
            first = Street.objects.get(external_id="osm-way:101")
            second = Street.objects.get(external_id="osm-way:102")
            self.assertNotEqual(first.name_bg, second.name_bg)
            for report, expected in zip(reports, (first.pk, None, None)):
                report.refresh_from_db()
                self.assertEqual((report.street_id, report.status), (expected, "verified"))

            response = self.client.get(reverse("damages:heatmap_streets")).json()
            counts = {feature["id"]: feature["properties"]["active"] for feature in response["features"]}
            self.assertEqual((counts[first.pk], counts[second.pk]), (1, 0))

            repeat = StringIO()
            call_command(*args, streets=streets_path, stdout=repeat)
            self.assertIn("Reports linked to streets: 0", repeat.getvalue())
            self.assertEqual(Street.objects.count(), 3)

    def test_rename_and_deactivation_preserve_historical_reports_and_invalid_rolls_back(self):
        zones_v1 = [
            {"type": "Feature", "id": "z-keep", "properties": {"name": "Квартал А", "code": "KA"},
             "geometry": _poly(25.90, 43.80, 25.92, 43.82)},
            {"type": "Feature", "id": "z-drop", "properties": {"name": "Квартал Б", "code": "KB"},
             "geometry": _poly(25.92, 43.80, 25.94, 43.82)},
        ]
        segments_v1 = [
            {"id": 201, "group": "street", "kind": "residential", "bg": "ул. Стара",
             "geometry": {"type": "LineString", "coordinates": [[25.925, 43.81], [25.935, 43.81]]}},
        ]

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            zp1, sp1 = self._write_snapshot(tmp, zones_v1, segments_v1, "v1")
            import_geodata(zp1, sp1, version_name="Snapshot 1")
            keep_zone = Zone.objects.get(external_id="z-keep")
            drop_zone = Zone.objects.get(external_id="z-drop")
            drop_street = Street.objects.get(zone=drop_zone, name_bg="Стара")

            report = flow.submit(
                self.citizen.pk,
                self.pothole.pk,
                Point(25.93, 43.81, srid=4326),
                "https://media.example.invalid/history-zone.jpg",
                "Report before deactivation",
                zone_id=drop_zone.pk,
                street_id=drop_street.pk,
            )

            # Version 2 renames z-keep and removes z-drop + its street.
            zones_v2 = [
                {"type": "Feature", "id": "z-keep", "properties": {"name": "Квартал А (обновен)", "code": "KA"},
                 "geometry": _poly(25.90, 43.80, 25.92, 43.82)},
            ]
            zp2, sp2 = self._write_snapshot(tmp, zones_v2, [], "v2")
            r2 = import_geodata(zp2, sp2, version_name="Snapshot 2")
            self.assertEqual((r2.zones_updated, r2.zones_deactivated, r2.streets_deactivated), (1, 1, 1))

            # Rename preserved primary key.
            keep_zone.refresh_from_db()
            self.assertEqual(keep_zone.name_bg, "Квартал А (обновен)")

            # Deactivated zone is hidden from public zones endpoint and new geocode.
            drop_zone.refresh_from_db()
            self.assertFalse(drop_zone.is_active)
            public_zones = self.client.get(reverse("damages:zones_geojson")).json()
            self.assertEqual([f["properties"]["name"] for f in public_zones["features"]], ["Квартал А (обновен)"])
            self.client.force_login(self.citizen)
            geo = self.client.get(reverse("reports:geocode"), {"lat": "43.81", "lng": "25.93"}).json()
            self.assertEqual(geo["zones"], [])

            # Historical report in deactivated zone can still be moderated and viewed!
            flow.moderate(self.official.pk, report.pk, "verified", "Valid historical report")
            report.refresh_from_db()
            self.assertEqual(report.status, "verified")
            self.assertEqual(report.zone_id, drop_zone.pk)
            self.assertEqual(report.street_id, drop_street.pk)
            self.assertEqual(self.client.get(reverse("damages:public_report", args=[report.pk])).status_code, 200)

            # Invalid self-intersecting polygon must roll back and leave Snapshot 2 active.
            invalid_zones = [
                {
                    "type": "Feature",
                    "id": "z-bad",
                    "properties": {"name": "Повредена зона"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[25.90, 43.80], [25.92, 43.82], [25.90, 43.82], [25.92, 43.80], [25.90, 43.80]]],
                    },
                }
            ]
            zp_bad, _ = self._write_snapshot(tmp, invalid_zones, [], "bad")
            with self.assertRaises(GeodataImportError):
                import_geodata(zp_bad, version_name="Bad snapshot")
            active = GeodataVersion.objects.get(is_active=True)
            self.assertEqual(active.name, "Snapshot 2")

    def test_deactivate_demo_command_keeps_demo_reports_intact(self):
        seed_geography()
        demo = Zone.objects.get(code="DEMO_RUSE")
        demo_street = Street.objects.get(zone=demo)
        report = flow.submit(
            self.citizen.pk,
            self.pothole.pk,
            Point(25.95, 43.84, srid=4326),
            "https://media.example.invalid/demo-kept.jpg",
            "Existing demo report",
            zone_id=demo.pk,
            street_id=demo_street.pk,
        )
        with tempfile.TemporaryDirectory() as td:
            zp, _ = self._write_snapshot(
                Path(td),
                [{"type": "Feature", "id": "z-real", "properties": {"name": "Реална зона"},
                  "geometry": _poly(25.90, 43.80, 25.92, 43.82)}],
                [],
            )
            out = StringIO()
            call_command("import_ruse_geodata", zones=zp, zones_only=True, deactivate_demo=True, stdout=out)
            self.assertIn("Demo zones deactivated: 2", out.getvalue())

        demo.refresh_from_db()
        demo_street.refresh_from_db()
        self.assertFalse(demo.is_active)
        self.assertFalse(demo_street.is_active)
        self.assertTrue(RoadReport.objects.filter(pk=report.pk).exists())

    def test_checked_in_ruse_zones_geojson_is_valid_and_non_overlapping(self):
        geojson_path = Path(settings.BASE_DIR) / "docs/reference/ruse-zones.geojson"
        self.assertTrue(geojson_path.exists())
        doc = json.loads(geojson_path.read_text(encoding="utf-8"))
        features = doc["features"]
        self.assertEqual(len(features), 32)
        names = {f["properties"]["name"] for f in features}
        for expected in ("Център", "ж.к. Родина 1", "ж.к. Родина 2", "ж.к. Здравец", "кв. Ялта", "ж.к. Чародейка - Юг"):
            self.assertIn(expected, names)
        for feat in features:
            geom = GEOSGeometry(json.dumps(feat["geometry"]), srid=4326)
            self.assertTrue(geom.valid, f"Invalid geometry for {feat['properties']['name']}: {geom.valid_reason}")
            self.assertGreater(geom.area, 0)
            self.assertEqual(len(geom), 1, f"Zone {feat['properties']['name']} must have 1 polygon part")
            self.assertEqual(len(geom[0]), 1, f"Zone {feat['properties']['name']} must have no holes")
            self.assertLessEqual(len(geom[0][0]), 2000, f"Zone {feat['properties']['name']} exceeds MAX_POINTS")
        with connection.cursor() as cur:
            cur.execute(
                """
                WITH z AS (
                    SELECT f->>'id' AS id, f->'properties'->>'name' AS name,
                           ST_SetSRID(ST_GeomFromGeoJSON(f->'geometry'), 4326) AS geom
                    FROM jsonb_array_elements(%s::jsonb) AS f
                )
                SELECT a.name, b.name
                FROM z a
                JOIN z b ON a.id < b.id AND ST_Intersects(a.geom, b.geom)
                WHERE ST_Area(ST_Intersection(a.geom, b.geom)::geography) > 10.0
                """,
                [json.dumps(features, ensure_ascii=False)],
            )
            self.assertEqual(cur.fetchall(), [])

    def test_batch_geodata_import_skips_unchanged_updates_handles_duplicate_codes_and_name_swaps(self):
        from unittest.mock import patch
        from django.test.utils import CaptureQueriesContext
        from registry import geodata_import

        zones_v1 = [
            {"type": "Feature", "id": "sw-1", "properties": {"name": "Зона Алфа", "code": "DUPCODE"},
             "geometry": _poly(25.80, 43.80, 25.82, 43.82)},
            {"type": "Feature", "id": "sw-2", "properties": {"name": "Зона Бета", "code": "DUPCODE"},
             "geometry": _poly(25.82, 43.80, 25.84, 43.82)},
        ]
        segments_v1 = [
            {"id": 501, "group": "street", "kind": "residential", "bg": "ул. Първа",
             "geometry": {"type": "LineString", "coordinates": [[25.805, 43.81], [25.810, 43.81]]}},
            {"id": 502, "group": "street", "kind": "residential", "bg": "ул. Първа",
             "geometry": {"type": "LineString", "coordinates": [[25.810, 43.81], [25.815, 43.81]]}},
            {"id": 503, "group": "street", "kind": "residential", "bg": "ул. Втора",
             "geometry": {"type": "LineString", "coordinates": [[25.805, 43.815], [25.815, 43.815]]}},
        ]

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            zp1, sp1 = self._write_snapshot(tmp, zones_v1, segments_v1, "b1")
            # Put fallback timestamp and source_sha256 in zones_doc only.
            zdoc = json.loads(zp1.read_text(encoding="utf-8"))
            zdoc["osm_timestamp"] = "2026-10-01T12:00:00Z"
            zdoc["source_sha256"] = "f" * 64
            zp1.write_text(json.dumps(zdoc, ensure_ascii=False), encoding="utf-8")
            with gzip.open(sp1, "rt", encoding="utf-8") as fh:
                sdoc = json.load(fh)
            sdoc.pop("osm_timestamp", None)
            sdoc.pop("source_sha256", None)
            with gzip.open(sp1, "wt", encoding="utf-8") as fh:
                json.dump(sdoc, fh, ensure_ascii=False)

            with patch.object(geodata_import, "STREET_IMPORT_BATCH_SIZE", 1):
                r1 = import_geodata(zp1, sp1, version_name="Batch V1")
            self.assertEqual((r1.zones_added, r1.streets_added), (2, 2))
            v1 = GeodataVersion.objects.get(name="Batch V1")
            self.assertEqual(v1.source_sha256, "f" * 64)
            self.assertIsNotNone(v1.source_timestamp)
            z1, z2 = Zone.objects.get(external_id="sw-1"), Zone.objects.get(external_id="sw-2")
            self.assertNotEqual(z1.code, z2.code)

            # New snapshot version with identical zones/streets must execute 0 UPDATEs on zones/streets.
            zp_same = tmp / "zones_same.geojson"
            zdoc_same = {**zdoc, "note": "new snapshot hash"}
            zp_same.write_text(json.dumps(zdoc_same, ensure_ascii=False), encoding="utf-8")
            with CaptureQueriesContext(connection) as ctx, \
                    patch.object(geodata_import, "STREET_IMPORT_BATCH_SIZE", 1):
                r_same = import_geodata(zp_same, sp1, version_name="Batch V1 Copy")
            self.assertEqual((r_same.zones_updated, r_same.zones_unchanged), (0, 2))
            self.assertEqual((r_same.streets_updated, r_same.streets_unchanged), (0, 2))
            zone_updates = [q["sql"] for q in ctx if q["sql"].lstrip().upper().startswith('UPDATE "ZONES"')]
            street_updates = [q["sql"] for q in ctx if q["sql"].lstrip().upper().startswith('UPDATE "STREETS"')]
            self.assertEqual(zone_updates, [])
            self.assertEqual(street_updates, [])

            # Swapping zone names and street names in place must succeed without IntegrityError.
            zones_swap = [
                {"type": "Feature", "id": "sw-1", "properties": {"name": "Зона Бета", "code": z1.code},
                 "geometry": _poly(25.80, 43.80, 25.82, 43.82)},
                {"type": "Feature", "id": "sw-2", "properties": {"name": "Зона Алфа", "code": z2.code},
                 "geometry": _poly(25.82, 43.80, 25.84, 43.82)},
            ]
            segments_swap = [
                {"id": 501, "group": "street", "kind": "residential", "bg": "ул. Втора",
                 "geometry": {"type": "LineString", "coordinates": [[25.805, 43.81], [25.810, 43.81]]}},
                {"id": 502, "group": "street", "kind": "residential", "bg": "ул. Втора",
                 "geometry": {"type": "LineString", "coordinates": [[25.810, 43.81], [25.815, 43.81]]}},
                {"id": 503, "group": "street", "kind": "residential", "bg": "ул. Първа",
                 "geometry": {"type": "LineString", "coordinates": [[25.805, 43.815], [25.815, 43.815]]}},
            ]
            zp_swap, sp_swap = self._write_snapshot(tmp, zones_swap, segments_swap, "swap")
            r_swap = import_geodata(zp_swap, sp_swap, version_name="Batch Swap")
            self.assertEqual((r_swap.zones_updated, r_swap.streets_updated), (2, 2))
            z1.refresh_from_db()
            z2.refresh_from_db()
            self.assertEqual((z1.name_bg, z2.name_bg), ("Зона Бета", "Зона Алфа"))
