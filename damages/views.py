from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Min, Q, Sum
from django.db.models.expressions import RawSQL
from registry.catalog import CATEGORY_NAMES, price_list_details
from registry.management.commands.import_prices import DEFAULT_FILE as PRICE_LIST
from registry import workflow
from registry.estimates import REVIEWERS
from registry.models import DamageCatalog, PRIORITY_LABELS, PriceBook
from registry.models import DamageDetection as RegistryDetection
from registry.models import RoadReport as RegistryReport
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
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
from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import UserRole
from damages.map_data import taken_note
from damages.models import DamageDetection
from reports.views import private_photo_response


def public_map(request):
    return render(request, "damages/map.html")


def _published_report(report_id):
    """A report anyone may see: only those on the public map, so nothing an inspector has not verified."""
    on_map = RawSQL("SELECT id FROM patch_public_map WHERE id = %s", [report_id])
    return get_object_or_404(RegistryReport.objects.select_related("catalog", "zone", "street"), pk__in=on_map)


@require_safe
def public_report(request, report_id):
    user = request.user
    reviewer = user.is_authenticated and user.role in REVIEWERS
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
        "taken_note": taken_note(user, report.status),
        "duplicates": len(workflow.nearby(report.pk)) if reviewer and report.awaiting_review else 0,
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
    order = ("-created_at", "pk")
    page = paginate(request, RegistryReport.objects.filter(pk__in=on_map).order_by(*order))
    page.object_list = (
        RegistryReport.objects.filter(pk__in=page.object_list.values("pk"))
        .select_related("catalog", "zone", "street")
        .annotate(cost=Sum("damagedetection__estimated_repair_cost", filter=Q(damagedetection__is_selected=True)))
        .order_by(*order)
    )
    for report in page:
        report.priority_label = PRIORITY_LABELS[report.official_priority]
    return render(request, "damages/register.html", {"reports": page})


def report_export_columns():
    return [
        ExportColumn(str(_("Zone")), width=1.6),
        ExportColumn(str(_("Street")), width=1.9),
        ExportColumn(str(_("Damages")), width=1.9),
        ExportColumn(str(_("Category")), width=1.5),
        ExportColumn(str(_("Priority")), width=0.9),
        ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.3),
        ExportColumn(str(_("Status")), width=1.4),
        ExportColumn(str(_("Submitted")), kind="datetime", width=1.4),
        ExportColumn(str(_("Latitude")), kind="coord", width=1.0),
        ExportColumn(str(_("Longitude")), kind="coord", width=1.0),
    ]


def report_export_rows(reports):
    rows = []
    cost_values = []
    for report in reports:
        street = f"{report.street.street_type} {report.street.name_bg}" if report.street and report.street.zone_id == report.zone_id else ""
        cost_values.append(report.cost)
        rows.append([
            str(report.zone_label),
            street,
            report.catalog.name,
            str(CATEGORY_NAMES.get(report.catalog.category, report.catalog.category)),
            str(PRIORITY_LABELS[report.official_priority]),
            report.cost,
            str(report.status_label),
            report.created_at,
            report.geom.y if report.geom else None,
            report.geom.x if report.geom else None,
        ])
    present = [Decimal(str(val)) for val in cost_values if val is not None]
    total_cost = sum(present, Decimal("0.00")) if present else None
    totals = [str(_("Total")), "", len(rows), "", "", total_cost, "", "", "", ""] if rows else None
    return rows, totals


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def public_register_export(request):
    on_map = RawSQL("SELECT id FROM patch_public_map", [])
    reports = (
        RegistryReport.objects.filter(pk__in=on_map)
        .select_related("catalog", "zone", "street")
        .annotate(cost=Sum("damagedetection__estimated_repair_cost", filter=Q(damagedetection__is_selected=True)))
        .order_by("-created_at", "pk")
    )
    rows, totals = report_export_rows(reports)
    doc = ExportDocument(
        filename=export_filename("patch-damage-register"),
        title=str(_("Public damage register")),
        metadata=[*generated_metadata(request), (str(_("Reports")), len(rows))],
        sections=[
            ExportSection(
                title=str(_("Public damage register")),
                columns=report_export_columns(),
                rows=rows,
                totals=totals,
                empty_message=str(_("The register is empty.")),
            )
        ],
        landscape=True,
        csv_flat=True,
    )
    return export_response(request, doc)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def price_source(request):
    return FileResponse(PRICE_LIST.open("rb"), as_attachment=True, filename=PRICE_LIST.name)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def catalog_list(request):
    items = list(DamageCatalog.objects.order_by("category", "name_bg"))
    if request.method == "POST":
        if not request.user.is_admin_role:
            raise PermissionDenied
        return _save_prices(request, items)
    book = PriceBook.objects.order_by("-pk").first()
    details = price_list_details(book)
    for item in items:
        item.price_info = details.get(item.damage_code)
    entries = []
    entry_categories = []
    category = request.GET.get("category", "")
    if book is not None:
        book_entries = book.priceentry_set.all()
        entry_categories = list(book_entries.values("category").annotate(first_number=Min("number"))
                                .order_by("first_number", "category").values_list("category", flat=True))
        if category and category in entry_categories:
            book_entries = book_entries.filter(category=category)
        else:
            category = ""
        entries = paginate(request, book_entries.order_by("number"), query_params={"tab": "prices"})
        for entry in entries:
            entry.rate_with_vat = (entry.rate * Decimal("1.20")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return render(request, "damages/catalog.html", {
        "items": items, "book": book, "entries": entries, "entry_categories": entry_categories,
        "category": category,
    })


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
