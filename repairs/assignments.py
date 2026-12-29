from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from PATCH import pagination
from PATCH.exports import (
    ExportColumn,
    ExportDocument,
    ExportSection,
    export_filename,
    export_response,
    generated_metadata,
)
from accounts.mixins import role_required
from accounts.models import UserRole
from registry import workflow
from registry.catalog import CATEGORY_NAMES
from registry.models import (
    Contract,
    DamageDetection,
    PRIORITY_LABELS,
    RepairTask,
    RoadReport,
    TaskInspection,
)
from registry.templatetags.app_text import app_text


class ContractChoice(forms.ModelChoiceField):
    def label_from_instance(self, contract):
        scopes = ", ".join(
            str(CATEGORY_NAMES.get(code, code))
            for code in sorted(cc.category for cc in contract.contractcategory_set.all())
        )
        scope_part = f" · {scopes}" if scopes else ""
        return f"{contract.contract_number} · {contract.contractor.company_name}{scope_part} ({contract.valid_until:%d.%m.%Y})"


class ReportChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, report):
        place = report.street.name_bg if report.street else report.zone_label
        category = CATEGORY_NAMES.get(report.catalog.category, report.catalog.category)
        return f"{report.catalog.name} ({category}) · {place} · {str(report.pk)[:8]}"


class AssignmentForm(forms.Form):
    contract = ContractChoice(queryset=Contract.objects.none(), label=_("Contract"), empty_label="—")
    reports = ReportChoices(queryset=RoadReport.objects.none(), label=_("Verified reports"),
                            widget=forms.CheckboxSelectMultiple)
    deadline = forms.DateTimeField(label=_("Deadline"), widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    instructions = forms.CharField(label=_("Instructions"), widget=forms.Textarea, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        self.fields["contract"].queryset = Contract.objects.filter(
            is_active=True, contractor__is_active=True, valid_from__lte=today, valid_until__gte=today,
        ).select_related("contractor").prefetch_related("contractcategory_set").order_by("contract_number")
        self.fields["reports"].queryset = RoadReport.objects.filter(status="verified").select_related(
            "catalog", "zone", "street"
        ).order_by("created_at", "pk")

    def clean_deadline(self):
        deadline = self.cleaned_data["deadline"]
        if deadline <= timezone.now():
            raise forms.ValidationError(_("Choose a future deadline."))
        return deadline

    def clean(self):
        data = super().clean()
        contract, reports, deadline = data.get("contract"), data.get("reports"), data.get("deadline")
        if contract and deadline and timezone.localdate(deadline) > contract.valid_until:
            self.add_error("deadline", _("Deadline cannot be after the contract expires."))
        if contract and reports:
            scope = set(contract.contractcategory_set.values_list("category", flat=True))
            if any(report.catalog.category not in scope for report in reports):
                self.add_error("contract", _("The contract must cover every selected report."))
        return data


@login_required
@require_http_methods(["GET", "POST"])
def create(request):
    if not request.user.is_inspector:
        raise PermissionDenied
    navigating = request.POST.get("reports_page")
    if navigating:
        initial = {key: request.POST.get(key) for key in ("contract", "deadline", "instructions")}
        initial["reports"] = request.POST.getlist("reports")
        form = AssignmentForm(initial=initial)
    else:
        form = AssignmentForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        data = form.cleaned_data
        try:
            workflow.assign(request.user.pk, f"PATCH-{uuid4().hex.upper()}", data["contract"].pk,
                            [report.pk for report in data["reports"]], data["deadline"], data["instructions"])
        except DatabaseError as error:
            if workflow.pg_sqlstate(error) not in {"P0001", "23505"}:
                raise
            form.add_error(None, _("Assignment changed. Check the contract and available reports."))
        else:
            return redirect("repairs:assignments")
    field = form.fields["reports"]
    report_page = pagination.paginate(request, field.queryset, number=navigating or request.POST.get("page"))
    field.widget.choices = [(str(report.pk), field.label_from_instance(report)) for report in report_page]
    visible_ids = {value for value, _label in field.widget.choices}
    selected_on_other_pages = [pk for pk in form["reports"].value() or [] if str(pk) not in visible_ids]
    if selected_on_other_pages and form.errors:
        # A report may have been reserved while the inspector was on another page.
        selected_ids = []
        for pk in selected_on_other_pages:
            try:
                selected_ids.append(UUID(str(pk)))
            except ValueError:
                continue
        available = set(field.queryset.filter(pk__in=selected_ids).values_list("pk", flat=True))
        selected_on_other_pages = [str(pk) for pk in selected_ids if pk in available]
    return render(request, "repairs/assignment_form.html", {
        "form": form, "report_page": report_page, "selected_on_other_pages": selected_on_other_pages,
    }, status=400 if form.errors else 200)


def visible_tasks(user):
    tasks = RepairTask.objects.select_related("contract__contractor").prefetch_related(
        "repairtaskitem_set__report__catalog", "repairtaskitem_set__report__street",
        "repairtaskitem_set__report__zone",
    ).order_by("-created_at", "pk")
    if user.is_contractor:
        if not user.contractor_id or not user.contractor.is_active:
            raise PermissionDenied
        tasks = tasks.filter(contract__contractor_id=user.contractor_id)
    elif not (user.is_inspector or user.is_admin_role):
        raise PermissionDenied
    return tasks


def _filtered_tasks(request):
    tasks = visible_tasks(request.user).annotate(listing_stage=RepairTask.stage_expression())
    counts = list(tasks.order_by().values("listing_stage").annotate(
        total=Count("pk"), dates=Count("pk", filter=Q(requested_to__isnull=False)),
    ))
    by_stage = {row["listing_stage"]: row["total"] for row in counts}
    open_tasks = tasks.exclude(status__in=RepairTask.CLOSED_STATUSES)
    # A cancelled reservation is only listed under its own tab.
    by_stage["all"] = sum(row["total"] for row in counts if row["listing_stage"] != "closed")
    labels = {"all": _("All"), **RepairTask.STAGE_LABELS}
    if request.user.is_admin_role:
        by_stage["dates"] = sum(row["dates"] for row in counts if row["listing_stage"] not in {"closed", "done"})
        labels["dates"] = _("Date requests")
    tab = request.GET.get("tab")
    if tab not in labels:
        tab = "all"
    if tab == "all":
        rows = open_tasks
    elif tab == "dates":
        rows = open_tasks.exclude(status__in=RepairTask.DONE_STATUSES).filter(requested_to__isnull=False)
    else:
        rows = tasks.filter(listing_stage=tab)
    tabs = [(key, label, by_stage.get(key, 0)) for key, label in labels.items()]
    return rows, tabs, tab, labels[tab]


def _selected_costs_by_report(report_ids):
    if not report_ids:
        return {}
    return dict(
        DamageDetection.objects.filter(report_id__in=report_ids, is_selected=True)
        .values_list("report_id", "estimated_repair_cost")
    )


def _sum_optional_cost(values):
    present = [Decimal(str(val)) for val in values if val is not None]
    return sum(present, Decimal("0.00")) if present else None


@login_required
@require_safe
def listing(request):
    rows, tabs, tab, _tab_label = _filtered_tasks(request)
    return render(request, "repairs/assignments.html", {
        "tasks": pagination.paginate(request, rows), "tabs": tabs, "tab": tab,
    })


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def listing_export(request):
    rows_qs, _tabs, tab, tab_label = _filtered_tasks(request)
    tasks = list(rows_qs)
    all_report_ids = [
        item.report_id
        for task in tasks
        for item in task.repairtaskitem_set.all()
    ]
    costs = _selected_costs_by_report(all_report_ids)

    table_rows = []
    total_reports = 0
    task_costs = []
    for task in tasks:
        task_items = list(task.repairtaskitem_set.all())
        report_count = len(task_items)
        total_reports += report_count
        task_cost = _sum_optional_cost([costs.get(item.report_id) for item in task_items])
        task_costs.append(task_cost)
        table_rows.append([
            task.task_number,
            task.name,
            task.contract.contractor.company_name,
            task.contract.contract_number,
            str(task.stage_label),
            report_count,
            task_cost,
            task.deadline,
            task.created_at,
        ])

    totals = [
        str(_("Total")),
        len(tasks),
        "",
        "",
        "",
        total_reports,
        _sum_optional_cost(task_costs),
        "",
        "",
    ] if table_rows else None

    doc = ExportDocument(
        filename=export_filename("patch-repair-tasks", tab),
        title=str(_("Repair tasks")),
        metadata=[
            *generated_metadata(request),
            (str(_("Filter")), str(tab_label)),
            (str(_("Tasks")), len(tasks)),
        ],
        sections=[
            ExportSection(
                title=str(_("Repair tasks")),
                columns=[
                    ExportColumn(str(_("Task number")), width=1.4),
                    ExportColumn(str(_("Task")), width=2.4),
                    ExportColumn(str(_("Contractor")), width=1.7),
                    ExportColumn(str(_("Contract number")), width=1.2),
                    ExportColumn(str(_("Status")), width=1.2),
                    ExportColumn(str(_("Reports")), kind="int", width=0.8),
                    ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.3),
                    ExportColumn(str(_("Deadline")), kind="datetime", width=1.3),
                    ExportColumn(str(_("Created")), kind="datetime", width=1.3),
                ],
                rows=table_rows,
                totals=totals,
                empty_message=str(_("Nothing here.")),
            )
        ],
        landscape=True,
        csv_flat=True,
    )
    return export_response(request, doc)


class DatesForm(forms.Form):
    finish_from = forms.DateField(label=_("Finished no earlier than"), widget=forms.DateInput(attrs={"type": "date"}))
    finish_to = forms.DateField(label=_("Finished no later than"), widget=forms.DateInput(attrs={"type": "date"}))

    new_work = True  # a first estimate cannot start in the past

    def __init__(self, *args, max_date=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_date = max_date

    def clean(self):
        data = super().clean()
        first, last = data.get("finish_from"), data.get("finish_to")
        today = timezone.localdate()
        if first and last:
            if last < first:
                self.add_error("finish_to", _("The second date can't be before the first."))
            elif (first if self.new_work else last) < today:
                self.add_error("finish_from" if self.new_work else "finish_to", _("Choose a date that hasn't passed."))
            elif self.max_date and last > self.max_date:
                self.add_error("finish_to", _("Finish date cannot be later than the assigned deadline."))
            elif last > today + timedelta(days=365):
                self.add_error("finish_to", _("Choose a date within a year."))
        return data


class DateChangeForm(DatesForm):
    new_work = False
    reason = forms.CharField(label=_("Why do the dates need to change?"), max_length=2000,
                             widget=forms.Textarea(attrs={"rows": 3}))


def suggested_dates():
    today = timezone.localdate()
    return {"finish_from": today + timedelta(days=3), "finish_to": today + timedelta(days=10)}


@login_required
@require_http_methods(["GET", "POST"])
def reserve(request, report_id):
    if not request.user.is_contractor or not request.user.contractor_id or not request.user.contractor.is_active:
        raise PermissionDenied
    report = workflow.reservable(request.user).select_related("catalog", "zone", "street").filter(pk=report_id).first()
    if not report:
        messages.error(request, _("That report can't be reserved any more."))
        return redirect("repairs:available")
    form = DatesForm(request.POST or None, initial=suggested_dates())
    if form.is_valid():
        try:
            workflow.reserve(request.user.pk, report.pk, **form.cleaned_data)
        except (PermissionError, ValueError, DatabaseError):
            messages.error(request, _("That report can't be reserved any more."))
            return redirect("repairs:available")
        messages.success(request, _("Reserved. Start the work from here when you're ready."))
        return redirect("repairs:assignments")
    return render(request, "repairs/reserve.html", {"report": report, "form": form},
                  status=400 if request.method == "POST" else 200)


def own_task(request, task_id):
    if not request.user.is_contractor:
        raise PermissionDenied
    return get_object_or_404(visible_tasks(request.user), pk=task_id)


@login_required
@require_POST
def start(request, task_id):
    task = own_task(request, task_id)
    dates = {}
    if not task.finish_to:
        # A task an inspector assigned has no dates yet, so they are asked for with Start.
        form = DatesForm(request.POST, max_date=timezone.localdate(task.deadline))
        if not form.is_valid():
            messages.error(request, " ".join(error for errors in form.errors.values() for error in errors))
            return redirect("repairs:assignments")
        dates = form.cleaned_data
    try:
        workflow.start(request.user.pk, task.pk, **dates)
    except (ValueError, DatabaseError):
        messages.error(request, _("The assignment changed. Reopen it before submitting."))
    return redirect("repairs:assignments")


@login_required
@require_POST
def release(request, task_id):
    task = own_task(request, task_id)
    try:
        if task.stage != "reserved":
            raise ValueError
        workflow.respond(request.user.pk, task.pk, "declined", "Reservation cancelled")
    except (ValueError, DatabaseError):
        messages.error(request, _("The assignment changed. Reopen it before submitting."))
    else:
        messages.success(request, _("Reservation cancelled. The report is available again."))
    return redirect("repairs:assignments")


@login_required
@require_http_methods(["GET", "POST"])
def change_dates(request, task_id):
    task = own_task(request, task_id)
    if task.stage not in {"reserved", "progress"}:
        raise PermissionDenied
    if not task.finish_to or task.requested_to:
        messages.error(request, _("The assignment changed. Reopen it before submitting."))
        return redirect("repairs:assignment", task.pk)
    initial = {"finish_from": task.finish_from, "finish_to": task.finish_to}
    form = DateChangeForm(request.POST or None, initial=initial)
    if form.is_valid():
        try:
            workflow.request_dates(request.user.pk, task.pk, **form.cleaned_data)
        except PermissionError:
            raise PermissionDenied
        except (ValueError, DatabaseError) as error:
            if isinstance(error, DatabaseError) and workflow.pg_sqlstate(error) not in workflow.CONFLICT_SQLSTATES:
                raise
            messages.error(request, _("The assignment changed. Reopen it before submitting."))
            return redirect("repairs:assignment", task.pk)
        messages.success(request, _("Sent to the admin. The old dates stay until it is approved."))
        return redirect("repairs:assignments")
    return render(request, "repairs/dates_form.html", {"task": task, "form": form},
                  status=400 if request.method == "POST" else 200)


@login_required
@require_POST
def decide_dates(request, task_id):
    if not request.user.is_admin_role or request.POST.get("decision") not in {"approve", "reject"}:
        raise PermissionDenied
    task = get_object_or_404(RepairTask, pk=task_id)
    try:
        workflow.decide_dates(request.user.pk, task.pk, request.POST["decision"] == "approve")
    except (ValueError, DatabaseError):
        messages.error(request, _("The assignment changed. Reopen it before submitting."))
    return redirect("repairs:assignment", task.pk)


ACTION_LABELS = {"revise": _("Revise assignment"), "cancel": _("Cancel assignment")}


def available_actions(user, task):
    """What an inspector can do. Contractors act through Start, Finish and Change dates instead."""
    if not user.is_inspector or task.status in {"approved", "declined", "cancelled"}:
        return []
    return ["revise", "cancel"] if task.status in {"assigned", "postpone_requested"} else ["cancel"]


class ActionForm(forms.Form):
    version = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, action, task, data=None):
        super().__init__(data, initial={"version": task.updated_at.isoformat(), "deadline": task.deadline,
                                       "instructions": task.instructions})
        self.fields["reason"] = forms.CharField(label=_("Reason"), widget=forms.Textarea)
        if action == "revise":
            self.fields["deadline"] = forms.DateTimeField(label=_("Deadline"), widget=forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
            self.fields["instructions"] = forms.CharField(label=_("Instructions"), widget=forms.Textarea, required=False)

    def clean_deadline(self):
        deadline = self.cleaned_data["deadline"]
        if deadline <= timezone.now():
            raise forms.ValidationError(_("Choose a future deadline."))
        return deadline


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def detail(request, task_id):
    tasks = visible_tasks(request.user)
    posting = request.method == "POST"
    if posting:
        tasks = tasks.select_for_update(of=("self",))
    task = get_object_or_404(tasks.prefetch_related(None), pk=task_id)
    actions = available_actions(request.user, task)
    action = request.POST.get("action") if posting else request.GET.get("action")
    form = None
    status = 200
    if action or posting:
        if action not in actions:
            raise PermissionDenied
        post_data = request.POST.copy() if posting else None
        form = ActionForm(action, task, post_data)
        if posting and form.is_valid():
            values = form.cleaned_data
            if values["version"] != task.updated_at.isoformat():
                post_data["version"] = task.updated_at.isoformat()
                form.add_error(None, _("The assignment changed. Reopen it before submitting."))
                status = 409
            else:
                try:
                    if action == "revise":
                        workflow.revise(request.user.pk, task.pk, values["deadline"], values["instructions"], values["reason"])
                    else:
                        workflow.cancel(request.user.pk, task.pk, values["reason"])
                except (ValueError, DatabaseError) as error:
                    if isinstance(error, DatabaseError) and workflow.pg_sqlstate(error) not in workflow.CONFLICT_SQLSTATES:
                        raise
                    task.refresh_from_db()
                    post_data["version"] = task.updated_at.isoformat()
                    form.add_error(None, _("The assignment changed. Reopen it before submitting."))
                    status = 409
                else:
                    return redirect("repairs:assignment", task.pk)
        elif posting:
            post_data["version"] = task.updated_at.isoformat()
            status = 400
    items = task.repairtaskitem_set.select_related("report__catalog", "report__street", "report__zone").order_by("added_at", "pk")
    number = request.GET.get("page")
    if number is None and request.GET.get("report"):
        try:
            report_id = UUID(request.GET["report"])
        except ValueError:
            report_id = None
        target = items.filter(report_id=report_id).values("added_at", "pk").first() if report_id else None
        if target:
            before = items.filter(Q(added_at__lt=target["added_at"])
                                  | Q(added_at=target["added_at"], pk__lt=target["pk"])).count()
            number = before // pagination.PAGE_SIZE + 1
    page = pagination.paginate(request, items.prefetch_related(
        Prefetch("taskinspection_set", queryset=TaskInspection.objects.order_by("submitted_at", "pk")),
    ), number=number)
    first = next(iter(page), None) if page.number == 1 else items.first()
    return render(request, "repairs/assignment_detail.html", {
        "task": task, "items": page, "task_name": task.name_with_items(first, page.paginator.count),
        "actions": [(key, ACTION_LABELS[key]) for key in actions], "form": form,
        "action": action, "action_label": ACTION_LABELS.get(action),
    }, status=status)


def _latest_inspection_label(attempts):
    if not attempts:
        return "—"
    attempt = attempts[-1]
    if attempt.is_positive_evaluation is True:
        return str(_("Inspection passed"))
    if attempt.is_positive_evaluation is False:
        return str(_("Rework required"))
    if attempt.inspection_accepted is False:
        return str(_("Visit declined"))
    if attempt.inspection_accepted is True:
        return str(_("Visit accepted"))
    return str(_("Awaiting inspection"))


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def detail_export(request, task_id):
    task = get_object_or_404(
        RepairTask.objects.select_related("contract__contractor", "assigned_by_user"),
        pk=task_id,
    )
    items = list(
        task.repairtaskitem_set.select_related("report__catalog", "report__street", "report__zone")
        .prefetch_related(
            Prefetch("taskinspection_set", queryset=TaskInspection.objects.order_by("submitted_at", "pk"))
        )
        .order_by("added_at", "pk")
    )
    costs = _selected_costs_by_report([item.report_id for item in items])
    task_name = task.name_with_items(items[0] if items else None, len(items))

    metadata = [
        *generated_metadata(request),
        (str(_("Task number")), task.task_number),
        (str(_("Contractor")), task.contract.contractor.company_name),
        (str(_("Contract number")), task.contract.contract_number),
        (str(_("Status")), str(task.stage_label)),
        (str(_("Assigned by")), task.assigned_by_user.full_name or task.assigned_by_user.email),
        (str(_("Deadline")), task.deadline),
    ]
    if task.finish_from and task.finish_to:
        metadata.append((str(_("Expected completion")), f"{task.finish_from:%d.%m.%Y} – {task.finish_to:%d.%m.%Y}"))
    elif task.finish_to:
        metadata.append((str(_("Expected completion")), task.finish_to))
    if task.assigned_team_info:
        metadata.append((str(_("Team")), task.assigned_team_info))
    if task.instructions:
        metadata.append((str(_("Instructions")), task.instructions))
    if task.contractor_explanation:
        metadata.append((str(_("Contractor response")), app_text(task.contractor_explanation)))
    if task.revision_reason:
        metadata.append((str(_("Latest revision")), app_text(task.revision_reason)))
    if task.cancellation_reason:
        metadata.append((str(_("Cancellation reason")), app_text(task.cancellation_reason)))

    rows = []
    cost_values = []
    for number, item in enumerate(items, start=1):
        report = item.report
        street = f"{report.street.street_type} {report.street.name_bg}" if report.street else ""
        cost = costs.get(report.pk)
        cost_values.append(cost)
        coords = f"{report.geom.y:.6f}, {report.geom.x:.6f}" if report.geom else ""
        attempts = list(item.taskinspection_set.all())
        rows.append([
            number,
            report.catalog.name,
            str(report.zone_label),
            street,
            str(PRIORITY_LABELS[report.official_priority]),
            str(report.status_label),
            _latest_inspection_label(attempts),
            cost,
            coords,
        ])

    totals = [
        len(rows),
        str(_("Total")),
        "",
        "",
        "",
        "",
        "",
        _sum_optional_cost(cost_values),
        "",
    ] if rows else None

    doc = ExportDocument(
        filename=export_filename("patch-task", task.serial or str(task.pk)[:8]),
        title=task_name,
        subtitle=f"{task.contract.contractor.company_name} · {task.contract.contract_number}",
        metadata=metadata,
        sections=[
            ExportSection(
                title=str(_("Reports")),
                columns=[
                    ExportColumn("№", kind="int", width=0.5),
                    ExportColumn(str(_("Damages")), width=1.8),
                    ExportColumn(str(_("Zone")), width=1.3),
                    ExportColumn(str(_("Street")), width=1.6),
                    ExportColumn(str(_("Priority")), width=0.9),
                    ExportColumn(str(_("Status")), width=1.3),
                    ExportColumn(str(_("Inspection")), width=1.3),
                    ExportColumn(str(_("Estimated cost (EUR, excl. VAT)")), kind="money", width=1.3),
                    ExportColumn(str(_("Coordinates")), width=1.4),
                ],
                rows=rows,
                totals=totals,
                empty_message=str(_("Nothing here.")),
            )
        ],
        landscape=True,
        csv_flat=False,
    )
    return export_response(request, doc)
