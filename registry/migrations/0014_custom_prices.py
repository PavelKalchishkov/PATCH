from django.db import migrations, models

from registry.models import BASE_PRICES, DAMAGE_NAMES


def use_price_list(apps, schema_editor):
    """Replace the 25 EUR placeholders with price-list rates, or nothing where the list has none."""
    catalog = apps.get_model("registry", "DamageCatalog").objects.using(schema_editor.connection.alias)
    for code in DAMAGE_NAMES:
        catalog.filter(damage_code=code).update(base_price_per_unit=BASE_PRICES.get(code))
    # The price list measures crack repair by area.
    catalog.filter(damage_code="CRACK").update(unit_of_measure="м²")


def restore_placeholders(apps, schema_editor):
    catalog = apps.get_model("registry", "DamageCatalog").objects.using(schema_editor.connection.alias)
    catalog.filter(base_price_per_unit=None).update(base_price_per_unit=25)


class Migration(migrations.Migration):
    dependencies = [("registry", "0013_close_and_purge_zones")]
    operations = [
        migrations.AlterField("damagecatalog", "base_price_per_unit",
                              models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
        migrations.AddField("damagecatalog", "custom_price",
                            models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
        migrations.AddConstraint("damagecatalog", models.CheckConstraint(
            condition=models.Q(("custom_price__gte", 0)), name="catalog_custom_nonnegative")),
        migrations.RunPython(use_price_list, restore_placeholders),
    ]
