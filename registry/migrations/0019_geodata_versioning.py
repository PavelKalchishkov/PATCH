from importlib import import_module

import django.db.models.deletion
import django.db.models.functions.datetime
from django.db import migrations, models

LOCATE_REPORT = """
CREATE OR REPLACE FUNCTION patch_report_location() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE matched integer[];
BEGIN
    IF ST_IsEmpty(NEW.geom) OR abs(ST_X(NEW.geom)) > 180 OR abs(ST_Y(NEW.geom)) > 90 THEN
        RAISE EXCEPTION 'Expected valid longitude and latitude';
    END IF;
    IF NEW.zone_id IS NULL THEN
        SELECT array_agg(id ORDER BY id) INTO matched FROM zones WHERE is_active AND ST_Covers(boundary_geom, NEW.geom);
        IF cardinality(matched) > 1 THEN
            RAISE EXCEPTION 'GPS is covered by several zones, so one must be specified';
        END IF;
        NEW.zone_id := matched[1];
    ELSIF NOT EXISTS (SELECT FROM zones WHERE id=NEW.zone_id AND is_active AND ST_Covers(boundary_geom,NEW.geom)) THEN
        RAISE EXCEPTION 'GPS outside specified zone';
    END IF;
    IF NEW.street_id IS NULL THEN
        SELECT id INTO NEW.street_id FROM streets
         WHERE zone_id=NEW.zone_id AND is_active AND ST_DWithin(line_geom::geography,NEW.geom::geography,30)
         ORDER BY ST_Distance(line_geom::geography,NEW.geom::geography), id LIMIT 1;
    ELSIF NOT EXISTS (SELECT FROM streets WHERE id=NEW.street_id AND zone_id=NEW.zone_id AND is_active) THEN
        RAISE EXCEPTION 'Street belongs to another zone';
    END IF;
    RETURN NEW;
END $$;
"""

PREVIOUS_LOCATE = import_module("registry.migrations.0015_reports_outside_zones").LOCATE_REPORT

GRANTS_UP = """
GRANT SELECT, INSERT, UPDATE ON TABLE geodata_versions TO patch_app;
GRANT USAGE, SELECT ON SEQUENCE geodata_versions_id_seq TO patch_app;
GRANT SELECT ON TABLE geodata_versions TO patch_reader;
"""

GRANTS_DOWN = """
REVOKE SELECT ON TABLE geodata_versions FROM patch_reader;
REVOKE USAGE, SELECT ON SEQUENCE geodata_versions_id_seq FROM patch_app;
REVOKE SELECT, INSERT, UPDATE ON TABLE geodata_versions FROM patch_app;
"""


class Migration(migrations.Migration):
    dependencies = [("registry", "0018_allow_contract_category_delete")]

    operations = [
        migrations.CreateModel(
            name="GeodataVersion",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("source", models.CharField(max_length=255)),
                ("license", models.CharField(max_length=255)),
                ("source_sha256", models.CharField(max_length=64)),
                ("snapshot_sha256", models.CharField(max_length=64, unique=True)),
                ("source_timestamp", models.DateTimeField(blank=True, null=True)),
                ("is_active", models.BooleanField(db_default=False, default=False)),
                ("notes", models.TextField(blank=True, null=True)),
                ("imported_at", models.DateTimeField(db_default=django.db.models.functions.datetime.Now())),
            ],
            options={
                "db_table": "geodata_versions",
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("is_active", True)),
                        fields=("is_active",),
                        name="one_active_geodata_version",
                    )
                ],
            },
        ),
        migrations.AddField(
            model_name="zone",
            name="external_id",
            field=models.CharField(blank=True, db_index=True, max_length=120, null=True),
        ),
        migrations.AddField(
            model_name="zone",
            name="is_active",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="zone",
            name="source_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="registry.geodataversion",
            ),
        ),
        migrations.AddField(
            model_name="street",
            name="external_id",
            field=models.CharField(blank=True, db_index=True, max_length=120, null=True),
        ),
        migrations.AddField(
            model_name="street",
            name="is_active",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="street",
            name="source_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="registry.geodataversion",
            ),
        ),
        migrations.RunSQL(LOCATE_REPORT, PREVIOUS_LOCATE),
        migrations.RunSQL(GRANTS_UP, GRANTS_DOWN),
    ]
