import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


UP_SYNC = """
CREATE OR REPLACE FUNCTION patch_sync_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE e repair_task_items; next_status task_status;
BEGIN
    SELECT * INTO STRICT e FROM repair_task_items WHERE id=NEW.item_id;
    IF TG_OP='INSERT' THEN
        UPDATE road_reports SET status='repaired_by_contractor' WHERE id=e.report_id;
    ELSIF NEW.inspection_accepted IS FALSE THEN
        UPDATE road_reports SET status='assigned_to_task' WHERE id=e.report_id;
    ELSE
        UPDATE road_reports SET status='awaiting_inspection' WHERE id=e.report_id AND status='repaired_by_contractor';
        IF NEW.is_positive_evaluation IS NOT NULL THEN
            UPDATE road_reports SET status=CASE WHEN NEW.is_positive_evaluation THEN 'repaired' ELSE 'assigned_to_task' END::report_status
              WHERE id=e.report_id;
        END IF;
    END IF;
    SELECT CASE WHEN bool_and(r.status='repaired') THEN 'approved'
                WHEN bool_or(r.status='assigned_to_task') THEN
                  CASE WHEN EXISTS (SELECT FROM task_inspections x JOIN repair_task_items j ON j.id=x.item_id
                       JOIN road_reports k ON k.id=j.report_id WHERE j.task_id=e.task_id AND k.status='assigned_to_task'
                       AND x.is_positive_evaluation IS FALSE) THEN 'rework_required'
                       WHEN EXISTS (
                           SELECT 1 FROM (
                               SELECT DISTINCT ON (j.id) x.inspection_accepted
                               FROM task_inspections x
                               JOIN repair_task_items j ON j.id = x.item_id
                               JOIN road_reports k ON k.id = j.report_id
                               WHERE j.task_id = e.task_id AND k.status = 'assigned_to_task'
                               ORDER BY j.id, x.submitted_at DESC, x.id DESC
                           ) latest WHERE latest.inspection_accepted IS FALSE
                       ) THEN 'inspection_declined'
                       WHEN NEW.inspection_accepted IS FALSE THEN 'inspection_declined' ELSE 'accepted' END
                WHEN bool_or(r.status='repaired_by_contractor') THEN 'completed_pending_inspection'
                ELSE 'inspection_accepted' END::task_status INTO next_status
      FROM repair_task_items j JOIN road_reports r ON r.id=j.report_id WHERE j.task_id=e.task_id;
    UPDATE repair_tasks SET status=next_status,
      completed_at=CASE WHEN next_status = 'approved'
                        THEN COALESCE(completed_at,statement_timestamp()) ELSE NULL END,
      requested_from=CASE WHEN next_status = 'approved' THEN NULL ELSE requested_from END,
      requested_to=CASE WHEN next_status = 'approved' THEN NULL ELSE requested_to END,
      request_reason=CASE WHEN next_status = 'approved' THEN NULL ELSE request_reason END
      WHERE id=e.task_id;
    IF NEW.is_positive_evaluation IS TRUE THEN UPDATE repair_task_items SET active=false WHERE id=e.id; END IF;
    RETURN NULL;
END $$;
"""

DOWN_SYNC = """
CREATE OR REPLACE FUNCTION patch_sync_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE e repair_task_items; next_status task_status;
BEGIN
    SELECT * INTO STRICT e FROM repair_task_items WHERE id=NEW.item_id;
    IF TG_OP='INSERT' THEN
        UPDATE road_reports SET status='repaired_by_contractor' WHERE id=e.report_id;
    ELSIF NEW.inspection_accepted IS FALSE THEN
        UPDATE road_reports SET status='assigned_to_task' WHERE id=e.report_id;
    ELSE
        UPDATE road_reports SET status='awaiting_inspection' WHERE id=e.report_id AND status='repaired_by_contractor';
        IF NEW.is_positive_evaluation IS NOT NULL THEN
            UPDATE road_reports SET status=CASE WHEN NEW.is_positive_evaluation THEN 'repaired' ELSE 'assigned_to_task' END::report_status
              WHERE id=e.report_id;
        END IF;
    END IF;
    SELECT CASE WHEN bool_and(r.status='repaired') THEN 'approved'
                WHEN bool_or(r.status='assigned_to_task') THEN
                  CASE WHEN EXISTS (SELECT FROM task_inspections x JOIN repair_task_items j ON j.id=x.item_id
                       JOIN road_reports k ON k.id=j.report_id WHERE j.task_id=e.task_id AND k.status='assigned_to_task'
                       AND x.is_positive_evaluation IS FALSE) THEN 'rework_required'
                       WHEN NEW.inspection_accepted IS FALSE THEN 'inspection_declined' ELSE 'accepted' END
                WHEN bool_or(r.status='repaired_by_contractor') THEN 'completed_pending_inspection'
                ELSE 'inspection_accepted' END::task_status INTO next_status
      FROM repair_task_items j JOIN road_reports r ON r.id=j.report_id WHERE j.task_id=e.task_id;
    UPDATE repair_tasks SET status=next_status,
      completed_at=CASE WHEN next_status IN ('approved','completed_pending_inspection','inspection_accepted')
                        THEN COALESCE(completed_at,statement_timestamp()) ELSE NULL END WHERE id=e.task_id;
    IF NEW.is_positive_evaluation IS TRUE THEN UPDATE repair_task_items SET active=false WHERE id=e.id; END IF;
    RETURN NULL;
END $$;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0023_shared_cache_table"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="taskinspection",
            name="visit_inspector_user",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="repairtask",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(("finish_from__isnull", True))
                    | models.Q(("finish_to__isnull", True))
                    | models.Q(("finish_to__gte", models.F("finish_from")))
                ),
                name="finish_range_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="repairtask",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(("requested_from__isnull", True))
                    | models.Q(("requested_to__isnull", True))
                    | models.Q(("requested_to__gte", models.F("requested_from")))
                ),
                name="requested_range_valid",
            ),
        ),
        migrations.RunSQL(UP_SYNC, DOWN_SYNC),
    ]
