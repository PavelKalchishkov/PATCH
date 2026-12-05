from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0004_workflow")]
    operations = [migrations.RunSQL(
        """
        CREATE VIEW patch_street_budget AS
        SELECT m.district_id,m.street_id,count(*) AS report_count,
               count(d.id) AS estimated_reports,sum(d.estimated_repair_cost) AS estimated_eur
        FROM patch_public_map m LEFT JOIN damage_detections d ON d.report_id=m.id AND d.is_selected
        WHERE m.status<>'repaired' GROUP BY m.district_id,m.street_id;
        GRANT SELECT ON patch_street_budget TO patch_app, patch_reader;

        CREATE FUNCTION patch_report_identity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.catalog_id<>OLD.catalog_id OR (OLD.parent_report_id IS NOT NULL AND
             OLD.parent_report_id IS DISTINCT FROM NEW.parent_report_id)
          THEN RAISE EXCEPTION 'Report subject and confirmed duplicate link are immutable'; END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER lock_report_identity BEFORE UPDATE ON road_reports
        FOR EACH ROW EXECUTE FUNCTION patch_report_identity();
        """,
        """
        DROP TRIGGER lock_report_identity ON road_reports;
        DROP FUNCTION patch_report_identity();
        DROP VIEW patch_street_budget;
        """
    )]
