"""Trusted backend operations. Pass the authenticated user's id, never a client-supplied identity."""
from contextlib import contextmanager

from django.db import connection, transaction
from django.utils import timezone

from accounts.models import User
from .models import Notification, RepairTask, RepairTaskItem, RoadReport, TaskInspection


@contextmanager
def acting(user_id, roles, reason):
    with transaction.atomic():
        actor = User.objects.get(pk=user_id, is_active=True)
        if actor.role not in roles:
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


def submit(user_id, catalog_id, point, photo_url, description="", district_id=None, street_id=None, *,
           device_metadata=None):
    with acting(user_id, {"citizen"}, "Подаване на сигнал"):
        report = RoadReport.objects.create(user_id=user_id, catalog_id=catalog_id, geom=point,
                     original_image_url=photo_url, citizen_description=description,
                     district_id=district_id, street_id=street_id, device_metadata=device_metadata)
        report.refresh_from_db()
        return report


def moderate(user_id, report_id, status, note):
    if status not in {"verified", "pending_manual_review", "rejected"} or not note.strip():
        raise ValueError("Expected moderation status and reason")
    with acting(user_id, {"admin", "municipal_official"}, note):
        report = RoadReport.objects.select_for_update().get(pk=report_id)
        if report.status not in {"submitted", "processing", "pending_manual_review"}:
            raise ValueError("Report is already processed")
        RoadReport.objects.filter(pk=report.pk).update(status=status, moderated_by_user_id=user_id, moderation_notes=note)


def prioritize(user_id, report_id, priority, reason):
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


def respond(user_id, task_id, decision, explanation="", team=""):
    if decision not in {"accepted", "postpone_requested", "declined"}:
        raise ValueError("Invalid contractor response")
    with acting(user_id, {"contractor"}, explanation or "Приемане на задача") as actor:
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
    items = RepairTaskItem.objects.filter(task=task, active=True)
    RoadReport.objects.filter(pk__in=items.values("report_id")).update(status="verified")
    items.update(active=False)


def revise(user_id, task_id, deadline, instructions, reason="Промяна по задача"):
    with acting(user_id, {"municipal_official"}, reason):
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        if task.status not in {"assigned","postpone_requested"} or deadline <= timezone.now():
            raise ValueError("Expected an open assignment and a future deadline")
        task.deadline, task.instructions, task.status = deadline, instructions, "assigned"
        task.revision_count += 1
        task.revision_reason = reason
        task.save(update_fields=["deadline","instructions","status","revision_count","revision_reason"])


def cancel(user_id, task_id, reason):
    with acting(user_id, {"municipal_official"}, reason):
        task = RepairTask.objects.select_for_update().get(pk=task_id)
        task.status, task.cancellation_reason = "cancelled", reason
        task.save(update_fields=["status","cancellation_reason"])
        release_items(task)


def submit_proof(user_id, item_id, photo_url, notes=""):
    with acting(user_id, {"contractor"}, "Отчет от изпълнител"):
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
    if positive is not None and not photo:
        raise ValueError("Control photo required")
    if positive is False and not notes.strip():
        raise ValueError("Reason for rework required")
    with acting(user_id, {"municipal_official"}, notes or "Общинска инспекция"):
        attempt = TaskInspection.objects.select_for_update().get(pk=attempt_id)
        attempt.inspector_user_id, attempt.inspection_accepted = user_id, accept_visit
        attempt.is_positive_evaluation, attempt.inspection_image_url = positive, photo
        attempt.inspection_data_notes = notes
        attempt.inspected_at = timezone.now() if positive is not None or not accept_visit else None
        attempt.save(update_fields=["inspector_user","inspection_accepted","is_positive_evaluation",
                                    "inspection_image_url","inspection_data_notes","inspected_at"])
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
