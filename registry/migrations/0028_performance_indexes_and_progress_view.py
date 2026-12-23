import django.contrib.postgres.indexes
from django.db import migrations, models


UP_SQL = """
CREATE INDEX street_active_location_metres
    ON streets USING gist ((line_geom::geography))
    WHERE is_active;

CREATE OR REPLACE VIEW patch_report_progress AS
WITH child_counts AS (
    SELECT parent_report_id, count(*) AS child_count
    FROM road_reports
    WHERE parent_report_id IS NOT NULL
    GROUP BY parent_report_id
)
SELECT r.id,
       r.parent_report_id,
       r.status,
       COALESCE(p.status, r.status) AS effective_status,
       COALESCE(c.child_count, 0) + 1 AS submission_count
FROM road_reports r
LEFT JOIN road_reports p ON p.id = r.parent_report_id
LEFT JOIN child_counts c ON c.parent_report_id = COALESCE(r.parent_report_id, r.id);
"""

DOWN_SQL = """
CREATE OR REPLACE VIEW patch_report_progress AS
 SELECT r.id,r.parent_report_id,r.status,COALESCE(p.status,r.status) AS effective_status,
 (SELECT count(*)+1 FROM road_reports child WHERE child.parent_report_id=COALESCE(r.parent_report_id,r.id)) AS submission_count
 FROM road_reports r LEFT JOIN road_reports p ON p.id=r.parent_report_id;

DROP INDEX street_active_location_metres;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0027_outside_streets_and_heat_cells"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="street",
            index=django.contrib.postgres.indexes.GistIndex(
                condition=models.Q(("is_active", True)),
                fields=["line_geom"],
                name="street_active_line_geom_gist",
            ),
        ),
        migrations.AddIndex(
            model_name="contract",
            index=models.Index(
                fields=["contractor", "is_active", "valid_from", "valid_until"],
                name="contract_active_window",
            ),
        ),
        migrations.AddIndex(
            model_name="roadreport",
            index=models.Index(
                fields=["status", "-created_at"],
                name="reports_status_created",
            ),
        ),
        migrations.AddIndex(
            model_name="repairtask",
            index=models.Index(
                fields=["status", "deadline"],
                name="task_status_deadline",
            ),
        ),
        migrations.AddConstraint(
            model_name="repairtask",
            constraint=models.UniqueConstraint(
                fields=("serial",),
                name="repair_task_serial_unique",
            ),
        ),
        migrations.AddIndex(
            model_name="notification",
            index=models.Index(
                fields=["type", "related_task"],
                name="notification_type_task",
            ),
        ),
        migrations.AddIndex(
            model_name="notification",
            index=models.Index(
                fields=["recipient_user", "-created_at"],
                name="notification_recipient_created",
            ),
        ),
        migrations.RunSQL(UP_SQL, DOWN_SQL),
    ]
