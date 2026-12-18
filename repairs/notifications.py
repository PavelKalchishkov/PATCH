from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST, require_safe

from PATCH.pagination import paginate
from registry.models import Notification, RepairTask, REPORT_STATUS_LABELS

SUBJECTS = {
    "report_status_changed": _("Report update"), "task_assigned": _("New repair task"),
    "task_updated": _("Task changed"), "task_cancelled": _("Task cancelled"),
    "contractor_explanation": _("Answer from the contractor"),
    "awaiting_inspection": _("Repair ready for inspection"),
    "inspection_approved": _("Inspection approved"), "inspection_rejected": _("Inspection rejected"),
}
def _target(notice):
    """The page a notification is about, if any."""
    back = "?from=notifications"  # that page then offers the way back
    if notice.related_task_id:
        url = reverse("repairs:assignment", args=[notice.related_task_id]) + back
        if notice.related_report_id:
            return f"{url}&report={notice.related_report_id}#report-{notice.related_report_id}"
        return url
    if notice.related_report_id:
        return reverse("reports:registry_detail", args=[notice.related_report_id]) + back
    return ""


@login_required
@require_safe
def inbox(request):
    mine = Notification.objects.filter(recipient_user=request.user)
    unread_only = request.GET.get("show") == "unread"
    notices = (mine.filter(is_read=False) if unread_only else mine).select_related(
        "sender_user", "related_task", "related_report__catalog", "related_report__zone",
        "related_report__street").prefetch_related(
        "related_task__repairtaskitem_set__report__catalog", "related_task__repairtaskitem_set__report__zone",
        "related_task__repairtaskitem_set__report__street").order_by("-created_at", "-pk")
    page = paginate(request, notices, per_page=30)
    labels = {**RepairTask.STATUS_LABELS, **REPORT_STATUS_LABELS, "visit_accepted": _("Visit accepted"),
              "visit_declined": _("Visit declined"), "inspection_passed": _("Inspection passed"),
              "assigned": _("Reserved"), "accepted": _("Work started"),
              "dates_requested": _("Date change requested"), "dates_approved": _("Date change approved"),
              "dates_rejected": _("Date change rejected")}
    for notice in page:
        notice.description = labels.get(notice.message, notice.message)
        notice.subject = SUBJECTS.get(notice.type, notice.title)
        notice.target = _target(notice)
    return render(request, "repairs/notifications.html", {
        "page": page, "unread_only": unread_only, "today": timezone.localdate(),
        "total": mine.count(), "unread": mine.filter(is_read=False).count()})


def _read(notices):
    notices.filter(is_read=False).update(is_read=True, read_at=timezone.now())


@login_required
@require_POST
def mark_read(request, pk):
    notice = get_object_or_404(Notification, pk=pk, recipient_user=request.user)
    _read(Notification.objects.filter(pk=notice.pk))
    # Opening an unread message marks it read and goes to what it is about.
    return redirect((request.POST.get("open") and _target(notice)) or "repairs:notifications")


@login_required
@require_POST
def mark_all_read(request):
    _read(Notification.objects.filter(recipient_user=request.user))
    return redirect("repairs:notifications")
