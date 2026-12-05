from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST, require_safe

from registry.models import Notification, RepairTask, REPORT_STATUS_LABELS


@login_required
@require_safe
def inbox(request):
    notices = Notification.objects.filter(recipient_user=request.user).order_by("-created_at", "-pk")
    page = Paginator(notices, 30).get_page(request.GET.get("page"))
    labels = {**RepairTask.STATUS_LABELS, **REPORT_STATUS_LABELS, "visit_accepted": _("Visit accepted"),
              "visit_declined": _("Visit declined"), "inspection_passed": _("Inspection passed")}
    for notice in page:
        notice.description = labels.get(notice.message, notice.message)
    return render(request, "repairs/notifications.html", {"page": page})


@login_required
@require_POST
def mark_read(request, pk):
    notice = get_object_or_404(Notification, pk=pk, recipient_user=request.user)
    Notification.objects.filter(pk=notice.pk, is_read=False).update(is_read=True, read_at=timezone.now())
    return redirect("repairs:notifications")
