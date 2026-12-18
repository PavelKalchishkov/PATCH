import logging

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from PATCH.errors import error_page
from registry import photos, workflow
from registry.models import RepairTask, TaskInspection
from reports.photo_quality import validate_photo
from reports.views import private_photo_response

logger = logging.getLogger(__name__)


class ProofForm(forms.Form):
    photo = forms.ImageField(label=_("Photo of the finished repair"), validators=[validate_photo])
    notes = forms.CharField(label=_("Note"), max_length=2000, widget=forms.Textarea(attrs={"rows": 3}))
    version = forms.CharField(widget=forms.HiddenInput)


@login_required
@require_http_methods(["GET", "POST"])
def submit(request, task_id, item_id):
    if not request.user.is_contractor or not request.user.contractor_id or not request.user.contractor.is_active:
        raise PermissionDenied
    posting = request.method == "POST"
    url = None
    try:
        with transaction.atomic():
            tasks = RepairTask.objects.filter(contract__contractor_id=request.user.contractor_id)
            if posting:
                tasks = tasks.select_for_update(of=("self",))
            task = get_object_or_404(tasks, pk=task_id)
            item = get_object_or_404(task.repairtaskitem_set.select_related("report__catalog"), pk=item_id)
            if not item.can_submit_proof:
                return error_page(request, None, _("The assignment changed. Reopen it before submitting."),
                                  task.name, status=409)
            version = item.report.updated_at.isoformat()
            form = ProofForm(request.POST if posting else None, request.FILES if posting else None,
                             initial={"version": version})
            if form.is_valid():
                if form.cleaned_data["version"] != version:
                    form.add_error(None, _("The assignment changed. Reopen it before submitting."))
                else:
                    url = photos.save(form.cleaned_data["photo"])
                    workflow.submit_proof(request.user.pk, item.pk, url, form.cleaned_data["notes"])
    except Http404:
        raise
    except Exception:
        logger.exception("Could not save proof for item %s", item_id)
        if url:
            try:
                photos.delete(url)
            except Exception:
                logger.exception("Could not remove unreferenced proof %s", url)
        return error_page(request, None, _("Photo unavailable"), _("Please try again."), status=503)
    if url:
        return redirect("repairs:assignment", task.pk)
    return render(request, "repairs/proof_form.html", {"item": item, "task": task, "form": form},
                  status=400 if posting else 200)


@login_required
@never_cache
@require_safe
def photo(request, attempt_id, control=False):
    attempts = TaskInspection.objects.all()
    if request.user.is_contractor:
        if not request.user.contractor_id or not request.user.contractor.is_active:
            raise PermissionDenied
        attempts = attempts.filter(item__task__contract__contractor_id=request.user.contractor_id)
    elif not (request.user.is_inspector or request.user.is_admin_role):
        raise PermissionDenied
    attempt = get_object_or_404(attempts, pk=attempt_id)
    url = attempt.inspection_image_url if control else attempt.contractor_proof_image_url
    if not url:
        raise Http404
    return private_photo_response(request, url)
