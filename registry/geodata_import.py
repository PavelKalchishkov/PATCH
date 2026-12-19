"""Versioned, dry-run-capable importer for city zones and OSM street networks."""
from __future__ import annotations

import gzip
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from django.contrib.gis.geos import GEOSException, GEOSGeometry, MultiPolygon, Polygon
from django.db import connection, transaction
from django.utils.dateparse import parse_datetime

from registry.geography import OSM_ROAD_GROUPS
from registry.models import GeodataVersion, Street, Zone

DEMO_ZONE_CODES = ("DEMO_RUSE", "DEMO_RUSE_EAST")
GEODATA_IMPORT_LOCK = 784120935
STREET_IMPORT_BATCH_SIZE = 400

ROAD_CLASS_PRIORITY = {
    "trunk": 1,
    "trunk_link": 2,
    "primary": 3,
    "primary_link": 4,
    "secondary": 5,
    "secondary_link": 6,
    "tertiary": 7,
    "tertiary_link": 8,
    "unclassified": 9,
    "residential": 10,
    "living_street": 11,
    "pedestrian": 12,
    "road": 13,
}

_STREET_PREFIXES = (
    (re.compile(r"^булевард\s+", re.IGNORECASE), "бул."),
    (re.compile(r"^бул\.\s*", re.IGNORECASE), "бул."),
    (re.compile(r"^площад\s+", re.IGNORECASE), "пл."),
    (re.compile(r"^пл\.\s*", re.IGNORECASE), "пл."),
    (re.compile(r"^улица\s+", re.IGNORECASE), "ул."),
    (re.compile(r"^ул\.\s*", re.IGNORECASE), "ул."),
    (re.compile(r"^квартал\s+", re.IGNORECASE), "кв."),
    (re.compile(r"^кв\.\s*", re.IGNORECASE), "кв."),
    (re.compile(r"^ж\.?\s*к\.?\s*", re.IGNORECASE), "ж.к."),
    (re.compile(r"^алея\s+", re.IGNORECASE), "алея"),
    (re.compile(r"^шосе\s+", re.IGNORECASE), "шосе"),
    (re.compile(r"^път\s+", re.IGNORECASE), "път"),
    (re.compile(r"^мост\s+", re.IGNORECASE), "мост"),
)


class GeodataImportError(ValueError):
    """Raised when input geodata is invalid or violates spatial integrity."""


@dataclass
class ImportReport:
    version_name: str
    snapshot_sha256: str
    source_sha256: str
    dry_run: bool
    already_active: bool = False
    zones_added: int = 0
    zones_updated: int = 0
    zones_unchanged: int = 0
    zones_deactivated: int = 0
    demo_deactivated: int = 0
    streets_added: int = 0
    streets_updated: int = 0
    streets_unchanged: int = 0
    streets_deactivated: int = 0
    unnamed_segments: int = 0
    out_of_zone_segments: int = 0
    reports_linked: int = 0


def parse_bulgarian_street_name(raw_name: str) -> tuple[str, str]:
    normalized = " ".join(str(raw_name).split())
    if not normalized:
        return "ул.", ""
    for pattern, stype in _STREET_PREFIXES:
        match = pattern.match(normalized)
        if match:
            rest = normalized[match.end():].strip()
            if rest:
                return stype[:20], rest[:150]
    return "ул.", normalized[:150]


def _read_raw_and_json(path: Path) -> tuple[bytes, dict]:
    if not path.exists():
        raise GeodataImportError(f"Missing geodata file: {path}")
    raw = path.read_bytes()
    try:
        if path.suffix == ".gz" or raw[:2] == b"\x1f\x8b":
            text = gzip.decompress(raw).decode("utf-8")
        else:
            text = raw.decode("utf-8")
        return raw, json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GeodataImportError(f"Could not parse {path}: {exc}") from exc


def _parse_zone_features(zones_doc: dict) -> list[dict]:
    if not isinstance(zones_doc, dict) or zones_doc.get("type") != "FeatureCollection":
        raise GeodataImportError("Zones file must be a GeoJSON FeatureCollection.")
    features = zones_doc.get("features")
    if not isinstance(features, list) or not features:
        raise GeodataImportError("Zones FeatureCollection must contain at least one feature.")

    parsed = []
    seen_ids = set()
    seen_names = set()
    for idx, feat in enumerate(features, start=1):
        if not isinstance(feat, dict) or feat.get("type") != "Feature":
            raise GeodataImportError(f"Feature #{idx} is not a valid GeoJSON Feature.")
        props = feat.get("properties") or {}
        name = " ".join(str(props.get("name") or "").split())
        if not name or len(name) > 100:
            raise GeodataImportError(f"Zone #{idx} must have a name between 1 and 100 characters.")
        ext_id = str(feat.get("id") or props.get("id") or name).strip()
        if not ext_id or len(ext_id) > 120:
            raise GeodataImportError(f"Zone '{name}' has an invalid external id.")
        if ext_id in seen_ids:
            raise GeodataImportError(f"Duplicate zone external id '{ext_id}'.")
        if name.casefold() in seen_names:
            raise GeodataImportError(f"Duplicate zone name '{name}'.")
        seen_ids.add(ext_id)
        seen_names.add(name.casefold())

        raw_geom = feat.get("geometry")
        if not raw_geom:
            raise GeodataImportError(f"Zone '{name}' is missing geometry.")
        try:
            geom = GEOSGeometry(json.dumps(raw_geom), srid=4326)
        except (GEOSException, TypeError, ValueError) as exc:
            raise GeodataImportError(f"Zone '{name}' has unparseable geometry: {exc}") from exc

        if isinstance(geom, Polygon):
            geom = MultiPolygon(geom, srid=4326)
        elif not isinstance(geom, MultiPolygon):
            raise GeodataImportError(f"Zone '{name}' must be a Polygon or MultiPolygon.")

        minx, miny, maxx, maxy = geom.extent
        if not (-180 <= minx <= maxx <= 180 and -90 <= miny <= maxy <= 90):
            raise GeodataImportError(f"Zone '{name}' coordinates are outside WGS84 bounds.")
        if not geom.valid or geom.area <= 0:
            raise GeodataImportError(f"Zone '{name}' has invalid or empty geometry ({geom.valid_reason}).")

        code_raw = str(props.get("code") or "").strip()
        if not code_raw:
            osm_node = props.get("osm_node")
            if osm_node is not None:
                code_raw = f"RUSE_{osm_node}"
            else:
                digest = hashlib.sha256(ext_id.encode("utf-8")).hexdigest()[:12].upper()
                code_raw = f"IMP_{digest}"
        parsed.append(
            {
                "external_id": ext_id,
                "name": name,
                "code": code_raw[:30],
                "geom": geom,
                "geojson": geom.geojson,
            }
        )
    return parsed


def _check_zone_overlaps(parsed_zones: list[dict]) -> None:
    payload = [{"id": z["external_id"], "name": z["name"], "geom": json.loads(z["geojson"])} for z in parsed_zones]
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH z AS (
                SELECT item->>'id' AS id, item->>'name' AS name,
                       ST_SetSRID(ST_GeomFromGeoJSON(item->'geom'), 4326) AS geom
                FROM jsonb_array_elements(%s::jsonb) AS item
            )
            SELECT a.name, b.name, round(ST_Area(ST_Intersection(a.geom, b.geom)::geography)::numeric, 2)
            FROM z a
            JOIN z b ON a.id < b.id AND ST_Intersects(a.geom, b.geom)
            WHERE ST_Area(ST_Intersection(a.geom, b.geom)::geography) > 10.0
            LIMIT 5
            """,
            [json.dumps(payload, ensure_ascii=False)],
        )
        overlaps = cur.fetchall()
    if overlaps:
        pairs = ", ".join(f"{a} / {b} ({area} m²)" for a, b, area in overlaps)
        raise GeodataImportError(f"Zones overlap unexpectedly: {pairs}")


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return parse_datetime(str(value))


def _deactivate_demo_zones() -> int:
    demo_zones = list(Zone.objects.filter(code__in=DEMO_ZONE_CODES, is_active=True))
    if not demo_zones:
        return 0
    zone_ids = [z.pk for z in demo_zones]
    Zone.objects.filter(pk__in=zone_ids).update(is_active=False)
    Street.objects.filter(zone_id__in=zone_ids, is_active=True).update(is_active=False)
    return len(zone_ids)


def _clip_and_merge_streets(segments: list[dict], zone_ids: list[int]) -> tuple[list[tuple], int, int]:
    """Clip roads to zones in batches, keeping unnamed OSM ways distinct."""
    roads = []
    unnamed_count = 0
    for seg in segments:
        group = seg.get("group")
        if group not in OSM_ROAD_GROUPS:
            continue
        way_id = int(seg["id"])
        stype, clean_name = parse_bulgarian_street_name(seg.get("bg") or seg.get("name") or "")
        if group == "service":
            stype = "обслужващ път"
        if not clean_name:
            unnamed_count += 1
            clean_name = f"Без име (OSM {way_id})"
        kind = seg.get("kind") or "unclassified"
        roads.append(
            {
                "id": way_id,
                "stype": stype,
                "name": clean_name,
                "kind": kind,
                "prio": ROAD_CLASS_PRIORITY.get(kind, 99),
                "geometry": seg["geometry"],
            }
        )

    if not roads or not zone_ids:
        return [], unnamed_count, 0

    valid_way_count = 0
    with connection.cursor() as cur:
        cur.execute(
            """
            CREATE TEMP TABLE IF NOT EXISTS _geodata_clipped (
                zone_id integer NOT NULL,
                osm_way_id bigint NOT NULL,
                street_type text NOT NULL,
                name_bg text NOT NULL,
                road_class text NOT NULL,
                prio integer NOT NULL,
                geom geometry NOT NULL
            ) ON COMMIT DROP
            """
        )
        cur.execute("TRUNCATE _geodata_clipped")

        batch_size = max(1, int(STREET_IMPORT_BATCH_SIZE))
        for start in range(0, len(roads), batch_size):
            batch = roads[start : start + batch_size]
            cur.execute(
                """
                WITH segs AS (
                    SELECT
                        (item->>'id')::bigint AS osm_way_id,
                        item->>'stype' AS street_type,
                        item->>'name' AS name_bg,
                        item->>'kind' AS road_class,
                        (item->>'prio')::int AS prio,
                        ST_SetSRID(ST_GeomFromGeoJSON(item->'geometry'), 4326) AS geom
                    FROM jsonb_array_elements(%s::jsonb) AS item
                ),
                valid_segs AS (
                    SELECT * FROM segs WHERE ST_IsValid(geom) AND NOT ST_IsEmpty(geom)
                ),
                target_zones AS (
                    SELECT id, boundary_geom FROM zones WHERE id = ANY(%s)
                ),
                clipped AS (
                    SELECT
                        z.id AS zone_id,
                        s.osm_way_id,
                        s.street_type,
                        s.name_bg,
                        s.road_class,
                        s.prio,
                        ST_CollectionExtract(ST_Intersection(s.geom, z.boundary_geom), 2) AS geom
                    FROM valid_segs s
                    JOIN target_zones z ON ST_Intersects(s.geom, z.boundary_geom)
                ),
                inserted AS (
                    INSERT INTO _geodata_clipped (zone_id, osm_way_id, street_type, name_bg, road_class, prio, geom)
                    SELECT zone_id, osm_way_id, street_type, name_bg, road_class, prio, geom
                    FROM clipped
                    WHERE NOT ST_IsEmpty(geom) AND ST_Length(geom) > 0
                )
                SELECT count(*) FROM valid_segs
                """,
                [json.dumps(batch, ensure_ascii=False), zone_ids],
            )
            valid_way_count += int(cur.fetchone()[0])

        cur.execute(
            """
            WITH matched AS (
                SELECT count(DISTINCT osm_way_id) AS cnt FROM _geodata_clipped
            ),
            grouped AS (
                SELECT
                    zone_id,
                    street_type,
                    name_bg,
                    (array_agg(road_class ORDER BY prio, osm_way_id))[1] AS road_class,
                    array_agg(osm_way_id ORDER BY osm_way_id) AS way_ids,
                    ST_Multi(
                        ST_CollectionExtract(
                            ST_MakeValid(ST_LineMerge(ST_Collect(geom))),
                            2
                        )
                    ) AS merged_geom
                FROM _geodata_clipped
                GROUP BY zone_id, street_type, name_bg
            )
            SELECT
                zone_id,
                street_type,
                name_bg,
                road_class,
                way_ids,
                ST_AsText(merged_geom),
                (SELECT cnt FROM matched)
            FROM grouped
            WHERE NOT ST_IsEmpty(merged_geom) AND ST_Length(merged_geom) > 0
            ORDER BY zone_id, street_type, name_bg
            """
        )
        rows = cur.fetchall()
        matched_count = int(rows[0][6]) if rows else 0
    out_of_zone = max(0, valid_way_count - matched_count)
    return rows, unnamed_count, out_of_zone


def _read_streets(streets_path: Path) -> tuple[bytes, dict]:
    raw, data = _read_raw_and_json(Path(streets_path))
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        raise GeodataImportError("Streets extract must be a JSON object with a 'segments' list.")
    return raw, data


def _street_external_id(way_ids: list[int]) -> str:
    if len(way_ids) == 1:
        return f"osm-way:{way_ids[0]}"
    digest = hashlib.sha256(",".join(map(str, way_ids)).encode("utf-8")).hexdigest()[:12]
    return f"osm-ways:{way_ids[0]}+{len(way_ids) - 1}:{digest}"


def _link_unassigned_reports(zone_ids: list[int]) -> int:
    """Backfill street links using the same single-candidate rule as report submission."""
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH matches AS (
                SELECT r.id AS report_id, candidate.street_id
                FROM road_reports r
                JOIN zones z ON z.id = r.zone_id
                CROSS JOIN LATERAL (
                    SELECT min(s.id) AS street_id
                    FROM streets s
                    WHERE s.zone_id = r.zone_id AND s.is_active
                      AND ST_DWithin(s.line_geom::geography, r.geom::geography, 30)
                    HAVING count(*) = 1
                ) candidate
                WHERE r.zone_id = ANY(%s) AND z.is_active AND r.street_id IS NULL
                  AND r.status NOT IN ('rejected', 'merged_duplicate')
                  AND ST_Covers(z.boundary_geom, r.geom)
                ORDER BY r.id
                FOR UPDATE OF r
            )
            UPDATE road_reports r
            SET street_id = matches.street_id
            FROM matches
            WHERE r.id = matches.report_id AND r.street_id IS NULL
            """,
            [zone_ids],
        )
        return cur.rowcount


@transaction.atomic
def import_missing_streets(
    streets_path: Path, *, dry_run: bool = False, version_name: str | None = None,
    link_missing_reports: bool = False,
) -> ImportReport:
    """Fill in street geometry for existing active zones while preserving their boundaries."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", [GEODATA_IMPORT_LOCK])
    zone_ids = list(Zone.objects.filter(is_active=True).exclude(code__in=DEMO_ZONE_CODES)
                    .values_list("pk", flat=True))
    if not zone_ids:
        raise GeodataImportError("No active Ruse zones. Run the full geodata import to load the reference zones.")

    raw, streets = _read_streets(streets_path)
    rows, unnamed, outside = _clip_and_merge_streets(streets["segments"], zone_ids)
    if not rows:
        raise GeodataImportError("No streets in the extract intersect the active zones.")

    snapshot = hashlib.sha256(b"streets-only|" + raw).hexdigest()
    source_sha = str(streets.get("source_sha256") or hashlib.sha256(raw).hexdigest())[:64]
    source_ts = _parse_timestamp(streets.get("osm_timestamp"))
    name = version_name or (f"Ruse streets {source_ts:%Y-%m-%d}" if source_ts else f"Ruse streets {snapshot[:8]}")
    version, _ = GeodataVersion.objects.get_or_create(snapshot_sha256=snapshot, defaults={
        "name": name[:120], "source": "OpenStreetMap / Geofabrik", "license": "ODbL 1.0",
        "source_sha256": source_sha, "source_timestamp": source_ts,
    })
    report = ImportReport(version.name, snapshot, source_sha, dry_run, zones_unchanged=len(zone_ids),
                          unnamed_segments=unnamed, out_of_zone_segments=outside)
    existing_by_key = {
        (s.zone_id, s.street_type, s.name_bg): s
        for s in Street.objects.filter(zone_id__in=zone_ids)
    }
    to_create: list[Street] = []
    to_update: list[Street] = []
    for zone_id, stype, name_bg, road_class, way_ids, wkt_geom, _ in rows:
        geom = GEOSGeometry(wkt_geom, srid=4326)
        key = (zone_id, stype, name_bg)
        street = existing_by_key.get(key)
        if street is None:
            new_street = Street(
                zone_id=zone_id,
                street_type=stype,
                name_bg=name_bg,
                road_class=road_class,
                line_geom=geom,
                external_id=_street_external_id(way_ids),
                source_version=version,
            )
            to_create.append(new_street)
            existing_by_key[key] = new_street
            report.streets_added += 1
        elif street.is_active and (street.line_geom is None or street.line_geom.empty):
            street.line_geom = geom
            to_update.append(street)
            report.streets_updated += 1
        else:
            report.streets_unchanged += 1
    if to_create:
        Street.objects.bulk_create(to_create, batch_size=500)
    if to_update:
        Street.objects.bulk_update(to_update, ["line_geom"], batch_size=500)

    if link_missing_reports:
        report.reports_linked = _link_unassigned_reports(zone_ids)
    if dry_run:
        transaction.set_rollback(True)
    return report


@transaction.atomic
def import_geodata(
    zones_path: Path,
    streets_path: Path | None = None,
    *,
    dry_run: bool = False,
    deactivate_demo: bool = False,
    version_name: str | None = None,
) -> ImportReport:
    """Validate and apply a versioned zone + street snapshot inside one transaction."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", [GEODATA_IMPORT_LOCK])

    zones_raw, zones_doc = _read_raw_and_json(Path(zones_path))
    parsed_zones = _parse_zone_features(zones_doc)
    _check_zone_overlaps(parsed_zones)

    streets_raw = b""
    streets_doc = None
    if streets_path is not None:
        streets_raw, streets_doc = _read_streets(streets_path)

    snapshot_sha256 = hashlib.sha256(zones_raw + b"|" + streets_raw).hexdigest()
    raw_source_sha = (streets_doc.get("source_sha256") if streets_doc else None) or zones_doc.get("source_sha256")
    source_sha256 = str(raw_source_sha or hashlib.sha256(streets_raw or zones_raw).hexdigest())[:64]
    raw_ts = (streets_doc.get("osm_timestamp") if streets_doc else None) or zones_doc.get("osm_timestamp")
    source_ts = _parse_timestamp(raw_ts)
    name = version_name or (
        f"Ruse geodata {source_ts:%Y-%m-%d}" if source_ts else f"Geodata {snapshot_sha256[:8]}"
    )

    report = ImportReport(
        version_name=name,
        snapshot_sha256=snapshot_sha256,
        source_sha256=source_sha256,
        dry_run=dry_run,
    )

    existing_active = GeodataVersion.objects.filter(snapshot_sha256=snapshot_sha256, is_active=True).first()
    if existing_active:
        report.version_name = existing_active.name
        report.already_active = True
        if deactivate_demo:
            report.demo_deactivated = _deactivate_demo_zones()
        if dry_run:
            transaction.set_rollback(True)
        return report

    GeodataVersion.objects.filter(is_active=True).update(is_active=False)
    version, created_ver = GeodataVersion.objects.update_or_create(
        snapshot_sha256=snapshot_sha256,
        defaults={
            "name": name[:120],
            "source": str(zones_doc.get("source") or "OpenStreetMap / Geofabrik")[:255],
            "license": str(zones_doc.get("license") or "ODbL 1.0")[:255],
            "source_sha256": source_sha256,
            "source_timestamp": source_ts,
            "is_active": True,
        },
    )

    existing_zones = list(Zone.objects.all())
    by_ext_id = {z.external_id: z for z in existing_zones if z.external_id}
    by_name = {z.name_bg.casefold(): z for z in existing_zones}
    by_code = {z.code: z for z in existing_zones}
    used_codes = set(by_code.keys())
    matched_zone_pks: set[int] = set()
    original_zone_names = {z.pk: z.name_bg for z in existing_zones}

    def _next_unique_code(preferred: str, ext_id: str) -> str:
        candidate = preferred[:30]
        if candidate not in used_codes:
            used_codes.add(candidate)
            return candidate
        base = f"IMP_{hashlib.sha256(ext_id.encode('utf-8')).hexdigest()[:12].upper()}"
        candidate = base[:30]
        suffix = 1
        while candidate in used_codes:
            tail = f"_{suffix}"
            candidate = f"{base[:30 - len(tail)]}{tail}"
            suffix += 1
        used_codes.add(candidate)
        return candidate

    zones_to_create: list[Zone] = []
    zones_to_update: list[Zone] = []
    imported_zone_ids: list[int] = []
    for z in parsed_zones:
        candidates = (
            by_ext_id.get(z["external_id"]),
            by_name.get(z["name"].casefold()),
            by_code.get(z["code"]),
        )
        existing = next((c for c in candidates if c is not None and c.pk not in matched_zone_pks), None)
        geom = z["geom"]
        center = geom.point_on_surface
        if existing is None:
            code = _next_unique_code(z["code"], z["external_id"])
            zones_to_create.append(
                Zone(
                    code=code,
                    name_bg=z["name"],
                    boundary_geom=geom,
                    center_geom=center,
                    external_id=z["external_id"],
                    source_version=version,
                    is_active=True,
                )
            )
            report.zones_added += 1
        else:
            matched_zone_pks.add(existing.pk)
            changed = (
                existing.name_bg != z["name"]
                or existing.external_id != z["external_id"]
                or not existing.is_active
                or existing.source_version_id is None
                or not existing.boundary_geom.equals_exact(geom, 1e-6)
            )
            imported_zone_ids.append(existing.pk)
            if changed:
                existing.name_bg = z["name"]
                existing.external_id = z["external_id"]
                existing.boundary_geom = geom
                existing.center_geom = center
                existing.source_version = version
                existing.is_active = True
                zones_to_update.append(existing)
                report.zones_updated += 1
            else:
                report.zones_unchanged += 1

    if zones_to_update:
        target_names = {z.name_bg for z in zones_to_update}
        swap_zones = []
        for z in zones_to_update:
            old_name = original_zone_names[z.pk]
            if z.name_bg != old_name and z.name_bg in original_zone_names.values() and z.name_bg in target_names:
                swap_zones.append(z)
        if swap_zones:
            intended = {z.pk: z.name_bg for z in swap_zones}
            for z in swap_zones:
                z.name_bg = f"__zswap_{z.pk}"[:100]
            Zone.objects.bulk_update(swap_zones, ["name_bg"], batch_size=500)
            for z in swap_zones:
                z.name_bg = intended[z.pk]
        Zone.objects.bulk_update(
            zones_to_update,
            ["name_bg", "external_id", "boundary_geom", "center_geom", "source_version", "is_active"],
            batch_size=500,
        )
    if zones_to_create:
        created_zones = Zone.objects.bulk_create(zones_to_create, batch_size=500)
        imported_zone_ids.extend(z.pk for z in created_zones)

    # Deactivate previously imported zones that disappeared in this snapshot.
    stale_zones = Zone.objects.filter(source_version__isnull=False, is_active=True).exclude(pk__in=imported_zone_ids)
    stale_zone_ids = list(stale_zones.values_list("pk", flat=True))
    if stale_zone_ids:
        report.zones_deactivated = Zone.objects.filter(pk__in=stale_zone_ids).update(is_active=False)
        report.streets_deactivated += Street.objects.filter(zone_id__in=stale_zone_ids, is_active=True).update(
            is_active=False
        )

    if deactivate_demo:
        report.demo_deactivated = _deactivate_demo_zones()

    if streets_doc is not None:
        merged_rows, unnamed, out_of_zone = _clip_and_merge_streets(streets_doc["segments"], imported_zone_ids)
        report.unnamed_segments = unnamed
        report.out_of_zone_segments = out_of_zone

        existing_streets = list(Street.objects.filter(zone_id__in=imported_zone_ids))
        streets_by_key = {(s.zone_id, s.street_type, s.name_bg): s for s in existing_streets}
        streets_by_ext = {(s.zone_id, s.external_id): s for s in existing_streets if s.external_id}
        original_street_keys = {s.pk: (s.zone_id, s.street_type, s.name_bg) for s in existing_streets}
        matched_street_pks: set[int] = set()
        streets_to_create: list[Street] = []
        streets_to_update: list[Street] = []
        imported_street_ids: list[int] = []

        for zone_id, stype, name_bg, road_class, way_ids, wkt_geom, _unused in merged_rows:
            geom = GEOSGeometry(wkt_geom, srid=4326)
            ext_id = _street_external_id(way_ids)
            candidates = (
                streets_by_key.get((zone_id, stype, name_bg)),
                streets_by_ext.get((zone_id, ext_id)),
            )
            existing_street = next(
                (c for c in candidates if c is not None and c.pk not in matched_street_pks),
                None,
            )
            if existing_street is None:
                streets_to_create.append(
                    Street(
                        zone_id=zone_id,
                        street_type=stype,
                        name_bg=name_bg,
                        road_class=road_class,
                        line_geom=geom,
                        external_id=ext_id,
                        source_version=version,
                        is_active=True,
                    )
                )
                report.streets_added += 1
            else:
                matched_street_pks.add(existing_street.pk)
                imported_street_ids.append(existing_street.pk)
                changed = (
                    existing_street.street_type != stype
                    or existing_street.name_bg != name_bg
                    or existing_street.road_class != road_class
                    or existing_street.external_id != ext_id
                    or not existing_street.is_active
                    or existing_street.source_version_id is None
                    or existing_street.line_geom is None
                    or not existing_street.line_geom.equals_exact(geom, 1e-6)
                )
                if changed:
                    existing_street.street_type = stype
                    existing_street.name_bg = name_bg
                    existing_street.road_class = road_class
                    existing_street.line_geom = geom
                    existing_street.external_id = ext_id
                    existing_street.source_version = version
                    existing_street.is_active = True
                    streets_to_update.append(existing_street)
                    report.streets_updated += 1
                else:
                    report.streets_unchanged += 1

        if streets_to_update:
            occupied_keys = set(original_street_keys.values())
            target_keys = {(s.zone_id, s.street_type, s.name_bg) for s in streets_to_update}
            swap_streets = [
                s for s in streets_to_update
                if (s.zone_id, s.street_type, s.name_bg) != original_street_keys[s.pk]
                and (s.zone_id, s.street_type, s.name_bg) in occupied_keys
                and (s.zone_id, s.street_type, s.name_bg) in target_keys
            ]
            if swap_streets:
                intended = {s.pk: s.name_bg for s in swap_streets}
                for s in swap_streets:
                    s.name_bg = f"__sswap_{s.pk}"[:150]
                Street.objects.bulk_update(swap_streets, ["name_bg"], batch_size=500)
                for s in swap_streets:
                    s.name_bg = intended[s.pk]
            Street.objects.bulk_update(
                streets_to_update,
                ["street_type", "name_bg", "road_class", "line_geom", "external_id", "source_version", "is_active"],
                batch_size=500,
            )
        if streets_to_create:
            created_streets = Street.objects.bulk_create(streets_to_create, batch_size=500)
            imported_street_ids.extend(s.pk for s in created_streets)

        stale_street_ids = list(
            Street.objects.filter(source_version__isnull=False, is_active=True)
            .exclude(pk__in=imported_street_ids)
            .values_list("pk", flat=True)
        )
        if stale_street_ids:
            report.streets_deactivated += Street.objects.filter(pk__in=stale_street_ids).update(is_active=False)

    if not dry_run and (report.zones_added or report.zones_updated or report.zones_deactivated or report.demo_deactivated):
        from damages.statistics import refresh_outside_streets
        refresh_outside_streets()

    if dry_run:
        transaction.set_rollback(True)

    return report
