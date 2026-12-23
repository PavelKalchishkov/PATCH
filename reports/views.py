import logging

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.contrib.gis.geos import Point
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.views.decorators.cache import never_cache
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe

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
from reports import antispam
from reports.forms import ConfirmationForm, DuplicateConfirmationForm, RegistryReviewForm, ReportSubmitForm
from registry import estimates, photos, workflow
from registry.geography import nearby_streets
from registry.models import AWAITING_REVIEW as REGISTRY_AWAITING_REVIEW
from registry.models import DamageDetection as RegistryDetection
from registry.models import PRIORITY_LABELS, Zone, RoadReport as RegistryReport
from registry.templatetags.app_text import app_text, unit_text
from reports.models import AWAITING_REVIEW, ReportConfirmation, ReportStatus, ReportVote, RoadReport, VoteKind
from repairs.models import PhotoKind, RepairTask, TaskStatus
from repairs.services import reservable_reports
from reports.services import delete_report_completely, transition_report

logger = logging.getLogger(__name__)

def _unconfirmed_estimate(report):
    """An analysis proposed a cost for this damage and nobody has chosen one yet."""
    findings = report.damagedetection_set
    return (findings.filter(catalog_id=report.catalog_id, is_selected=False, boqitem__isnull=False).exists()
            and not findings.filter(is_selected=True).exists())


def _reporting_block(user):
    """Why this user can't send a report right now ("banned", "limit" or None), plus their quota."""
    if user.reporting_banned:
        return "banned", None
    quota = antispam.quota_for(user)
    if not quota.allowed:
        return "limit", quota
    return None, quota


def _limit_message(quota):
    return _("You've reached the limit of %(hour)s reports an hour and %(day)s a day. "
             "You can send the next one at %(time)s.") % {
        "hour": antispam.HOURLY_LIMIT, "day": antispam.DAILY_LIMIT,
        "time": timezone.localtime(quota.next_allowed_at).strftime("%H:%M"),
    }


def _banned_message():
    return _("Your account can no longer send reports because %(limit)s of your reports were marked as spam. "
             "If you think this is a mistake, contact an administrator.") % {"limit": SPAM_STRIKE_LIMIT}


@login_required
def submit_report(request):
    if request.user.role == UserRole.CONTRACTOR:
        messages.info(request, _("Contractor accounts don't file damage reports. Pick up verified damage from Available work."))
        return redirect("repairs:available")
    if not request.user.is_citizen:
        return redirect("reports:moderation")
    block, quota = _reporting_block(request.user)
    form = ReportSubmitForm(request.POST or None, request.FILES or None)
    context = {
        "form": form,
        # Not "block": inside {% block %} tags Django already uses that name.
        "report_block": block,
        "quota": quota,
        "block_message": _banned_message() if block == "banned" else (_limit_message(quota) if block else ""),
        "limits": {"hour": antispam.HOURLY_LIMIT, "day": antispam.DAILY_LIMIT},
    }
    if request.method != "POST":
        return render(request, "reports/submit.html", context)
    if block:
        return render(request, "reports/submit.html", {**context, "problems": [context["block_message"]]},
                      status=429 if block == "limit" else 403)
    if not form.is_valid():
        # One line per problem; the location fields share a single message.
        problems = list(dict.fromkeys(str(e) for errors in form.errors.values() for e in errors))
        return render(request, "reports/submit.html", {**context, "problems": problems}, status=400)
    data = form.cleaned_data
    url = None
    try:
        with transaction.atomic():
            actor = User.objects.select_for_update().get(pk=request.user.pk)
            block, quota = _reporting_block(actor)
            if block:
                context.update(report_block=block, quota=quota,
                               block_message=_banned_message() if block == "banned" else _limit_message(quota))
                return render(request, "reports/submit.html", context, status=403 if block == "banned" else 429)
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
    return redirect("reports:registry_detail", report_id=report.pk)


@login_required
@require_GET
def nearby_reports(request):
    """Open reports close to a photo's location, so the citizen can add to one instead of duplicating it."""
    try:
        lat, lng = float(request.GET["lat"]), float(request.GET["lng"])
    except (KeyError, ValueError):
        return JsonResponse({"error": "lat and lng are required"}, status=400)
    confirmed = set(ReportConfirmation.objects.filter(user=request.user).values_list("report_id", flat=True))
    results = [{
        "id": str(report.id),
        "title": report.street_name or report.zone or _("Road report"),
        "damages": report.damage_names,
        "status": report.status,
        "status_label": report.get_status_display(),
        "distance_m": round(distance),
        "image": report.annotated_image.url if report.annotated_image else "",
        "mine": report.user_id == request.user.id,
        "already_confirmed": report.id in confirmed,
        "confirm_url": reverse("reports:confirm", args=[report.id]),
    } for report, distance in antispam.nearby_open_reports(lat, lng)[:3]]
    return JsonResponse({"reports": results})


@login_required
def confirm_report(request, report_id):
    """Add the citizen's photo to an existing report rather than filing a duplicate."""
    report = get_object_or_404(RoadReport, pk=report_id)
    if request.method != "POST":
        return redirect("reports:detail", report_id=report.id)
    block, quota = _reporting_block(request.user)
    form = ConfirmationForm(request.POST, request.FILES)
    problem = None
    if request.user.role == UserRole.CONTRACTOR:
        problem = _("Contractor accounts don't file damage reports. Pick up verified damage from Available work.")
    elif block == "banned":
        problem = _banned_message()
    elif block == "limit":
        problem = _limit_message(quota)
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
    older = RoadReport.objects.filter(user=request.user).order_by("-created_at", "pk")
    reports = registry_reports().filter(user=request.user)
    return render(request, "reports/list.html", {
        "reports": paginate(request, older, parameter="older_page"), "title": _("My reports"),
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
    can_review = request.user.role in {UserRole.ADMIN, UserRole.MUNICIPAL_OFFICIAL}
    form = None
    if request.method == "POST":
        if not can_review:
            return HttpResponseForbidden()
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
                    workflow.moderate(request.user.pk, report.pk, data["status"], data["reason"])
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
    findings = RegistryDetection.objects.filter(
        Q(report=report) | Q(report__source_report=report)
    ).select_related("catalog", "report").prefetch_related("boqitem_set").order_by("created_at", "pk")
    confirmed_total = findings.filter(is_selected=True).aggregate(total=Sum("estimated_repair_cost", default=0))["total"]
    return render(request, "reports/registry_detail.html",
                  {"report": report, "form": form, "history": paginate(request, history), "candidates": candidates,
                   "findings": paginate(request, findings, parameter="estimates_page"),
                   "confirmed_total": confirmed_total, "manual_threshold": estimates.MANUAL_THRESHOLD,
                   "show_demo_analysis": settings.DEBUG,
                   "can_estimate": can_review and not report.source_report_id and (report.awaiting_review or report.status == "verified")},
                  status=400 if request.method == "POST" else 200)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def decide_report(request, report_id):
    """The Approve and Reject buttons on the map and on the report page."""
    if request.user.role not in estimates.REVIEWERS:
        return HttpResponseForbidden()
    action = request.POST.get("action")
    reason = request.POST.get("reason", "").strip()[:2000]
    page = redirect("damages:public_report", report_id=report_id)
    with transaction.atomic():
        report = get_object_or_404(RegistryReport.objects.select_for_update(), pk=report_id)
        if action not in ("approve", "reject") or not report.awaiting_review:
            messages.error(request, _("This report has already been reviewed."))
            return redirect("reports:moderation")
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
            workflow.moderate(request.user.pk, report.pk, "rejected", reason)
            messages.success(request, _("Report rejected."))
    return redirect("reports:moderation")


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def review_estimate(request, report_id, finding_id=None):
    report = get_object_or_404(RegistryReport, pk=report_id)
    if request.user.role not in estimates.REVIEWERS:
        return HttpResponseForbidden()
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
    if request.user.role not in {UserRole.ADMIN, UserRole.MUNICIPAL_OFFICIAL}:
        return HttpResponseForbidden()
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
@never_cache
def original_photo(request, report_id):
    report = private_report(request, report_id)
    return private_photo_response(request, report.original_image_url)


def private_photo_response(request, url):
    try:
        obj = photos.open_original(url)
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
    return FileResponse(obj["Body"], content_type=obj["ContentType"])


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_POST
def verify_registry_report(request, report_id):
    return registry_detail(request, report_id, verify_only=True)


def report_detail(request, report_id):
    report = get_object_or_404(
        RoadReport.objects.prefetch_related("detections__catalog", "detections__boq_items"),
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
    confirmations = report.confirmations.order_by("-created_at", "pk")
    confirmation_page = paginate(request, confirmations.select_related("user")) if can_moderate else None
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
            "confirmations": confirmation_page,
            "confirmation_count": confirmation_page.paginator.count if can_moderate else confirmations.count(),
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


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def moderation_queue(request):
    tab = request.GET.get("tab")
    if tab == "repairs":
        repairs = (RepairTask.objects.filter(status=TaskStatus.COMPLETED)
                   .select_related("assigned_to", "team").prefetch_related("damages__report")
                   .order_by("updated_at", "pk"))
        context = {"tab": tab, "repairs": paginate(request, repairs)}
    else:
        older = (RoadReport.objects.exclude(status=ReportStatus.REJECTED).select_related("user")
                 .order_by("-created_at", "pk"))
        waiting = registry_reports().select_related("user").filter(status__in=REGISTRY_AWAITING_REVIEW)
        older_page = paginate(request, older, parameter="older_page")
        older_page.object_list = (older.filter(pk__in=older_page.object_list.values("pk"))
                                  .annotate(confirmation_count=Count("confirmations")))
        context = {
            "tab": "damages", "reports": older_page,
            "registry_reports": paginate(request, waiting),
        }
    return render(request, "reports/moderate.html", context)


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
    if report.status != ReportStatus.REPAIRED:
        return redirect("reports:detail", report_id=report.id)
    repairs = list(report.approved_repairs())
    photos = [p for task in repairs for p in task.photos.all()]
    # Prefer photos the contractor tagged "after"; otherwise the newest site photo.
    after_photo = next((p for p in photos if p.kind == PhotoKind.AFTER), None) or (photos[0] if photos else None)
    repaired_on = report.history.filter(new_status=ReportStatus.REPAIRED).first()
    # The annotated image has faces and plates blurred, so it is the one safe to show publicly.
    before_image = report.annotated_image or report.original_image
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
