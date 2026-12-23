from django.db import migrations


UP = """
CREATE OR REPLACE FUNCTION patch_guard_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r road_reports; t repair_tasks; e repair_task_items; v_task_id uuid;
BEGIN
    SELECT task_id INTO STRICT v_task_id FROM repair_task_items WHERE id=NEW.item_id;
    SELECT * INTO STRICT t FROM repair_tasks WHERE id=v_task_id FOR UPDATE;
    SELECT * INTO STRICT e FROM repair_task_items WHERE id=NEW.item_id FOR UPDATE;
    SELECT * INTO STRICT r FROM road_reports WHERE id=e.report_id FOR UPDATE;
    IF NOT e.active OR t.status IN ('declined','cancelled','approved') THEN RAISE EXCEPTION 'Assignment is closed'; END IF;
    IF TG_OP='INSERT' THEN
        IF r.status<>'assigned_to_task' OR t.accepted_at IS NULL OR
           NEW.inspection_accepted IS NOT NULL OR NEW.is_positive_evaluation IS NOT NULL
        THEN RAISE EXCEPTION 'Item is not ready for a new proof'; END IF;
        IF NOT EXISTS (SELECT FROM users u JOIN contracts c ON c.contractor_id=u.contractor_id
             JOIN contractors f ON f.id=c.contractor_id
             WHERE c.id=t.contract_id AND u.id=NEW.contractor_user_id AND u.role='contractor' AND u.is_active AND f.is_active)
        THEN RAISE EXCEPTION 'Wrong contractor'; END IF;
    ELSE
        IF OLD.is_positive_evaluation IS NOT NULL OR OLD.inspection_accepted IS FALSE OR
           NEW.item_id<>OLD.item_id OR NEW.contractor_user_id<>OLD.contractor_user_id OR
           NEW.contractor_proof_image_url<>OLD.contractor_proof_image_url OR
           NEW.submitted_at<>OLD.submitted_at OR NEW.contractor_notes IS DISTINCT FROM OLD.contractor_notes OR
           (OLD.inspection_accepted IS TRUE AND NEW.inspection_accepted IS DISTINCT FROM TRUE)
        THEN RAISE EXCEPTION 'Inspection attempt is immutable'; END IF;
        IF NEW.inspection_accepted IS NULL OR NOT EXISTS (SELECT FROM users
             WHERE id=NEW.inspector_user_id AND role='municipal_official' AND is_active)
        THEN RAISE EXCEPTION 'Municipal inspector required'; END IF;
    END IF;
    RETURN NEW;
END $$;
"""

DOWN = """
CREATE OR REPLACE FUNCTION patch_guard_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r road_reports; t repair_tasks; e repair_task_items;
BEGIN
    SELECT * INTO STRICT e FROM repair_task_items WHERE id=NEW.item_id;
    SELECT * INTO STRICT t FROM repair_tasks WHERE id=e.task_id FOR UPDATE;
    SELECT * INTO STRICT r FROM road_reports WHERE id=e.report_id FOR UPDATE;
    IF NOT e.active OR t.status IN ('declined','cancelled','approved') THEN RAISE EXCEPTION 'Assignment is closed'; END IF;
    IF TG_OP='INSERT' THEN
        IF r.status<>'assigned_to_task' OR t.accepted_at IS NULL OR
           NEW.inspection_accepted IS NOT NULL OR NEW.is_positive_evaluation IS NOT NULL
        THEN RAISE EXCEPTION 'Item is not ready for a new proof'; END IF;
        IF NOT EXISTS (SELECT FROM users u JOIN contracts c ON c.contractor_id=u.contractor_id
             JOIN contractors f ON f.id=c.contractor_id
             WHERE c.id=t.contract_id AND u.id=NEW.contractor_user_id AND u.role='contractor' AND u.is_active AND f.is_active)
        THEN RAISE EXCEPTION 'Wrong contractor'; END IF;
    ELSE
        IF OLD.is_positive_evaluation IS NOT NULL OR OLD.inspection_accepted IS FALSE OR
           NEW.item_id<>OLD.item_id OR NEW.contractor_user_id<>OLD.contractor_user_id OR
           NEW.contractor_proof_image_url<>OLD.contractor_proof_image_url OR
           NEW.submitted_at<>OLD.submitted_at OR NEW.contractor_notes IS DISTINCT FROM OLD.contractor_notes OR
           (OLD.inspection_accepted IS TRUE AND NEW.inspection_accepted IS DISTINCT FROM TRUE)
        THEN RAISE EXCEPTION 'Inspection attempt is immutable'; END IF;
        IF NEW.inspection_accepted IS NULL OR NOT EXISTS (SELECT FROM users
             WHERE id=NEW.inspector_user_id AND role='municipal_official' AND is_active)
        THEN RAISE EXCEPTION 'Municipal inspector required'; END IF;
    END IF;
    RETURN NEW;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("registry", "0024_workflow_stage_one_fixes")]
    operations = [migrations.RunSQL(UP, DOWN)]
