from django.db import migrations


# The web role needs sessions and the prototype features during the staged cutover.
# Obtain sequence names from PostgreSQL, including implicit ManyToMany tables.
WEB_TABLES = """
    django_session django_admin_log
    users_groups users_user_permissions contractor_profiles contractor_teams contractor_teams_members
    prototype_road_reports prototype_report_history report_votes report_confirmations report_submissions
    prototype_damage_catalog prototype_damage_detections prototype_boq_items
    prototype_repair_tasks prototype_repair_tasks_damages task_history task_photos vision_jobs
""".split()


def access(schema_editor, grant):
    with schema_editor.connection.cursor() as cursor:
        for table in WEB_TABLES:
            permission = "SELECT, INSERT, UPDATE, DELETE"
            change_access(cursor, table, permission, "TABLE", grant)
            if table != "django_session":
                cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
                sequence = cursor.fetchone()[0]
                if sequence:
                    change_access(cursor, sequence, "USAGE, SELECT", "SEQUENCE", grant)
        for table in ("auth_group", "auth_permission", "auth_group_permissions", "django_content_type", "django_migrations"):
            change_access(cursor, table, "SELECT", "TABLE", grant)


def change_access(cursor, name, privileges, kind, grant):
    if grant:
        cursor.execute(f"GRANT {privileges} ON {kind} {name} TO patch_app")
    else:
        cursor.execute(f"REVOKE {privileges} ON {kind} {name} FROM patch_app")


def forwards(apps, schema_editor):
    access(schema_editor, True)


def backwards(apps, schema_editor):
    access(schema_editor, False)


class Migration(migrations.Migration):
    dependencies = [
        ("registry", "0005_reporting"), ("admin", "0003_logentry_add_action_flag_choices"),
        ("sessions", "0001_initial"), ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [migrations.RunPython(forwards, backwards)]
