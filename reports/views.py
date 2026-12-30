import hashlib
import logging
import math

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Sum
from django.contrib.gis.geos import Point
from django.http import FileResponse, Http404, HttpResponseNotModified, JsonResponse
from django.views.decorators.cache import never_cache
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_safe
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from PATCH.errors import error_page
from PATCH.exports import (
    ExportColumn,
    ExportDocument,
    ExportSection,
    export_filename,
    export_response,
    generated_metadata,
    vat_breakdown,
)
from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import SPAM_STRIKE_LIMIT, User, UserRole
from damages.statistics import etag_matches
from reports import antispam, photo_quality
from reports.forms import DuplicateConfirmationForm, MAX_PHOTO_AGE_SECONDS, RegistryReviewForm, ReportSubmitForm
from registry import estimates, photos, workflow
from registry.geography import nearby_streets
from registry.models import AWAITING_REVIEW as REGISTRY_AWAITING_REVIEW
from registry.models import DamageDetection as RegistryDetection
from registry.models import PRIORITY_LABELS, TaskInspection, Zone, RoadReport as RegistryReport
from registry.templatetags.app_text import app_text, unit_text
from vision.pipeline import enqueue_vision_job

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
    submit_config = {
        "zonesUrl": reverse("damages:zones_geojson"),
        "geocodeUrl": reverse("reports:geocode"),
        "nearbyUrl": reverse("reports:nearby"),
        "maxPhotoAgeMs": MAX_PHOTO_AGE_SECONDS * 1000,
        "blocked": bool(block),
        "text": {
            "starting": _("Starting the camera…"),
            "insecure": _("The camera and location only work over a secure connection (HTTPS). Open PATCH through its https:// address."),
            "unsupported": _("This browser can't use the camera. Try a current version of Chrome, Safari, Firefox or Edge."),
            "cameraBlocked": _("Camera access is blocked. Allow the camera for this site in your browser settings, then reload the page."),
            "noCamera": _("No camera was found on this device."),
            "cameraBusy": _("The camera is being used by another app. Close it and reload the page."),
            "cameraFailed": _("The camera couldn't be started. Reload the page to try again."),
            "locating": _("Getting your location…"),
            "located": _("Location found (± {m} m)."),
            "photoLocated": _("Photo taken here (± {m} m)."),
            "waitingFix": _("Photo taken. Waiting for your location…"),
            "locationBlocked": _("Location access is blocked. Allow location for this site in your browser settings, then reload the page."),
            "locationFailed": _("Your location couldn't be found. Turn on location services, step outside if you can, and retake the photo."),
            "noPhoto": _("Take a photo of the damage with the camera."),
            "noLocation": _("Your location wasn't captured. Allow location access and take the photo again."),
            "tooOld": _("The photo is too old. Take a new photo and send the report right away."),
            "sending": _("Sending…"),
            "outside": _("Outside registered zones"),
            "choose": _("Choose a zone covering this location."),
            "chooseStreet": _("Choose the street where the damage is located."),
            "lookupFailed": _("Zone lookup failed. Please retry."),
            "catalog": _("Choose a damage type."),
            "zoneClosed": _("This zone is closed for new reports."),
            "zoneInside": _("You are in a registered zone: {zone}"),
            "zoneOutside": _("You are not in a registered zone. You can still send a report, but it might not be a priority or might not be approved."),
            "photoOutside": _("This place is not a registered zone. The report might not be a priority or might not be approved."),
            "nearbyTitle": _("Possible duplicate nearby"),
            "nearbyBody": _("There are already open reports close to this location. Check them before sending a duplicate."),
            "nearbyYours": _("Your report"),
            "nearbyView": _("View report"),
            "nearbyMeters": _("{m} m away"),
            "photoFailed": _("The photo couldn't be read. Please take it again."),
            "photoTooLarge": _("The photo file is too large (maximum 10 MB). Please take it again."),
            "photoProblem": {
                "too_small": _("The photo is too small. Take it with the camera on this page."),
                "too_dark": _("The photo is too dark. Make sure nothing covers the camera and there is enough light, then take it again."),
                "too_bright": _("The photo is almost white. Don't point the camera at the sun or a bright light, then take it again."),
                "blank": _("The photo looks blank, with no detail. Point the camera at the road damage and take it again."),
                "blurry": _("The photo is too blurry. Hold the phone still for a moment and take it again."),
            },
        },
    }
    context = {
        "form": form,
        # Not "block": inside {% block %} tags Django already uses that name.
        "report_block": block,
        "quota": quota,
        "block_message": _block_message(block, quota),
        "unverified_notice": not request.user.email_verified and not antispam.is_exempt(request.user),
        "limits": {"hour": antispam.HOURLY_LIMIT, "day": antispam.DAILY_LIMIT},
        "photo_quality": photo_quality.client_thresholds(),
        "submit_config": submit_config,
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
            if settings.PATCH_VISION_ENABLED:
                enqueue_vision_job(report)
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
    reports = registry_reports().filter(user=request.user)
    return render(request, "reports/list.html", {
        "title": _("My reports"),
        "registry_reports": paginate(request, reports),
    })


def registry_reports():
    return RegistryReport.objects.select_related("catalog", "zone", "street", "parent_report").order_by("-created_at", "pk")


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
    findings_qs = RegistryDetection.objects.filter(
        Q(report=report) | Q(report__source_report=report)
    ).select_related("catalog", "report").prefetch_related("boqitem_set").order_by("created_at", "pk")
    confirmed_total = findings_qs.filter(is_selected=True).aggregate(
        total=Sum("estimated_repair_cost", default=0)
    )["total"]
    can_estimate = can_review and not report.source_report_id and (report.awaiting_review or report.status == "verified")
    can_confirm_secondary = can_review and not report.source_report_id and report.status not in {"rejected", "merged_duplicate"}
    has_selected_finding = findings_qs.filter(is_selected=True, report_id=report.pk).exists()
    findings_page = paginate(request, findings_qs, parameter="estimates_page")
    for item in findings_page:
        is_secondary = item.catalog_id != report.catalog_id or has_selected_finding
        item.can_confirm = not (item.is_selected and item.is_confirmed_by_human) and (
            can_confirm_secondary if is_secondary else can_estimate
        )
    return render(request, "reports/registry_detail.html",
                  {"report": report, "form": form, "history": paginate(request, history), "candidates": candidates,
                   "findings": findings_page,
                   "confirmed_total": confirmed_total, "manual_threshold": estimates.MANUAL_THRESHOLD,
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
def moderation_queue(request):
    waiting = registry_reports().select_related("user").filter(status__in=REGISTRY_AWAITING_REVIEW)
    return render(
        request,
        "reports/moderate.html",
        {"registry_reports": paginate(request, waiting)},
    )


def _estimate_source_label(item):
    labels = {
        "measured_patch_v1": _("Measured asphalt repair"),
        "custom_price_v1": _("Custom catalog price"),
        "catalog_rate_v1": _("Base catalog price"),
        "manual_rate_v1": _("Manual unit rate"),
        "boq_builder_v1": _("Price list BOQ"),
        "ruse_demo_v1": _("Prepared demo result"),
    }
    return str(labels.get(item.analysis_source, _("Analysis")))


def _estimate_measurements(item):
    parts = []
    if item.estimated_area_sqm:
        parts.append(f"{item.estimated_area_sqm} m²")
    if item.estimated_depth_cm:
        parts.append(f"{item.estimated_depth_cm} cm")
    if item.estimated_length_m:
        parts.append(f"{item.estimated_length_m} m")
    if item.catalog.unit_of_measure == "бр." and item.detected_items_count:
        parts.append(f"{item.detected_items_count} {item.catalog.unit}")
    return " · ".join(parts)


@never_cache
@require_safe
@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def registry_estimate_export(request, report_id):
    from decimal import Decimal

    report = get_object_or_404(registry_reports(), pk=report_id)
    findings = list(
        RegistryDetection.objects.filter(Q(report=report) | Q(report__source_report=report))
        .select_related("catalog", "report")
        .prefetch_related("boqitem_set")
        .order_by("created_at", "pk")
    )
    line_types = {
        "material": _("Material"),
        "labor": _("Labor"),
        "machinery": _("Machinery"),
    }
    street_label = f"{report.street.street_type} {report.street.name_bg}" if report.street else ""
    metadata = [
        *generated_metadata(request),
        (str(_("Report ID")), str(report.pk)),
        (str(_("Damages")), report.catalog.name),
        (str(_("Zone")), str(report.zone_label)),
    ]
    if street_label:
        metadata.append((str(_("Street")), street_label))
    if report.geom:
        metadata.append((str(_("Coordinates")), f"{report.geom.y:.6f}, {report.geom.x:.6f}"))
    metadata.extend([
        (str(_("Status")), str(report.status_label)),
        (str(_("Priority")), str(PRIORITY_LABELS[report.official_priority])),
        (str(_("Submitted")), report.created_at),
        (str(_("Currency")), "EUR"),
    ])

    boq_columns = [
        ExportColumn("№", kind="int", width=0.5),
        ExportColumn(str(_("Item")), width=3.2),
        ExportColumn(str(_("Line type")), width=1.1),
        ExportColumn(str(_("Quantity")), kind="decimal", width=0.9),
        ExportColumn(str(_("Unit")), width=0.7),
        ExportColumn(str(_("Unit rate (EUR)")), kind="money", width=1.2),
        ExportColumn(str(_("Amount (EUR)")), kind="money", width=1.2),
    ]

    sections = []
    confirmed_subtotal = Decimal("0.00")
    for idx, item in enumerate(findings, start=1):
        lines = sorted(item.boqitem_set.all(), key=lambda line: (line.created_at, str(line.pk)))
        rows = [
            [
                line_num,
                app_text(line.material_or_service),
                str(line_types.get(line.item_type, line.item_type)),
                line.quantity,
                unit_text(line.unit),
                line.unit_rate,
                line.total_line_cost,
            ]
            for line_num, line in enumerate(lines, start=1)
        ]
        sub, vat, total = vat_breakdown(item.estimated_repair_cost)
        if item.is_selected:
            confirmed_subtotal += sub
        status_note = str(_("Confirmed")) if (item.is_selected and item.is_confirmed_by_human) else str(_("Pending manual review"))
        title_parts = [f"{idx}. {item.catalog.name}", status_note, _estimate_source_label(item)]
        measures = _estimate_measurements(item)
        if measures:
            title_parts.append(measures)
        sections.append(
            ExportSection(
                title=" · ".join(title_parts),
                columns=boq_columns,
                rows=rows,
                summary_rows=[
                    (str(_("Subtotal (excl. VAT)")), sub, "money"),
                    (f"{_('VAT')} (20%)", vat, "money"),
                    (str(_("Total (incl. VAT)")), total, "money"),
                ],
                empty_message=str(_("No BOQ lines recorded.")),
            )
        )

    if len(findings) > 1:
        sub, vat, total = vat_breakdown(confirmed_subtotal)
        sections.append(
            ExportSection(
                title=str(_("Confirmed total")),
                columns=[
                    ExportColumn(str(_("Item")), width=3.5),
                    ExportColumn(str(_("Amount (EUR)")), kind="money", width=1.6),
                ],
                rows=[
                    [str(_("Subtotal (excl. VAT)")), sub],
                    [f"{_('VAT')} (20%)", vat],
                ],
                totals=[str(_("Total (incl. VAT)")), total],
            )
        )

    if not sections:
        sections.append(
            ExportSection(
                title=str(_("Bill of Quantities (BOQ)")),
                columns=boq_columns,
                rows=[],
                empty_message=str(_("No cost estimates recorded yet.")),
            )
        )

    subtitle = " · ".join(part for part in [str(report.zone_label), street_label, report.catalog.name] if part)
    doc = ExportDocument(
        filename=export_filename("patch-kss", str(report.pk)[:8]),
        title=str(_("Bill of Quantities (BOQ)")),
        subtitle=subtitle,
        metadata=metadata,
        sections=sections,
        landscape=False,
        csv_flat=False,
    )
    return export_response(request, doc)
