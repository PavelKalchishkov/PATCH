from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.mixins import role_required
from registry import universal_cost
from registry.catalog import price_list_details
from registry.estimates import REVIEWERS
from registry.models import PriceBook, RoadReport


def _parse_decimal(raw, label):
    text = (raw or "").strip().replace(",", ".")
    if not text:
        raise ValueError(_("Enter %(field)s.") % {"field": label})
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(_("Invalid number for %(field)s.") % {"field": label}) from exc
    if not value.is_finite():
        raise ValueError(_("Invalid number for %(field)s.") % {"field": label})
    return value


def _grouped_entries(book):
    if book is None:
        return []
    groups = []
    current_cat = None
    for entry in book.priceentry_set.order_by("number"):
        if entry.category != current_cat:
            current_cat = entry.category
            groups.append((current_cat, []))
        groups[-1][1].append(entry)
    return groups


def _parse_boq_post(post):
    entry_ids = post.getlist("entry_id[]")
    entry_qtys = post.getlist("entry_qty[]")
    entry_count = max(len(entry_ids), len(entry_qtys))
    submitted_entries = []
    parsed_entries = []
    for i in range(entry_count):
        eid = (entry_ids[i] if i < len(entry_ids) else "").strip()
        eqty = (entry_qtys[i] if i < len(entry_qtys) else "").strip()
        submitted_entries.append({"entry_id": eid, "qty": eqty})
        if not eid and not eqty:
            continue
        if not eid or not eqty:
            raise ValueError(_("Complete both the price list item and quantity, or clear the row."))
        try:
            pk = int(eid)
        except ValueError as exc:
            raise ValueError(_("Select a valid price list item.")) from exc
        parsed_entries.append((pk, _parse_decimal(eqty, _("Quantity"))))

    c_types = post.getlist("custom_type[]")
    c_names = post.getlist("custom_name[]")
    c_qtys = post.getlist("custom_qty[]")
    c_units = post.getlist("custom_unit[]")
    c_rates = post.getlist("custom_rate[]")
    custom_count = max(len(c_types), len(c_names), len(c_qtys), len(c_units), len(c_rates), 0)
    submitted_custom = []
    parsed_custom = []
    for i in range(custom_count):
        ctype = (c_types[i] if i < len(c_types) else "material").strip() or "material"
        cname = (c_names[i] if i < len(c_names) else "").strip()
        cqty = (c_qtys[i] if i < len(c_qtys) else "").strip()
        cunit = (c_units[i] if i < len(c_units) else "").strip()
        crate = (c_rates[i] if i < len(c_rates) else "").strip()
        submitted_custom.append({"type": ctype, "name": cname, "qty": cqty, "unit": cunit, "rate": crate})
        if not any((cname, cqty, cunit, crate)):
            continue
        if not all((cname, cqty, cunit, crate)):
            raise ValueError(_("Complete all fields for each custom line, or clear the row."))
        parsed_custom.append((
            ctype, cname, _parse_decimal(cqty, _("Quantity")), cunit, _parse_decimal(crate, _("Unit rate")),
        ))
    return parsed_entries, parsed_custom


def _raw_boq_rows(post):
    entry_ids = post.getlist("entry_id[]")
    entry_qtys = post.getlist("entry_qty[]")
    entries = [
        {"entry_id": (entry_ids[i] if i < len(entry_ids) else "").strip(),
         "qty": (entry_qtys[i] if i < len(entry_qtys) else "").strip()}
        for i in range(max(len(entry_ids), len(entry_qtys), 0))
    ]
    c_types = post.getlist("custom_type[]")
    c_names = post.getlist("custom_name[]")
    c_qtys = post.getlist("custom_qty[]")
    c_units = post.getlist("custom_unit[]")
    c_rates = post.getlist("custom_rate[]")
    custom = [
        {"type": (c_types[i] if i < len(c_types) else "material").strip() or "material",
         "name": (c_names[i] if i < len(c_names) else "").strip(),
         "qty": (c_qtys[i] if i < len(c_qtys) else "").strip(),
         "unit": (c_units[i] if i < len(c_units) else "").strip(),
         "rate": (c_rates[i] if i < len(c_rates) else "").strip()}
        for i in range(max(len(c_types), len(c_names), len(c_qtys), len(c_units), len(c_rates), 0))
    ]
    return entries or [{"entry_id": "", "qty": ""}], custom or [{"type": "material", "name": "", "qty": "", "unit": "", "rate": ""}]


@role_required(*REVIEWERS)
@never_cache
@require_http_methods(["GET", "POST"])
def universal_estimate(request, report_id):
    if not request.user.can_moderate:
        raise PermissionDenied
    report = get_object_or_404(RoadReport.objects.select_related("catalog", "zone", "street"), pk=report_id)
    if (report.source_report_id or report.damagedetection_set.exists()
            or not (report.awaiting_review or report.status == "verified")):
        messages.info(request, _("This report already has an analysis or is closed."))
        return redirect("reports:registry_detail", report_id=report_id)

    mode = request.POST.get("mode") if request.method == "POST" else request.GET.get("mode", "quick")
    if mode not in ("quick", "boq"):
        mode = "quick"

    book = PriceBook.objects.order_by("-pk").first()
    price_info = price_list_details(book).get(report.catalog.damage_code)
    effective_rate, rate_source = universal_cost.effective_catalog_rate(report.catalog)

    context = {
        "report": report,
        "mode": mode,
        "book": book,
        "price_info": price_info,
        "effective_rate": effective_rate,
        "rate_source": rate_source,
        "grouped_entries": _grouped_entries(book),
        "price_level": "rate",
        "quantity": "1" if report.catalog.unit_of_measure == "бр." else "",
        "unit_rate": "",
        "entry_rows": [{"entry_id": "", "qty": ""}],
        "custom_rows": [{"type": "material", "name": "", "qty": "", "unit": "", "rate": ""}],
        "errors": [],
    }

    if request.method == "POST":
        errors = []
        if mode == "quick":
            context["quantity"] = request.POST.get("quantity", "")
            context["unit_rate"] = request.POST.get("unit_rate", "")
            try:
                qty = _parse_decimal(context["quantity"], _("Quantity"))
                manual_rate = None
                if effective_rate is None:
                    manual_rate = _parse_decimal(context["unit_rate"], _("Unit rate (EUR excl. VAT)"))
                lines, analysis_source, snapshot, measurements = universal_cost.calculate_quick(
                    report.catalog, qty, manual_rate=manual_rate, book=book
                )
            except ValueError as err:
                errors.append(str(err))
                lines = None
        else:
            context["price_level"] = request.POST.get("price_level", "rate")
            context["entry_rows"], context["custom_rows"] = _raw_boq_rows(request.POST)
            try:
                parsed_entries, parsed_custom = _parse_boq_post(request.POST)
                lines, analysis_source, snapshot, measurements = universal_cost.calculate_boq(
                    book, context["price_level"], parsed_entries, parsed_custom
                )
            except ValueError as err:
                errors.append(str(err))
                lines = None

        if lines:
            payload = [
                str(report_id),
                str(request.user.pk),
                mode,
                analysis_source,
                snapshot.get("version", ""),
                [[line.kind, line.name, str(line.quantity), line.unit, str(line.rate), line.entry_id] for line in lines],
            ]
            token = signing.Signer(salt="universal-estimate-v1").sign_object(payload)
            if request.POST.get("action") == "confirm":
                if constant_time_compare(token, request.POST.get("preview", "")):
                    try:
                        universal_cost.confirm(
                            request.user.pk, report_id, lines, analysis_source, snapshot, measurements
                        )
                    except ValueError as err:
                        errors.append(str(err))
                    else:
                        return redirect("reports:registry_detail", report_id=report_id)
                else:
                    messages.info(request, _("The estimate changed. Review the new amounts before confirming."))
            total = sum(line.amount for line in lines)
            context.update(
                lines=lines,
                total=total,
                total_with_vat=(total * Decimal("1.20")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                preview=token,
            )
        context["errors"] = errors

    return render(request, "reports/universal_estimate.html", context, status=400 if context["errors"] else 200)
