import re
from datetime import timedelta
from math import isfinite
from uuid import UUID

from django.contrib.gis.geos import Polygon
from django.db.models import Case, Count, Exists, OuterRef, Q, Subquery, Sum, Value, When
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _, pgettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from PATCH.exports import (
    ExportDocument,
    ExportSection,
    export_filename,
    export_response,
    generated_metadata,
)
from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import UserRole
from registry import workflow
from registry.models import AWAITING_REVIEW, ReportHistory, RoadReport, Zone, public_status


MAP_GEOJSON_LIMIT = 2000
# How long a finished repair stays on the everyday map.
RECENT_REPAIR_DAYS = 30


# The public statuses match patch_public_map. Pending reports only expose their location publicly.
STATUS_FILTERS = {
    "review": AWAITING_REVIEW,
    "open": ("verified", "assigned_to_task", "repaired_by_contractor", "awaiting_inspection"),
    "fixed": ("repaired",),
}
MAP_STATUSES = tuple(status for group in STATUS_FILTERS.values() for status in group)


def _reports(request):
    zones = request.GET.getlist("zone")
    ids = {int(zone) for zone in zones if re.fullmatch(r"[1-9][0-9]{0,9}", zone)}
    reports = RoadReport.objects.filter(status__in=MAP_STATUSES)
    if ids or "outside" in zones:
        selected = Q(zone_id__in=ids)
        if "outside" in zones:
            selected |= Q(zone_id__isnull=True)
        reports = reports.filter(selected)
    return reports


def _repairs():
    """History rows that record when the outer report was accepted as repaired."""
    return ReportHistory.objects.filter(report_id=OuterRef("pk"), new_status="repaired")


def _recently_repaired():
    since = timezone.now() - timedelta(days=RECENT_REPAIR_DAYS)
    return Exists(_repairs().filter(created_at__gte=since))


def _apply_status(request, reports):
    statuses = STATUS_FILTERS.get(request.GET.get("show"))
    return reports.filter(status__in=statuses) if statuses else reports


def _on_map(request, reports):
    """What the map shows: without a filter, old repairs stay out and live in the repair history."""
    if request.GET.get("show") in STATUS_FILTERS:
        return _apply_status(request, reports)
    return reports.filter(~Q(status="repaired") | Q(_recently_repaired()))


def _viewport(value):
    west, south, east, north = map(float, value.split(","))
    if not all(map(isfinite, (west, south, east, north))) or not (-90 <= south < north <= 90 and west < east):
        raise ValueError("Invalid bounds")
    width = east - west
    if width >= 360:
        west, east = -180, 180
    elif west < -180 or east > 180:
        west = (west + 180) % 360 - 180
        east = west + width
    first = Polygon.from_bbox((west, south, min(east, 180), north))
    first.srid = 4326
    bounds = Q(geom__bboverlaps=first)
    if east > 180:
        second = Polygon.from_bbox((-180, south, east - 360, north))
        second.srid = 4326
        bounds |= Q(geom__bboverlaps=second)
    return bounds


def _with_details(user, reports, *, history=False):
    newest = ["-repaired_at"] if history else [
        Case(When(status__in=AWAITING_REVIEW, then=Value(0)), default=Value(1))]
    return reports.select_related("catalog", "zone", "street").only(
        "geom", "status", "user_id", "citizen_description", "created_at",
        "catalog__damage_code", "catalog__name_bg", "zone__name_bg",
        "street__name_bg", "street__zone_id",
    ).annotate(
        can_reserve=Exists(workflow.reservable(user).filter(pk=OuterRef("pk"))),
        repaired_at=Subquery(_repairs().order_by("-created_at").values("created_at")[:1]),
    ).order_by(*newest, "-created_at", "pk")


def taken_note(user, status):
    """Tell a contractor why there is no Reserve button."""
    if user.is_authenticated and user.is_contractor:
        if status == "assigned_to_task":
            return _("Already reserved.")
        if status in ("repaired_by_contractor", "awaiting_inspection"):
            return _("Repaired, waiting for the inspector's check.")
    return ""


def _feature(user, report):
    review = report.awaiting_review
    reviewer = user.is_authenticated and user.can_moderate
    can_open = not review or (user.is_authenticated and (user.can_moderate or report.user_id == user.pk))
    status, label = (report.status, _("Awaiting review")) if review else public_status(report.status)
    url_name = "reports:registry_detail" if review and not reviewer else "damages:public_report"
    photo_name = "reports:original" if review else "damages:public_photo"
    args = [report.pk]
    street = report.street
    repaired_at = report.repaired_at if report.status == "repaired" else None
    recent = bool(repaired_at and repaired_at >= timezone.now() - timedelta(days=RECENT_REPAIR_DAYS))
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [report.geom.x, report.geom.y]},
        "properties": {
            "id": report.pk, "status": status, "status_label": label, "repaired": status == "repaired",
            "recent": recent,
            "repaired_on": date_format(timezone.localtime(repaired_at), "d.m.Y") if repaired_at else "",
            "review": review, "damage": report.catalog.name, "zone": report.zone_label, "zone_id": report.zone_id,
            "street_name": street.name_bg if street and street.zone_id == report.zone_id else "",
            "url": reverse(url_name, args=args) if can_open else "",
            "photo": f"{reverse(photo_name, args=args)}?size=thumb" if can_open else "",
            "description": (report.citizen_description or "") if review and can_open else "",
            "decide": reverse("reports:decide", args=args) if review and reviewer else "",
            "reserve": reverse("repairs:reserve_report", args=args) if report.can_reserve else "",
            "note": taken_note(user, report.status),
        },
    }


@never_cache
@require_safe
def map_geojson(request):
    # A link to one report finds it even after it has moved to the repair history.
    reports = _reports(request)
    reports = _apply_status(request, reports) if "report" in request.GET else _on_map(request, reports)
    try:
        if "bbox" in request.GET:
            reports = reports.filter(_viewport(request.GET["bbox"]))
        if "report" in request.GET:
            reports = reports.filter(pk=UUID(request.GET["report"]))
    except ValueError:
        return JsonResponse({"type": "FeatureCollection", "features": []}, status=400)
    history = request.GET.get("show") == "fixed"
    rows = _with_details(request.user, reports, history=history)[:MAP_GEOJSON_LIMIT]
    return JsonResponse({"type": "FeatureCollection", "features": [_feature(request.user, row) for row in rows]})


@never_cache
@require_safe
def report_list(request):
    reports = _reports(request)
    totals = dict(reports.order_by().values_list("status").annotate(total=Count("pk")))
    counts = {name: sum(totals.get(status, 0) for status in statuses)
              for name, statuses in STATUS_FILTERS.items()}
    recent = reports.filter(_recently_repaired(), status="repaired").count()
    counts["all"] = counts["review"] + counts["open"] + recent
    filtered = _on_map(request, reports)
    count = counts.get(request.GET.get("show"), counts["all"])
    page = paginate(request, range(count))
    offset = (page.number - 1) * page.paginator.per_page
    history = request.GET.get("show") == "fixed"
    rows = _with_details(request.user, filtered, history=history)[offset:offset + page.paginator.per_page]
    pager = render_to_string("pagination.html", {"page": page, "async_controls": True}) if page.has_other_pages() else ""
    return JsonResponse({
        "features": [_feature(request.user, row) for row in rows],
        "page": page.number, "pages": page.paginator.num_pages, "counts": counts,
        "pagination": pager,
    })


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def map_export(request):
    from damages.views import report_export_columns, report_export_rows

    reports = (
        _apply_status(request, _reports(request))
        .select_related("catalog", "zone", "street")
        .annotate(cost=Sum("damagedetection__estimated_repair_cost", filter=Q(damagedetection__is_selected=True)))
        .order_by(Case(When(status__in=AWAITING_REVIEW, then=Value(0)), default=Value(1)), "-created_at", "pk")
    )
    rows, totals = report_export_rows(reports)

    status_labels = {
        "all": _("All"),
        "open": pgettext("count", "Not repaired"),
        "fixed": pgettext("count", "Repaired"),
        "review": _("Awaiting review"),
    }
    raw_status = request.GET.get("show") or "all"
    status_label = status_labels.get(raw_status, status_labels["all"])

    zone_params = request.GET.getlist("zone")
    zone_ids = {int(z) for z in zone_params if re.fullmatch(r"[1-9][0-9]{0,9}", z)}
    selected_zone_names = []
    if zone_ids:
        selected_zone_names.extend(Zone.objects.filter(pk__in=zone_ids).order_by("name_bg").values_list("name_bg", flat=True))
    if "outside" in zone_params:
        selected_zone_names.append(str(_("Outside registered zones")))
    zone_label = ", ".join(selected_zone_names) if selected_zone_names else str(_("All zones"))

    doc = ExportDocument(
        filename=export_filename("patch-map-reports"),
        title=str(_("Public damage map")),
        metadata=[
            *generated_metadata(request),
            (str(_("Status")), str(status_label)),
            (str(_("Zones")), zone_label),
            (str(_("Reports")), len(rows)),
        ],
        sections=[
            ExportSection(
                title=str(_("Registered problems")),
                columns=report_export_columns(),
                rows=rows,
                totals=totals,
                empty_message=str(_("No registered problems on the map yet.")),
            )
        ],
        landscape=True,
        csv_flat=True,
    )
    return export_response(request, doc)
