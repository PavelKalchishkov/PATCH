"""Spam protection for citizen reports: a rate limit, duplicate detection and spam strikes."""
import math
from dataclasses import dataclass
from datetime import timedelta

from django.db import connection
from django.db.models import F
from django.utils import timezone

from PATCH import ratelimit
from accounts.models import User, UserRole
from registry.models import RoadReport as RegistryRoadReport
from reports.models import ReportStatus, RoadReport, SubmissionLog

HOURLY_LIMIT = 15
DAILY_LIMIT = 50
IP_HOURLY_LIMIT = 30
IP_DAILY_LIMIT = 100
UNVERIFIED_TOTAL_LIMIT = 1
DUPLICATE_RADIUS_M = 10

client_ip = ratelimit.client_ip
# A confirmation must be close to the report it confirms; GPS drift gets a little slack.
CONFIRMATION_MAX_DISTANCE_M = 60
OPEN_STATUSES = (
    ReportStatus.SUBMITTED, ReportStatus.PROCESSING, ReportStatus.VERIFIED, ReportStatus.SCHEDULED_FOR_REPAIR,
)
REGISTRY_OPEN_STATUSES = (
    "submitted",
    "processing",
    "pending_manual_review",
    "verified",
    "assigned_to_task",
    "repaired_by_contractor",
    "awaiting_inspection",
)


# ---------- A. Rate limit ----------

@dataclass
class Quota:
    allowed: bool
    remaining_hour: int
    remaining_day: int
    next_allowed_at: object = None  # datetime when the next slot opens, if blocked


def is_exempt(user):
    return user.is_superuser or user.role in (UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)


def unverified_limit_reached(user) -> bool:
    if is_exempt(user) or user.email_verified:
        return False
    return (
        SubmissionLog.objects.filter(user=user).count() >= UNVERIFIED_TOTAL_LIMIT
        or RegistryRoadReport.objects.filter(user=user).count() >= UNVERIFIED_TOTAL_LIMIT
    )


def ip_quota_for(ip: str) -> Quota:
    hour = ratelimit.check_limit("report_ip_hour", ip, IP_HOURLY_LIMIT, 3600)
    day = ratelimit.check_limit("report_ip_day", ip, IP_DAILY_LIMIT, 86400)
    if hour.allowed and day.allowed:
        return Quota(True, hour.remaining, day.remaining)
    candidates = []
    if not hour.allowed:
        candidates.append(hour.reset_at)
    if not day.allowed:
        candidates.append(day.reset_at)
    return Quota(False, hour.remaining, day.remaining, max(candidates))


def record_ip_submission(ip: str) -> None:
    ratelimit.record_hit("report_ip_hour", ip, IP_HOURLY_LIMIT, 3600)
    ratelimit.record_hit("report_ip_day", ip, IP_DAILY_LIMIT, 86400)


def quota_for(user) -> Quota:
    if is_exempt(user):
        return Quota(True, HOURLY_LIMIT, DAILY_LIMIT)
    now = timezone.now()
    hour_start, day_start = now - timedelta(hours=1), now - timedelta(days=1)
    recent = list(SubmissionLog.objects.filter(user=user, created_at__gte=day_start).values_list("created_at", flat=True))
    in_hour = sorted(t for t in recent if t >= hour_start)
    in_day = sorted(recent)
    remaining_hour = max(0, HOURLY_LIMIT - len(in_hour))
    remaining_day = max(0, DAILY_LIMIT - len(in_day))
    if remaining_hour and remaining_day:
        return Quota(True, remaining_hour, remaining_day)
    # The next slot opens when the oldest submission in the full window ages out.
    candidates = []
    if not remaining_hour:
        candidates.append(in_hour[-HOURLY_LIMIT] + timedelta(hours=1))
    if not remaining_day:
        candidates.append(in_day[-DAILY_LIMIT] + timedelta(days=1))
    return Quota(False, remaining_hour, remaining_day, max(candidates))


def log_submission(user):
    SubmissionLog.objects.create(user=user)


# ---------- B. Duplicates ----------

def distance_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres."""
    lat1, lng1, lat2, lng2 = map(math.radians, map(float, (lat1, lng1, lat2, lng2)))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def nearby_open_reports(lat, lng, radius_m=DUPLICATE_RADIUS_M, *, limit=5):
    """Open, non-spam registry reports within radius_m, nearest first, as (report, distance) pairs."""
    try:
        lat, lng, radius_m = float(lat), float(lng), float(radius_m)
    except (TypeError, ValueError):
        return []
    if (
        not (math.isfinite(lat) and math.isfinite(lng) and math.isfinite(radius_m))
        or not (-90 <= lat <= 90 and -180 <= lng <= 180)
        or radius_m <= 0
    ):
        return []
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, ST_Distance(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) AS metres
            FROM road_reports
            WHERE status = ANY(%s::report_status[])
              AND NOT is_spam
              AND ST_DWithin(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
            ORDER BY metres, id
            LIMIT %s
            """,
            [lng, lat, list(REGISTRY_OPEN_STATUSES), lng, lat, radius_m, limit],
        )
        rows = cursor.fetchall()
    if not rows:
        return []
    reports = RegistryRoadReport.objects.select_related("catalog", "zone", "street").in_bulk(
        [pk for pk, _ in rows]
    )
    return [(reports[pk], float(metres)) for pk, metres in rows if pk in reports]


# ---------- C. Spam strikes ----------

def update_spam_strike(report, was_spam):
    """Give or take back a strike when an inspector marks or unmarks a report as spam."""
    if not report.user_id or was_spam == report.is_spam:
        return
    if report.is_spam:
        User.objects.filter(pk=report.user_id).update(spam_strikes=F("spam_strikes") + 1)
    else:
        User.objects.filter(pk=report.user_id, spam_strikes__gt=0).update(spam_strikes=F("spam_strikes") - 1)
