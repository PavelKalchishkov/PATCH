from django.db import migrations


UP = """
CREATE TABLE IF NOT EXISTS patch_cache (
    cache_key varchar(255) NOT NULL PRIMARY KEY,
    value text NOT NULL,
    expires timestamp with time zone NOT NULL
);
CREATE INDEX IF NOT EXISTS patch_cache_expires ON patch_cache (expires);
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE patch_cache TO patch_app;
"""

DOWN = """
DROP TABLE IF EXISTS patch_cache;
"""


class Migration(migrations.Migration):
    dependencies = [("registry", "0022_contractor_and_contract_guards")]
    operations = [migrations.RunSQL(UP, DOWN)]
