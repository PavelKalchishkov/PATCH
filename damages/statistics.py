import json

from django.db import connection
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_safe

from registry.models import CityDistrict, PRIORITY_LABELS, REPORT_STATUS_LABELS, Street


CATEGORY_NAMES = {
    "road_surface": _("Road surface"), "sidewalk_curb": _("Sidewalks and curbs"),
    "street_lighting": _("Street lighting"), "traffic_signaling": _("Traffic signals"),
    "trees_greenery": _("Trees and green spaces"), "public_facilities": _("Public facilities"),
}


@require_safe
def districts(request):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT d.id, d.name_bg, COALESCE(sum(s.report_count), 0)
            FROM city_districts d LEFT JOIN patch_district_stats s ON s.district_id = d.id
            GROUP BY d.id ORDER BY d.name_bg, d.id
        """)
        rows = cursor.fetchall()
        cursor.execute("SELECT tasks, responded, mean_hours FROM patch_first_response_stats")
        tasks, responded, mean_hours = cursor.fetchone()
    return render(request, "damages/stat_districts.html", {"districts": rows, "tasks": tasks,
                  "responded": responded, "mean_hours": mean_hours})


@require_safe
def heatmap(request):
    with connection.cursor() as cursor:
        cursor.execute("""SELECT ST_AsGeoJSON(geom), reports, highest_priority, estimated_reports, estimated_eur
                          FROM patch_heat_cells""")
        cells = [{"type": "Feature", "geometry": json.loads(geometry), "properties": {
            "density": count, "priority": priority, "estimated": estimated,
            "cost": float(cost) if cost is not None else None,
        }} for geometry, count, priority, estimated, cost in cursor]
    return render(request, "damages/heatmap.html", {"cells": cells})


@require_safe
def district(request, district_id):
    area = get_object_or_404(CityDistrict.objects.only("name_bg"), pk=district_id)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.category, count(*) FROM patch_public_map m
            JOIN damage_catalog c ON c.damage_code = m.damage_code
            WHERE m.district_id = %s GROUP BY c.category
        """, [area.pk])
        counts = dict(cursor.fetchall())
        cursor.execute("""
            WITH totals AS (
                SELECT street_id, count(*) AS reports FROM patch_public_map
                WHERE district_id = %s GROUP BY street_id
            ), locations AS (
                SELECT id, street_type || ' ' || name_bg AS name FROM streets WHERE district_id = %s
                UNION ALL SELECT NULL, NULL WHERE EXISTS (SELECT FROM totals WHERE street_id IS NULL)
            )
            SELECT l.id, l.name, COALESCE(t.reports, 0), COALESCE(b.report_count, 0),
                   COALESCE(b.report_count - b.estimated_reports, 0),
                   CASE WHEN b.report_count IS NULL THEN 0 ELSE b.estimated_eur END
            FROM locations l
            LEFT JOIN totals t ON t.street_id IS NOT DISTINCT FROM l.id
            LEFT JOIN patch_street_budget b ON b.district_id = %s AND b.street_id IS NOT DISTINCT FROM l.id
            ORDER BY l.name NULLS LAST, l.id
        """, [area.pk, area.pk, area.pk])
        streets = cursor.fetchall()
    return render(request, "damages/stat_district.html", {
        "district": area, "streets": streets,
        "categories": [(label, counts.get(code, 0)) for code, label in CATEGORY_NAMES.items()],
    })


@require_safe
def street(request, district_id, street_id=None):
    area = get_object_or_404(CityDistrict.objects.only("name_bg"), pk=district_id)
    road = get_object_or_404(Street.objects.only("name_bg", "street_type"), pk=street_id,
                             district=area) if street_id is not None else None
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id, name_bg, status, official_priority, created_at FROM patch_public_map
            WHERE district_id = %s AND street_id IS NOT DISTINCT FROM %s
            ORDER BY created_at DESC, id
        """, [area.pk, street_id])
        reports = [(pk, name, REPORT_STATUS_LABELS[status], PRIORITY_LABELS[priority], created)
                   for pk, name, status, priority, created in cursor]
    return render(request, "damages/stat_street.html", {"district": area, "street": road, "reports": reports})
