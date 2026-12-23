"""Prepared Ruse demo findings. All BOQ rates are snapshots in EUR excluding VAT."""
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils.translation import gettext as _

from . import workflow
from .models import BOQItem, DamageCatalog, DamageDetection, RoadReport


REVIEWERS = {"admin", "municipal_official"}
MANUAL_THRESHOLD = Decimal("0.80")
CUSTOM_LINE = "Ремонт по въведена цена"

# Material rates: Ценоразпис!F14 and F27. Curb installation: rounded midpoint
# of E29 and G29. Crew and machinery hours below are illustrative demo inputs.
DEMO_FINDINGS = (
    ("POTHOLE", "0.95", [0.12, 0.30, 0.55, 0.72], {"estimated_area_sqm": "2", "estimated_depth_cm": "5"}, (
        ("material", "Плътен асфалтобетон", "0.240", "т", "88.00"),
        ("labor", "Труд за локална кръпка", "1.5", "ч", "18.00"),
        ("machinery", "Уплътняване с техника", "0.5", "ч", "24.00"),
    )),
    ("BROKEN_CURB", "0.65", [0.62, 0.18, 0.92, 0.40], {"estimated_length_m": "3"}, (
        ("material", "Бетонов пътен бордюр 15/25", "3", "м", "9.41"),
        ("labor", "Монтаж на бордюр", "3", "м", "13.62"),
    )),
)


def prepare_demo(actor_id, report_id):
    with workflow.acting(actor_id, REVIEWERS, _("Prepared demo analysis")):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if report.source_report_id or not report.awaiting_review or report.catalog.damage_code != "POTHOLE":
            raise ValueError(_("The demo requires a pothole report awaiting review."))
        if report.damagedetection_set.exists():
            return
        catalogs = DamageCatalog.objects.in_bulk(["POTHOLE", "BROKEN_CURB"], field_name="damage_code")
        if len(catalogs) != 2:
            raise ValueError(_("Load the demo damage catalog first."))
        for code, confidence, bounds, measurements, items in DEMO_FINDINGS:
            finding = DamageDetection.objects.create(report=report, catalog=catalogs[code], analysis_source="ruse_demo_v1",
                                                     confidence=confidence, raw_bbox=bounds, **measurements)
            custom = catalogs[code].custom_price
            if custom is not None:
                area = measurements.get("estimated_area_sqm")
                items = (("material", CUSTOM_LINE, area or measurements["estimated_length_m"],
                          "м²" if area else "м", custom),)
            for kind, name, qty, unit, rate in items:
                BOQItem.objects.create(detection=finding, item_type=kind, material_or_service=name,
                                       quantity=qty, unit=unit, unit_rate=rate)
            finding.estimated_repair_cost = finding.boqitem_set.aggregate(total=Sum("total_line_cost"))["total"]
            finding.save(update_fields=["estimated_repair_cost"])
        if report.status != "pending_manual_review" and report.damagedetection_set.filter(confidence__lt=MANUAL_THRESHOLD).exists():
            workflow.moderate(actor_id, report.pk, "pending_manual_review", _("Low confidence requires manual review."))


def confirm_finding(actor_id, source_id, finding_id):
    reason = _("Damage and estimate confirmed after review.")
    with workflow.acting(actor_id, REVIEWERS, reason):
        source = RoadReport.objects.select_for_update().get(pk=source_id)
        finding = DamageDetection.objects.select_for_update(of=("self",)).filter(
            Q(report_id=source.pk) | Q(report__source_report_id=source.pk), pk=finding_id,
        ).first()
        if not finding or source.source_report_id:
            raise ValueError(_("This finding does not belong to this submission."))
        if finding.is_selected and finding.is_confirmed_by_human:
            return
        is_secondary = finding.catalog_id != source.catalog_id or source.damagedetection_set.filter(is_selected=True).exists()
        if is_secondary:
            if source.status in {"rejected", "merged_duplicate"}:
                raise ValueError(_("This report has already been reviewed."))
        elif not source.awaiting_review and source.status != "verified":
            raise ValueError(_("This report has already been reviewed."))
        if not finding.boqitem_set.exists():
            raise ValueError(_("An estimate is required for confirmation."))
        report = source
        if is_secondary:
            report = RoadReport.objects.create(
                source_report=source, user_id=source.user_id, catalog_id=finding.catalog_id,
                original_image_url=source.original_image_url, geom=source.geom, zone_id=source.zone_id,
                street_id=source.street_id, citizen_description=source.citizen_description,
                street_number_landmark=source.street_number_landmark, device_metadata=source.device_metadata,
            )
        finding.report = report
        finding.is_selected = finding.is_confirmed_by_human = True
        finding.save(update_fields=["report", "is_selected", "is_confirmed_by_human"])
        if report.status != "verified":
            workflow.moderate(actor_id, report.pk, "verified", reason)
