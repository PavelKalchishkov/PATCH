from django.db import migrations


REVOKE_DELETE_TABLES = (
    "django_admin_log",
    "users_groups",
    "users_user_permissions",
    "prototype_road_reports",
    "prototype_report_history",
    "report_votes",
    "report_confirmations",
    "prototype_damage_catalog",
    "prototype_damage_detections",
    "prototype_boq_items",
    "prototype_repair_tasks",
    "prototype_repair_tasks_damages",
    "task_history",
    "task_photos",
)


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table in REVOKE_DELETE_TABLES:
            cursor.execute(f"REVOKE DELETE ON TABLE {table} FROM patch_app")


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table in REVOKE_DELETE_TABLES:
            cursor.execute(f"GRANT DELETE ON TABLE {table} TO patch_app")


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0029_spam_flag_and_admin_report_delete"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
