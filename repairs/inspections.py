import logging

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from PATCH.errors import error_page
from registry import photos, workflow
from registry.models import RepairTask, TaskInspection
from reports.photo_quality import validate_photo

logger = logging.getLogger(__name__)


class VisitForm(forms.Form):
    decision = forms.ChoiceField(label=_("Inspection visit"), widget=forms.RadioSelect,
                                 choices=[("accept", _("Accept visit")), ("decline", _("Decline visit"))])
    notes = forms.CharField(label=_("Note"), required=False, max_length=2000, widget=forms.Textarea)

    def clean(self):
        data = super().clean()
        if data.get("decision") in {"decline", "rework"} and not data.get("notes"):
            self.add_error("notes", _("Enter a reason."))
        return data


class VerdictForm(VisitForm):
    decision = forms.ChoiceField(label=_("Inspection result"), widget=forms.RadioSelect,
                                 choices=[("approve", _("Inspection passed")), ("rework", _("Rework required"))])
    photo = forms.ImageField(label=_("Control photo"), validators=[validate_photo])


def _can_review(attempt, verdict):
    return (
        attempt.item.active
        and attempt.is_positive_evaluation is None
        and attempt.inspection_accepted is (True if verdict else None)
    )


@login_required
@require_http_methods(["GET", "POST"])
def review(request, task_id, attempt_id, verdict=False):
    if not request.user.is_inspector:
        raise PermissionDenied
    posting = request.method == "POST"
    task = get_object_or_404(RepairTask.objects.all(), pk=task_id)
    attempt = get_object_or_404(TaskInspection.objects.select_related("item__report__catalog"),
                                pk=attempt_id, item__task=task)
    if not _can_review(attempt, verdict):
        return error_page(request, None, _("The assignment changed. Reopen it before submitting."),
                          task.name, status=409)
    cls = VerdictForm if verdict else VisitForm
    form = cls(request.POST if posting else None, request.FILES if posting else None)
    if not posting or not form.is_valid():
        return render(request, "repairs/inspection_form.html", {"task": task, "attempt": attempt, "form": form},
                      status=400 if posting else 200)

    values = form.cleaned_data
    url = None
    committed = False
    response = None
    try:
        if verdict:
            try:
                url = photos.save(values["photo"])
            except Exception:
                logger.exception("Could not upload inspection photo %s", attempt_id)
                return error_page(request, None, _("Photo unavailable"), _("Please try again."), status=503)

        try:
            with transaction.atomic():
                task = get_object_or_404(RepairTask.objects.select_for_update(), pk=task_id)
                attempt = get_object_or_404(
                    TaskInspection.objects.select_for_update(of=("self",)).select_related("item__report__catalog"),
                    pk=attempt_id, item__task=task,
                )
                if not _can_review(attempt, verdict):
                    response = error_page(request, None, _("The assignment changed. Reopen it before submitting."),
                                          task.name, status=409)
                else:
                    workflow.inspect(request.user.pk, attempt.pk, accept_visit=values["decision"] != "decline",
                                     positive=values["decision"] == "approve" if verdict else None,
                                     photo=url, notes=values["notes"])
                    committed = True
        except Http404:
            raise
        except PermissionError:
            raise PermissionDenied
        except ValueError:
            return error_page(request, None, _("The assignment changed. Reopen it before submitting."),
                              task.name, status=409)
        except DatabaseError as error:
            if workflow.pg_sqlstate(error) in workflow.CONFLICT_SQLSTATES:
                return error_page(request, None, _("The assignment changed. Reopen it before submitting."),
                                  task.name, status=409)
            logger.exception("Could not save inspection %s", attempt_id)
            return error_page(request, None, _("Something went wrong on our side"), _("Please try again."), status=503)
        except Exception:
            logger.exception("Could not save inspection %s", attempt_id)
            return error_page(request, None, _("Something went wrong on our side"), _("Please try again."), status=503)
    finally:
        if url and not committed:
            try:
                photos.delete(url)
            except Exception:
                logger.exception("Could not remove unreferenced inspection photo %s", url)

    if response is not None:
        return response
    return redirect("repairs:assignment", task.pk)
