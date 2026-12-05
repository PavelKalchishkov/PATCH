from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0001_initial")]
    operations = [
        migrations.RunSQL(
            """CREATE TYPE user_role AS ENUM ('citizen', 'municipal_official', 'contractor', 'admin');
CREATE TYPE issue_category AS ENUM ('road_surface', 'sidewalk_curb', 'street_lighting', 'traffic_signaling', 'trees_greenery', 'public_facilities');
CREATE TYPE report_status AS ENUM ('submitted', 'processing', 'pending_manual_review', 'verified', 'merged_duplicate', 'assigned_to_task', 'repaired_by_contractor', 'awaiting_inspection', 'repaired', 'rejected');
CREATE TYPE severity_level AS ENUM ('low', 'medium', 'high', 'critical');
CREATE TYPE task_status AS ENUM ('assigned', 'accepted', 'postpone_requested', 'declined', 'completed_pending_inspection', 'inspection_accepted', 'inspection_declined', 'approved', 'rework_required', 'cancelled');
CREATE TYPE notification_type AS ENUM ('task_assigned', 'task_updated', 'task_cancelled', 'contractor_explanation', 'awaiting_inspection', 'inspection_approved', 'inspection_rejected', 'report_status_changed');""",
            """DROP TYPE user_role;
DROP TYPE issue_category;
DROP TYPE report_status;
DROP TYPE severity_level;
DROP TYPE task_status;
DROP TYPE notification_type;""",
        )
    ]
