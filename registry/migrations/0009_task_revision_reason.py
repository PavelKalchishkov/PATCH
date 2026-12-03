from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registry", "0008_measured_estimates")]
    operations = [
        migrations.AddField(model_name="repairtask", name="revision_reason",
                            field=models.TextField(blank=True, null=True)),
    ]
