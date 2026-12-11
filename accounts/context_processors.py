from django.db import DatabaseError
from django.db.models import CharField
from django.db.models.functions import Cast

from accounts.models import User
from registry.models import AWAITING_REVIEW as REGISTRY_AWAITING_REVIEW
from registry.models import Notification, RoadReport as RegistryReport
from reports.models import AWAITING_REVIEW, RoadReport


def unread_notifications(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {}
    try:
        count = Notification.objects.filter(recipient_user=user, is_read=False).count()
    except DatabaseError:
        # The same header is rendered on error pages.
        return {}
    return {"unread_notification_count": count}


def reports_waiting(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and user.can_moderate):
        return {}
    try:
        registry_count = RegistryReport.objects.filter(status__in=REGISTRY_AWAITING_REVIEW).count()
        prototype_count = RoadReport.objects.filter(status__in=AWAITING_REVIEW, is_spam=False).count()
    except DatabaseError:
        return {}
    return {"reports_waiting": registry_count + prototype_count}


def pending_role_requests(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and user.is_admin_role):
        return {}
    try:
        count = User.objects.exclude(requested_role="").exclude(requested_role=Cast("role", CharField())).count()
    except Exception:
        # Never let the nav badge break a page, least of all the error page itself.
        return {}
    return {"pending_role_requests": count}
