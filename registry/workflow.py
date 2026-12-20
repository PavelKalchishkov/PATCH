"""Trusted backend operations. Pass the authenticated user's id, never a client-supplied identity."""
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import User
from .models import Contract, ContractCategory, Notification, PRIORITY_LABELS, RepairTask, RepairTaskItem, RoadReport, TaskInspection


CONFLICT_SQLSTATES = frozenset({"P0001", "23505", "40001"})


def pg_sqlstate(error):
    cause = getattr(error, "__cause__", None)
    return (
        getattr(cause, "pgcode", None)
        or getattr(getattr(cause, "diag", None), "sqlstate", None)
        or getattr(cause, "sqlstate", None)
    )


@contextmanager
def acting(user_id, roles, reason):
    with transaction.atomic():
        actor = User.objects.get(pk=user_id, is_active=True)
        if actor.role not in roles and not (actor.is_superuser and "admin" in roles):
            raise PermissionError("Insufficient role")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('patch.actor', true), current_setting('patch.reason', true)")
            previous_actor, previous_reason = cursor.fetchone()
            cursor.execute("SELECT set_config('patch.actor', %s, true), set_config('patch.reason', %s, true)",
                           [str(actor.pk), reason])
        yield actor
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('patch.actor', %s, true), set_config('patch.reason', %s, true)",
                           [previous_actor or "", previous_reason or ""])


def submit(user_id, catalog_id, point, photo_url, description="", zone_id=None, street_id=None, *,
           device_metadata=None):
    with acting(user_id, {"citizen"}, "Подаване на сигнал"):
        report = RoadReport.objects.create(user_id=user_id, catalog_id=catalog_id, geom=point,
                     original_image_url=photo_url, citizen_description=description,
                     zone_id=zone_id, street_id=street_id, device_metadata=device_metadata)
        report.refresh_from_db()
        return report


def moderate(user_id, report_id, status, note, *, is_spam=False):
    if status not in {"verified", "pending_manual_review", "rejected"} or not note.strip():
        raise ValueError("Expected moderation status and reason")
    if is_spam and status != "rejected":
        raise ValueError("Only rejected reports can be marked as spam")
    audit_reason = f"[Spam] {note.strip()}" if is_spam else note
    with acting(user_id, {"admin", "municipal_official"}, audit_reason):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if report.status not in {"submitted", "processing", "pending_manual_review"}:
            raise ValueError("Report is already processed")
        was_spam = report.is_spam
        RoadReport.objects.filter(pk=report.pk).update(
            status=status,
            is_spam=is_spam,
            moderated_by_user_id=user_id,
            moderation_notes=note,
        )
        if is_spam and not was_spam and report.user_id:
            User.objects.filter(pk=report.user_id).update(spam_strikes=F("spam_strikes") + 1)


def admin_delete_report(user_id, report_id, reason):
    if not (reason and reason.strip()):
        raise ValueError("A reason is required")
    with acting(user_id, {"admin"}, reason.strip()):
        with connection.cursor() as cursor:
            cursor.execute("SELECT patch_delete_report(%s, %s)", [report_id, user_id])
            row = cursor.fetchone()
        return list(row[0] or []) if row else []


def prioritize(user_id, report_id, priority, reason):
    if priority not in PRIORITY_LABELS:
        raise ValueError("Invalid priority")
    if not reason.strip():
        raise ValueError("Priority change requires a reason")
    with acting(user_id, {"municipal_official"}, reason):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if report.status in {"merged_duplicate", "repaired", "rejected"}:
            raise ValueError("Report is closed")
        RoadReport.objects.filter(pk=report.pk).update(official_priority=priority)


def nearby(report_id):
    with connection.cursor() as cursor:
        cursor.execute("""
          SELECT p.id, ST_Distance(p.geom::geography,r.geom::geography) AS metres
            FROM road_reports r JOIN damage_catalog a ON a.id=r.catalog_id
            JOIN damage_catalog b ON b.category=a.category JOIN road_reports p ON p.catalog_id=b.id
           WHERE r.id=%s AND p.id<>r.id AND p.status NOT IN ('rejected','repaired','merged_duplicate')
             AND r.status IN ('submitted','processing','pending_manual_review','verified')
             AND NOT EXISTS (SELECT FROM road_reports child WHERE child.parent_report_id=r.id)
             AND ST_DWithin(p.geom::geography,r.geom::geography,10)
           ORDER BY metres,p.id""", [report_id])
        return cursor.fetchall()


def merge(user_id, child_id, parent_id, reason):
    if child_id == parent_id or not reason.strip():
        raise ValueError("Distinct reports and a reason are required")
    with acting(user_id, {"admin", "municipal_official"}, reason):
        locked = list(RoadReport.objects.select_for_update().filter(pk__in=[child_id, parent_id]).order_by("pk"))
        if len(locked) != 2:
            raise ValueError("Two existing reports required")
        if parent_id not in {candidate_id for candidate_id, _ in nearby(child_id)}:
            raise ValueError("Reports can no longer be linked")
        RoadReport.objects.filter(pk=child_id).update(parent_report_id=parent_id, status="merged_duplicate",
                                                      moderated_by_user_id=user_id, moderation_notes=reason)


def assign(user_id, number, contract_id, report_ids, deadline, instructions=""):
    ids = list(report_ids)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Supply distinct reports")
    with acting(user_id, {"municipal_official"}, "Възлагане на ремонт"):
        task = RepairTask.objects.create(task_number=number, contract_id=contract_id,
                    assigned_by_user_id=user_id, deadline=deadline, instructions=instructions)
        for report_id in sorted(ids):
            RepairTaskItem.objects.create(task=task, report_id=report_id)
        return task


def end_of_day(day):
    return timezone.make_aware(datetime.combine(day, time(23, 59, 59)))


def contracts_in_force(contractor_id):
    today = timezone.localdate()
    return Contract.objects.filter(contractor_id=contractor_id, is_active=True, contractor__is_active=True,
                                   valid_from__lte=today, valid_until__gte=today)


def reservable(user):
    """Any verified report, for any active contractor. Empty for everyone else."""
    if (not user.is_authenticated or user.role != "contractor" or not user.contractor_id
            or not user.contractor.is_active):
        return RoadReport.objects.none()
    return RoadReport.objects.filter(status="verified")


def _require_active_contractor(actor):
    if not actor.contractor_id or not actor.contractor.is_active:
        raise PermissionError("No active firm")


def _contract_for(contractor, category):
    """The database ties every task to a contract. A firm without a fitting one gets an open contract."""
    fitting = contracts_in_force(contractor.pk).filter(contractcategory__category=category)
    contract = fitting.order_by("contract_number").select_for_update(of=("self",)).first()
    if contract:
        return contract
    today = timezone.localdate()
    far = today.replace(year=today.year + 10, day=min(today.day, 28))
    open_number = f"PATCH-OPEN-{contractor.pk.hex[:12].upper()}"
    contract = Contract.objects.select_for_update().filter(contract_number=open_number).first()
    if contract is None:
        contract, _made = Contract.objects.get_or_create(
            contract_number=open_number,
            defaults={"contractor": contractor, "valid_from": today, "valid_until": far},
        )
        contract = Contract.objects.select_for_update().get(pk=contract.pk)
    if contract.contractor_id != contractor.pk:
        raise PermissionError("Contract belongs to another firm")
    if not contract.is_active or contract.valid_from > today or contract.valid_until < today:
        raise PermissionError("Open contract is inactive or outside its validity dates")
    ContractCategory.objects.bulk_create(
        [ContractCategory(contract=contract, category=category)], ignore_conflicts=True
    )
    return contract


def reserve(user_id, report_id, finish_from, finish_to):
    """A contractor takes a verified report. The inspector who approved it looks after the task."""
    if finish_to < finish_from:
        raise ValueError("Finish date cannot be before start date")
    if finish_to < timezone.localdate():
        raise ValueError("Finish date has already passed")
    with acting(user_id, {"contractor"}, "Reserved by contractor") as actor:
        report = RoadReport.objects.select_for_update(of=("self",)).select_related("catalog").get(pk=report_id)
        if report.status != "verified":
            raise ValueError("Report is no longer available")
        _require_active_contractor(actor)
        contract = _contract_for(actor.contractor, report.catalog.category)
        officials = User.objects.filter(role="municipal_official", is_active=True)
        official = officials.filter(pk=report.moderated_by_user_id).first() or officials.order_by("pk").first()
        if not official:
            raise ValueError("No inspector can take the task")
        deadline = end_of_day(finish_to)
        now = timezone.now()
        if deadline <= now:
            deadline = now + timedelta(minutes=1)
        task = RepairTask.objects.create(task_number=f"PATCH-{uuid4().hex.upper()}", contract=contract,
                    assigned_by_user=official, deadline=deadline,
                    finish_from=finish_from, finish_to=finish_to)
        RepairTaskItem.objects.create(task=task, report=report)
        return task


def _own_task(actor, task_id):
    _require_active_contractor(actor)
    task = RepairTask.objects.select_for_update().get(pk=task_id)
    if actor.contractor_id != task.contract.contractor_id:
        raise PermissionError("Task belongs to another firm")
    return task


def start(user_id, task_id, finish_from=None, finish_to=None):
    """Starting is also how a firm takes on a task an inspector gave it: there is no separate accept step."""
    if (finish_from is None) != (finish_to is None):
        raise ValueError("Supply both start and finish dates")
    with acting(user_id, {"contractor"}, "Приемане на задача") as actor:
        task = _own_task(actor, task_id)
        if task.stage != "reserved":
            raise ValueError("Task has already moved on")
        if finish_from and finish_to:
            if finish_to < finish_from:
                raise ValueError("Finish date cannot be before start date")
            if task.deadline and finish_to > timezone.localdate(task.deadline):
                raise ValueError("Finish date cannot exceed the assigned deadline")
            task.finish_from, task.finish_to = finish_from, finish_to
            target_deadline = end_of_day(finish_to)
            task.deadline = min(task.deadline, target_deadline) if task.deadline else target_deadline
        if not task.finish_to:
            raise ValueError("Say when the work will be finished")
        task.started_at = timezone.now()
        if task.status != "accepted":
            task.status, task.accepted_at = "accepted", task.started_at
            task.assigned_team_info = task.assigned_team_info or actor.contractor.company_name
        task.save(update_fields=["status", "accepted_at", "assigned_team_info", "started_at",
                                 "finish_from", "finish_to", "deadline"])


def _tell(recipients, sender_id, task, message):
    Notification.objects.bulk_create([
        Notification(recipient_user_id=pk, sender_user_id=sender_id, type="task_updated", title=task.task_number,
                     message=message, related_task=task)
        for pk in recipients.values_list("pk", flat=True)
    ])


def request_dates(user_id, task_id, finish_from, finish_to, reason):
    if finish_to < finish_from:
        raise ValueError("Finish date cannot be before start date")
    if not reason.strip():
        raise ValueError("A reason is required")
    with acting(user_id, {"contractor"}, reason) as actor:
        task = _own_task(actor, task_id)
        if task.stage not in {"reserved", "progress"}:
            raise ValueError("The work is already over")
        if not task.finish_to:
            raise ValueError("Set the initial finish dates before requesting a change")
        if task.requested_to:
            raise ValueError("A date change request is already pending")
        task.requested_from, task.requested_to, task.request_reason = finish_from, finish_to, reason
        task.save(update_fields=["requested_from", "requested_to", "request_reason"])
        _tell(User.objects.filter(role="admin", is_active=True), user_id, task, "dates_requested")


def decide_dates(user_id, task_id, approve):
    with acting(user_id, {"admin"}, "Промяна по задача"):
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        if not task.requested_to or task.stage in {"closed", "done"}:
            raise ValueError("No date change is waiting")
        if approve:
            task.finish_from, task.finish_to = task.requested_from, task.requested_to
            task.deadline = end_of_day(task.finish_to)
        task.requested_from = task.requested_to = task.request_reason = None
        task.save(update_fields=["finish_from", "finish_to", "deadline", "requested_from",
                                 "requested_to", "request_reason"])
        _tell(User.objects.filter(role="contractor", contractor_id=task.contract.contractor_id, is_active=True),
              user_id, task, "dates_approved" if approve else "dates_rejected")


def respond(user_id, task_id, decision, explanation="", team=""):
    if decision not in {"accepted", "postpone_requested", "declined"}:
        raise ValueError("Invalid contractor response")
    with acting(user_id, {"contractor"}, explanation or "Приемане на задача") as actor:
        _require_active_contractor(actor)
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        if actor.contractor_id != task.contract.contractor_id:
            raise PermissionError("Task belongs to another firm")
        if task.status not in {"assigned", "postpone_requested"}:
            raise ValueError("Task has already moved on")
        if decision == "accepted" and not team.strip():
            raise ValueError("Supply the assigned team")
        if decision != "accepted" and not explanation.strip():
            raise ValueError("Supply an explanation")
        task.status = decision
        if explanation:
            task.contractor_explanation = explanation
        if decision == "accepted":
            task.accepted_at, task.assigned_team_info = timezone.now(), team
        task.save(update_fields=["status", "contractor_explanation", "accepted_at", "assigned_team_info"])
        if decision == "declined":
            release_items(task)


def release_items(task):
    items = list(RepairTaskItem.objects.select_for_update().filter(task=task, active=True).order_by("pk"))
    if not items:
        return
    report_ids = sorted({item.report_id for item in items})
    list(RoadReport.objects.select_for_update().filter(pk__in=report_ids).order_by("pk"))
    RoadReport.objects.filter(pk__in=report_ids).update(status="verified")
    RepairTaskItem.objects.filter(pk__in=[item.pk for item in items]).update(active=False)


def revise(user_id, task_id, deadline, instructions, reason="Промяна по задача"):
    with acting(user_id, {"municipal_official"}, reason):
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        if task.status not in {"assigned","postpone_requested"} or deadline <= timezone.now():
            raise ValueError("Expected an open assignment and a future deadline")
        task.deadline, task.instructions, task.status = deadline, instructions, "assigned"
        task.finish_from = task.finish_to = None
        task.revision_count += 1
        task.revision_reason = reason
        task.save(update_fields=["deadline","instructions","status","finish_from","finish_to",
                                 "revision_count","revision_reason"])


def cancel(user_id, task_id, reason):
    if not (reason and reason.strip()):
        raise ValueError("A reason is required")
    with acting(user_id, {"municipal_official"}, reason):
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        if task.status in {"approved", "declined", "cancelled"}:
            raise ValueError("Task is already closed")
        task.status, task.cancellation_reason = "cancelled", reason
        task.save(update_fields=["status","cancellation_reason"])
        release_items(task)


def submit_proof(user_id, item_id, photo_url, notes=""):
    with acting(user_id, {"contractor"}, "Отчет от изпълнител") as actor:
        _require_active_contractor(actor)
        attempt = TaskInspection.objects.create(item_id=item_id, contractor_user_id=user_id,
                   contractor_proof_image_url=photo_url, contractor_notes=notes)
        task = attempt.item.task
        Notification.objects.create(recipient_user_id=task.assigned_by_user_id, sender_user_id=user_id,
            type="awaiting_inspection", title=task.task_number, message="repaired_by_contractor",
            related_task=task, related_report_id=attempt.item.report_id)
        return attempt


def inspect(user_id, attempt_id, *, accept_visit=True, positive=None, photo=None, notes=""):
    if not accept_visit and positive is not None:
        raise ValueError("A verdict requires an accepted visit")
    if not accept_visit and not (notes and notes.strip()):
        raise ValueError("Reason for declining visit required")
    if positive is not None and not photo:
        raise ValueError("Control photo required")
    if positive is False and not notes.strip():
        raise ValueError("Reason for rework required")
    with acting(user_id, {"municipal_official"}, notes or "Общинска инспекция"):
        task_id = TaskInspection.objects.values_list("item__task_id", flat=True).get(pk=attempt_id)
        RepairTask.objects.select_for_update().get(pk=task_id)
        attempt = TaskInspection.objects.select_for_update(of=("self",)).select_related(
            "item__task__contract"
        ).get(pk=attempt_id)
        if positive is None:
            if attempt.inspection_accepted is not None or attempt.is_positive_evaluation is not None:
                raise ValueError("Inspection visit was already decided")
            attempt.visit_inspector_user_id = user_id
        else:
            if attempt.is_positive_evaluation is not None or attempt.inspection_accepted is False:
                raise ValueError("Inspection attempt is already closed")
            if attempt.visit_inspector_user_id is None:
                attempt.visit_inspector_user_id = user_id
        attempt.inspector_user_id, attempt.inspection_accepted = user_id, accept_visit
        attempt.is_positive_evaluation, attempt.inspection_image_url = positive, photo
        clean_notes = (notes or "").strip()
        existing_notes = (attempt.inspection_data_notes or "").strip()
        if clean_notes:
            attempt.inspection_data_notes = (
                f"{existing_notes}\n{clean_notes}" if existing_notes and existing_notes != clean_notes else clean_notes
            )
        elif existing_notes:
            attempt.inspection_data_notes = existing_notes
        else:
            attempt.inspection_data_notes = notes
        attempt.inspected_at = timezone.now() if positive is not None or not accept_visit else None
        attempt.save(update_fields=["visit_inspector_user","inspector_user","inspection_accepted",
                                    "is_positive_evaluation","inspection_image_url","inspection_data_notes",
                                    "inspected_at"])
        task = attempt.item.task
        if positive is None:
            event = "task_updated" if accept_visit else "inspection_rejected"
            message = "visit_accepted" if accept_visit else "visit_declined"
        else:
            event = "inspection_approved" if positive else "inspection_rejected"
            message = "inspection_passed" if positive else "rework_required"
        recipients = User.objects.filter(is_active=True, contractor_id=task.contract.contractor_id, role="contractor")
        Notification.objects.bulk_create([
            Notification(recipient_user_id=pk, sender_user_id=user_id, type=event, title=task.task_number,
                         message=message, related_task=task, related_report_id=attempt.item.report_id)
            for pk in recipients.values_list("pk", flat=True)
        ])
