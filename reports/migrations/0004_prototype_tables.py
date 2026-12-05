from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0001_initial"), ("reports", "0003_report_votes"), ("repairs", "0004_one_task_per_report"), ("vision", "0001_initial")]
    operations = [
        migrations.AlterModelTable("roadreport", "prototype_road_reports"),
        migrations.AlterModelTable("reporthistory", "prototype_report_history"),
    ]
