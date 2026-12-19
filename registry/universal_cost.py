from decimal import Decimal, ROUND_HALF_UP

from django.utils.translation import gettext as _

from registry import workflow
from registry.estimates import CUSTOM_LINE, REVIEWERS
from registry.models import BOQItem, DamageDetection, RoadReport
from registry.patch_cost import CostLine

PRICE_LEVELS = ("low", "rate", "high")
ITEM_TYPES = ("material", "labor", "machinery")
MAX_TOTAL = Decimal("100000000")


def effective_catalog_rate(catalog):
    """Return (rate, source) where source is 'custom', 'base', or 'manual'."""
    if catalog.custom_price is not None:
        return catalog.custom_price, "custom"
    if catalog.base_price_per_unit is not None:
        return catalog.base_price_per_unit, "base"
    return None, "manual"


def infer_item_type(entry):
    wording = f"{entry.name} {entry.note}".lower()
    if not entry.includes_labor_and_materials and ("валяк" in wording or "механизация" in wording):
        return "machinery"
    if not entry.includes_labor_and_materials and "труд" in wording:
        return "labor"
    return "material"


def _is_finite_decimal(value):
    return isinstance(value, Decimal) and value.is_finite()


def _quantize_quantity(quantity, unit):
    if not _is_finite_decimal(quantity):
        raise ValueError(_("Quantity must be greater than 0 and fit the estimate precision."))
    if unit == "бр.":
        if quantity != quantity.to_integral_value() or not 1 <= quantity <= 99999:
            raise ValueError(_("Enter a whole number of items between 1 and 99999."))
        return quantity.quantize(Decimal("1"))
    qty = quantity.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    limit = Decimal("10000") if unit in ("м²", "м") else Decimal("100000")
    if not Decimal("0.001") <= qty < limit:
        raise ValueError(_("Quantity must be greater than 0 and fit the estimate precision."))
    return qty


def _validate_rate(raw_rate):
    if not _is_finite_decimal(raw_rate):
        raise ValueError(_("Enter a valid unit rate of 0 or more."))
    rate = raw_rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not Decimal("0") <= rate < MAX_TOTAL:
        raise ValueError(_("Enter a valid unit rate of 0 or more."))
    return rate


def calculate_quick(catalog, quantity, manual_rate=None, book=None):
    qty = _quantize_quantity(quantity, catalog.unit_of_measure)
    rate, rate_source = effective_catalog_rate(catalog)
    if rate is None:
        rate = _validate_rate(manual_rate)
    else:
        rate = _validate_rate(rate)
    name = CUSTOM_LINE if rate_source == "custom" else catalog.name_bg
    line = CostLine("material", name, qty, catalog.unit_of_measure, rate, entry_id=None)
    if line.amount >= MAX_TOTAL:
        raise ValueError(_("Total exceeds the supported estimate amount."))
    measurements = {"detected_items_count": 1}
    if catalog.unit_of_measure == "м²":
        measurements["estimated_area_sqm"] = qty
    elif catalog.unit_of_measure == "м":
        measurements["estimated_length_m"] = qty
    elif catalog.unit_of_measure == "бр.":
        measurements["detected_items_count"] = int(qty)
    analysis_source = {
        "custom": "custom_price_v1",
        "base": "catalog_rate_v1",
        "manual": "manual_rate_v1",
    }[rate_source]
    snapshot = {
        "mode": "quick",
        "rate_source": rate_source,
        "quantity": str(qty),
        "unit": catalog.unit_of_measure,
        "unit_rate": str(rate),
        "currency": "EUR",
    }
    if rate_source == "base" and book is not None:
        snapshot.update(book=book.filename, version=book.sha256)
    return [line], analysis_source, snapshot, measurements


def calculate_boq(book, price_level, entry_rows, custom_rows):
    if price_level not in PRICE_LEVELS:
        raise ValueError(_("Select a valid price level."))
    lines = []
    if entry_rows:
        if book is None:
            raise ValueError(_("Import a price book before calculating."))
        entry_ids = [entry_id for entry_id, _qty in entry_rows]
        entries = {entry.pk: entry for entry in book.priceentry_set.filter(pk__in=entry_ids)}
        for entry_id, qty in entry_rows:
            entry = entries.get(entry_id)
            if entry is None:
                raise ValueError(_("Selected price list item was not found in the active price book."))
            if not _is_finite_decimal(qty):
                raise ValueError(_("Quantity must be between 0.001 and 99999.999."))
            q = qty.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            if not Decimal("0.001") <= q < Decimal("100000"):
                raise ValueError(_("Quantity must be between 0.001 and 99999.999."))
            rate = getattr(entry, price_level)
            line = CostLine(infer_item_type(entry), entry.name[:150], q, entry.unit[:20], rate, entry_id=entry.pk)
            if line.amount >= MAX_TOTAL:
                raise ValueError(_("Total exceeds the supported estimate amount."))
            lines.append(line)
    for item_type, name, qty, unit, rate in custom_rows:
        if item_type not in ITEM_TYPES:
            raise ValueError(_("Select a valid line type."))
        clean_name = name.strip()
        clean_unit = unit.strip()
        if not clean_name or len(clean_name) > 150:
            raise ValueError(_("Enter a description of up to 150 characters."))
        if not clean_unit or len(clean_unit) > 20:
            raise ValueError(_("Enter a unit of up to 20 characters."))
        if not _is_finite_decimal(qty):
            raise ValueError(_("Quantity must be between 0.001 and 99999.999."))
        q = qty.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if not Decimal("0.001") <= q < Decimal("100000"):
            raise ValueError(_("Quantity must be between 0.001 and 99999.999."))
        r = _validate_rate(rate)
        line = CostLine(item_type, clean_name, q, clean_unit, r, entry_id=None)
        if line.amount >= MAX_TOTAL:
            raise ValueError(_("Total exceeds the supported estimate amount."))
        lines.append(line)
    if not lines:
        raise ValueError(_("Add at least one estimate line."))
    if sum(line.amount for line in lines) >= MAX_TOTAL:
        raise ValueError(_("Total exceeds the supported estimate amount."))
    snapshot = {"mode": "boq", "price_level": price_level, "currency": "EUR"}
    if book is not None and any(line.entry_id is not None for line in lines):
        snapshot.update(book=book.filename, version=book.sha256)
    return lines, "boq_builder_v1", snapshot, {"detected_items_count": 1}


def confirm(actor_id, report_id, lines, analysis_source, snapshot, measurements):
    if not lines:
        raise ValueError(_("Add at least one estimate line."))
    for line in lines:
        if (not _is_finite_decimal(line.rate) or not Decimal("0") <= line.rate < MAX_TOTAL
                or not _is_finite_decimal(line.amount) or not Decimal("0") <= line.amount < MAX_TOTAL):
            raise ValueError(_("Total exceeds the supported estimate amount."))
    total = sum((line.amount for line in lines), Decimal("0.00"))
    if not total.is_finite() or not Decimal("0") <= total < MAX_TOTAL:
        raise ValueError(_("Total exceeds the supported estimate amount."))
    reason = _("Repair estimate confirmed.")
    with workflow.acting(actor_id, REVIEWERS, reason):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if (report.source_report_id
                or not (report.awaiting_review or report.status == "verified")
                or report.damagedetection_set.exists()):
            raise ValueError(_("This report already has an analysis or is closed."))
        detection = DamageDetection.objects.create(
            report=report,
            catalog_id=report.catalog_id,
            analysis_source=analysis_source,
            calculation_inputs=snapshot,
            raw_bbox=[],
            confidence=1,
            is_selected=True,
            is_confirmed_by_human=True,
            estimated_repair_cost=total,
            **measurements,
        )
        BOQItem.objects.bulk_create([
            BOQItem(
                detection=detection,
                item_type=line.kind,
                material_or_service=line.name,
                quantity=line.quantity,
                unit=line.unit,
                unit_rate=line.rate,
                price_entry_id=line.entry_id,
            )
            for line in lines
        ])
        if report.awaiting_review:
            workflow.moderate(actor_id, report.pk, "verified", reason)
