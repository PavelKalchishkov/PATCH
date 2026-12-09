from django.db import migrations


class Migration(migrations.Migration):
    """The zone editor may remove an unused zone, so the web role needs DELETE on the zone table."""

    dependencies = [("registry", "0010_stage_seven_statistics")]
    operations = [
        migrations.RunSQL(
            "GRANT DELETE ON city_districts TO patch_app",
            "REVOKE DELETE ON city_districts FROM patch_app",
        ),
    ]
