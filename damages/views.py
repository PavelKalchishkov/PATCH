import logging
import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from django import forms
from django.contrib import messages
from django.contrib.gis.geos import Polygon
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Q, Sum
from django.db.models.expressions import RawSQL
from registry.catalog import price_list_details
from registry.management.commands.import_prices import DEFAULT_FILE as PRICE_LIST
from registry import workflow
from registry.estimates import REVIEWERS
from registry.models import DamageCatalog, PRIORITY_LABELS, PriceBook, damage_name, public_status
from registry.models import DamageDetection as RegistryDetection
from registry.models import RoadReport as RegistryReport
from django.http import FileResponse, Http404, JsonResponse

logger = logging.getLogger(__name__)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from accounts.mixins import role_required
from accounts.models import UserRole
from reports.views import private_photo_response


def public_map(request):
    map_config = {
        "mapUrl": reverse("damages:map_geojson"),
        "zonesUrl": reverse("damages:zones_geojson"),
        "text": {
            "roadReport": _("Road report"),
            "wholeReport": _("See the whole report"),
            "photo": _("Photo of the damage"),
            "reason": _("Reason (required to reject)"),
            "approve": _("Approve"),
            "reserve": _("Reserve"),
            "reject": _("Reject"),
            "markSpam": _("Mark as spam (counts toward reporting ban)"),
            "notReviewed": _("An inspector hasn't checked this report yet. The photo appears after approval."),
            "unnamed": _("Unnamed location"),
            "empty": _("No registered problems on the map yet."),
            "emptyZone": _("No reports match the zone filter."),
            "emptyFilter": {
                "open": _("No unrepaired road problems right now."),
                "fixed": _("No repaired road problems yet."),
                "review": _("Nothing is waiting for review. Every report has been verified or rejected."),
            },
        },
    }
    return render(request, "damages/map.html", {"map_config": map_config})


REGISTER_PAGE_SIZE = 50
MAP_GEOJSON_LIMIT = 2000


def _parse_bbox(raw):
    if not raw:
        return None
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) != 4:
        return None
    try:
        min_lng, min_lat, max_lng, max_lat = (float(p) for p in parts)
    except ValueError:
        return None
    if not all(math.isfinite(v) for v in (min_lng, min_lat, max_lng, max_lat)):
        return None
    if not (-180 <= min_lng < max_lng <= 180 and -90 <= min_lat < max_lat <= 90):
        return None
    return min_lng, min_lat, max_lng, max_lat


def _awaiting_review(user, *, bbox=None, limit=MAP_GEOJSON_LIMIT):
    """Reports no inspector has decided on. Everyone sees where they are; the photo stays private."""
    reports = (RegistryReport.objects.filter(status__in=("submitted", "processing", "pending_manual_review"))
               .select_related("catalog", "zone", "street").order_by("-created_at", "pk"))
    if bbox is not None:
        reports = reports.filter(geom__bboverlaps=Polygon.from_bbox(bbox))
    if limit is not None:
        reports = reports[:limit]
    reviewer = user.is_authenticated and user.can_moderate
    for report in reports:
        can_open = user.is_authenticated and (user.can_moderate or report.user_id == user.pk)
        page = "damages:public_report" if reviewer else "reports:registry_detail"
        yield {"type": "Feature", "geometry": {"type": "Point", "coordinates": [report.geom.x, report.geom.y]},
               "properties": {"id": report.pk, "status": report.status, "status_label": _("Awaiting review"),
                              "review": True, "repaired": False, "damage": report.catalog.name,
                              "zone": str(report.zone_label), "zone_id": report.zone_id,
                              "street_name": report.street.name_bg if report.street else "",
                              "url": reverse(page, args=[report.pk]) if can_open else "",
                              "description": (report.citizen_description or "") if can_open else "",
                              "decide": reverse("reports:decide", args=[report.pk]) if reviewer else "",
                              "photo": f"{reverse('reports:original', args=[report.pk])}?size=thumb" if can_open else ""}}


def _taken_note(user, status):
    """Tells a contractor why an unrepaired report has no Reserve button."""
    if user.is_authenticated and user.is_contractor:
        if status == "assigned_to_task":
            return _("Already reserved.")
        if status in ("repaired_by_contractor", "awaiting_inspection"):
            return _("Repaired, waiting for the inspector's check.")
    return ""


@never_cache
def map_geojson(request):
    bbox = _parse_bbox(request.GET.get("bbox"))
    waiting_features = list(_awaiting_review(request.user, bbox=bbox, limit=MAP_GEOJSON_LIMIT))
    remaining = max(0, MAP_GEOJSON_LIMIT - len(waiting_features))
    features = []
    if remaining:
        reservable = set(workflow.reservable(request.user).values_list("pk", flat=True))
        where_clause = "WHERE m.geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)" if bbox else ""
        params = [*bbox, remaining] if bbox else [remaining]
        with connection.cursor() as cursor:
            cursor.execute(f"""
                SELECT m.id, ST_X(m.geom), ST_Y(m.geom), m.status, m.damage_code, m.name_bg, d.name_bg, s.name_bg, m.zone_id
                FROM patch_public_map m
                LEFT JOIN zones d ON d.id = m.zone_id
                LEFT JOIN streets s ON s.id = m.street_id AND s.zone_id = m.zone_id
                {where_clause}
                ORDER BY m.created_at DESC, m.id
                LIMIT %s
            """, params)
            features = [
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lng, lat]},
                 "properties": {"id": report_id, "status": public_status(status)[0], "status_label": str(public_status(status)[1]),
                                "repaired": status == "repaired", "damage": damage_name(code, damage),
                                "zone": zone or _("Outside registered zones"), "zone_id": zone_id,
                                "street_name": street or "",
                                "url": reverse("damages:public_report", args=[report_id]),
                                "reserve": reverse("repairs:reserve_report", args=[report_id])
                                           if report_id in reservable else "",
                                "note": str(_taken_note(request.user, status)),
                                "photo": f"{reverse('damages:public_photo', args=[report_id])}?size=thumb"}}
                for report_id, lng, lat, status, code, damage, zone, street, zone_id in cursor
            ]
    return JsonResponse({"type": "FeatureCollection",
                         "features": [*waiting_features, *features]})


def _published_report(report_id):
    """A report anyone may see: only those on the public map, so nothing an inspector has not verified."""
    on_map = RawSQL("SELECT id FROM patch_public_map WHERE id = %s", [report_id])
    return get_object_or_404(RegistryReport.objects.select_related("catalog", "zone", "street"), pk__in=on_map)


@require_safe
def public_report(request, report_id):
    user = request.user
    reviewer = user.is_authenticated and user.can_moderate
    report = None
    if reviewer:
        # Inspectors see the same page before approval, with the buttons to decide.
        report = (RegistryReport.objects.select_related("catalog", "zone", "street")
                  .filter(pk=report_id, status__in=("submitted", "processing", "pending_manual_review")).first())
    report = report or _published_report(report_id)
    return render(request, "damages/report.html", {
        "report": report,
        "can_decide": reviewer and report.awaiting_review,
        "can_reserve": workflow.reservable(user).filter(pk=report.pk).exists(),
        "taken_note": _taken_note(user, report.status),
        "duplicates": len(workflow.nearby(report.pk)) if reviewer and report.awaiting_review else 0,
        "priority": PRIORITY_LABELS[report.official_priority],
        "cost": RegistryDetection.objects.filter(report=report, is_selected=True)
                .aggregate(total=Sum("estimated_repair_cost"))["total"],
        # The private page, with history and review tools, stays for staff and the sender.
        "can_manage": user.is_authenticated and (user.can_moderate or report.user_id == user.pk),
    })


@require_safe
def public_photo(request, report_id):
    report = _published_report(report_id)
    return private_photo_response(
        request,
        report.annotated_image_url or report.original_image_url,
        public=True,
        thumb=request.GET.get("size") == "thumb",
    )


def public_register(request):
    """The same verified reports as the public map, as a table."""
    on_map = RawSQL("SELECT id FROM patch_public_map", [])
    reports = (
        RegistryReport.objects.filter(pk__in=on_map)
        .select_related("catalog", "zone", "street")
        .annotate(cost=Sum("damagedetection__estimated_repair_cost", filter=Q(damagedetection__is_selected=True)))
        .order_by("-created_at", "pk")
    )
    page = Paginator(reports, REGISTER_PAGE_SIZE).get_page(request.GET.get("page"))
    for report in page.object_list:
        report.priority_label = PRIORITY_LABELS[report.official_priority]
    return render(request, "damages/register.html", {"reports": page, "page": page})


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def price_source(request):
    book = PriceBook.objects.order_by("-pk").first()
    reference_dir = PRICE_LIST.parent.resolve()
    if book is not None:
        if not book.filename or Path(book.filename).name != book.filename:
            raise Http404(_("The price list file is not available."))
        target = (reference_dir / book.filename).resolve()
        if target.parent != reference_dir or not target.is_file():
            raise Http404(_("The price list file is not available."))
    else:
        target = PRICE_LIST.resolve()
        if not target.is_file():
            raise Http404(_("The price list file is not available."))
    return FileResponse(target.open("rb"), as_attachment=True, filename=target.name)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def catalog_list(request):
    if request.method == "POST":
        if not request.user.is_admin_role:
            raise PermissionDenied
        return _save_prices(request)
    items = list(DamageCatalog.objects.order_by("category", "name_bg"))
    book = PriceBook.objects.order_by("-pk").first()
    details = price_list_details(book)
    for item in items:
        item.price_info = details.get(item.damage_code)
    entries = []
    entry_categories = []
    if book is not None:
        entries = list(book.priceentry_set.order_by("number"))
        entry_categories = list(dict.fromkeys(entry.category for entry in entries))
        for entry in entries:
            entry.rate_with_vat = (entry.rate * Decimal("1.20")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    catalog_notes = {
        "custom": _("✓ Custom price in use"),
        "base": _("Base price in use"),
        "none": _("No price yet"),
        "typing": _("Not saved yet: will be used instead of the base price"),
        "removing": _("Not saved yet: custom price will be removed"),
        "invalid": _("Not saved: enter a price of 0 or more."),
        "saving": _("Saving…"),
        "saved": _("Prices saved."),
        "sessionExpired": _("Your session expired. Reload the page and sign in again."),
        "failed": _("Not saved. Check your connection and try again."),
    }
    return render(request, "damages/catalog.html", {
        "items": items, "book": book, "entries": entries, "entry_categories": entry_categories,
        "catalog_notes": catalog_notes,
    })


def _save_prices(request):
    """Save the custom prices sent by the page atomically, or none of them when one is invalid."""
    field = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2)
    with transaction.atomic():
        items = list(DamageCatalog.objects.select_for_update().order_by("category", "name_bg"))
        changed = []
        audit_entries = []
        for item in items:
            value = request.POST.get(f"custom-{item.pk}")
            if value is None:
                continue
            value = value.strip().replace(",", ".")
            try:
                # An empty box removes the custom price.
                price = field.clean(value) if value else None
            except ValidationError as exc:
                codes = {e.code for e in getattr(exc, "error_list", []) if e.code}
                if codes & {"max_digits", "max_whole_digits"}:
                    msg = _("Not saved: price for %(item)s exceeds the maximum allowed amount.") % {"item": item.name}
                elif "max_decimal_places" in codes:
                    msg = _("Not saved: use up to 2 decimal places for %(item)s.") % {"item": item.name}
                else:
                    msg = _("Not saved: enter a valid price of 0 or more for %(item)s.") % {"item": item.name}
                return JsonResponse({"error": msg}, status=400)
            if price != item.custom_price:
                audit_entries.append(f"{item.damage_code}: {item.custom_price} -> {price}")
                item.custom_price = price
                changed.append(item)
        if changed:
            DamageCatalog.objects.bulk_update(changed, ["custom_price"])
            logger.info("Catalog custom prices updated by user %s: %s", request.user.pk, ", ".join(audit_entries))
    return JsonResponse({})
