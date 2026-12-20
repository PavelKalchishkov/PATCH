import django.db.models.deletion
from django.db import migrations, models


def prune_orphans_forward(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DELETE FROM vision_jobs WHERE report_id NOT IN (SELECT id FROM road_reports)")


def prune_orphans_backward(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DELETE FROM vision_jobs WHERE report_id NOT IN (SELECT id FROM prototype_road_reports)")


class Migration(migrations.Migration):

    dependencies = [
        ("vision", "0001_initial"),
        ("registry", "0030_tighten_patch_app_grants"),
    ]

    operations = [
        migrations.RunPython(prune_orphans_forward, prune_orphans_backward),
        migrations.AlterField(
            model_name="visionjob",
            name="report",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="vision_jobs",
                to="registry.roadreport",
            ),
        ),
        migrations.AddField(
            model_name="visionjob",
            name="attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="visionjob",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.AddIndex(
            model_name="visionjob",
            index=models.Index(fields=["status", "created_at"], name="vision_jobs_status_created"),
        ),
    ]
