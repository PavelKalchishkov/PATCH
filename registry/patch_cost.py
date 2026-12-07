from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.utils.translation import gettext as _

from registry import workflow
from registry.estimates import CUSTOM_LINE, REVIEWERS
from registry.models import BOQItem, DamageDetection, RoadReport


@dataclass(frozen=True)
class CostLine:
    kind: str
    name: str
    quantity: Decimal
    unit: str
    rate: Decimal
    entry_id: int | None = None

    @property
    def amount(self):
        return (self.rate * self.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate(book, inputs, custom=None):
    if custom is not None:
        # An administrator's price per square metre covers the whole repair.
        line = CostLine("material", CUSTOM_LINE, inputs["area"], "м²", custom)
        if line.amount >= 100000000:
            raise ValueError(_("Total exceeds the supported estimate amount."))
        return [line]
    if book is None:
        raise ValueError(_("Import a price book before calculating."))
    entries = {entry.number: entry for entry in book.priceentry_set.filter(number__in=[5, 10])}
    for number, name, unit in [(10, "Плътен асфалтобетон (материал)", "тон"),
                               (5, "Уплътняване с вибрационен валяк (труд)", "м²")]:
        entry = entries.get(number)
        if (not entry or entry.name != name or entry.unit != unit or entry.includes_labor_and_materials
                or ("ддс" in entry.note.lower() and "без ддс" not in entry.note.lower())):
            raise ValueError(_("Missing compatible net rate for %(item)s.") % {"item": name})
    tonnes = (inputs["area"] * inputs["thickness"] / 100 * inputs["density"]).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP)
    if not 0 < tonnes < 100000:
        raise ValueError(_("Asphalt quantity must fit the estimate precision (0.001–99999.999 t)."))
    material, roller = entries[10], entries[5]
    lines = [
        CostLine("material", material.name, tonnes, material.unit, material.rate, material.pk),
        CostLine("labor", _("Asphalt placement labor (excluding rolling)"), inputs["hours"], "ч", inputs["labor_rate"]),
        CostLine("machinery", roller.name, inputs["area"], roller.unit, roller.rate, roller.pk),
    ]
    if sum(line.amount for line in lines) >= 100000000:
        raise ValueError(_("Total exceeds the supported estimate amount."))
    return lines


def confirm(actor_id, report_id, book, inputs, lines, custom=None):
    reason = _("Measured asphalt repair estimate confirmed.")
    with workflow.acting(actor_id, REVIEWERS, reason):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if (report.source_report_id or report.catalog.damage_code != "POTHOLE"
                or not (report.awaiting_review or report.status == "verified") or report.damagedetection_set.exists()):
            raise ValueError(_("This report already has an analysis or is closed."))
        snapshot = {key: str(value) for key, value in inputs.items()}
        if custom is None:
            snapshot.update(book=book.filename, version=book.sha256, currency=book.currency)
        else:
            snapshot.update(custom_price=str(custom), currency="EUR")
        detection = DamageDetection.objects.create(
            report=report, catalog_id=report.catalog_id, analysis_source="measured_patch_v1" if custom is None else "custom_price_v1",
            calculation_inputs=snapshot, estimated_area_sqm=inputs["area"], raw_bbox=[],
            confidence=1, is_selected=True, is_confirmed_by_human=True,
            estimated_repair_cost=sum(line.amount for line in lines),
        )
        BOQItem.objects.bulk_create([BOQItem(detection=detection, item_type=line.kind,
            material_or_service=line.name, quantity=line.quantity, unit=line.unit,
            unit_rate=line.rate, price_entry_id=line.entry_id) for line in lines])
        if report.awaiting_review:
            workflow.moderate(actor_id, report.pk, "verified", reason)
