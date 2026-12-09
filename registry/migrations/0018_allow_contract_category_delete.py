from django.db import migrations


class Migration(migrations.Migration):
    """Allow the web role to remove covered categories when updating a contract."""

    dependencies = [("registry", "0017_catalog_types_and_methods")]
    operations = [
        migrations.RunSQL(
            "GRANT DELETE ON contract_categories TO patch_app",
            "REVOKE DELETE ON contract_categories FROM patch_app",
        ),
    ]
