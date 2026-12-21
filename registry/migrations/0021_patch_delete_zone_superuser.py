from django.db import migrations


UP = """
CREATE OR REPLACE FUNCTION patch_delete_zone(target integer, actor uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE doomed uuid[]; touched uuid[]; emptied uuid[];
BEGIN
    IF NOT EXISTS (SELECT FROM users WHERE id = actor AND (role = 'admin' OR is_superuser) AND is_active) THEN
        RAISE EXCEPTION 'Only an administrator can delete a zone';
    END IF;
    PERFORM 1 FROM zones WHERE id = target FOR UPDATE;
    doomed := ARRAY(SELECT patch_zone_reports(target));
    touched := ARRAY(SELECT DISTINCT task_id FROM repair_task_items WHERE report_id = ANY(doomed));
    DELETE FROM task_inspections WHERE item_id IN (SELECT id FROM repair_task_items WHERE report_id = ANY(doomed));
    DELETE FROM repair_task_items WHERE report_id = ANY(doomed);
    emptied := ARRAY(SELECT t.id FROM repair_tasks t WHERE t.id = ANY(touched)
                     AND NOT EXISTS (SELECT FROM repair_task_items i WHERE i.task_id = t.id));
    DELETE FROM notifications WHERE related_report_id = ANY(doomed) OR related_task_id = ANY(emptied);
    DELETE FROM repair_tasks WHERE id = ANY(emptied);
    DELETE FROM boq_items WHERE detection_id IN (SELECT id FROM damage_detections WHERE report_id = ANY(doomed));
    DELETE FROM damage_detections WHERE report_id = ANY(doomed);
    DELETE FROM report_history WHERE report_id = ANY(doomed);
    DELETE FROM road_reports WHERE id = ANY(doomed);
    DELETE FROM streets WHERE zone_id = target;
    DELETE FROM zones WHERE id = target;
END $$;
"""

DOWN = """
CREATE OR REPLACE FUNCTION patch_delete_zone(target integer, actor uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE doomed uuid[]; touched uuid[]; emptied uuid[];
BEGIN
    IF NOT EXISTS (SELECT FROM users WHERE id = actor AND role = 'admin' AND is_active) THEN
        RAISE EXCEPTION 'Only an administrator can delete a zone';
    END IF;
    PERFORM 1 FROM zones WHERE id = target FOR UPDATE;
    doomed := ARRAY(SELECT patch_zone_reports(target));
    touched := ARRAY(SELECT DISTINCT task_id FROM repair_task_items WHERE report_id = ANY(doomed));
    DELETE FROM task_inspections WHERE item_id IN (SELECT id FROM repair_task_items WHERE report_id = ANY(doomed));
    DELETE FROM repair_task_items WHERE report_id = ANY(doomed);
    emptied := ARRAY(SELECT t.id FROM repair_tasks t WHERE t.id = ANY(touched)
                     AND NOT EXISTS (SELECT FROM repair_task_items i WHERE i.task_id = t.id));
    DELETE FROM notifications WHERE related_report_id = ANY(doomed) OR related_task_id = ANY(emptied);
    DELETE FROM repair_tasks WHERE id = ANY(emptied);
    DELETE FROM boq_items WHERE detection_id IN (SELECT id FROM damage_detections WHERE report_id = ANY(doomed));
    DELETE FROM damage_detections WHERE report_id = ANY(doomed);
    DELETE FROM report_history WHERE report_id = ANY(doomed);
    DELETE FROM road_reports WHERE id = ANY(doomed);
    DELETE FROM streets WHERE zone_id = target;
    DELETE FROM zones WHERE id = target;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("registry", "0020_annotated_photo_https")]
    operations = [migrations.RunSQL(UP, DOWN)]
