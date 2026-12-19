from django.db import DatabaseError, connection

from registry.models import AWAITING_REVIEW as REGISTRY_AWAITING_REVIEW
from reports.models import AWAITING_REVIEW


def _nav_counts(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {}
    cached = getattr(request, "_patch_nav_counts", None)
    if cached is not None:
        return cached
    selects = ["(SELECT count(*) FROM notifications WHERE recipient_user_id = %s AND is_read = false)"]
    params = [user.pk]
    keys = ["unread_notification_count"]
    if user.can_moderate:
        selects.append("(SELECT count(*) FROM road_reports WHERE status = ANY(%s::report_status[]))")
        params.append(list(REGISTRY_AWAITING_REVIEW))
        keys.append("_registry_waiting")
        selects.append("(SELECT count(*) FROM prototype_road_reports WHERE status = ANY(%s) AND is_spam = false)")
        params.append(list(AWAITING_REVIEW))
        keys.append("_prototype_waiting")
    if user.is_admin_role:
        selects.append("(SELECT count(*) FROM users WHERE requested_role <> '' AND requested_role <> role::text)")
        keys.append("pending_role_requests")
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {', '.join(selects)}", params)
            row = cursor.fetchone()
    except DatabaseError:
        # Never let the nav badge break a page, least of all the error page itself.
        return {}
    data = dict(zip(keys, row))
    result = {"unread_notification_count": data["unread_notification_count"]}
    if user.can_moderate:
        result["reports_waiting"] = data["_registry_waiting"] + data["_prototype_waiting"]
    if user.is_admin_role:
        result["pending_role_requests"] = data["pending_role_requests"]
    request._patch_nav_counts = result
    return result


def unread_notifications(request):
    counts = _nav_counts(request)
    if "unread_notification_count" not in counts:
        return {}
    return {"unread_notification_count": counts["unread_notification_count"]}


def reports_waiting(request):
    counts = _nav_counts(request)
    if "reports_waiting" not in counts:
        return {}
    return {"reports_waiting": counts["reports_waiting"]}


def pending_role_requests(request):
    counts = _nav_counts(request)
    if "pending_role_requests" not in counts:
        return {}
    return {"pending_role_requests": counts["pending_role_requests"]}
