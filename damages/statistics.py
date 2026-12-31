import gzip
import hashlib
import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.http import HttpResponse, HttpResponseNotModified
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _, pgettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from PATCH.exports import (
    ExportColumn,
    ExportDocument,
    ExportSection,
    export_filename,
    export_response,
    generated_metadata,
)
from PATCH.pagination import paginate, paginate_sql
from accounts.mixins import role_required
from accounts.models import UserRole
from registry.catalog import CATEGORY_NAMES
from registry.geography import OSM_ROAD_GROUPS
from registry.models import PRIORITY_LABELS, REPORT_STATUS_LABELS, Street, Zone, damage_name, public_status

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
    show_empty = request.GET.get("empty") == "1"
    active_zones = list(Zone.objects.filter(is_active=True).order_by("name_bg", "pk").values_list("pk", "name_bg"))
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT s.zone_id, sum(s.report_count)
            FROM patch_zone_stats s
            LEFT JOIN zones z ON z.id = s.zone_id
            WHERE s.zone_id IS NULL OR z.is_active
            GROUP BY s.zone_id
        """)
        all_counts = dict(cursor.fetchall())
        outside_count = int(all_counts.get(None, 0) or 0)
        total_reports = sum(int(v or 0) for v in all_counts.values())
        cursor.execute("""
            SELECT b.zone_id, COALESCE(sum(b.report_count), 0), sum(b.estimated_eur)
            FROM patch_street_budget b
            LEFT JOIN zones z ON z.id = b.zone_id
            WHERE b.zone_id IS NULL OR z.is_active
            GROUP BY b.zone_id
        """)
        budget_map = {pk: (int(pending or 0), cost) for pk, pending, cost in cursor.fetchall()}
        outside_pending, outside_cost = budget_map.get(None, (0, None))
        total_pending = sum(pending for pending, _cost in budget_map.values())
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()
    all_rows = [
        (pk, name, int(all_counts.get(pk, 0) or 0), *budget_map.get(pk, (0, None)))
        for pk, name in active_zones
    ]
    all_rows.sort(key=lambda row: (-row[3], -row[2], row[1].casefold(), row[0]))
    empty_zone_count = sum(1 for row in all_rows if row[2] == 0)
    visible_rows = all_rows if show_empty else [row for row in all_rows if row[2] > 0]
    page = paginate(request, visible_rows)
    return render(request, "damages/stat_zones.html", {
        "zones": page,
        "show_empty": show_empty,
        "empty_zone_count": empty_zone_count,
        "show_outside": bool(outside_count or show_empty),
        "outside_count": outside_count,
        "outside_pending": outside_pending,
        "outside_cost": outside_cost,
        "total_reports": total_reports,
        "total_pending": total_pending,
        "tasks": tasks,
        "responded": responded,
        "mean_hours": mean_hours,
    })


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
            SELECT c.category,
                   count(*) AS total,
                   count(*) FILTER (WHERE m.status <> 'repaired') AS pending,
                   count(*) FILTER (WHERE m.status <> 'repaired' AND d.id IS NULL) AS missing,
                   sum(d.estimated_repair_cost) FILTER (WHERE m.status <> 'repaired') AS cost
            FROM patch_public_map m
            JOIN damage_catalog c ON c.damage_code = m.damage_code
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
            WHERE m.zone_id = %s
            GROUP BY c.category
        """, [area.pk])
        cat_rows = cursor.fetchall()
        counts = {cat: int(total or 0) for cat, total, _p, _m, _c in cat_rows}
        total_reports = sum(counts.values())
        total_pending = sum(int(p or 0) for _cat, _t, p, _m, _c in cat_rows)
        total_missing = sum(int(m or 0) for _cat, _t, _p, m, _c in cat_rows)
        cost_values = [c for _cat, _t, _p, _m, c in cat_rows if c is not None]
        total_cost = sum(cost_values, Decimal("0.00")) if cost_values else (Decimal("0.00") if total_pending == 0 else None)
        page = paginate_sql(
            request, cursor,
            count_sql="""
                SELECT (SELECT count(*) FROM streets WHERE zone_id = %s AND is_active) + (EXISTS (
                    SELECT 1 FROM patch_public_map m
                    LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                    WHERE m.zone_id = %s AND s.id IS NULL
                ))::int
            """,
            count_params=(area.pk, area.pk),
            rows_sql="""
                WITH totals AS (
                    SELECT s.id AS street_id, count(*) AS reports
                    FROM patch_public_map m
                    LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                    WHERE m.zone_id = %s
                    GROUP BY s.id
                ), locations AS (
                    SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s AND is_active
                    UNION ALL SELECT NULL, NULL WHERE EXISTS (SELECT 1 FROM totals WHERE street_id IS NULL)
                )
                SELECT l.id, l.name, COALESCE(t.reports, 0)
                FROM locations l
                LEFT JOIN totals t ON t.street_id IS NOT DISTINCT FROM l.id
                ORDER BY COALESCE(t.reports, 0) DESC, l.name NULLS LAST, l.id
            """,
            rows_params=(area.pk, area.pk),
        )
        photos = {}
        budgets = {}
        if page:
            ids = [row[0] for row in page]
            location_params = (area.pk, [pk for pk in ids if pk is not None], None in ids)
            cursor.execute("""
                SELECT s.id AS street_id,
                       count(*) AS pending,
                       count(*) - count(d.id) AS missing,
                       sum(d.estimated_repair_cost) AS cost
                FROM patch_public_map m
                LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
                WHERE m.zone_id = %s AND m.status <> 'repaired'
                  AND (s.id = ANY(%s) OR (s.id IS NULL AND %s))
                GROUP BY s.id
            """, location_params)
            budgets = {pk: (pending, missing, 0 if pending == 0 else cost) for pk, pending, missing, cost in cursor}
            cursor.execute("""
                SELECT street_id, id FROM (
                    SELECT s.id AS street_id, m.id,
                           row_number() OVER (PARTITION BY s.id ORDER BY m.created_at DESC, m.id) AS place
                    FROM patch_public_map m
                    LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                    WHERE m.zone_id = %s
                      AND (s.id = ANY(%s) OR (s.id IS NULL AND %s))
                ) newest WHERE place <= 3 ORDER BY street_id, place
            """, location_params)
            for street_id, report_id in cursor:
                photos.setdefault(street_id, []).append(report_id)
    categories = [(label, counts.get(code, 0)) for code, label in CATEGORY_NAMES.items()]
    active_categories = sorted(
        ((label, count, round(count * 100 / total_reports)) for label, count in categories if count > 0),
        key=lambda row: (-row[1], str(row[0]).casefold()),
    )
    zero_categories = [label for label, count in categories if count == 0]
    page.object_list = [(*row, *budgets.get(row[0], (0, 0, 0)), photos.get(row[0], [])) for row in page]
    return render(request, "damages/stat_zone.html", {
        "zone": area,
        "streets": page,
        "categories": categories,
        "active_categories": active_categories,
        "zero_categories": zero_categories,
        "total_reports": total_reports,
        "total_pending": total_pending,
        "total_missing": total_missing,
        "total_cost": total_cost,
    })


@require_safe
def street(request, zone_id=None, street_id=None):
    if zone_id is None:
        area = None
        road = None
        count_sql = "SELECT count(*) FROM patch_public_map WHERE zone_id IS NULL"
        rows_sql = """
            SELECT id, damage_code, name_bg, status, official_priority, created_at, ST_Y(geom), ST_X(geom)
            FROM patch_public_map
            WHERE zone_id IS NULL
            ORDER BY created_at DESC, id
        """
        params = ()
    else:
        area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
        road = get_object_or_404(Street.objects.only("name_bg", "street_type", "line_geom"), pk=street_id,
                                 zone=area, is_active=True) if street_id is not None else None
        if street_id is None:
            count_sql = """
                SELECT count(*)
                FROM patch_public_map m
                WHERE m.zone_id = %s
                  AND (m.street_id IS NULL OR NOT EXISTS (
                      SELECT 1 FROM streets s WHERE s.id = m.street_id AND s.is_active
                  ))
            """
            rows_sql = """
                SELECT m.id, m.damage_code, m.name_bg, m.status, m.official_priority, m.created_at,
                       ST_Y(m.geom), ST_X(m.geom)
                FROM patch_public_map m
                WHERE m.zone_id = %s
                  AND (m.street_id IS NULL OR NOT EXISTS (
                      SELECT 1 FROM streets s WHERE s.id = m.street_id AND s.is_active
                  ))
                ORDER BY m.created_at DESC, m.id
            """
            params = (area.pk,)
        else:
            count_sql = "SELECT count(*) FROM patch_public_map WHERE zone_id = %s AND street_id = %s"
            rows_sql = """
                SELECT id, damage_code, name_bg, status, official_priority, created_at, ST_Y(geom), ST_X(geom)
                FROM patch_public_map
                WHERE zone_id = %s AND street_id = %s
                ORDER BY created_at DESC, id
            """
            params = (area.pk, street_id)
    with connection.cursor() as cursor:
        page = paginate_sql(
            request, cursor,
            count_sql=count_sql,
            count_params=params,
            rows_sql=rows_sql,
            rows_params=params,
        )
        reports, pins = [], []
        for number, (pk, code, name, status, priority, created, lat, lng) in enumerate(page, page.start_index()):
            damage = damage_name(code, name)
            status_class, label = public_status(status)
            reports.append((pk, damage, label, PRIORITY_LABELS[priority], created, status_class))
            pins.append({"number": number, "lat": lat, "lng": lng, "name": str(damage), "status": str(label),
                         "repaired": status_class == "repaired", "url": reverse("damages:public_report", args=[pk]),
                         "photo": f"{reverse('damages:public_photo', args=[pk])}?size=thumb"})
    line = json.loads(road.line_geom.geojson) if road is not None and road.line_geom else None
    page.object_list = reports
    return render(request, "damages/stat_street.html", {"zone": area, "street": road, "reports": page,
                  "snapshot": {"line": line, "pins": pins}})


def _street_label(road):
    return f"{road.street_type} {road.name_bg}" if road is not None else str(_("Without assigned street"))


def _sum_optional_cost(values):
    present = [Decimal(str(val)) for val in values if val is not None]
    return sum(present, Decimal("0.00")) if present else None


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def zones_export(request):
    all_zones = list(Zone.objects.filter(is_active=True).order_by("name_bg", "pk").values_list("pk", "name_bg"))
    with connection.cursor() as cursor:
        cursor.execute("SELECT zone_id, sum(report_count) FROM patch_zone_stats GROUP BY zone_id")
        totals_map = dict(cursor.fetchall())
        cursor.execute("""
            SELECT zone_id, sum(report_count), sum(report_count - estimated_reports), sum(estimated_eur)
            FROM patch_street_budget GROUP BY zone_id
        """)
        budget_map = {pk: (pending, missing, cost) for pk, pending, missing, cost in cursor.fetchall()}
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()

    rows = []
    sum_reports = 0
    sum_pending = 0
    sum_missing = 0
    cost_values = []
    for pk, name in [*all_zones, (None, str(_("Outside registered zones")))]:
        report_count = int(totals_map.get(pk, 0) or 0)
        pending, missing, cost = budget_map.get(pk, (0, 0, None))
        pending_int = int(pending or 0)
        missing_int = int(missing or 0)
        sum_reports += report_count
        sum_pending += pending_int
        sum_missing += missing_int
        cost_values.append(cost)
        rows.append([name, report_count, pending_int, missing_int, cost])

    avg_label = f"{mean_hours:.2f} {_('hours')}" if mean_hours is not None else "—"
    doc = ExportDocument(
        filename=export_filename("patch-zone-statistics"),
        title=str(_("Zone statistics")),
        metadata=[
            *generated_metadata(request),
            (str(_("First response (average)")), avg_label),
            (str(_("Recorded responses")), f"{responded} / {tasks}"),
        ],
        sections=[
            ExportSection(
                title=str(_("Zones")),
                columns=[
                    ExportColumn(str(_("Zone")), width=3.0),
                    ExportColumn(str(_("Public reports")), kind="int", width=1.2),
                    ExportColumn(str(pgettext("count", "Not repaired")), kind="int", width=1.2),
                    ExportColumn(str(_("Without estimate")), kind="int", width=1.2),
                    ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.6),
                ],
                rows=rows,
                totals=[str(_("Total")), sum_reports, sum_pending, sum_missing, _sum_optional_cost(cost_values)] if rows else None,
                empty_message=str(_("No zones.")),
            )
        ],
        landscape=False,
        csv_flat=False,
    )
    return export_response(request, doc)


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def zone_export(request, zone_id):
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.category,
                   count(*) AS total,
                   count(*) FILTER (WHERE m.status <> 'repaired') AS pending,
                   count(*) FILTER (WHERE m.status <> 'repaired' AND d.id IS NULL) AS missing,
                   sum(d.estimated_repair_cost) FILTER (WHERE m.status <> 'repaired') AS cost
            FROM patch_public_map m
            JOIN damage_catalog c ON c.damage_code = m.damage_code
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
            WHERE m.zone_id = %s
            GROUP BY c.category
        """, [area.pk])
        cat_rows = cursor.fetchall()
        counts = {cat: int(total or 0) for cat, total, _p, _m, _c in cat_rows}
        total_reports = sum(counts.values())
        total_pending = sum(int(p or 0) for _cat, _t, p, _m, _c in cat_rows)
        total_missing = sum(int(m or 0) for _cat, _t, _p, m, _c in cat_rows)
        cost_values = [c for _cat, _t, _p, _m, c in cat_rows if c is not None]
        total_cost = sum(cost_values, Decimal("0.00")) if cost_values else (Decimal("0.00") if total_pending == 0 else None)
        cursor.execute("""
            WITH totals AS (
                SELECT s.id AS street_id, count(*) AS reports
                FROM patch_public_map m
                LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                WHERE m.zone_id = %s
                GROUP BY s.id
            ), budgets AS (
                SELECT s.id AS street_id,
                       count(*) AS pending,
                       count(*) - count(d.id) AS missing,
                       sum(d.estimated_repair_cost) AS cost
                FROM patch_public_map m
                LEFT JOIN streets s ON s.id = m.street_id AND s.is_active
                LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
                WHERE m.zone_id = %s AND m.status <> 'repaired'
                GROUP BY s.id
            ), locations AS (
                SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s AND is_active
                UNION ALL SELECT NULL, NULL WHERE EXISTS (SELECT 1 FROM totals WHERE street_id IS NULL)
            )
            SELECT l.id, l.name, COALESCE(t.reports, 0),
                   COALESCE(b.pending, 0),
                   COALESCE(b.missing, 0),
                   CASE WHEN COALESCE(b.pending, 0) = 0 THEN 0 ELSE b.cost END
            FROM locations l
            LEFT JOIN totals t ON t.street_id IS NOT DISTINCT FROM l.id
            LEFT JOIN budgets b ON b.street_id IS NOT DISTINCT FROM l.id
            ORDER BY COALESCE(t.reports, 0) DESC, l.name NULLS LAST, l.id
        """, [area.pk, area.pk, area.pk])
        street_rows = cursor.fetchall()

    rows = []
    sum_reports = 0
    sum_pending = 0
    sum_missing = 0
    cost_values = []
    for street_id, name, total, pending, missing, cost in street_rows:
        total_int = int(total or 0)
        pending_int = int(pending or 0)
        missing_int = int(missing or 0)
        sum_reports += total_int
        sum_pending += pending_int
        sum_missing += missing_int
        cost_values.append(cost)
        rows.append([
            name if street_id is not None else str(_("Without assigned street")),
            total_int, pending_int, missing_int, cost,
        ])

    cat_rows = [[str(label), int(counts.get(code, 0) or 0)] for code, label in CATEGORY_NAMES.items()]
    cat_total = sum(count for _, count in cat_rows)

    doc = ExportDocument(
        filename=export_filename("patch-zone", area.pk),
        title=f"{_('Zone statistics')} · {area.name_bg}",
        subtitle=str(_("The amount sums available estimates for unfinished repairs. Reports awaiting an estimate are counted separately.")),
        metadata=[*generated_metadata(request), (str(_("Zone")), area.name_bg)],
        sections=[
            ExportSection(
                title=str(_("Remaining repair estimates")),
                columns=[
                    ExportColumn(str(_("Street")), width=3.2),
                    ExportColumn(str(_("Public reports")), kind="int", width=1.1),
                    ExportColumn(str(pgettext("count", "Not repaired")), kind="int", width=1.1),
                    ExportColumn(str(_("Without estimate")), kind="int", width=1.1),
                    ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.6),
                ],
                rows=rows,
                totals=[str(_("Total")), sum_reports, sum_pending, sum_missing, _sum_optional_cost(cost_values)] if rows else None,
                empty_message=str(_("No streets.")),
            ),
            ExportSection(
                title=str(_("Damage by category")),
                columns=[
                    ExportColumn(str(_("Category")), width=3.2),
                    ExportColumn(str(_("Public reports")), kind="int", width=1.4),
                ],
                rows=cat_rows,
                totals=[str(_("Total")), cat_total],
                empty_message=str(_("No data.")),
            ),
        ],
        landscape=False,
        csv_flat=False,
    )
    return export_response(request, doc)


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def street_export(request, zone_id=None, street_id=None):
    if zone_id is None:
        area = None
        road = None
        rows_sql = """
            SELECT m.damage_code, m.name_bg, m.status, m.official_priority,
                   d.estimated_repair_cost, m.created_at, ST_Y(m.geom), ST_X(m.geom)
            FROM patch_public_map m
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
            WHERE m.zone_id IS NULL
            ORDER BY m.created_at DESC, m.id
        """
        params = ()
    else:
        area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
        road = get_object_or_404(Street.objects.only("name_bg", "street_type"), pk=street_id,
                                 zone=area, is_active=True) if street_id is not None else None
        if street_id is None:
            rows_sql = """
                SELECT m.damage_code, m.name_bg, m.status, m.official_priority,
                       d.estimated_repair_cost, m.created_at, ST_Y(m.geom), ST_X(m.geom)
                FROM patch_public_map m
                LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
                WHERE m.zone_id = %s
                  AND (m.street_id IS NULL OR NOT EXISTS (
                      SELECT 1 FROM streets s WHERE s.id = m.street_id AND s.is_active
                  ))
                ORDER BY m.created_at DESC, m.id
            """
            params = (area.pk,)
        else:
            rows_sql = """
                SELECT m.damage_code, m.name_bg, m.status, m.official_priority,
                       d.estimated_repair_cost, m.created_at, ST_Y(m.geom), ST_X(m.geom)
                FROM patch_public_map m
                LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
                WHERE m.zone_id = %s AND m.street_id = %s
                ORDER BY m.created_at DESC, m.id
            """
            params = (area.pk, street_id)

    with connection.cursor() as cursor:
        cursor.execute(rows_sql, params)
        fetched = cursor.fetchall()

    rows = []
    cost_values = []
    for number, (code, name, status, priority, cost, created, lat, lng) in enumerate(fetched, start=1):
        cost_values.append(cost)
        rows.append([
            number,
            damage_name(code, name),
            str(REPORT_STATUS_LABELS.get(status, status)),
            str(PRIORITY_LABELS.get(priority, priority)),
            cost,
            created,
            lat,
            lng,
        ])

    if area is None:
        title = str(_("Outside registered zones"))
        metadata = [
            *generated_metadata(request),
            (str(_("Zone")), title),
            (str(_("Reports")), len(rows)),
        ]
        filename = export_filename("patch-outside-zones")
    else:
        label = _street_label(road)
        title = f"{area.name_bg} · {label}"
        metadata = [
            *generated_metadata(request),
            (str(_("Zone")), area.name_bg),
            (str(_("Street")), label),
            (str(_("Reports")), len(rows)),
        ]
        filename = export_filename("patch-street", road.pk) if road is not None else export_filename("patch-zone", area.pk, "without-street")

    doc = ExportDocument(
        filename=filename,
        title=title,
        metadata=metadata,
        sections=[
            ExportSection(
                title=str(_("Public reports")),
                columns=[
                    ExportColumn("№", kind="int", width=0.5),
                    ExportColumn(str(_("Damages")), width=2.4),
                    ExportColumn(str(_("Status")), width=1.6),
                    ExportColumn(str(_("Priority")), width=1.0),
                    ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.4),
                    ExportColumn(str(_("Submitted")), kind="datetime", width=1.5),
                    ExportColumn(str(_("Latitude")), kind="coord", width=1.1),
                    ExportColumn(str(_("Longitude")), kind="coord", width=1.1),
                ],
                rows=rows,
                totals=[len(rows), str(_("Total")), "", "", _sum_optional_cost(cost_values), "", "", ""] if rows else None,
                empty_message=str(_("The register is empty.")),
            )
        ],
        landscape=True,
        csv_flat=True,
    )
    return export_response(request, doc)
