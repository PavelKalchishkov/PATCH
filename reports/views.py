import hashlib
import logging
import math

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.contrib.gis.geos import Point
from django.http import FileResponse, Http404, HttpResponseForbidden, HttpResponseNotModified, JsonResponse
from django.views.decorators.cache import never_cache
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from PATCH.errors import error_page
from accounts.mixins import role_required
from accounts.models import SPAM_STRIKE_LIMIT, User, UserRole
from damages.statistics import etag_matches
from reports import antispam
from reports.forms import ConfirmationForm, DuplicateConfirmationForm, RegistryReviewForm, ReportSubmitForm
from registry import estimates, photos, workflow
from registry.geography import nearby_streets
from registry.models import AWAITING_REVIEW as REGISTRY_AWAITING_REVIEW
from registry.models import DamageDetection as RegistryDetection
from registry.models import TaskInspection
from registry.models import Zone, RoadReport as RegistryReport
from reports.models import AWAITING_REVIEW, ReportConfirmation, ReportStatus, ReportVote, RoadReport, VoteKind
from repairs.models import PhotoKind, RepairTask, TaskStatus
from repairs.services import reservable_reports
from reports.services import delete_report_completely, transition_report

logger = logging.getLogger(__name__)

def _unconfirmed_estimate(report):
    """An analysis proposed a cost for this damage and nobody has chosen one yet."""
    findings = report.damagedetection_set
    return (findings.filter(is_selected=False, boqitem__isnull=False).exists()
            and not findings.filter(is_selected=True).exists())


def _reporting_block(user, ip=None):
    """Why this user can't send a report right now ("banned", "unverified", "limit", "ip_limit" or None)."""
    if user.reporting_banned:
        return "banned", None
    if antispam.unverified_limit_reached(user):
        return "unverified", None
    quota = antispam.quota_for(user)
    if not quota.allowed:
        return "limit", quota
    if ip and not antispam.is_exempt(user):
        ip_quota = antispam.ip_quota_for(ip)
        if not ip_quota.allowed:
            return "ip_limit", ip_quota
    return None, quota


def _limit_message(quota):
    return _("You've reached the limit of %(hour)s reports an hour and %(day)s a day. "
             "You can send the next one at %(time)s.") % {
        "hour": antispam.HOURLY_LIMIT, "day": antispam.DAILY_LIMIT,
        "time": timezone.localtime(quota.next_allowed_at).strftime("%H:%M"),
    }


def _ip_limit_message(quota):
    return _("This network has reached the temporary limit of %(hour)s reports an hour and %(day)s a day. "
             "You can try again at %(time)s.") % {
        "hour": antispam.IP_HOURLY_LIMIT, "day": antispam.IP_DAILY_LIMIT,
        "time": timezone.localtime(quota.next_allowed_at).strftime("%H:%M"),
    }


def _unverified_message():
    return _("Unverified accounts can send only %(limit)s report. "
             "Confirm your email address from your profile to keep reporting.") % {
        "limit": antispam.UNVERIFIED_TOTAL_LIMIT,
    }


def _banned_message():
    return _("Your account can no longer send reports because %(limit)s of your reports were marked as spam. "
             "If you think this is a mistake, contact an administrator.") % {"limit": SPAM_STRIKE_LIMIT}


def _block_message(block, quota):
    if block == "banned":
        return _banned_message()
    if block == "unverified":
        return _unverified_message()
    if block == "ip_limit":
        return _ip_limit_message(quota)
    if block == "limit":
        return _limit_message(quota)
    return ""


def _block_status(block):
    return 429 if block in ("limit", "ip_limit") else 403


@login_required
def submit_report(request):
    if request.user.role == UserRole.CONTRACTOR:
        messages.info(request, _("Contractor accounts don't file damage reports. Pick up verified damage from Available work."))
        return redirect("repairs:available")
    if not request.user.is_citizen:
        return redirect("reports:moderation")
    ip = antispam.client_ip(request)
    block, quota = _reporting_block(request.user, ip=ip)
    form = ReportSubmitForm(request.POST or None, request.FILES or None)
    context = {
        "form": form,
        # Not "block": inside {% block %} tags Django already uses that name.
        "report_block": block,
        "quota": quota,
        "block_message": _block_message(block, quota),
        "unverified_notice": not request.user.email_verified and not antispam.is_exempt(request.user),
        "limits": {"hour": antispam.HOURLY_LIMIT, "day": antispam.DAILY_LIMIT},
    }
    if request.method != "POST":
        return render(request, "reports/submit.html", context)
    if block:
        return render(request, "reports/submit.html", {**context, "problems": [context["block_message"]]},
                      status=_block_status(block))
    if not form.is_valid():
        # One line per problem; the location fields share a single message.
        problems = list(dict.fromkeys(str(e) for errors in form.errors.values() for e in errors))
        return render(request, "reports/submit.html", {**context, "problems": problems}, status=400)
    data = form.cleaned_data
    url = None
    try:
        with transaction.atomic():
            actor = User.objects.select_for_update().get(pk=request.user.pk)
            block, quota = _reporting_block(actor, ip=ip)
            if block:
                context.update(report_block=block, quota=quota, block_message=_block_message(block, quota))
                return render(request, "reports/submit.html", {**context, "problems": [context["block_message"]]},
                              status=_block_status(block))
            url = photos.save(data["original_image"])
            report = workflow.submit(actor.pk, data["catalog"].pk, data["point"], url,
                                     data["description"], zone_id=data["zone"], street_id=data["street"], device_metadata={
                                         "source": "camera", "captured_at_ms": data["captured_at"],
                                         "location_accuracy_m": round(data["location_accuracy"], 1),
                                     })
            antispam.log_submission(actor)
    except Exception:
        logger.exception("Saving a registry report failed")
        if url:
            try:
                photos.delete(url)
            except Exception:
                logger.exception("Removing unreferenced original failed: %s", url)
        return error_page(request, None, _("Your report wasn't submitted"),
                          _("Please try again."), status=503, retry_url=reverse("reports:submit"))
    if not antispam.is_exempt(actor):
        try:
            antispam.record_ip_submission(ip)
        except Exception:
            logger.warning("Failed to record IP submission rate limit", exc_info=True)
    return redirect("reports:registry_detail", report_id=report.pk)


@login_required
@require_GET
def nearby_reports(request):
    """Open registry reports close to a photo's location, so citizens see potential duplicates."""
    try:
        lat, lng = float(request.GET["lat"]), float(request.GET["lng"])
    except (KeyError, ValueError):
        return JsonResponse({"error": "lat and lng are required"}, status=400)
    if not (math.isfinite(lat) and math.isfinite(lng)) or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return JsonResponse({"error": "coordinates out of range"}, status=400)
    results = []
    for report, distance in antispam.nearby_open_reports(lat, lng, limit=3):
        is_public = not report.awaiting_review
        is_owner = report.user_id == request.user.id
        can_open_private = is_owner or request.user.can_moderate
        if is_public:
            url = reverse("damages:public_report", args=[report.pk])
            image = f"{reverse('damages:public_photo', args=[report.pk])}?size=thumb"
            status_label = str(report.public_status[1])
        elif can_open_private:
            url = reverse("reports:registry_detail", args=[report.pk])
            image = f"{reverse('reports:original', args=[report.pk])}?size=thumb"
            status_label = str(_("Awaiting review"))
        else:
            url = ""
            image = ""
            status_label = str(_("Awaiting review"))
        results.append({
            "id": str(report.pk),
            "title": f"{report.street.street_type} {report.street.name_bg}" if report.street_id else str(report.zone_label),
            "damage": str(report.catalog.name),
            "status": report.status,
            "status_label": status_label,
            "distance_m": round(distance),
            "image": image,
            "url": url,
            "mine": is_owner,
        })
    return JsonResponse({"reports": results})


@login_required
def confirm_report(request, report_id):
    """Add the citizen's photo to an existing report rather than filing a duplicate."""
    report = get_object_or_404(RoadReport, pk=report_id)
    if request.method != "POST":
        return redirect("reports:detail", report_id=report.id)
    ip = antispam.client_ip(request)
    block, quota = _reporting_block(request.user, ip=ip)
    form = ConfirmationForm(request.POST, request.FILES)
    problem = None
    if request.user.role == UserRole.CONTRACTOR:
        problem = _("Contractor accounts don't file damage reports. Pick up verified damage from Available work.")
    elif block:
        problem = _block_message(block, quota)
    elif report.user_id == request.user.id:
        problem = _("You already reported this problem.")
    elif report.status not in antispam.OPEN_STATUSES or report.is_spam:
        problem = _("This report is already closed, so it can't take more photos.")
    elif ReportConfirmation.objects.filter(report=report, user=request.user).exists():
        problem = _("You've already added a photo to this report.")
    elif not form.is_valid():
        problem = next(str(e) for errors in form.errors.values() for e in errors)
    elif antispam.distance_m(form.cleaned_data["latitude"], form.cleaned_data["longitude"],
                             report.latitude, report.longitude) > antispam.CONFIRMATION_MAX_DISTANCE_M:
        problem = _("Your photo was taken too far from this report to confirm it.")
    if problem:
        messages.error(request, problem)
        return redirect("reports:submit")

    with transaction.atomic():
        ReportConfirmation.objects.create(
            report=report,
            user=request.user,
            photo=form.cleaned_data["photo"],
            latitude=form.cleaned_data["latitude"],
            longitude=form.cleaned_data["longitude"],
            location_accuracy_m=round(form.cleaned_data["location_accuracy"], 1),
        )
        antispam.log_submission(request.user)
    messages.success(request, _("Thank you. Your photo was added to the existing report, "
                                "which helps inspectors prioritise it."))
    return redirect("reports:detail", report_id=report.id)


@login_required
def vote(request, report_id, kind):
    """Mark a report accurate or flag it as spam; the same click again takes the vote back."""
    report = get_object_or_404(RoadReport, pk=report_id)
    if request.method != "POST" or kind not in VoteKind.values:
        return redirect("reports:detail", report_id=report.id)
    if not report.can_vote(request.user):
        messages.error(request, _("You can't vote on this report."))
        return redirect("reports:detail", report_id=report.id)
    existing = ReportVote.objects.filter(report=report, user=request.user).first()
    if existing and existing.kind == kind:
        existing.delete()
        messages.info(request, _("Your vote was removed."))
    else:
        ReportVote.objects.update_or_create(report=report, user=request.user, defaults={"kind": kind})
        if kind == VoteKind.SPAM:
            messages.success(request, _("Thank you. Inspectors will see that you flagged this report as spam."))
        else:
            messages.success(request, _("Thank you for confirming this report is accurate."))
    return redirect(f"{reverse('reports:detail', args=[report.id])}#votes")


@login_required
@require_GET
def geocode(request):
    """Return covering zones and their streets within 30 metres of the photo."""
    try:
        lat, lng = float(request.GET["lat"]), float(request.GET["lng"])
    except (KeyError, ValueError):
        return JsonResponse({"error": "lat and lng are required"}, status=400)
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return JsonResponse({"error": "coordinates out of range"}, status=400)
    point = Point(lng, lat, srid=4326)
    covering = Zone.objects.filter(is_active=True, boundary_geom__covers=point)
    zones = list(covering.filter(is_closed=False).order_by("name_bg").values("id", "name_bg"))
    streets = nearby_streets(point, [d["id"] for d in zones])
    return JsonResponse({"zones": zones, "closed": not zones and covering.exists(), "streets": list(streets.values(
        "id", "zone_id", "street_type", "name_bg"
    ))})


@login_required
def my_reports(request):
    qs = RoadReport.objects.filter(user=request.user)
    return render(request, "reports/list.html", {"reports": qs, "title": _("My reports"),
                                                "registry_reports": registry_reports().filter(user=request.user)})


def registry_reports():
    return RegistryReport.objects.select_related("catalog", "zone", "street", "parent_report").order_by("-created_at")


def private_report(request, report_id):
    queryset = registry_reports()
    if not request.user.can_moderate:
        queryset = queryset.filter(user=request.user)
    return get_object_or_404(queryset, pk=report_id)


@login_required
@never_cache
def registry_detail(request, report_id, *, verify_only=False):
    report = private_report(request, report_id)
    can_review = request.user.can_moderate
    form = None
    if request.method == "POST":
        if not can_review:
            raise PermissionDenied
        with transaction.atomic():
            report = RegistryReport.objects.select_for_update().get(pk=report.pk)
            data = request.POST
            if verify_only:
                data = {"status": "verified", "reason": request.POST.get("reason", "")}
            form = RegistryReviewForm(data, report=report, user=request.user)
            if form.is_valid() and form.cleaned_data["status"] == "verified" and _unconfirmed_estimate(report):
                form.add_error("status", _("Confirm the damage estimate below."))
            if form.is_valid():
                data = form.cleaned_data
                if data["priority"]:
                    workflow.prioritize(request.user.pk, report.pk, data["priority"], data["reason"])
                if data["status"]:
                    workflow.moderate(
                        request.user.pk,
                        report.pk,
                        data["status"],
                        data["reason"],
                        is_spam=data.get("is_spam", False),
                    )
                return redirect("reports:registry_detail", report_id=report.pk)
    elif can_review and (report.awaiting_review or (
        request.user.is_inspector and report.status not in {"rejected", "merged_duplicate", "repaired"}
    )):
        form = RegistryReviewForm(report=report, user=request.user)
    history = report.reporthistory_set.select_related("changed_by_user").order_by("-created_at", "-pk")
    candidates = []
    if can_review and (report.awaiting_review or report.status == "verified"):
        distances = workflow.nearby(report.pk)
        matches = registry_reports().in_bulk([pk for pk, _ in distances])
        candidates = [(matches[pk], distance) for pk, distance in distances if pk in matches]
    findings = list(RegistryDetection.objects.filter(
        Q(report=report) | Q(report__source_report=report)
    ).select_related("catalog", "report").prefetch_related("boqitem_set").order_by("created_at", "pk"))
    confirmed_total = sum(item.estimated_repair_cost for item in findings if item.is_selected)
    can_estimate = can_review and not report.source_report_id and (report.awaiting_review or report.status == "verified")
    can_confirm_secondary = can_review and not report.source_report_id and report.status not in {"rejected", "merged_duplicate"}
    has_selected_finding = any(item.is_selected and item.report_id == report.pk for item in findings)
    for item in findings:
        is_secondary = item.catalog_id != report.catalog_id or has_selected_finding
        item.can_confirm = not (item.is_selected and item.is_confirmed_by_human) and (
            can_confirm_secondary if is_secondary else can_estimate
        )
    return render(request, "reports/registry_detail.html",
                  {"report": report, "form": form, "history": history, "candidates": candidates,
                   "findings": findings, "confirmed_total": confirmed_total, "manual_threshold": estimates.MANUAL_THRESHOLD,
                   "show_demo_analysis": settings.DEBUG,
                   "can_estimate": can_estimate},
                  status=400 if request.method == "POST" else 200)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def decide_report(request, report_id):
    """The Approve and Reject buttons on the map and on the report page."""
    if not request.user.can_moderate:
        raise PermissionDenied
    action = request.POST.get("action")
    reason = request.POST.get("reason", "").strip()[:2000]
    is_spam = bool(request.POST.get("is_spam"))
    page = redirect("damages:public_report", report_id=report_id)
    with transaction.atomic():
        report = get_object_or_404(RegistryReport.objects.select_for_update(), pk=report_id)
        if action not in ("approve", "reject") or not report.awaiting_review:
            messages.error(request, _("This report has already been reviewed."))
            return redirect("reports:moderation")
        if action == "approve" and is_spam:
            messages.error(request, _("A report cannot be approved and marked as spam at the same time."))
            return page
        if action == "reject" and not reason:
            messages.error(request, _("Write why you are rejecting the report."))
            return page
        if action == "approve" and _unconfirmed_estimate(report):
            messages.error(request, _("Confirm the damage estimate below."))
            return redirect("reports:registry_detail", report_id=report_id)
        if action == "approve":
            workflow.moderate(request.user.pk, report.pk, "verified", reason or _("Approved after review"))
            messages.success(request, _("Report approved. It is now public."))
        else:
            workflow.moderate(request.user.pk, report.pk, "rejected", reason, is_spam=is_spam)
            messages.success(
                request,
                _("Report rejected and marked as spam.") if is_spam else _("Report rejected."),
            )
    return redirect("reports:moderation")


def _approved_inspection(report):
    return (
        TaskInspection.objects.filter(
            item__report=report,
            inspection_accepted=True,
            is_positive_evaluation=True,
        )
        .exclude(inspection_image_url__isnull=True)
        .exclude(inspection_image_url="")
        .select_related("item__task__contract__contractor")
        .order_by("-inspected_at", "-pk")
        .first()
    )


@require_GET
def registry_before_after(request, report_id):
    report = get_object_or_404(
        RegistryReport.objects.select_related("catalog", "zone", "street"),
        pk=report_id,
    )
    if report.is_spam:
        raise Http404
    if report.status != "repaired":
        if report.status in {"verified", "assigned_to_task", "repaired_by_contractor", "awaiting_inspection"}:
            return redirect("damages:public_report", report_id=report.pk)
        raise Http404
    inspection = _approved_inspection(report)
    repaired_on = (
        inspection.inspected_at
        if inspection
        else report.reporthistory_set.filter(new_status="repaired")
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    cost = RegistryDetection.objects.filter(report=report, is_selected=True).aggregate(
        total=Sum("estimated_repair_cost")
    )["total"]
    return render(
        request,
        "reports/registry_before_after.html",
        {
            "report": report,
            "inspection": inspection,
            "repaired_on": repaired_on,
            "cost": cost,
            "has_before_photo": bool(report.annotated_image_url),
            "has_after_photo": bool(inspection),
            "can_manage": request.user.is_authenticated and (request.user.can_moderate or report.user_id == request.user.pk),
        },
    )


@require_GET
def registry_before_photo(request, report_id):
    report = get_object_or_404(RegistryReport, pk=report_id, status="repaired", is_spam=False)
    if not report.annotated_image_url:
        raise Http404
    return private_photo_response(
        request,
        report.annotated_image_url,
        public=True,
        thumb=request.GET.get("size") == "thumb",
    )


@require_GET
def registry_after_photo(request, report_id):
    report = get_object_or_404(RegistryReport, pk=report_id, status="repaired", is_spam=False)
    inspection = _approved_inspection(report)
    if not inspection:
        raise Http404
    return private_photo_response(
        request,
        inspection.inspection_image_url,
        public=True,
        thumb=request.GET.get("size") == "thumb",
    )


@role_required(UserRole.ADMIN)
@require_POST
def registry_admin_delete(request, report_id):
    report = get_object_or_404(
        RegistryReport.objects.select_related("catalog", "zone", "street"),
        pk=report_id,
    )
    reason = (request.POST.get("reason") or "").strip()[:500]
    if not reason:
        messages.error(request, _("Enter a reason for removing this report."))
        return redirect("reports:registry_detail", report_id=report.pk)
    title = f"{report.catalog.name} ({report.zone_label})"
    removable_urls = workflow.admin_delete_report(request.user.pk, report.pk, reason)
    for url in removable_urls:
        try:
            photos.delete(url)
        except Exception:
            logger.exception("Removing deleted report photo failed: %s", url)
    logger.warning("Registry report %s deleted by admin %s: %s", report_id, request.user.pk, reason)
    messages.success(
        request,
        _("The report \"%(title)s\" and everything attached to it were deleted.") % {"title": title},
    )
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("reports:moderation")


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def review_estimate(request, report_id, finding_id=None):
    if finding_id is None and not settings.DEBUG:
        raise Http404
    report = get_object_or_404(RegistryReport, pk=report_id)
    if not request.user.can_moderate:
        raise PermissionDenied
    try:
        if finding_id is None:
            estimates.prepare_demo(request.user.pk, report.pk)
        else:
            estimates.confirm_finding(request.user.pk, report.pk, finding_id)
    except ValueError as error:
        messages.error(request, str(error))
    return redirect("reports:registry_detail", report_id=report.pk)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def confirm_duplicate(request, report_id):
    report = get_object_or_404(RegistryReport, pk=report_id)
    if not request.user.can_moderate:
        raise PermissionDenied
    form = DuplicateConfirmationForm(request.POST)
    if form.is_valid():
        try:
            workflow.merge(request.user.pk, report.pk, form.cleaned_data["parent"], form.cleaned_data["reason"])
        except ValueError:
            messages.error(request, _("This pair of reports can no longer be linked."))
        else:
            messages.success(request, _("Duplicate confirmed."))
    else:
        messages.error(request, _("Select a report and enter a reason of up to 2000 characters."))
    return redirect("reports:registry_detail", report_id=report.pk)


@login_required
def original_photo(request, report_id):
    report = private_report(request, report_id)
    return private_photo_response(
        request, report.original_image_url, public=False, thumb=request.GET.get("size") == "thumb"
    )


def private_photo_response(request, url, *, public=False, thumb=False):
    variant = "thumb" if thumb else "orig"
    etag = f'"{hashlib.sha256(f"{variant}:{url}".encode("utf-8")).hexdigest()[:24]}"'
    cache_control = "public, max-age=86400" if public else "private, max-age=300"
    if etag_matches(request.headers.get("If-None-Match", ""), etag):
        response = HttpResponseNotModified()
        response["ETag"] = etag
        response["Cache-Control"] = cache_control
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        if not public:
            response["Vary"] = "Cookie"
        return response
    try:
        obj = photos.open_thumbnail(url) if thumb else photos.open_original(url)
    except ValueError:
        raise Http404
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            raise Http404 from error
        logger.exception("Could not retrieve report photo")
        return error_page(request, None, _("Photo unavailable"), _("Please try again."), status=503)
    except BotoCoreError:
        logger.exception("Could not reach photo storage")
        return error_page(request, None, _("Photo unavailable"), _("Please try again."), status=503)
    raw_type = (obj.get("ContentType") or "").split(";", 1)[0].strip().lower()
    if raw_type in photos.ALLOWED_SERVED_MIME_TYPES:
        content_type = raw_type
        disposition = "inline"
    else:
        logger.warning("Unexpected photo Content-Type %r for %s; serving as attachment", raw_type, url)
        content_type = "application/octet-stream"
        disposition = 'attachment; filename="photo.bin"'
    response = FileResponse(obj["Body"], content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = disposition
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    if raw_type in photos.ALLOWED_SERVED_MIME_TYPES:
        response["ETag"] = etag
        response["Cache-Control"] = cache_control
        if not public:
            response["Vary"] = "Cookie"
    else:
        response["Cache-Control"] = "private, no-store"
    return response


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def verify_registry_report(request, report_id):
    return registry_detail(request, report_id, verify_only=True)


def report_detail(request, report_id):
    report = get_object_or_404(
        RoadReport.objects.prefetch_related("detections__catalog", "detections__boq_items", "history"),
        pk=report_id,
    )
    is_public = report.status != ReportStatus.REJECTED and not report.is_spam
    is_owner = request.user.is_authenticated and report.user_id == request.user.id
    can_moderate = request.user.is_authenticated and request.user.can_moderate
    if not (is_public or is_owner or can_moderate):
        if not request.user.is_authenticated:
            return redirect("accounts:login")
        messages.error(request, _("You can only view your own reports."))
        return redirect("reports:mine")
    repair_task = RepairTask.objects.filter(report=report).select_related("assigned_to").first()
    can_reserve = (
        request.user.is_authenticated
        and request.user.role == UserRole.CONTRACTOR
        and reservable_reports().filter(pk=report.pk).exists()
    )
    awaiting_review = report.status in AWAITING_REVIEW
    vision_job = report.vision_jobs.order_by("-created_at").first()
    # The inspector's verify/reject decision, shown in place of the buttons once it has been made.
    decision = None
    if not awaiting_review:
        decision = (
            report.history.filter(new_status__in=(ReportStatus.VERIFIED, ReportStatus.REJECTED))
            .select_related("changed_by")
            .first()
        )
    return render(
        request,
        "reports/detail.html",
        {
            "report": report,
            "can_reserve": can_reserve,
            "repair_task": repair_task,
            "awaiting_review": awaiting_review,
            "decision": decision,
            "vision_job": vision_job,
            "can_vote": report.can_vote(request.user),
            "my_vote": (
                ReportVote.objects.filter(report=report, user=request.user).values_list("kind", flat=True).first()
                if request.user.is_authenticated else None
            ),
        },
    )


@login_required
def delete_report(request, report_id):
    report = get_object_or_404(RoadReport, pk=report_id, user=request.user)
    if request.method != "POST":
        return redirect("reports:detail", report_id=report.id)
    if not report.can_owner_delete:
        messages.error(request, _("This report is already in the repair workflow and can no longer be deleted."))
        return redirect("reports:detail", report_id=report.id)
    delete_report_completely(report)
    messages.success(request, _("Report deleted."))
    return redirect("reports:mine")


@role_required(UserRole.ADMIN)
def admin_delete_report(request, report_id):
    """Administrators can delete any report, whatever its status or who reviewed it."""
    report = get_object_or_404(RoadReport, pk=report_id)
    if request.method != "POST":
        return redirect("reports:detail", report_id=report.id)
    title = report.street_name or report.zone or _("Road report")
    delete_report_completely(report)
    messages.success(request, _("The report \"%(title)s\" and everything attached to it were deleted.") % {"title": title})
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("reports:moderation")


MODERATION_PAGE_SIZE = 50


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def moderation_queue(request):
    reports = RoadReport.objects.exclude(status=ReportStatus.REJECTED).select_related("user").order_by("-created_at", "pk")
    repairs = (
        RepairTask.objects.filter(status=TaskStatus.COMPLETED)
        .select_related("assigned_to", "team")
        .prefetch_related("damages__report")
        .order_by("updated_at", "pk")
    )
    waiting = (registry_reports().select_related("user")
               .filter(status__in=REGISTRY_AWAITING_REVIEW))
    tab = request.GET.get("tab")
    if tab not in ("damages", "repairs"):
        tab = "damages"
    page_num = request.GET.get("page")
    registry_page = Paginator(waiting, MODERATION_PAGE_SIZE).get_page(page_num if tab == "damages" else 1)
    legacy_page = Paginator(reports, MODERATION_PAGE_SIZE).get_page(page_num if tab == "damages" else 1)
    repairs_page = Paginator(repairs, MODERATION_PAGE_SIZE).get_page(page_num if tab == "repairs" else 1)
    return render(
        request,
        "reports/moderate.html",
        {
            "tab": tab,
            "reports": legacy_page,
            "repairs": repairs_page,
            "repairs_count": repairs_page.paginator.count,
            "registry_reports": registry_page,
            "page": registry_page if tab == "damages" else repairs_page,
        },
    )


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def moderate_report(request, report_id):
    report = get_object_or_404(RoadReport, pk=report_id)
    if request.method != "POST":
        return redirect("reports:detail", report_id=report.id)

    action = request.POST.get("action")
    if action in ("verify", "reject") and report.status not in AWAITING_REVIEW:
        messages.error(request, _("This report has already been reviewed."))
        return redirect("reports:detail", report_id=report.id)
    reason = request.POST.get("reason", "")
    was_spam = report.is_spam
    report.inspector_notes = request.POST.get("inspector_notes", report.inspector_notes)
    report.is_spam = bool(request.POST.get("is_spam"))
    report.is_duplicate = bool(request.POST.get("is_duplicate"))
    duplicate_of = request.POST.get("duplicate_of")
    if duplicate_of:
        report.duplicate_of_id = duplicate_of
    report.save()
    antispam.update_spam_strike(report, was_spam)

    if action == "verify":
        for detection in report.detections.all():
            detection.is_confirmed_by_human = True
            detection.save(update_fields=["is_confirmed_by_human"])
        transition_report(report, ReportStatus.VERIFIED, user=request.user, reason=reason or "Inspector verified")
        return redirect("reports:moderation_result", report_id=report.id)
    elif action == "reject":
        transition_report(report, ReportStatus.REJECTED, user=request.user, reason=reason or "Rejected after review")
        return redirect("reports:moderation_result", report_id=report.id)
    else:
        messages.info(request, _("Moderation flags saved."))
    return redirect("reports:detail", report_id=report.id)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def moderation_result(request, report_id):
    report = get_object_or_404(RoadReport.objects.prefetch_related("detections__catalog"), pk=report_id)
    if report.status not in (ReportStatus.VERIFIED, ReportStatus.REJECTED):
        return redirect("reports:detail", report_id=report.id)
    last_change = report.history.filter(new_status=report.status).select_related("changed_by").first()
    next_report = (
        RoadReport.objects.filter(status__in=AWAITING_REVIEW, is_spam=False)
        .exclude(pk=report.pk)
        .order_by("created_at")
        .first()
    )
    return render(
        request,
        "reports/moderation_result.html",
        {
            "report": report,
            "verified": report.status == ReportStatus.VERIFIED,
            "last_change": last_change,
            "next_report": next_report,
            "remaining": RoadReport.objects.filter(status__in=AWAITING_REVIEW, is_spam=False).count(),
        },
    )


def before_after(request, report_id):
    report = get_object_or_404(RoadReport.objects.prefetch_related("detections__catalog"), pk=report_id)
    if report.status != ReportStatus.REPAIRED or report.is_spam:
        return redirect("reports:detail", report_id=report.id)
    repairs = list(report.approved_repairs())
    photos = [p for task in repairs for p in task.photos.all()]
    # Prefer photos the contractor tagged "after"; otherwise the newest site photo.
    after_photo = next((p for p in photos if p.kind == PhotoKind.AFTER), None) or (photos[0] if photos else None)
    repaired_on = report.history.filter(new_status=ReportStatus.REPAIRED).first()
    # The annotated image has faces and plates blurred, so it is the one safe to show publicly.
    before_image = report.annotated_image or None
    return render(
        request,
        "reports/before_after.html",
        {
            "report": report,
            "repairs": repairs,
            "before_image": before_image,
            "after_photo": after_photo,
            "repaired_on": repaired_on,
        },
    )
