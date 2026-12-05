from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0001_initial"), ("repairs", "0004_one_task_per_report")]
    operations = [
        migrations.AlterModelTable("repairtask", "prototype_repair_tasks"),
    ]
