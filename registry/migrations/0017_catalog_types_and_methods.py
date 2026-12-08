from django.db import migrations

from registry.catalog import NEW_CATALOG_CODES, sync_catalog


def forwards(apps, schema_editor):
    alias = schema_editor.connection.alias
    catalog_model = apps.get_model("registry", "DamageCatalog")
    book = apps.get_model("registry", "PriceBook").objects.using(alias).order_by("-pk").first()
    sync_catalog(catalog_model=catalog_model, book=book, using=alias)


def backwards(apps, schema_editor):
    alias = schema_editor.connection.alias
    catalog_model = apps.get_model("registry", "DamageCatalog")
    report_model = apps.get_model("registry", "RoadReport")
    detection_model = apps.get_model("registry", "DamageDetection")
    used_ids = set(report_model.objects.using(alias).values_list("catalog_id", flat=True))
    used_ids.update(detection_model.objects.using(alias).values_list("catalog_id", flat=True))
    catalog_model.objects.using(alias).filter(damage_code__in=NEW_CATALOG_CODES).exclude(pk__in=used_ids).delete()


class Migration(migrations.Migration):
    dependencies = [("registry", "0016_contractor_work")]
    operations = [
        migrations.RunPython(forwards, backwards),
    ]
