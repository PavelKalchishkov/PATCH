import gzip
import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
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


@require_safe
def zones(request):
    page = paginate(request, Zone.objects.order_by("name_bg", "pk").values_list("pk", "name_bg"))
    counts = {}
    with connection.cursor() as cursor:
        if page:
            cursor.execute("""
                SELECT zone_id, sum(report_count) FROM patch_zone_stats
                WHERE zone_id = ANY(%s) GROUP BY zone_id
            """, [[pk for pk, _name in page]])
            counts = dict(cursor.fetchall())
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()
    page.object_list = [(pk, name, counts.get(pk, 0)) for pk, name in page]
    return render(request, "damages/stat_zones.html", {"zones": page, "tasks": tasks,
                  "responded": responded, "mean_hours": mean_hours})


@require_safe
def heatmap(request):
    return render(request, "damages/heatmap.html")


@never_cache
@require_safe
def heatmap_streets(request):
    features = []
    with connection.cursor() as cursor:
        cursor.execute("""
            WITH boundaries AS MATERIALIZED (
                SELECT ST_SetSRID(ST_GeomFromGeoJSON(%s::jsonb), 4326) AS city,
                       COALESCE(ST_Union(boundary_geom), ST_GeomFromText('MULTIPOLYGON EMPTY', 4326)) AS zones
                FROM zones WHERE is_active
            ),
            registered AS MATERIALIZED (
                SELECT s.id, s.street_type || ' ' || s.name_bg AS name, z.id AS zone_id, z.name_bg AS zone_name,
                       s.line_geom AS geom
                FROM streets s JOIN zones z ON z.id = s.zone_id
                WHERE s.is_active AND z.is_active AND s.line_geom IS NOT NULL AND NOT ST_IsEmpty(s.line_geom)
            ),
            osm_ways AS (
                SELECT id, name, ST_SetSRID(ST_GeomFromGeoJSON(geometry), 4326) AS geom
                FROM jsonb_to_recordset(%s::jsonb) AS way(id bigint, name text, geometry jsonb)
            ),
            outside_streets AS MATERIALIZED (
                SELECT 'osm:' || way.id || ':' || COALESCE(piece.path[1], 1) AS id, way.name, piece.geom
                FROM osm_ways way CROSS JOIN boundaries b
                CROSS JOIN LATERAL ST_Dump(ST_CollectionExtract(
                    ST_Difference(ST_Intersection(way.geom, b.city), b.zones), 2
                )) piece
                WHERE ST_Intersects(way.geom, b.city) AND NOT ST_Covers(b.zones, way.geom)
                  AND NOT ST_IsEmpty(piece.geom) AND ST_Length(piece.geom) > 0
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
                FROM active_reports r CROSS JOIN boundaries b
                WHERE ST_Covers(b.city, r.geom) AND NOT ST_Covers(b.zones, r.geom)
                  AND NOT EXISTS (SELECT FROM registered s WHERE s.id = r.street_id)
            ),
            links AS MATERIALIZED (
                SELECT r.id AS report_id, 'street' AS kind, s.id::text AS street_id
                FROM active_reports r JOIN registered s ON s.id = r.street_id
                UNION ALL
                SELECT r.id, 'outside_street', candidate.street_id
                FROM outside_candidates r
                CROSS JOIN LATERAL (
                    SELECT min(s.id) AS street_id FROM outside_streets s
                    WHERE ST_DWithin(s.geom::geography, r.geom::geography, 30)
                    HAVING count(*) = 1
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
            SELECT s.kind, s.id, s.name, s.zone_id, s.zone_name, ST_AsGeoJSON(s.geom),
                   COALESCE(a.active, 0) AS active, a.priority, COALESCE(a.estimated, 0), a.cost, NULL
            FROM lines s LEFT JOIN totals a ON a.kind = s.kind AND a.street_id = s.id
            UNION ALL
            SELECT 'unmatched_report', r.id::text, r.name_bg, NULL, NULL, ST_AsGeoJSON(r.geom),
                   1, r.official_priority, CASE WHEN r.cost IS NULL THEN 0 ELSE 1 END, r.cost, r.damage_code
            FROM active_reports r WHERE NOT EXISTS (SELECT FROM links l WHERE l.report_id = r.id)
            ORDER BY kind, active, id
        """, _ruse_road_geometries(settings.BASE_DIR))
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
    return JsonResponse({"type": "FeatureCollection", "features": features}, content_type="application/geo+json")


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
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.category, count(*) FROM patch_public_map m
            JOIN damage_catalog c ON c.damage_code = m.damage_code
            WHERE m.zone_id = %s GROUP BY c.category
        """, [area.pk])
        counts = dict(cursor.fetchall())
        page = paginate_sql(
            request, cursor,
            count_sql="""
                SELECT (SELECT count(*) FROM streets WHERE zone_id = %s) + (EXISTS (
                    SELECT FROM patch_public_map WHERE zone_id = %s AND street_id IS NULL
                ))::int
            """,
            count_params=(area.pk, area.pk),
            rows_sql="""
                WITH totals AS (
                    SELECT street_id, count(*) AS reports FROM patch_public_map
                    WHERE zone_id = %s GROUP BY street_id
                ), locations AS (
                    SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s
                    UNION ALL SELECT NULL, NULL WHERE EXISTS (SELECT FROM totals WHERE street_id IS NULL)
                )
                SELECT l.id, l.name, COALESCE(t.reports, 0)
                FROM locations l
                LEFT JOIN totals t ON t.street_id IS NOT DISTINCT FROM l.id
                ORDER BY COALESCE(t.reports, 0) DESC, l.name NULLS LAST, l.id
            """,
            rows_params=(area.pk, area.pk),
        )
        # The three newest reports of each street, shown as small photos.
        photos = {}
        budgets = {}
        if page:
            ids = [row[0] for row in page]
            location_params = (area.pk, [pk for pk in ids if pk is not None], None in ids)
            cursor.execute("""
                SELECT street_id, report_count, report_count - estimated_reports, estimated_eur
                FROM patch_street_budget WHERE zone_id = %s
                  AND (street_id = ANY(%s) OR (street_id IS NULL AND %s))
            """, location_params)
            budgets = {pk: (pending, missing, cost) for pk, pending, missing, cost in cursor}
            cursor.execute("""
                SELECT street_id, id FROM (
                    SELECT street_id, id, row_number() OVER (PARTITION BY street_id ORDER BY created_at DESC, id) AS place
                    FROM patch_public_map WHERE zone_id = %s
                      AND (street_id = ANY(%s) OR (street_id IS NULL AND %s))
                ) newest WHERE place <= 3 ORDER BY street_id, place
            """, location_params)
            for street_id, report_id in cursor:
                photos.setdefault(street_id, []).append(report_id)
    page.object_list = [(*row, *budgets.get(row[0], (0, 0, 0)), photos.get(row[0], [])) for row in page]
    return render(request, "damages/stat_zone.html", {
        "zone": area, "streets": page,
        "categories": [(label, counts.get(code, 0)) for code, label in CATEGORY_NAMES.items()],
    })


@require_safe
def street(request, zone_id, street_id=None):
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id)
    road = get_object_or_404(Street.objects.only("name_bg", "street_type", "line_geom"), pk=street_id,
                             zone=area) if street_id is not None else None
    with connection.cursor() as cursor:
        page = paginate_sql(
            request, cursor,
            count_sql="SELECT count(*) FROM patch_public_map WHERE zone_id = %s AND street_id IS NOT DISTINCT FROM %s",
            count_params=(area.pk, street_id),
            rows_sql="""
                SELECT id, damage_code, name_bg, status, official_priority, created_at, ST_Y(geom), ST_X(geom)
                FROM patch_public_map
                WHERE zone_id = %s AND street_id IS NOT DISTINCT FROM %s
                ORDER BY created_at DESC, id
            """,
            rows_params=(area.pk, street_id),
        )
        reports, pins = [], []
        for number, (pk, code, name, status, priority, created, lat, lng) in enumerate(page, page.start_index()):
            damage = damage_name(code, name)
            status_class, label = public_status(status)
            reports.append((pk, damage, label, PRIORITY_LABELS[priority], created, status_class))
            pins.append({"number": number, "lat": lat, "lng": lng, "name": str(damage), "status": str(label),
                         "repaired": status_class == "repaired", "url": reverse("damages:public_report", args=[pk]),
                         "photo": reverse("damages:public_photo", args=[pk])})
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
    all_zones = list(Zone.objects.order_by("name_bg", "pk").values_list("pk", "name_bg"))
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
    for pk, name in all_zones:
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
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.category, count(*) FROM patch_public_map m
            JOIN damage_catalog c ON c.damage_code = m.damage_code
            WHERE m.zone_id = %s GROUP BY c.category
        """, [area.pk])
        counts = dict(cursor.fetchall())
        cursor.execute("""
            WITH totals AS (
                SELECT street_id, count(*) AS reports FROM patch_public_map
                WHERE zone_id = %s GROUP BY street_id
            ), locations AS (
                SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE zone_id = %s
                UNION ALL SELECT NULL, NULL WHERE EXISTS (SELECT FROM totals WHERE street_id IS NULL)
            )
            SELECT l.id, l.name, COALESCE(t.reports, 0),
                   COALESCE(b.report_count, 0),
                   COALESCE(b.report_count - b.estimated_reports, 0),
                   b.estimated_eur
            FROM locations l
            LEFT JOIN totals t ON t.street_id IS NOT DISTINCT FROM l.id
            LEFT JOIN patch_street_budget b ON b.zone_id = %s AND b.street_id IS NOT DISTINCT FROM l.id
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
def street_export(request, zone_id, street_id=None):
    area = get_object_or_404(Zone.objects.only("name_bg"), pk=zone_id)
    road = get_object_or_404(Street.objects.only("name_bg", "street_type"), pk=street_id,
                             zone=area) if street_id is not None else None
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT m.damage_code, m.name_bg, m.status, m.official_priority,
                   d.estimated_repair_cost, m.created_at, ST_Y(m.geom), ST_X(m.geom)
            FROM patch_public_map m
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
            WHERE m.zone_id = %s AND m.street_id IS NOT DISTINCT FROM %s
            ORDER BY m.created_at DESC, m.id
        """, [area.pk, street_id])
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

    label = _street_label(road)
    filename = export_filename("patch-street", road.pk) if road is not None else export_filename("patch-zone", area.pk, "without-street")
    doc = ExportDocument(
        filename=filename,
        title=f"{area.name_bg} · {label}",
        metadata=[
            *generated_metadata(request),
            (str(_("Zone")), area.name_bg),
            (str(_("Street")), label),
            (str(_("Reports")), len(rows)),
        ],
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
