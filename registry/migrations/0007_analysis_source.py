from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("registry", "0006_site_access")]
    operations = [
        migrations.AddField(
            model_name="damagedetection", name="analysis_source",
            field=models.CharField(max_length=80, blank=True, default=""),
        ),
        migrations.AddField(
            model_name="roadreport", name="source_report",
            field=models.ForeignKey(to="registry.roadreport", related_name="derived_reports", null=True,
                                    blank=True, on_delete=django.db.models.deletion.PROTECT),
        ),
        migrations.AddField(
            model_name="damagedetection", name="estimated_length_m",
            field=models.DecimalField(max_digits=7, decimal_places=3, null=True),
        ),
    ]
