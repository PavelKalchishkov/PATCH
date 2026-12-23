from django.db import migrations


UP_DELETE_ZONE = """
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
    DELETE FROM vision_jobs WHERE report_id = ANY(doomed);
    DELETE FROM road_reports WHERE id = ANY(doomed);
    DELETE FROM streets WHERE zone_id = target;
    DELETE FROM zones WHERE id = target;
END $$;
"""

DOWN_DELETE_ZONE = """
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

UP_DELETE_REPORT = """
CREATE OR REPLACE FUNCTION patch_delete_report(target uuid, actor uuid) RETURNS text[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    doomed uuid[];
    touched uuid[];
    emptied uuid[];
    candidate_urls text[];
    removable_urls text[];
    tid uuid;
    next_status task_status;
BEGIN
    IF NOT EXISTS (SELECT FROM users WHERE id = actor AND (role = 'admin' OR is_superuser) AND is_active) THEN
        RAISE EXCEPTION 'Only an administrator can delete a report';
    END IF;

    PERFORM 1 FROM road_reports WHERE id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Report not found';
    END IF;

    WITH RECURSIVE found AS (
        SELECT id FROM road_reports WHERE id = target
        UNION
        SELECT r.id FROM road_reports r JOIN found f ON r.parent_report_id = f.id OR r.source_report_id = f.id
    )
    SELECT ARRAY(SELECT id FROM found) INTO doomed;

    PERFORM 1 FROM road_reports WHERE id = ANY(doomed) ORDER BY id FOR UPDATE;

    touched := ARRAY(
        SELECT DISTINCT task_id FROM repair_task_items WHERE report_id = ANY(doomed)
    );
    IF cardinality(touched) > 0 THEN
        PERFORM 1 FROM repair_tasks WHERE id = ANY(touched) ORDER BY id FOR UPDATE;
    END IF;

    candidate_urls := ARRAY(
        SELECT DISTINCT url FROM (
            SELECT original_image_url AS url FROM road_reports WHERE id = ANY(doomed)
            UNION
            SELECT annotated_image_url AS url FROM road_reports WHERE id = ANY(doomed)
            UNION
            SELECT i.contractor_proof_image_url AS url
            FROM task_inspections i
            JOIN repair_task_items ti ON ti.id = i.item_id
            WHERE ti.report_id = ANY(doomed)
            UNION
            SELECT i.inspection_image_url AS url
            FROM task_inspections i
            JOIN repair_task_items ti ON ti.id = i.item_id
            WHERE ti.report_id = ANY(doomed)
        ) u
        WHERE url IS NOT NULL AND url <> ''
    );

    DELETE FROM task_inspections
    WHERE item_id IN (SELECT id FROM repair_task_items WHERE report_id = ANY(doomed));

    DELETE FROM repair_task_items WHERE report_id = ANY(doomed);

    emptied := ARRAY(
        SELECT t.id FROM repair_tasks t
        WHERE t.id = ANY(touched)
          AND NOT EXISTS (SELECT FROM repair_task_items i WHERE i.task_id = t.id)
    );

    DELETE FROM notifications
    WHERE related_report_id = ANY(doomed) OR related_task_id = ANY(emptied);

    DELETE FROM repair_tasks WHERE id = ANY(emptied);

    FOR tid IN
        SELECT t.id
        FROM repair_tasks t
        WHERE t.id = ANY(touched)
          AND NOT (t.id = ANY(emptied))
          AND t.status IN ('accepted', 'completed_pending_inspection', 'inspection_accepted', 'inspection_declined', 'rework_required')
          AND t.accepted_at IS NOT NULL
        ORDER BY t.id
    LOOP
        SELECT CASE
            WHEN bool_and(r.status = 'repaired') THEN 'approved'
            WHEN bool_or(r.status = 'assigned_to_task') THEN
                CASE
                    WHEN EXISTS (
                        SELECT FROM task_inspections x
                        JOIN repair_task_items j ON j.id = x.item_id
                        JOIN road_reports k ON k.id = j.report_id
                        WHERE j.task_id = tid AND k.status = 'assigned_to_task'
                          AND x.is_positive_evaluation IS FALSE
                    ) THEN 'rework_required'
                    WHEN EXISTS (
                        SELECT 1 FROM (
                            SELECT DISTINCT ON (j.id) x.inspection_accepted
                            FROM task_inspections x
                            JOIN repair_task_items j ON j.id = x.item_id
                            JOIN road_reports k ON k.id = j.report_id
                            WHERE j.task_id = tid AND k.status = 'assigned_to_task'
                            ORDER BY j.id, x.submitted_at DESC, x.id DESC
                        ) latest WHERE latest.inspection_accepted IS FALSE
                    ) THEN 'inspection_declined'
                    ELSE 'accepted'
                END
            WHEN bool_or(r.status = 'repaired_by_contractor') THEN 'completed_pending_inspection'
            ELSE 'inspection_accepted'
        END::task_status INTO next_status
        FROM repair_task_items j
        JOIN road_reports r ON r.id = j.report_id
        WHERE j.task_id = tid;

        UPDATE repair_tasks SET
            status = next_status,
            completed_at = CASE WHEN next_status = 'approved'
                                THEN COALESCE(completed_at, statement_timestamp()) ELSE NULL END,
            requested_from = CASE WHEN next_status = 'approved' THEN NULL ELSE requested_from END,
            requested_to = CASE WHEN next_status = 'approved' THEN NULL ELSE requested_to END,
            request_reason = CASE WHEN next_status = 'approved' THEN NULL ELSE request_reason END
        WHERE id = tid;
    END LOOP;

    DELETE FROM boq_items
    WHERE detection_id IN (SELECT id FROM damage_detections WHERE report_id = ANY(doomed));

    DELETE FROM damage_detections WHERE report_id = ANY(doomed);
    DELETE FROM report_history WHERE report_id = ANY(doomed);
    DELETE FROM vision_jobs WHERE report_id = ANY(doomed);
    DELETE FROM road_reports WHERE id = ANY(doomed);

    removable_urls := ARRAY(
        SELECT u FROM unnest(COALESCE(candidate_urls, ARRAY[]::text[])) AS u
        WHERE NOT EXISTS (
            SELECT 1 FROM road_reports
            WHERE original_image_url = u OR annotated_image_url = u
        )
          AND NOT EXISTS (
            SELECT 1 FROM task_inspections
            WHERE contractor_proof_image_url = u OR inspection_image_url = u
        )
    );

    RETURN COALESCE(removable_urls, ARRAY[]::text[]);
END $$;
"""

DOWN_DELETE_REPORT = """
CREATE OR REPLACE FUNCTION patch_delete_report(target uuid, actor uuid) RETURNS text[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    doomed uuid[];
    touched uuid[];
    emptied uuid[];
    candidate_urls text[];
    removable_urls text[];
    tid uuid;
    next_status task_status;
BEGIN
    IF NOT EXISTS (SELECT FROM users WHERE id = actor AND (role = 'admin' OR is_superuser) AND is_active) THEN
        RAISE EXCEPTION 'Only an administrator can delete a report';
    END IF;

    PERFORM 1 FROM road_reports WHERE id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Report not found';
    END IF;

    WITH RECURSIVE found AS (
        SELECT id FROM road_reports WHERE id = target
        UNION
        SELECT r.id FROM road_reports r JOIN found f ON r.parent_report_id = f.id OR r.source_report_id = f.id
    )
    SELECT ARRAY(SELECT id FROM found) INTO doomed;

    PERFORM 1 FROM road_reports WHERE id = ANY(doomed) ORDER BY id FOR UPDATE;

    touched := ARRAY(
        SELECT DISTINCT task_id FROM repair_task_items WHERE report_id = ANY(doomed)
    );
    IF cardinality(touched) > 0 THEN
        PERFORM 1 FROM repair_tasks WHERE id = ANY(touched) ORDER BY id FOR UPDATE;
    END IF;

    candidate_urls := ARRAY(
        SELECT DISTINCT url FROM (
            SELECT original_image_url AS url FROM road_reports WHERE id = ANY(doomed)
            UNION
            SELECT annotated_image_url AS url FROM road_reports WHERE id = ANY(doomed)
            UNION
            SELECT i.contractor_proof_image_url AS url
            FROM task_inspections i
            JOIN repair_task_items ti ON ti.id = i.item_id
            WHERE ti.report_id = ANY(doomed)
            UNION
            SELECT i.inspection_image_url AS url
            FROM task_inspections i
            JOIN repair_task_items ti ON ti.id = i.item_id
            WHERE ti.report_id = ANY(doomed)
        ) u
        WHERE url IS NOT NULL AND url <> ''
    );

    DELETE FROM task_inspections
    WHERE item_id IN (SELECT id FROM repair_task_items WHERE report_id = ANY(doomed));

    DELETE FROM repair_task_items WHERE report_id = ANY(doomed);

    emptied := ARRAY(
        SELECT t.id FROM repair_tasks t
        WHERE t.id = ANY(touched)
          AND NOT EXISTS (SELECT FROM repair_task_items i WHERE i.task_id = t.id)
    );

    DELETE FROM notifications
    WHERE related_report_id = ANY(doomed) OR related_task_id = ANY(emptied);

    DELETE FROM repair_tasks WHERE id = ANY(emptied);

    FOR tid IN
        SELECT t.id
        FROM repair_tasks t
        WHERE t.id = ANY(touched)
          AND NOT (t.id = ANY(emptied))
          AND t.status IN ('accepted', 'completed_pending_inspection', 'inspection_accepted', 'inspection_declined', 'rework_required')
          AND t.accepted_at IS NOT NULL
        ORDER BY t.id
    LOOP
        SELECT CASE
            WHEN bool_and(r.status = 'repaired') THEN 'approved'
            WHEN bool_or(r.status = 'assigned_to_task') THEN
                CASE
                    WHEN EXISTS (
                        SELECT FROM task_inspections x
                        JOIN repair_task_items j ON j.id = x.item_id
                        JOIN road_reports k ON k.id = j.report_id
                        WHERE j.task_id = tid AND k.status = 'assigned_to_task'
                          AND x.is_positive_evaluation IS FALSE
                    ) THEN 'rework_required'
                    WHEN EXISTS (
                        SELECT 1 FROM (
                            SELECT DISTINCT ON (j.id) x.inspection_accepted
                            FROM task_inspections x
                            JOIN repair_task_items j ON j.id = x.item_id
                            JOIN road_reports k ON k.id = j.report_id
                            WHERE j.task_id = tid AND k.status = 'assigned_to_task'
                            ORDER BY j.id, x.submitted_at DESC, x.id DESC
                        ) latest WHERE latest.inspection_accepted IS FALSE
                    ) THEN 'inspection_declined'
                    ELSE 'accepted'
                END
            WHEN bool_or(r.status = 'repaired_by_contractor') THEN 'completed_pending_inspection'
            ELSE 'inspection_accepted'
        END::task_status INTO next_status
        FROM repair_task_items j
        JOIN road_reports r ON r.id = j.report_id
        WHERE j.task_id = tid;

        UPDATE repair_tasks SET
            status = next_status,
            completed_at = CASE WHEN next_status = 'approved'
                                THEN COALESCE(completed_at, statement_timestamp()) ELSE NULL END,
            requested_from = CASE WHEN next_status = 'approved' THEN NULL ELSE requested_from END,
            requested_to = CASE WHEN next_status = 'approved' THEN NULL ELSE requested_to END,
            request_reason = CASE WHEN next_status = 'approved' THEN NULL ELSE request_reason END
        WHERE id = tid;
    END LOOP;

    DELETE FROM boq_items
    WHERE detection_id IN (SELECT id FROM damage_detections WHERE report_id = ANY(doomed));

    DELETE FROM damage_detections WHERE report_id = ANY(doomed);
    DELETE FROM report_history WHERE report_id = ANY(doomed);
    DELETE FROM road_reports WHERE id = ANY(doomed);

    removable_urls := ARRAY(
        SELECT u FROM unnest(COALESCE(candidate_urls, ARRAY[]::text[])) AS u
        WHERE NOT EXISTS (
            SELECT 1 FROM road_reports
            WHERE original_image_url = u OR annotated_image_url = u
        )
          AND NOT EXISTS (
            SELECT 1 FROM task_inspections
            WHERE contractor_proof_image_url = u OR inspection_image_url = u
        )
    );

    RETURN COALESCE(removable_urls, ARRAY[]::text[]);
END $$;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0030_tighten_patch_app_grants"),
        ("vision", "0002_retarget_registry_report"),
    ]

    operations = [
        migrations.RunSQL(UP_DELETE_ZONE, DOWN_DELETE_ZONE),
        migrations.RunSQL(UP_DELETE_REPORT, DOWN_DELETE_REPORT),
    ]
