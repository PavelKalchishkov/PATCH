from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("registry", "0001_initial"), ("damages", "0004_backfill_cost_estimates"), ("repairs", "0004_one_task_per_report")]
    operations = [
        migrations.AlterModelTable("damagecatalog", "prototype_damage_catalog"),
        migrations.AlterModelTable("damagedetection", "prototype_damage_detections"),
        migrations.AlterModelTable("boqitem", "prototype_boq_items"),
        migrations.RunSQL(
            "ALTER SEQUENCE damage_catalog_id_seq RENAME TO prototype_damage_catalog_id_seq",
            "ALTER SEQUENCE prototype_damage_catalog_id_seq RENAME TO damage_catalog_id_seq",
        ),
    ]
