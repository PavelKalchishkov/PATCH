CREATE INDEX report_location_metres ON road_reports USING gist ((geom::geography));
CREATE INDEX street_location_metres ON streets USING gist ((line_geom::geography));
CREATE FUNCTION patch_touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER touch_user BEFORE UPDATE ON users FOR EACH ROW EXECUTE FUNCTION patch_touch();
CREATE TRIGGER touch_task BEFORE UPDATE ON repair_tasks FOR EACH ROW EXECUTE FUNCTION patch_touch();
CREATE TRIGGER touch_report BEFORE UPDATE ON road_reports FOR EACH ROW EXECUTE FUNCTION patch_touch();

CREATE FUNCTION patch_report_location() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE matched integer[];
BEGIN
    IF ST_IsEmpty(NEW.geom) OR abs(ST_X(NEW.geom)) > 180 OR abs(ST_Y(NEW.geom)) > 90 THEN
        RAISE EXCEPTION 'Expected valid longitude and latitude';
    END IF;
    IF NEW.district_id IS NULL THEN
        SELECT array_agg(id ORDER BY id) INTO matched FROM city_districts
          WHERE ST_Covers(boundary_geom, NEW.geom);
        IF COALESCE(cardinality(matched), 0) <> 1 THEN
            RAISE EXCEPTION 'GPS needs exactly one covering district, or an explicit covering district';
        END IF;
        NEW.district_id := matched[1];
    ELSIF NOT EXISTS (SELECT FROM city_districts WHERE id=NEW.district_id AND ST_Covers(boundary_geom,NEW.geom)) THEN
        RAISE EXCEPTION 'GPS outside specified district';
    END IF;
    IF NEW.street_id IS NULL THEN
        SELECT id INTO NEW.street_id FROM streets
         WHERE district_id=NEW.district_id AND ST_DWithin(line_geom::geography,NEW.geom::geography,30)
         ORDER BY ST_Distance(line_geom::geography,NEW.geom::geography), id LIMIT 1;
    ELSIF NOT EXISTS (SELECT FROM streets WHERE id=NEW.street_id AND district_id=NEW.district_id) THEN
        RAISE EXCEPTION 'Street belongs to another district';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER locate_report BEFORE INSERT OR UPDATE OF geom, district_id, street_id ON road_reports
FOR EACH ROW EXECUTE FUNCTION patch_report_location();

CREATE FUNCTION patch_guard_report() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='INSERT' THEN
        IF NEW.status <> 'submitted' THEN RAISE EXCEPTION 'New report must be submitted'; END IF;
        RETURN NEW;
    END IF;
    IF NEW.status=OLD.status THEN RETURN NEW; END IF;
    IF NOT (CASE OLD.status
        WHEN 'submitted' THEN NEW.status IN ('processing','pending_manual_review','verified','merged_duplicate','rejected')
        WHEN 'processing' THEN NEW.status IN ('pending_manual_review','verified','merged_duplicate','rejected')
        WHEN 'pending_manual_review' THEN NEW.status IN ('verified','merged_duplicate','rejected')
        WHEN 'verified' THEN NEW.status IN ('assigned_to_task','merged_duplicate')
        WHEN 'assigned_to_task' THEN NEW.status IN ('repaired_by_contractor','verified')
        WHEN 'repaired_by_contractor' THEN NEW.status IN ('awaiting_inspection','assigned_to_task','verified')
        WHEN 'awaiting_inspection' THEN NEW.status IN ('repaired','assigned_to_task','verified')
        ELSE FALSE END) THEN RAISE EXCEPTION 'Invalid report transition: % -> %', OLD.status, NEW.status;
    END IF;
    IF NEW.status='assigned_to_task' AND NOT EXISTS (
        SELECT FROM repair_task_items WHERE report_id=NEW.id AND active
    ) THEN RAISE EXCEPTION 'Assignment requires an active task item'; END IF;
    IF NEW.status='repaired' AND NOT EXISTS (
        SELECT FROM task_inspections i JOIN repair_task_items t ON t.id=i.item_id
        WHERE t.report_id=NEW.id AND t.active AND i.is_positive_evaluation
    ) THEN RAISE EXCEPTION 'Positive inspection required'; END IF;
    IF NEW.status='merged_duplicate' THEN
        IF EXISTS (SELECT FROM road_reports WHERE parent_report_id=NEW.id) OR NOT EXISTS (
            SELECT FROM road_reports p JOIN damage_catalog a ON a.id=p.catalog_id
            JOIN damage_catalog b ON b.id=NEW.catalog_id AND b.category=a.category
            WHERE p.id=NEW.parent_report_id AND p.id<>NEW.id AND p.parent_report_id IS NULL
            AND p.status NOT IN ('merged_duplicate','rejected','repaired')
            AND ST_DWithin(p.geom::geography,NEW.geom::geography,10)
        ) THEN RAISE EXCEPTION 'Invalid duplicate target'; END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_report BEFORE INSERT OR UPDATE ON road_reports
FOR EACH ROW EXECUTE FUNCTION patch_guard_report();

CREATE FUNCTION patch_audit_report() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE actor uuid := nullif(current_setting('patch.actor', true),'')::uuid;
DECLARE reason text := nullif(current_setting('patch.reason', true),'');
BEGIN
    IF TG_OP='UPDATE' AND NEW.status=OLD.status AND NEW.official_priority=OLD.official_priority THEN RETURN NULL; END IF;
    INSERT INTO report_history (report_id,changed_by_user_id,old_status,new_status,old_priority,new_priority,change_reason)
    VALUES (NEW.id,actor,OLD.status,NEW.status,OLD.official_priority,NEW.official_priority,reason);
    IF TG_OP='UPDATE' AND NEW.status<>OLD.status THEN
        INSERT INTO notifications (recipient_user_id,sender_user_id,type,title,message,related_report_id)
        SELECT r.user_id,actor,'report_status_changed','Промяна по сигнал',NEW.status::text,r.id
        FROM road_reports r WHERE (r.id=NEW.id OR r.parent_report_id=NEW.id) AND r.user_id IS NOT NULL;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER audit_report AFTER INSERT OR UPDATE ON road_reports FOR EACH ROW EXECUTE FUNCTION patch_audit_report();

CREATE FUNCTION patch_guard_item() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r road_reports; t repair_tasks;
BEGIN
    SELECT * INTO STRICT t FROM repair_tasks WHERE id=NEW.task_id FOR UPDATE;
    SELECT * INTO STRICT r FROM road_reports WHERE id=NEW.report_id FOR UPDATE;
    IF t.status<>'assigned' OR r.status<>'verified' OR NOT NEW.active THEN
        RAISE EXCEPTION 'Expected an assigned task and verified report';
    END IF;
    IF NOT EXISTS (SELECT FROM contracts c JOIN contractors f ON f.id=c.contractor_id
       JOIN contract_categories s ON s.contract_id=c.id JOIN damage_catalog d ON d.category=s.category
       WHERE c.id=t.contract_id AND d.id=r.catalog_id AND c.is_active AND f.is_active
       AND (statement_timestamp() AT TIME ZONE 'Europe/Sofia')::date BETWEEN c.valid_from AND c.valid_until)
    THEN RAISE EXCEPTION 'Contract inactive, expired or outside scope'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER validate_item BEFORE INSERT ON repair_task_items FOR EACH ROW EXECUTE FUNCTION patch_guard_item();
CREATE FUNCTION patch_assign_report() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE road_reports SET status='assigned_to_task' WHERE id=NEW.report_id;
    RETURN NULL;
END $$;
CREATE TRIGGER assign_report AFTER INSERT ON repair_task_items FOR EACH ROW EXECUTE FUNCTION patch_assign_report();

CREATE FUNCTION patch_guard_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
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
             WHERE c.id=t.contract_id AND u.id=NEW.contractor_user_id AND u.role='contractor' AND u.is_active)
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
CREATE TRIGGER validate_inspection BEFORE INSERT OR UPDATE ON task_inspections
FOR EACH ROW EXECUTE FUNCTION patch_guard_inspection();

CREATE FUNCTION patch_sync_inspection() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER sync_inspection AFTER INSERT OR UPDATE ON task_inspections FOR EACH ROW EXECUTE FUNCTION patch_sync_inspection();

CREATE FUNCTION patch_guard_task() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='INSERT' THEN
        IF NEW.status<>'assigned' OR NEW.deadline<=statement_timestamp() OR NOT EXISTS (
            SELECT FROM users WHERE id=NEW.assigned_by_user_id AND role='municipal_official' AND is_active)
        OR NOT EXISTS (SELECT FROM contracts c JOIN contractors f ON f.id=c.contractor_id
            WHERE c.id=NEW.contract_id AND c.is_active AND f.is_active
            AND (statement_timestamp() AT TIME ZONE 'Europe/Sofia')::date BETWEEN c.valid_from AND c.valid_until)
        THEN RAISE EXCEPTION 'Invalid assignment'; END IF;
        RETURN NEW;
    END IF;
    IF OLD.status IN ('approved','cancelled','declined') OR NEW.contract_id<>OLD.contract_id
    THEN RAISE EXCEPTION 'Closed task or contract change'; END IF;
    IF NEW.status='approved' AND (NOT EXISTS (SELECT FROM repair_task_items WHERE task_id=NEW.id)
       OR EXISTS (SELECT FROM repair_task_items i JOIN road_reports r ON r.id=i.report_id
        WHERE i.task_id=NEW.id AND r.status<>'repaired'))
    THEN RAISE EXCEPTION 'All items require approval'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_task BEFORE INSERT OR UPDATE ON repair_tasks FOR EACH ROW EXECUTE FUNCTION patch_guard_task();

CREATE FUNCTION patch_task_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE event notification_type;
BEGIN
    IF TG_OP='UPDATE' AND NEW.status=OLD.status AND NEW.revision_count=OLD.revision_count THEN RETURN NULL; END IF;
    event := CASE WHEN TG_OP='INSERT' THEN 'task_assigned'
                  WHEN NEW.status='cancelled' THEN 'task_cancelled'
                  WHEN NEW.status IN ('postpone_requested','declined') THEN 'contractor_explanation'
                  WHEN NEW.status='completed_pending_inspection' THEN 'awaiting_inspection'
                  WHEN NEW.status='approved' THEN 'inspection_approved'
                  WHEN NEW.status IN ('rework_required','inspection_declined') THEN 'inspection_rejected'
                  ELSE 'task_updated' END;
    INSERT INTO notifications (recipient_user_id,sender_user_id,type,title,message,related_task_id)
        SELECT u.id,nullif(current_setting('patch.actor',true),'')::uuid,event,NEW.task_number,NEW.status::text,NEW.id
        FROM users u JOIN contracts c ON c.id=NEW.contract_id WHERE u.is_active
        AND (u.id=NEW.assigned_by_user_id OR u.contractor_id=c.contractor_id);
    RETURN NULL;
END $$;
CREATE TRIGGER task_events AFTER INSERT OR UPDATE ON repair_tasks FOR EACH ROW EXECUTE FUNCTION patch_task_event();

CREATE FUNCTION patch_guard_selection() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.is_selected AND NOT EXISTS (SELECT FROM road_reports WHERE id=NEW.report_id AND catalog_id=NEW.catalog_id)
    THEN RAISE EXCEPTION 'Selected detection must match the reported problem'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_selection BEFORE INSERT OR UPDATE ON damage_detections FOR EACH ROW EXECUTE FUNCTION patch_guard_selection();

CREATE VIEW patch_public_map AS
 SELECT r.id,r.district_id,r.street_id,r.geom,d.damage_code,d.name_bg,r.status,r.official_priority,r.created_at
 FROM road_reports r JOIN damage_catalog d ON d.id=r.catalog_id
 WHERE r.status IN ('verified','assigned_to_task','repaired_by_contractor','awaiting_inspection','repaired');
CREATE VIEW patch_district_stats AS SELECT district_id,status,count(*) AS report_count
 FROM patch_public_map GROUP BY district_id,status;
CREATE VIEW patch_report_progress AS
 SELECT r.id,r.parent_report_id,r.status,COALESCE(p.status,r.status) AS effective_status,
 (SELECT count(*)+1 FROM road_reports child WHERE child.parent_report_id=COALESCE(r.parent_report_id,r.id)) AS submission_count
 FROM road_reports r LEFT JOIN road_reports p ON p.id=r.parent_report_id;

GRANT SELECT ON patch_public_map, patch_district_stats TO patch_reader, patch_app;
GRANT SELECT ON patch_report_progress, report_history TO patch_app;
GRANT SELECT, INSERT, UPDATE ON users, city_districts, streets, damage_catalog, contractors, contracts, contract_categories,
 road_reports, damage_detections, boq_items, repair_tasks, repair_task_items, task_inspections, notifications TO patch_app;
GRANT USAGE, SELECT ON SEQUENCE streets_id_seq, city_districts_id_seq, damage_catalog_id_seq, contract_categories_id_seq TO patch_app;
