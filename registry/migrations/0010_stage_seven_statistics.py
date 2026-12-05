from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0009_task_revision_reason")]
    operations = [migrations.RunSQL(
        """
        CREATE VIEW patch_heat_cells AS
        WITH points AS (
            SELECT ST_Transform(m.geom, 32635) AS point, m.official_priority, d.estimated_repair_cost
            FROM patch_public_map m
            LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
        ), cells AS (
            SELECT floor(ST_X(point) / 100)::integer AS x, floor(ST_Y(point) / 100)::integer AS y,
                   count(*) AS reports, max(official_priority) AS highest_priority,
                   count(estimated_repair_cost) AS estimated_reports, sum(estimated_repair_cost) AS estimated_eur
            FROM points GROUP BY 1, 2
        )
        SELECT ST_Transform(ST_MakeEnvelope(x*100, y*100, (x+1)*100, (y+1)*100, 32635), 4326) AS geom,
               reports, highest_priority, estimated_reports, estimated_eur FROM cells;

        CREATE VIEW patch_first_response_stats AS
        WITH explanations AS (
            SELECT related_task_id, min(created_at) AS responded_at
            FROM notifications WHERE type='contractor_explanation' AND message IN ('postpone_requested', 'declined')
            GROUP BY related_task_id
        ), responses AS (
            SELECT t.created_at, least(t.accepted_at, e.responded_at) AS responded_at
            FROM repair_tasks t LEFT JOIN explanations e ON e.related_task_id=t.id
        )
        SELECT count(*) AS tasks, count(responded_at) AS responded,
               avg(extract(epoch FROM responded_at-created_at))/3600 AS mean_hours FROM responses;
        GRANT SELECT ON patch_heat_cells, patch_first_response_stats TO patch_app, patch_reader;
        """,
        "DROP VIEW patch_first_response_stats, patch_heat_cells;",
    )]
