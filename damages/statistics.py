import gzip
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.http import HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe

from registry.catalog import CATEGORY_NAMES
from registry.geography import OSM_ROAD_GROUPS
from registry.models import Zone, PRIORITY_LABELS, Street, damage_name, public_status

OUTSIDE_STREETS_LOCK = 784120936
HEATMAP_CACHE_TTL = 300
HEATMAP_SIMPLIFY_TOLERANCE = 0.00001

HEATMAP_QUERY = """
    WITH registered AS MATERIALIZED (
        SELECT s.id, s.street_type || ' ' || s.name_bg AS name, z.id AS zone_id, z.name_bg AS zone_name,
               s.line_geom AS geom
        FROM streets s JOIN zones z ON z.id = s.zone_id
        WHERE s.is_active AND z.is_active AND s.line_geom IS NOT NULL AND NOT ST_IsEmpty(s.line_geom)
    ),
    active_reports AS MATERIALIZED (
        SELECT m.id, m.street_id, m.geom, m.damage_code, m.name_bg,
               m.official_priority, d.estimated_repair_cost AS cost
        FROM patch_public_map m
        LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
        WHERE m.status <> 'repaired'
    ),
    outside_candidates AS (
        SELECT r.id, r.geom
        FROM active_reports r
        JOIN outside_streets_state b ON b.id = 1
        WHERE b.city_boundary IS NOT NULL
          AND ST_Covers(b.city_boundary, r.geom)
          AND (b.zones_union IS NULL OR NOT ST_Covers(b.zones_union, r.geom))
          AND NOT EXISTS (SELECT FROM registered s WHERE s.id = r.street_id)
    ),
    links AS MATERIALIZED (
        SELECT r.id AS report_id, 'street' AS kind, s.id::text AS street_id
        FROM active_reports r JOIN registered s ON s.id = r.street_id
        UNION ALL
        SELECT r.id, 'outside_street', candidate.street_id
        FROM outside_candidates r
        CROSS JOIN LATERAL (
            SELECT s.id AS street_id
            FROM outside_streets s
            WHERE ST_DWithin(s.geom::geography, r.geom::geography, 30)
            ORDER BY ST_Distance(s.geom::geography, r.geom::geography), s.id
            LIMIT 1
        ) candidate
    ),
    totals AS (
        SELECT l.kind, l.street_id, count(*) AS active, max(r.official_priority) AS priority,
               count(r.cost) AS estimated, sum(r.cost) AS cost
        FROM links l JOIN active_reports r ON r.id = l.report_id
        GROUP BY l.kind, l.street_id
    ),
    lines AS (
        SELECT 'street' AS kind, id::text AS id, name, zone_id, zone_name, geom FROM registered
        UNION ALL
        SELECT 'outside_street', id, name, NULL, NULL, geom FROM outside_streets
    )
    SELECT s.kind, s.id, s.name, s.zone_id, s.zone_name,
           ST_AsGeoJSON(
               CASE WHEN s.kind = 'street'
                    THEN ST_Multi(ST_SimplifyPreserveTopology(s.geom, %s))
                    ELSE ST_SimplifyPreserveTopology(s.geom, %s)
               END, 6
           ),
           COALESCE(a.active, 0) AS active, a.priority, COALESCE(a.estimated, 0), a.cost, NULL
    FROM lines s LEFT JOIN totals a ON a.kind = s.kind AND a.street_id = s.id
    UNION ALL
    SELECT 'unmatched_report', r.id::text, r.name_bg, NULL, NULL, ST_AsGeoJSON(r.geom, 6),
           1, r.official_priority, CASE WHEN r.cost IS NULL THEN 0 ELSE 1 END, r.cost, r.damage_code
    FROM active_reports r WHERE NOT EXISTS (SELECT FROM links l WHERE l.report_id = r.id)
    ORDER BY kind, active, id
"""


def etag_matches(header_value, etag):
    if not header_value:
        return False
    target = etag.removeprefix("W/").strip()
    for raw in header_value.split(","):
        token = raw.strip()
        if token == "*" or token.removeprefix("W/").strip() == target:
            return True
    return False


@lru_cache(maxsize=4)
def _hash_road_source(city_json, roads_json):
    digest = hashlib.sha256()
    digest.update((city_json or "").encode("utf-8"))
    digest.update(b"|")
    digest.update((roads_json or "[]").encode("utf-8"))
    return digest.hexdigest()


def _active_zones_hash(cursor):
    cursor.execute("""
        SELECT md5(COALESCE(string_agg(id::text || ':' || md5(ST_AsBinary(boundary_geom)), '|' ORDER BY id), ''))
        FROM zones WHERE is_active
    """)
    return cursor.fetchone()[0]


def _heatmap_fingerprint(cursor, source_hash):
    cursor.execute("""
        SELECT
            (SELECT md5(COALESCE(string_agg(
                id::text || ':' || name_bg || ':' || md5(ST_AsBinary(boundary_geom)), '|' ORDER BY id
             ), '')) FROM zones WHERE is_active),
            (SELECT md5(COALESCE(string_agg(
                id::text || ':' || zone_id::text || ':' || street_type || ':' || name_bg || ':' ||
                COALESCE(md5(ST_AsBinary(line_geom)), ''), '|' ORDER BY id
             ), '')) FROM streets WHERE is_active),
            (SELECT md5(COALESCE(string_agg(
                m.id::text || ':' || COALESCE(m.street_id::text, '') || ':' || m.damage_code || ':' ||
                m.name_bg || ':' || m.official_priority::text || ':' || COALESCE(d.estimated_repair_cost::text, '') || ':' ||
                md5(ST_AsBinary(m.geom)), '|' ORDER BY m.id
             ), '')) FROM patch_public_map m
             LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
             WHERE m.status <> 'repaired')
    """)
    zones_hash, streets_hash, reports_hash = cursor.fetchone()
    lang = translation.get_language() or settings.LANGUAGE_CODE
    raw = f"{source_hash}|{zones_hash}|{streets_hash}|{reports_hash}|{lang}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def refresh_outside_streets(base_dir=None, *, force=False):
    """Materialize OSM road pieces clipped outside active zones into outside_streets."""
    city_json, roads_json = _ruse_road_geometries(base_dir or settings.BASE_DIR)
    source_hash = _hash_road_source(city_json, roads_json)

    with connection.cursor() as cursor:
        zones_hash = _active_zones_hash(cursor)
        if not force:
            cursor.execute("SELECT source_hash, zones_hash FROM outside_streets_state WHERE id = 1")
            state = cursor.fetchone()
            if state and state[0] == source_hash and state[1] == zones_hash:
                return False

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [OUTSIDE_STREETS_LOCK])
            zones_hash = _active_zones_hash(cursor)
            if not force:
                cursor.execute("SELECT source_hash, zones_hash FROM outside_streets_state WHERE id = 1")
                state = cursor.fetchone()
                if state and state[0] == source_hash and state[1] == zones_hash:
                    return False

            cursor.execute("DELETE FROM outside_streets")
            cursor.execute("""
                INSERT INTO outside_streets_state (id, source_hash, zones_hash, city_boundary, zones_union, updated_at)
                SELECT
                    1,
                    %s,
                    %s,
                    CASE WHEN %s::text IS NULL THEN NULL ELSE ST_SetSRID(ST_GeomFromGeoJSON(%s::jsonb), 4326) END,
                    (SELECT ST_Union(boundary_geom) FROM zones WHERE is_active),
                    statement_timestamp()
                ON CONFLICT (id) DO UPDATE SET
                    source_hash = EXCLUDED.source_hash,
                    zones_hash = EXCLUDED.zones_hash,
                    city_boundary = EXCLUDED.city_boundary,
                    zones_union = EXCLUDED.zones_union,
                    updated_at = EXCLUDED.updated_at
            """, [source_hash, zones_hash, city_json, city_json])

            if city_json is not None and roads_json and roads_json != "[]":
                cursor.execute("""
                    WITH boundaries AS (
                        SELECT city_boundary AS city,
                               COALESCE(zones_union, ST_GeomFromText('MULTIPOLYGON EMPTY', 4326)) AS zones
                        FROM outside_streets_state WHERE id = 1
                    ),
                    osm_ways AS (
                        SELECT id, name, ST_SetSRID(ST_GeomFromGeoJSON(geometry), 4326) AS geom
                        FROM jsonb_to_recordset(%s::jsonb) AS way(id bigint, name text, geometry jsonb)
                    )
                    INSERT INTO outside_streets (id, name, geom)
                    SELECT 'osm:' || way.id || ':' || COALESCE(piece.path[1], 1), way.name, piece.geom
                    FROM osm_ways way
                    CROSS JOIN boundaries b
                    CROSS JOIN LATERAL ST_Dump(ST_CollectionExtract(
                        ST_Difference(ST_Intersection(way.geom, b.city), b.zones), 2
                    )) piece
                    WHERE ST_Intersects(way.geom, b.city)
                      AND NOT ST_Covers(b.zones, way.geom)
                      AND NOT ST_IsEmpty(piece.geom)
                      AND ST_Length(piece.geom) > 0
                """, [roads_json])
    return True


@require_safe
def zones(request):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT d.id, d.name_bg, COALESCE(sum(s.report_count), 0)
            FROM zones d LEFT JOIN patch_zone_stats s ON s.zone_id = d.id
            WHERE d.is_active
            GROUP BY d.id ORDER BY d.name_bg, d.id
        """)
        rows = cursor.fetchall()
        cursor.execute("SELECT COALESCE(sum(report_count), 0) FROM patch_zone_stats WHERE zone_id IS NULL")
        outside_count = cursor.fetchone()[0]
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()
    return render(request, "damages/stat_zones.html", {"zones": rows, "outside_count": outside_count, "tasks": tasks,
                  "responded": responded, "mean_hours": mean_hours})


@require_safe
def heatmap(request):
    return render(request, "damages/heatmap.html")


@require_safe
def heatmap_streets(request):
    city_json, roads_json = _ruse_road_geometries(settings.BASE_DIR)
    source_hash = _hash_road_source(city_json, roads_json)
    with connection.cursor() as cursor:
        digest = _heatmap_fingerprint(cursor, source_hash)
    etag = f'"{digest}"'
    cache_key = f"heatmap_streets:v1:{digest}"

    if etag_matches(request.headers.get("If-None-Match", ""), etag):
        response = HttpResponseNotModified()
        response["ETag"] = etag
        response["Cache-Control"] = "public, max-age=30, must-revalidate"
        response["Vary"] = "Accept-Language, Cookie"
        return response

    payload = cache.get(cache_key)
    if payload is None:
        refresh_outside_streets()
        features = []
        with connection.cursor() as cursor:
            cursor.execute(HEATMAP_QUERY, [HEATMAP_SIMPLIFY_TOLERANCE, HEATMAP_SIMPLIFY_TOLERANCE])
            for kind, feature_id, name, zone_id, zone_name, geometry, active, priority, estimated, cost, code in cursor:
                properties = {"kind": kind, "active": active, "priority": priority, "estimated": estimated,
                              "cost": float(cost) if cost is not None else None}
                if kind == "unmatched_report":
                    properties.update(damage=damage_name(code, name), url=reverse("damages:public_report", args=[feature_id]))
                else:
                    properties.update(street=name or _("Unnamed street"), zone=zone_name or _("Outside registered zones"))
                    if kind == "street":
                        feature_id = int(feature_id)
                        properties["url"] = reverse("damages:stat_street", args=[zone_id, feature_id])
                features.append({"type": "Feature", "id": feature_id, "geometry": json.loads(geometry),
                                 "properties": properties})
        payload = json.dumps(
            {"type": "FeatureCollection", "features": features},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        cache.set(cache_key, payload, HEATMAP_CACHE_TTL)

    response = HttpResponse(payload, content_type="application/geo+json")
    response["ETag"] = etag
    response["Cache-Control"] = "public, max-age=30, must-revalidate"
    response["Vary"] = "Accept-Language, Cookie"
    return response


@lru_cache(maxsize=1)
def _ruse_road_geometries(base_dir):
    """Cache source input only. Coverage and reports use the current database state."""
    path = Path(base_dir) / "docs/reference/ruse-streets.json.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            snapshot = json.load(file)
    except FileNotFoundError:
        return None, "[]"
    roads = [
        {"id": way["id"], "name": way.get("bg") or way.get("name") or way.get("ref"), "geometry": way["geometry"]}
        for way in snapshot["segments"] if way["group"] in OSM_ROAD_GROUPS
    ]
    return json.dumps(snapshot["boundary"]), json.dumps(roads, ensure_ascii=False, separators=(",", ":"))


@require_safe
def zone(request, zone_id):
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
    with connection.cursor() as cursor:
        cursor.execute("""
            WITH zone_reports AS MATERIALIZED (
                SELECT m.id, s.id AS street_id, m.status, m.created_at, c.category,
                       d.id AS detection_id, d.estimated_repair_cost AS cost
                FROM patch_public_map m
                JOIN damage_catalog c ON c.damage_code = m.damage_code
                LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
                WHERE m.zone_id = %s
            ),
            category_counts AS (
                SELECT category, count(*) AS cnt
                FROM zone_reports
                GROUP BY category
            ),
            street_stats AS (
                SELECT street_id,
                       count(*) AS reports,
                       count(*) FILTER (WHERE status <> 'repaired') AS pending,
                       count(detection_id) FILTER (WHERE status <> 'repaired') AS estimated,
                       sum(cost) FILTER (WHERE status <> 'repaired') AS cost
                FROM zone_reports
                GROUP BY street_id
            ),
            newest_photos AS (
                SELECT street_id, array_agg(id ORDER BY place) AS photos
                FROM (
                    SELECT street_id, id,
                           row_number() OVER (PARTITION BY street_id ORDER BY created_at DESC, id) AS place
                    FROM zone_reports
                ) ranked
                WHERE place <= 3
                GROUP BY street_id
            ),
            locations AS (
                SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s AND is_active
                UNION ALL
                SELECT NULL, NULL WHERE EXISTS (SELECT 1 FROM street_stats WHERE street_id IS NULL)
            )
            SELECT l.id,
                   l.name,
                   COALESCE(t.reports, 0) AS reports,
                   COALESCE(t.pending, 0) AS pending,
                   COALESCE(t.pending - t.estimated, 0) AS missing,
                   CASE WHEN COALESCE(t.pending, 0) = 0 THEN 0 ELSE t.cost END AS cost,
                   COALESCE(p.photos, ARRAY[]::uuid[]) AS photos,
                   (SELECT COALESCE(json_object_agg(category, cnt), '{}'::json) FROM category_counts) AS categories
            FROM locations l
            LEFT JOIN street_stats t ON t.street_id IS NOT DISTINCT FROM l.id
            LEFT JOIN newest_photos p ON p.street_id IS NOT DISTINCT FROM l.id
            ORDER BY COALESCE(t.reports, 0) DESC, l.name NULLS LAST, l.id
        """, [area.pk, area.pk])
        fetched = cursor.fetchall()
    if fetched:
        raw_counts = fetched[0][7]
        counts = json.loads(raw_counts) if isinstance(raw_counts, str) else (raw_counts or {})
        streets = [(*row[:6], list(row[6])) for row in fetched]
    else:
        counts = {}
        streets = []
    return render(request, "damages/stat_zone.html", {
        "zone": area, "streets": streets,
        "categories": [(label, counts.get(code, 0)) for code, label in CATEGORY_NAMES.items()],
    })


@require_safe
def street(request, zone_id=None, street_id=None):
    if zone_id is None:
        area = None
        road = None
        sql = """
            SELECT id, damage_code, name_bg, status, official_priority, created_at, ST_Y(geom), ST_X(geom)
            FROM patch_public_map
            WHERE zone_id IS NULL
            ORDER BY created_at DESC, id
        """
        params = []
    else:
        area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
        road = get_object_or_404(Street.objects.only("name_bg", "street_type", "line_geom"), pk=street_id,
                                 zone=area, is_active=True) if street_id is not None else None
        if street_id is None:
            sql = """
                SELECT m.id, m.damage_code, m.name_bg, m.status, m.official_priority, m.created_at,
                       ST_Y(m.geom), ST_X(m.geom)
                FROM patch_public_map m
                WHERE m.zone_id = %s
                  AND (m.street_id IS NULL OR NOT EXISTS (
                      SELECT 1 FROM streets s WHERE s.id = m.street_id AND s.is_active
                  ))
                ORDER BY m.created_at DESC, m.id
            """
            params = [area.pk]
        else:
            sql = """
                SELECT id, damage_code, name_bg, status, official_priority, created_at, ST_Y(geom), ST_X(geom)
                FROM patch_public_map
                WHERE zone_id = %s AND street_id = %s
                ORDER BY created_at DESC, id
            """
            params = [area.pk, street_id]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        reports, pins = [], []
        for pk, code, name, status, priority, created, lat, lng in cursor:
            damage = damage_name(code, name)
            status_class, label = public_status(status)
            reports.append((pk, damage, label, PRIORITY_LABELS[priority], created, status_class))
            pins.append({"number": len(reports), "lat": lat, "lng": lng, "name": str(damage), "status": str(label),
                         "repaired": status_class == "repaired", "url": reverse("damages:public_report", args=[pk]),
                         "photo": f"{reverse('damages:public_photo', args=[pk])}?size=thumb"})
    line = json.loads(road.line_geom.geojson) if road is not None and road.line_geom else None
    return render(request, "damages/stat_street.html", {"zone": area, "street": road, "reports": reports,
                  "snapshot": {"line": line, "pins": pins}})
