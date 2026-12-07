from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.db.models import Q, Sum
from django.db.models.expressions import RawSQL
from registry.management.commands.import_prices import DEFAULT_FILE as PRICE_LIST
from registry.models import DamageCatalog, PRIORITY_LABELS, REPORT_STATUS_LABELS, damage_name
from registry.models import DamageDetection as RegistryDetection
from registry.models import RoadReport as RegistryReport
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from accounts.mixins import role_required
from accounts.models import UserRole
from damages.models import DamageDetection
from reports.views import private_photo_response


def public_map(request):
    return render(request, "damages/map.html")


def map_geojson(request):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT m.id, ST_X(m.geom), ST_Y(m.geom), m.status, m.damage_code, m.name_bg, d.name_bg, s.name_bg
            FROM patch_public_map m
            JOIN zones d ON d.id = m.zone_id
            LEFT JOIN streets s ON s.id = m.street_id AND s.zone_id = m.zone_id
            ORDER BY m.created_at DESC, m.id
        """)
        features = [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lng, lat]},
             "properties": {"id": report_id, "status": status, "status_label": str(REPORT_STATUS_LABELS[status]),
                            "repaired": status == "repaired", "damage": damage_name(code, damage),
                            "zone": zone, "street_name": street or "",
                            "url": reverse("damages:public_report", args=[report_id]),
                            "photo": reverse("damages:public_photo", args=[report_id])}}
            for report_id, lng, lat, status, code, damage, zone, street in cursor
        ]
    return JsonResponse({"type": "FeatureCollection", "features": features})


def _published_report(report_id):
    """A report anyone may see: only those on the public map, so nothing an inspector has not verified."""
    on_map = RawSQL("SELECT id FROM patch_public_map WHERE id = %s", [report_id])
    return get_object_or_404(RegistryReport.objects.select_related("catalog", "zone", "street"), pk__in=on_map)


@require_safe
def public_report(request, report_id):
    report = _published_report(report_id)
    user = request.user
    return render(request, "damages/report.html", {
        "report": report,
        "priority": PRIORITY_LABELS[report.official_priority],
        "cost": RegistryDetection.objects.filter(report=report, is_selected=True)
                .aggregate(total=Sum("estimated_repair_cost"))["total"],
        # The private page, with history and review tools, stays for staff and the sender.
        "can_manage": user.is_authenticated and (user.can_moderate or report.user_id == user.pk),
    })


@require_safe
@never_cache
def public_photo(request, report_id):
    return private_photo_response(request, _published_report(report_id).original_image_url)


def public_register(request):
    """The same verified reports as the public map, as a table."""
    on_map = RawSQL("SELECT id FROM patch_public_map", [])
    reports = (
        RegistryReport.objects.filter(pk__in=on_map)
        .select_related("catalog", "zone", "street")
        .annotate(cost=Sum("damagedetection__estimated_repair_cost", filter=Q(damagedetection__is_selected=True)))
        .order_by("-created_at", "pk")
    )
    for report in reports:
        report.priority_label = PRIORITY_LABELS[report.official_priority]
    return render(request, "damages/register.html", {"reports": reports})


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def price_source(request):
    return FileResponse(PRICE_LIST.open("rb"), as_attachment=True, filename=PRICE_LIST.name)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def catalog_list(request):
    items = DamageCatalog.objects.order_by("category", "name_bg")
    if request.method == "POST":
        if not request.user.is_admin_role:
            raise PermissionDenied
        return _save_prices(request, items)
    return render(request, "damages/catalog.html", {"items": items})


def _save_prices(request, items):
    """Save the custom prices sent by the page, or none of them when one is not a valid amount."""
    field = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2)
    changed = []
    for item in items:
        value = request.POST.get(f"custom-{item.pk}")
        if value is None:
            continue
        value = value.strip().replace(",", ".")
        try:
            # An empty box removes the custom price.
            price = field.clean(value) if value else None
        except ValidationError:
            return JsonResponse({"error": _("Not saved: enter a price of 0 or more.")}, status=400)
        if price != item.custom_price:
            item.custom_price = price
            changed.append(item)
    DamageCatalog.objects.bulk_update(changed, ["custom_price"])
    return JsonResponse({})


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def override_priority(request, detection_id):
    detection = get_object_or_404(DamageDetection, pk=detection_id)
    if request.method == "POST":
        value = request.POST.get("priority_override")
        detection.priority_override = int(value) if value else None
        detection.save(update_fields=["priority_override"])
        messages.success(request, _("Priority override saved."))
    return redirect("reports:detail", report_id=detection.report_id)
