import uuid

from django.contrib.gis.db import models
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.db.models.functions import Now
from django.contrib.postgres.functions import RandomUUID
from django.contrib.postgres.indexes import GistIndex
from django.db.models import Case, F, Q, Value, When

from registry.catalog import (
    BASE_PRICES,  # noqa: F401 - re-exported for historical migration 0014_custom_prices
    DAMAGE_NAMES,
    DEFAULT_METHOD_BG,
    REPAIR_METHODS,
)
from .fields import EnumField


class GeodataVersion(models.Model):
    name = models.CharField(max_length=120)
    source = models.CharField(max_length=255)
    license = models.CharField(max_length=255)
    source_sha256 = models.CharField(max_length=64)
    snapshot_sha256 = models.CharField(max_length=64, unique=True)
    source_timestamp = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(db_default=False, default=False)
    notes = models.TextField(blank=True, null=True)
    imported_at = models.DateTimeField(db_default=Now())

    def __str__(self):
        return f"{self.name} ({self.snapshot_sha256[:8]})"

    class Meta:
        db_table = "geodata_versions"
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=Q(is_active=True),
                name="one_active_geodata_version",
            )
        ]


class Zone(models.Model):
    code = models.CharField(max_length=30, unique=True)
    name_bg = models.CharField(max_length=100, unique=True)
    boundary_geom = models.MultiPolygonField(srid=4326)
    center_geom = models.PointField(srid=4326, null=True, blank=True)
    # A closed zone stays on the map with its reports, but accepts no new ones.
    is_closed = models.BooleanField(db_default=False, default=False)
    external_id = models.CharField(max_length=120, null=True, blank=True, db_index=True)
    source_version = models.ForeignKey(GeodataVersion, on_delete=models.PROTECT, null=True, blank=True)
    is_active = models.BooleanField(db_default=True, default=True)
    created_at = models.DateTimeField(db_default=Now())

    def __str__(self):
        return self.name_bg

    class Meta:
        db_table = "zones"


class Street(models.Model):
    zone = models.ForeignKey(Zone, on_delete=models.PROTECT)
    street_type = models.CharField(max_length=20, db_default="ул.")
    name_bg = models.CharField(max_length=150)
    road_class = models.CharField(max_length=50, null=True, blank=True)
    line_geom = models.MultiLineStringField(srid=4326, null=True, blank=True)
    external_id = models.CharField(max_length=120, null=True, blank=True, db_index=True)
    source_version = models.ForeignKey(GeodataVersion, on_delete=models.PROTECT, null=True, blank=True)
    is_active = models.BooleanField(db_default=True, default=True)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "streets"
        indexes = [
            GistIndex(
                fields=["line_geom"],
                condition=Q(is_active=True),
                name="street_active_line_geom_gist",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["zone", "street_type", "name_bg"],
                name="street_unique_per_zone",
            )
        ]


class UUIDRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, db_default=RandomUUID())

    class Meta:
        abstract = True


class Contractor(UUIDRecord):
    company_name = models.CharField(max_length=200)
    eik_bulstat = models.CharField(max_length=20, unique=True, null=True, blank=True)
    contact_person = models.CharField(max_length=150, blank=True, null=True)
    contact_phone = models.CharField(max_length=30, blank=True, null=True)
    contact_email = models.EmailField(blank=True, null=True)
    is_active = models.BooleanField(db_default=True)
    created_at = models.DateTimeField(db_default=Now())

    def __str__(self):
        return self.company_name

    class Meta:
        db_table = "contractors"


class Contract(UUIDRecord):
    contractor = models.ForeignKey("Contractor", on_delete=models.PROTECT)
    contract_number = models.CharField(max_length=100, unique=True)
    valid_from = models.DateField()
    valid_until = models.DateField()
    is_active = models.BooleanField(db_default=True)

    def __str__(self):
        return f"{self.contract_number} · {self.contractor.company_name}"

    class Meta:
        db_table = "contracts"
        indexes = [
            models.Index(
                fields=["contractor", "is_active", "valid_from", "valid_until"],
                name="contract_active_window",
            ),
        ]
        constraints = [models.CheckConstraint(condition=Q(valid_until__gte=F("valid_from")), name="contract_dates")]


class ContractCategory(models.Model):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE)
    category = EnumField("issue_category", max_length=32)

    class Meta:
        db_table = "contract_categories"
        constraints = [models.UniqueConstraint(fields=["contract", "category"], name="contract_scope_unique")]


# Shown instead of the stored Bulgarian name and unit, so they follow the site language.
UNIT_LABELS = {"м²": _("m²"), "м": _("m"), "бр.": _("pcs")}


def damage_name(code, fallback):
    return str(DAMAGE_NAMES.get(code, fallback))


class DamageCatalog(models.Model):
    damage_code = models.CharField(max_length=50, unique=True)
    category = EnumField("issue_category", max_length=32)
    name_bg = models.CharField(max_length=120)
    description = models.TextField(blank=True, null=True)
    requires_area_calc = models.BooleanField(db_default=True)
    unit_of_measure = models.CharField(max_length=20)
    base_price_per_unit = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Set by an administrator. New estimates use it instead of any price-list rate.
    custom_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    default_repair_method = models.CharField(max_length=250, blank=True, null=True)
    created_at = models.DateTimeField(db_default=Now())

    @property
    def name(self):
        return damage_name(self.damage_code, self.name_bg)

    @property
    def unit(self):
        return UNIT_LABELS.get(self.unit_of_measure, self.unit_of_measure)

    @property
    def repair_method(self):
        if not self.default_repair_method:
            return ""
        if self.default_repair_method == DEFAULT_METHOD_BG.get(self.damage_code) and self.damage_code in REPAIR_METHODS:
            return str(REPAIR_METHODS[self.damage_code])
        return self.default_repair_method

    def __str__(self):
        return self.name

    class Meta:
        db_table = "damage_catalog"
        constraints = [models.CheckConstraint(condition=Q(base_price_per_unit__gte=0), name="catalog_rate_nonnegative"),
                       models.CheckConstraint(condition=Q(custom_price__gte=0), name="catalog_custom_nonnegative")]


REPORT_STATUS_LABELS = {
    "submitted": _("Submitted"), "processing": _("Processing"), "pending_manual_review": _("Pending manual review"),
    "verified": _("Verified"), "merged_duplicate": _("Duplicate"), "assigned_to_task": _("Reserved"),
    "repaired_by_contractor": _("Repaired by contractor"), "awaiting_inspection": _("Awaiting inspection"),
    "repaired": _("Repaired"), "rejected": _("Rejected"),
}


def public_status(status):
    """What visitors see for a verified report: (badge style, label). Staff pages show the exact step."""
    return ("repaired", _("Repaired")) if status == "repaired" else ("unrepaired", _("Not repaired"))


PRIORITY_LABELS = {"low": _("Low"), "medium": _("Medium"), "high": _("High"), "critical": _("Critical")}


AWAITING_REVIEW = ("submitted", "processing", "pending_manual_review")


class RoadReport(UUIDRecord):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    catalog = models.ForeignKey("DamageCatalog", on_delete=models.PROTECT)
    # Empty when the photo was taken outside every registered zone.
    zone = models.ForeignKey("Zone", on_delete=models.PROTECT, null=True, blank=True)
    street = models.ForeignKey("Street", on_delete=models.PROTECT, null=True, blank=True)
    geom = models.PointField(srid=4326)
    street_number_landmark = models.CharField(max_length=100, blank=True, null=True)
    status = EnumField("report_status", max_length=32, db_default="submitted")
    suggested_priority = EnumField("severity_level", max_length=16, db_default="medium")
    official_priority = EnumField("severity_level", max_length=16, db_default="medium")
    parent_report = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True)
    source_report = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True,
                                      related_name="derived_reports")
    original_image_url = models.URLField(max_length=2048)
    annotated_image_url = models.URLField(max_length=2048, blank=True, null=True)
    citizen_description = models.TextField(blank=True, null=True)
    device_metadata = models.JSONField(blank=True, null=True)
    moderated_by_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    moderation_notes = models.TextField(null=True, blank=True)
    is_spam = models.BooleanField(db_default=False, default=False)
    created_at = models.DateTimeField(db_default=Now())
    updated_at = models.DateTimeField(db_default=Now())

    @property
    def status_label(self):
        return REPORT_STATUS_LABELS[self.status]

    @property
    def zone_label(self):
        return self.zone.name_bg if self.zone_id else _("Outside registered zones")

    @property
    def public_status(self):
        return public_status(self.status)

    @property
    def awaiting_review(self):
        return self.status in AWAITING_REVIEW

    class Meta:
        db_table = "road_reports"
        indexes = [
            models.Index(fields=["zone", "street", "status"], name="reports_zone_street_status"),
            models.Index(fields=["official_priority", "-created_at"], name="reports_priority_created"),
            models.Index(fields=["status", "-created_at"], name="reports_status_created"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(original_image_url__regex=r"^https://[^/\s]+"), name="report_photo_https"),
            models.CheckConstraint(
                condition=Q(annotated_image_url__isnull=True) | Q(annotated_image_url="") | Q(annotated_image_url__regex=r"^https://[^/\s]+"),
                name="report_annotated_photo_https",
            ),
            models.CheckConstraint(condition=(Q(status="merged_duplicate") & Q(parent_report__isnull=False)) |
                                   (~Q(status="merged_duplicate") & Q(parent_report__isnull=True)), name="report_merge_link"),
            models.CheckConstraint(condition=~Q(id=F("parent_report")), name="report_not_own_parent"),
            models.CheckConstraint(
                condition=~Q(is_spam=True) | Q(status="rejected"),
                name="report_spam_must_be_rejected",
            ),
        ]


class ReportHistory(UUIDRecord):
    report = models.ForeignKey("RoadReport", on_delete=models.PROTECT)
    changed_by_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    old_status = EnumField("report_status", max_length=32, null=True)
    new_status = EnumField("report_status", max_length=32)
    old_priority = EnumField("severity_level", max_length=16, null=True)
    new_priority = EnumField("severity_level", max_length=16)
    change_reason = models.TextField(null=True)
    created_at = models.DateTimeField(db_default=Now())

    @property
    def status_change(self):
        return REPORT_STATUS_LABELS.get(self.old_status), REPORT_STATUS_LABELS[self.new_status]

    @property
    def priority_change(self):
        return PRIORITY_LABELS.get(self.old_priority), PRIORITY_LABELS[self.new_priority]

    class Meta:
        db_table = "report_history"
        indexes = [models.Index(fields=["report", "created_at"], name="history_report_time")]


class PriceBook(models.Model):
    filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64, unique=True)
    imported_at = models.DateTimeField(db_default=Now())
    currency = models.CharField(max_length=3)
    vat_basis = models.TextField()


class PriceEntry(models.Model):
    book = models.ForeignKey(PriceBook, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    category = models.CharField(max_length=150)
    name = models.CharField(max_length=200)
    unit = models.CharField(max_length=20)
    low = models.DecimalField(max_digits=10, decimal_places=2)
    rate = models.DecimalField(max_digits=10, decimal_places=2)
    high = models.DecimalField(max_digits=10, decimal_places=2)
    source = models.CharField(max_length=120)
    note = models.TextField(blank=True)
    includes_labor_and_materials = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["book", "number"], name="price_number_per_book")]


class DamageDetection(UUIDRecord):
    calculation_inputs = models.JSONField(null=True, blank=True)
    analysis_source = models.CharField(max_length=80, blank=True, default="")
    report = models.ForeignKey("RoadReport", on_delete=models.PROTECT)
    catalog = models.ForeignKey("DamageCatalog", on_delete=models.PROTECT)
    confidence = models.DecimalField(max_digits=4, decimal_places=3)
    severity = EnumField("severity_level", max_length=16, db_default="medium")
    raw_bbox = models.JSONField()
    detected_items_count = models.PositiveIntegerField(db_default=1)
    estimated_area_sqm = models.DecimalField(max_digits=7, decimal_places=3, null=True)
    estimated_depth_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    estimated_length_m = models.DecimalField(max_digits=7, decimal_places=3, null=True)
    estimated_repair_cost = models.DecimalField(max_digits=10, decimal_places=2, db_default=0)
    is_selected = models.BooleanField(db_default=False)
    is_confirmed_by_human = models.BooleanField(db_default=False)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "damage_detections"
        constraints = [
            models.UniqueConstraint(fields=["report"], condition=Q(is_selected=True), name="one_selected_detection"),
            models.CheckConstraint(condition=Q(confidence__range=(0, 1), detected_items_count__gt=0,
                                             estimated_repair_cost__gte=0, estimated_area_sqm__gte=0,
                                             estimated_depth_cm__gte=0), name="valid_detection_measurements"),
            models.CheckConstraint(
                condition=Q(estimated_length_m__isnull=True) | Q(estimated_length_m__gte=0),
                name="detection_length_nonnegative",
            ),
        ]


class BOQItem(UUIDRecord):
    price_entry = models.ForeignKey(PriceEntry, on_delete=models.PROTECT, null=True, blank=True)
    detection = models.ForeignKey("DamageDetection", on_delete=models.PROTECT)
    item_type = models.CharField(max_length=30, db_default="material")
    material_or_service = models.CharField(max_length=150)
    quantity = models.DecimalField(max_digits=8, decimal_places=3)
    unit = models.CharField(max_length=20)
    unit_rate = models.DecimalField(max_digits=10, decimal_places=2)
    total_line_cost = models.GeneratedField(expression=F("quantity") * F("unit_rate"),
        output_field=models.DecimalField(max_digits=10, decimal_places=2), db_persist=True)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "boq_items"
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0, unit_rate__gte=0,
                     item_type__in=["material", "labor", "machinery"]), name="valid_boq_item")]


class RepairTask(UUIDRecord):
    STATUS_LABELS = {
        "assigned": _("Assigned"), "accepted": _("Accepted"), "postpone_requested": _("Postponement requested"),
        "declined": _("Task declined"), "cancelled": _("Task cancelled"), "approved": _("Approved"),
        "completed_pending_inspection": _("Awaiting inspection"), "inspection_accepted": _("Visit accepted"),
        "inspection_declined": _("Inspection failed"), "rework_required": _("Rework required"),
    }

    @property
    def status_label(self):
        return self.STATUS_LABELS[self.status]

    STAGE_LABELS = {
        "reserved": _("Reserved"), "progress": _("In progress"), "check": _("Waiting for check"),
        "done": _("Finished"), "closed": _("Cancelled"),
    }
    CLOSED_STATUSES = ("declined", "cancelled")
    DONE_STATUSES = ("approved",)
    CHECK_STATUSES = ("completed_pending_inspection", "inspection_accepted")
    PROGRESS_STATUSES = ("rework_required", "inspection_declined")

    @classmethod
    def stage_expression(cls):
        return Case(
            When(status__in=cls.CLOSED_STATUSES, then=Value("closed")),
            When(status__in=cls.DONE_STATUSES, then=Value("done")),
            When(status__in=cls.CHECK_STATUSES, then=Value("check")),
            When(Q(started_at__isnull=False) | Q(status__in=cls.PROGRESS_STATUSES), then=Value("progress")),
            default=Value("reserved"),
        )

    @property
    def stage(self):
        """The few steps people care about, whatever the exact database status."""
        if self.status in self.CLOSED_STATUSES:
            return "closed"
        if self.status in self.DONE_STATUSES:
            return "done"
        if self.status in self.CHECK_STATUSES:
            return "check"
        if self.started_at or self.status in self.PROGRESS_STATUSES:
            return "progress"
        return "reserved"

    @property
    def stage_label(self):
        return self.STATUS_LABELS[self.status] if self.status == "rework_required" else self.STAGE_LABELS[self.stage]

    @property
    def name(self):
        """Place, problem and a running number, such as "Zone 4 · Pothole #12"."""
        prefetched = getattr(self, "_prefetched_objects_cache", {})
        if "repairtaskitem_set" in prefetched:
            raw_items = self.repairtaskitem_set.all()
        else:
            raw_items = self.repairtaskitem_set.select_related("report__catalog", "report__street", "report__zone")
        items = sorted(raw_items, key=lambda item: (item.added_at, str(item.pk)))
        return self.name_with_items(items[0] if items else None, len(items))

    def name_with_items(self, first, count):
        if first is None:
            return f"#{self.serial}"
        report = first.report
        street = f"{report.street.street_type} {report.street.name_bg}, " if report.street_id else ""
        more = f" +{count - 1}" if count > 1 else ""
        return f"{street}{report.zone_label} · {report.catalog.name}{more} #{self.serial}"

    task_number = models.CharField(max_length=50, unique=True)
    contract = models.ForeignKey("Contract", on_delete=models.PROTECT)
    assigned_by_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status = EnumField("task_status", max_length=40, db_default="assigned")
    instructions = models.TextField(null=True, blank=True)
    assigned_team_info = models.CharField(max_length=255, null=True, blank=True)
    contractor_explanation = models.TextField(null=True, blank=True)
    cancellation_reason = models.TextField(null=True, blank=True)
    revision_count = models.PositiveIntegerField(db_default=0)
    revision_reason = models.TextField(null=True, blank=True)
    deadline = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(db_default=Now())
    updated_at = models.DateTimeField(db_default=Now())
    serial = models.IntegerField(db_default=0, editable=False)  # filled by the database
    started_at = models.DateTimeField(null=True, blank=True)
    # The contractor expects to finish between these two days.
    finish_from = models.DateField(null=True, blank=True)
    finish_to = models.DateField(null=True, blank=True)
    # New days the contractor has asked for and the admin has not decided on yet.
    requested_from = models.DateField(null=True, blank=True)
    requested_to = models.DateField(null=True, blank=True)
    request_reason = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "repair_tasks"
        indexes = [
            models.Index(fields=["status", "deadline"], name="task_status_deadline"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["serial"], name="repair_task_serial_unique"),
            models.CheckConstraint(condition=~Q(status__in=["declined", "postpone_requested"]) |
                Q(contractor_explanation__isnull=False, contractor_explanation__regex=r"\S"), name="task_needs_explanation"),
            models.CheckConstraint(condition=~Q(status="cancelled") |
                Q(cancellation_reason__isnull=False, cancellation_reason__regex=r"\S"), name="task_cancellation_reason"),
            models.CheckConstraint(
                condition=Q(finish_from__isnull=True) | Q(finish_to__isnull=True) | Q(finish_to__gte=F("finish_from")),
                name="finish_range_valid",
            ),
            models.CheckConstraint(
                condition=Q(requested_from__isnull=True) | Q(requested_to__isnull=True) | Q(requested_to__gte=F("requested_from")),
                name="requested_range_valid",
            ),
        ]


class RepairTaskItem(UUIDRecord):
    @property
    def can_submit_proof(self):
        return self.active and self.task.accepted_at is not None and self.report.status == "assigned_to_task"

    task = models.ForeignKey("RepairTask", on_delete=models.PROTECT)
    report = models.ForeignKey("RoadReport", on_delete=models.PROTECT)
    active = models.BooleanField(db_default=True)
    added_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "repair_task_items"
        constraints = [
            models.UniqueConstraint(fields=["task", "report"], name="unique_task_report"),
            models.UniqueConstraint(fields=["report"], condition=Q(active=True), name="one_active_assignment"),
        ]


class TaskInspection(UUIDRecord):
    item = models.ForeignKey("RepairTaskItem", on_delete=models.PROTECT)
    contractor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    contractor_proof_image_url = models.URLField(max_length=2048)
    contractor_notes = models.TextField(null=True, blank=True)
    submitted_at = models.DateTimeField(db_default=Now())
    visit_inspector_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )
    inspector_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    inspection_accepted = models.BooleanField(null=True)
    inspection_image_url = models.URLField(max_length=2048, null=True)
    is_positive_evaluation = models.BooleanField(null=True)
    inspection_data_notes = models.TextField(null=True)
    inspected_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "task_inspections"
        constraints = [
            models.UniqueConstraint(fields=["item"], condition=Q(is_positive_evaluation__isnull=True) &
                                    ~Q(inspection_accepted=False), name="one_open_inspection"),
            models.CheckConstraint(condition=Q(contractor_proof_image_url__regex=r"^https://[^/\s]+"), name="contractor_proof_https"),
            models.CheckConstraint(condition=Q(is_positive_evaluation__isnull=True) |
                Q(inspection_accepted=True, inspection_accepted__isnull=False, inspector_user__isnull=False,
                  inspection_image_url__isnull=False, inspection_image_url__regex=r"^https://[^/\s]+",
                  inspected_at__isnull=False), name="inspection_verdict_evidence"),
            models.CheckConstraint(condition=~Q(is_positive_evaluation=False) |
                Q(inspection_data_notes__isnull=False, inspection_data_notes__regex=r"\S"), name="rework_needs_reason"),
        ]


class Notification(UUIDRecord):
    recipient_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    sender_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+")
    type = EnumField("notification_type", max_length=40)
    title = models.CharField(max_length=200)
    message = models.TextField()
    related_report = models.ForeignKey("RoadReport", on_delete=models.PROTECT, null=True, blank=True)
    related_task = models.ForeignKey("RepairTask", on_delete=models.PROTECT, null=True, blank=True)
    is_read = models.BooleanField(db_default=False)
    read_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "notifications"
        indexes = [
            models.Index(fields=["recipient_user"], condition=Q(is_read=False), name="notification_unread"),
            models.Index(fields=["type", "related_task"], name="notification_type_task"),
            models.Index(fields=["recipient_user", "-created_at"], name="notification_recipient_created"),
        ]
        constraints = [models.CheckConstraint(condition=Q(is_read=True, read_at__isnull=False) |
                                              Q(is_read=False, read_at__isnull=True), name="notification_read_time")]
