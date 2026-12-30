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

REPORT_FILTERS = {
    "all": "TRUE",
    "open": "m.status <> 'repaired'",
    "fixed": "m.status = 'repaired'",
}
STREET_FILTERS = {
    "all": "total > 0",
    "open": "pending > 0",
    "fixed": "repaired > 0",
    "completed": "repaired > 0 AND pending = 0",
    "empty": "total = 0",
}

ZONE_STREETS = """
    WITH locations AS (
        SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s AND is_active
    ), counts AS (
        SELECT l.id AS street_id,
               count(*) AS total,
               count(*) FILTER (WHERE m.status = 'repaired') AS repaired,
               count(*) FILTER (WHERE m.status <> 'repaired') AS pending,
               count(*) FILTER (WHERE m.status <> 'repaired' AND d.id IS NULL) AS missing,
               sum(d.estimated_repair_cost) AS cost
        FROM patch_public_map m
        LEFT JOIN locations l ON l.id = m.street_id
        LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected AND m.status <> 'repaired'
        WHERE m.zone_id = %s
        GROUP BY l.id
    ), streets_with_counts AS (
        SELECT l.id, l.name, COALESCE(c.total, 0) AS total, COALESCE(c.repaired, 0) AS repaired,
               COALESCE(c.pending, 0) AS pending, COALESCE(c.missing, 0) AS missing, c.cost
        FROM locations l
        FULL JOIN counts c ON c.street_id = l.id
    )
"""

ZONE_STREET_ORDER = "pending DESC, repaired DESC, name NULLS LAST, id"
REPAIRED_STREET_ORDER = "repaired DESC, pending DESC, name NULLS LAST, id"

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
    page = paginate(request, Zone.objects.filter(is_active=True).order_by("name_bg", "pk").values_list("pk", "name_bg"))
    counts = {}
    with connection.cursor() as cursor:
        if page:
            cursor.execute("""
                SELECT zone_id, sum(report_count),
                       COALESCE(sum(report_count) FILTER (WHERE status <> 'repaired'), 0),
                       COALESCE(sum(report_count) FILTER (WHERE status = 'repaired'), 0)
                FROM patch_zone_stats
                WHERE zone_id = ANY(%s) GROUP BY zone_id
            """, [[pk for pk, _name in page]])
            counts = {pk: (total, pending, repaired) for pk, total, pending, repaired in cursor}
        cursor.execute("""
            SELECT COALESCE(sum(report_count), 0),
                   COALESCE(sum(report_count) FILTER (WHERE status <> 'repaired'), 0),
                   COALESCE(sum(report_count) FILTER (WHERE status = 'repaired'), 0)
            FROM patch_zone_stats WHERE zone_id IS NULL
        """)
        outside_count, outside_pending, outside_repaired = cursor.fetchone()
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()
    page.object_list = [(pk, name, *counts.get(pk, (0, 0, 0))) for pk, name in page]
    return render(request, "damages/stat_zones.html", {
        "zones": page, "outside_count": outside_count, "outside_pending": outside_pending,
        "outside_repaired": outside_repaired, "tasks": tasks, "responded": responded, "mean_hours": mean_hours,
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


def _zone_categories(cursor, zone_id):
    cursor.execute("""
        SELECT c.category, count(*),
               count(*) FILTER (WHERE m.status <> 'repaired'),
               count(*) FILTER (WHERE m.status = 'repaired'),
               sum(d.estimated_repair_cost)
        FROM patch_public_map m
        JOIN damage_catalog c ON c.damage_code = m.damage_code
        LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected AND m.status <> 'repaired'
        WHERE m.zone_id = %s
        GROUP BY c.category
    """, [zone_id])
    counts = {code: (total, pending, repaired, cost) for code, total, pending, repaired, cost in cursor}
    return [(label, *counts.get(code, (0, 0, 0, None))) for code, label in CATEGORY_NAMES.items()]


@require_safe
def zone(request, zone_id):
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
    show = request.GET.get("show", "all")
    if show not in STREET_FILTERS:
        show = "all"
    where = STREET_FILTERS[show]
    order = REPAIRED_STREET_ORDER if show in {"fixed", "completed"} else ZONE_STREET_ORDER
    report_show = "fixed" if show == "completed" else show
    params = (area.pk, area.pk)
    with connection.cursor() as cursor:
        categories = _zone_categories(cursor, area.pk)
        page = paginate_sql(
            request, cursor,
            count_sql=ZONE_STREETS + f"SELECT count(*) FROM streets_with_counts WHERE {where}",
            count_params=params,
            rows_sql=ZONE_STREETS + f"""
                SELECT id, name, total, repaired, pending, missing, cost
                FROM streets_with_counts WHERE {where} ORDER BY {order}
            """,
            rows_params=params,
        )
    return render(request, "damages/stat_zone.html", {
        "zone": area, "streets": page, "show": show, "report_show": report_show, "categories": categories,
        "filters": [
            ("all", _("All with reports")),
            ("open", _("With unrepaired reports")),
            ("fixed", _("With repaired reports")),
            ("completed", _("All reports repaired")),
            ("empty", _("Without reports")),
        ],
        "total": sum(total for _, total, _, _, _ in categories),
        "pending": sum(pending for _, _, pending, _, _ in categories),
        "repaired": sum(repaired for _, _, _, repaired, _ in categories),
        "remaining_cost": _sum_optional_cost(cost for _, _, _, _, cost in categories),
    })


def _street_scope(zone_id, street_id):
    if zone_id is None:
        return None, None, "m.zone_id IS NULL", ()

    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id, is_active=True)
    if street_id is None:
        return area, None, """
            m.zone_id = %s AND NOT EXISTS (
                SELECT FROM streets s WHERE s.id = m.street_id AND s.zone_id = m.zone_id AND s.is_active
            )
        """, (area.pk,)

    road = get_object_or_404(Street.objects.only("name_bg", "street_type", "line_geom"), pk=street_id,
                             zone=area, is_active=True)
    return area, road, "m.zone_id = %s AND m.street_id = %s", (area.pk, road.pk)


@require_safe
def street(request, zone_id=None, street_id=None):
    area, road, where, params = _street_scope(zone_id, street_id)
    show = request.GET.get("show", "all")
    if show not in REPORT_FILTERS:
        show = "all"
    status_filter = REPORT_FILTERS[show]
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE m.status = 'repaired')
            FROM patch_public_map m WHERE {where}
        """, params)
        total, repaired = cursor.fetchone()
        page = paginate_sql(
            request, cursor,
            count_sql=f"SELECT count(*) FROM patch_public_map m WHERE {where} AND {status_filter}",
            count_params=params,
            rows_sql=f"""
                SELECT m.id, m.damage_code, m.name_bg, m.status, m.official_priority, m.created_at,
                       ST_Y(m.geom), ST_X(m.geom)
                FROM patch_public_map m WHERE {where} AND {status_filter}
                ORDER BY m.created_at DESC, m.id
            """,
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
    return render(request, "damages/stat_street.html", {
        "zone": area, "street": road, "reports": page, "show": show,
        "total": total, "pending": total - repaired, "repaired": repaired,
        "filters": [
            ("all", _("All")),
            ("open", pgettext("count", "Not repaired")),
            ("fixed", pgettext("count", "Repaired")),
        ],
        "snapshot": {"line": line, "pins": pins},
    })


def _sum_optional_cost(values):
    present = [Decimal(str(val)) for val in values if val is not None]
    return sum(present, Decimal("0.00")) if present else None


def _street_label(road):
    return f"{road.street_type} {road.name_bg}" if road is not None else str(_("Without assigned street"))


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
    show = request.GET.get("show")
    where = STREET_FILTERS[show] if show in STREET_FILTERS else "TRUE"
    order = REPAIRED_STREET_ORDER if show in {"fixed", "completed"} else ZONE_STREET_ORDER
    if show not in STREET_FILTERS:
        order = "total DESC, name NULLS LAST, id"
    with connection.cursor() as cursor:
        categories = _zone_categories(cursor, area.pk)
        cursor.execute(ZONE_STREETS + f"""
            SELECT id, name, total, pending, missing, CASE WHEN pending = 0 THEN 0 ELSE cost END
            FROM streets_with_counts WHERE {where} ORDER BY {order}
        """, [area.pk, area.pk])
        street_rows = cursor.fetchall()

    rows = [
        [name if street_id is not None else str(_("Without assigned street")), total, pending, missing, cost]
        for street_id, name, total, pending, missing, cost in street_rows
    ]
    sum_reports = sum(row[1] for row in rows)
    sum_pending = sum(row[2] for row in rows)
    sum_missing = sum(row[3] for row in rows)
    cost_values = [row[4] for row in rows]
    cat_rows = [[str(label), total] for label, total, _, _, _ in categories]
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
    area, road, where, params = _street_scope(zone_id, street_id)
    status_filter = REPORT_FILTERS.get(request.GET.get("show"), REPORT_FILTERS["all"])
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT m.damage_code, m.name_bg, m.status, m.official_priority,
                   d.estimated_repair_cost, m.created_at, ST_Y(m.geom), ST_X(m.geom)
            FROM patch_public_map m
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
            WHERE {where} AND {status_filter}
            ORDER BY m.created_at DESC, m.id
        """, params)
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
