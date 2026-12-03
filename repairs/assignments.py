from uuid import uuid4

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods, require_safe

from registry import workflow
from registry.models import Contract, RepairTask, RepairTaskItem, RoadReport, TaskInspection


class ContractChoice(forms.ModelChoiceField):
    def label_from_instance(self, contract):
        return f"{contract.contract_number} · {contract.contractor.company_name}"


class ReportChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, report):
        place = report.street.name_bg if report.street else report.district.name_bg
        return f"{report.catalog.name_bg} · {place} · {str(report.pk)[:8]}"


class AssignmentForm(forms.Form):
    contract = ContractChoice(queryset=Contract.objects.none(), label=_("Contract"))
    reports = ReportChoices(queryset=RoadReport.objects.none(), label=_("Verified reports"),
                            widget=forms.CheckboxSelectMultiple)
    deadline = forms.DateTimeField(label=_("Deadline"), widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    instructions = forms.CharField(label=_("Instructions"), widget=forms.Textarea, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        self.fields["contract"].queryset = Contract.objects.filter(
            is_active=True, contractor__is_active=True, valid_from__lte=today, valid_until__gte=today,
        ).select_related("contractor").order_by("contract_number")
        self.fields["reports"].queryset = RoadReport.objects.filter(status="verified").select_related(
            "catalog", "district", "street"
        ).order_by("created_at", "pk")

    def clean_deadline(self):
        deadline = self.cleaned_data["deadline"]
        if deadline <= timezone.now():
            raise forms.ValidationError(_("Choose a future deadline."))
        return deadline

    def clean(self):
        data = super().clean()
        contract, reports = data.get("contract"), data.get("reports")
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
    form = AssignmentForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        data = form.cleaned_data
        try:
            workflow.assign(request.user.pk, f"PATCH-{uuid4().hex.upper()}", data["contract"].pk,
                            [report.pk for report in data["reports"]], data["deadline"], data["instructions"])
        except DatabaseError as error:
            if getattr(error.__cause__, "sqlstate", None) not in {"P0001", "23505"}:
                raise
            form.add_error(None, _("Assignment changed. Check the contract and available reports."))
        else:
            return redirect("repairs:assignments")
    return render(request, "repairs/assignment_form.html", {"form": form},
                  status=400 if form.errors else 200)


def visible_tasks(user):
    tasks = RepairTask.objects.select_related("contract__contractor").prefetch_related(
        "repairtaskitem_set__report__catalog", "repairtaskitem_set__report__street",
        "repairtaskitem_set__report__district",
    ).order_by("-created_at")
    if user.is_contractor:
        tasks = tasks.filter(contract__contractor_id=user.contractor_id)
    elif not user.is_inspector:
        raise PermissionDenied
    return tasks


@login_required
@require_safe
def listing(request):
    return render(request, "repairs/assignments.html", {"tasks": visible_tasks(request.user)})


ACTION_LABELS = {
    "accepted": _("Accept task"), "postpone_requested": _("Request postponement"), "declined": _("Decline"),
    "revise": _("Revise assignment"), "cancel": _("Cancel assignment"),
}


def available_actions(user, task):
    awaiting = task.status in {"assigned", "postpone_requested"}
    if user.is_contractor:
        return ["accepted", "postpone_requested", "declined"] if awaiting else []
    if awaiting:
        return ["revise", "cancel"]
    return [] if task.status in {"approved", "declined", "cancelled"} else ["cancel"]


class ActionForm(forms.Form):
    version = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, action, task, data=None):
        super().__init__(data, initial={"version": task.updated_at.isoformat(), "deadline": task.deadline,
                                       "instructions": task.instructions})
        if action == "accepted":
            self.fields["team"] = forms.CharField(label=_("Team"), max_length=255)
        else:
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
    items = RepairTaskItem.objects.select_related("report__catalog", "report__street", "report__district").prefetch_related(
        Prefetch("taskinspection_set", queryset=TaskInspection.objects.order_by("submitted_at", "pk"))
    ).order_by("added_at", "pk")
    task = get_object_or_404(tasks.prefetch_related(None).prefetch_related(Prefetch("repairtaskitem_set", queryset=items)),
                             pk=task_id)
    actions = available_actions(request.user, task)
    action = request.POST.get("action") if posting else request.GET.get("action")
    form = None
    status = 200
    if action or posting:
        if action not in actions:
            raise PermissionDenied
        form = ActionForm(action, task, request.POST if posting else None)
        if posting and form.is_valid():
            values = form.cleaned_data
            if values["version"] != task.updated_at.isoformat():
                form.add_error(None, _("The assignment changed. Reopen it before submitting."))
                status = 409
            else:
                if action == "revise":
                    workflow.revise(request.user.pk, task.pk, values["deadline"], values["instructions"], values["reason"])
                elif action == "cancel":
                    workflow.cancel(request.user.pk, task.pk, values["reason"])
                else:
                    workflow.respond(request.user.pk, task.pk, action, values.get("reason", ""), values.get("team", ""))
                return redirect("repairs:assignment", task.pk)
        elif posting:
            status = 400
    return render(request, "repairs/assignment_detail.html", {
        "task": task, "actions": [(key, ACTION_LABELS[key]) for key in actions], "form": form,
        "action": action, "action_label": ACTION_LABELS.get(action),
    }, status=status)
