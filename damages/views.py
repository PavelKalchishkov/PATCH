import json

from django.conf import settings
from django.contrib import messages
from django.db import connection
from registry.models import DamageCatalog, REPORT_STATUS_LABELS
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from accounts.mixins import role_required
from accounts.models import UserRole
from damages.models import DamageDetection
from reports.models import ReportStatus, RoadReport


def public_map(request):
    return render(request, "damages/map.html")


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def district_editor(request):
    source = settings.BASE_DIR / "docs/reference/ruse-district-drafts.geojson"
    return render(request, "damages/district_editor.html", {"drafts": json.loads(source.read_text(encoding="utf-8"))})


def map_geojson(request):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT m.id, ST_X(m.geom), ST_Y(m.geom), m.status, m.name_bg, d.name_bg, s.name_bg
            FROM patch_public_map m
            JOIN city_districts d ON d.id = m.district_id
            LEFT JOIN streets s ON s.id = m.street_id AND s.district_id = m.district_id
            ORDER BY m.created_at DESC, m.id
        """)
        features = [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lng, lat]},
             "properties": {"id": report_id, "status": status, "status_label": str(REPORT_STATUS_LABELS[status]),
                            "repaired": status == "repaired", "damage": damage,
                            "district": district, "street_name": street or ""}}
            for report_id, lng, lat, status, damage, district, street in cursor
        ]
    return JsonResponse({"type": "FeatureCollection", "features": features})


def public_register(request):
    # One row per report: a report is repaired as a single job, whatever damages it shows.
    reports = (
        RoadReport.objects.exclude(status=ReportStatus.REJECTED)
        .exclude(is_spam=True)
        .filter(detections__isnull=False)
        .distinct()
        .prefetch_related("detections__catalog")
    )
    return render(request, "damages/register.html", {"reports": reports})


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def catalog_list(request):
    return render(request, "damages/catalog.html", {"items": DamageCatalog.objects.order_by("category", "name_bg")})


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def override_priority(request, detection_id):
    detection = get_object_or_404(DamageDetection, pk=detection_id)
    if request.method == "POST":
        value = request.POST.get("priority_override")
        detection.priority_override = int(value) if value else None
        detection.save(update_fields=["priority_override"])
        messages.success(request, _("Priority override saved."))
    return redirect("reports:detail", report_id=detection.report_id)
