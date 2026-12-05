REVOKE USAGE, SELECT ON SEQUENCE streets_id_seq, city_districts_id_seq, damage_catalog_id_seq, contract_categories_id_seq FROM patch_app;
REVOKE SELECT, INSERT, UPDATE ON users, city_districts, streets, damage_catalog, contractors, contracts, contract_categories,
 road_reports, damage_detections, boq_items, repair_tasks, repair_task_items, task_inspections, notifications FROM patch_app;
REVOKE SELECT ON report_history FROM patch_app;
DROP VIEW patch_report_progress, patch_district_stats, patch_public_map;
DROP TRIGGER guard_selection ON damage_detections;
DROP TRIGGER task_events ON repair_tasks;
DROP TRIGGER guard_task ON repair_tasks;
DROP FUNCTION patch_guard_selection(), patch_task_event(), patch_guard_task();
DROP TRIGGER sync_inspection ON task_inspections;
DROP TRIGGER validate_inspection ON task_inspections;
DROP TRIGGER assign_report ON repair_task_items;
DROP TRIGGER validate_item ON repair_task_items;
DROP TRIGGER audit_report ON road_reports;
DROP TRIGGER guard_report ON road_reports;
DROP TRIGGER locate_report ON road_reports;
DROP TRIGGER touch_report ON road_reports;
DROP TRIGGER touch_task ON repair_tasks;
DROP TRIGGER touch_user ON users;
DROP FUNCTION patch_sync_inspection(), patch_guard_inspection(), patch_assign_report(), patch_guard_item(),
 patch_audit_report(), patch_guard_report(), patch_report_location(), patch_touch();
DROP INDEX report_location_metres, street_location_metres;
