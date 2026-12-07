from django.db import migrations


class Migration(migrations.Migration):
    # repairs.0004 reads the old field name, so it has to run before this rename.
    dependencies = [("reports", "0004_prototype_tables"), ("repairs", "0004_one_task_per_report")]
    operations = [migrations.RenameField("roadreport", "district", "zone")]
