from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models

# A report outside every zone is now kept without one. Everything else is checked as before.
LOCATE_REPORT = """
CREATE OR REPLACE FUNCTION patch_report_location() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE matched integer[];
BEGIN
    IF ST_IsEmpty(NEW.geom) OR abs(ST_X(NEW.geom)) > 180 OR abs(ST_Y(NEW.geom)) > 90 THEN
        RAISE EXCEPTION 'Expected valid longitude and latitude';
    END IF;
    IF NEW.zone_id IS NULL THEN
        SELECT array_agg(id ORDER BY id) INTO matched FROM zones WHERE ST_Covers(boundary_geom, NEW.geom);
        IF cardinality(matched) > 1 THEN
            RAISE EXCEPTION 'GPS is covered by several zones, so one must be specified';
        END IF;
        NEW.zone_id := matched[1];
    ELSIF NOT EXISTS (SELECT FROM zones WHERE id=NEW.zone_id AND ST_Covers(boundary_geom,NEW.geom)) THEN
        RAISE EXCEPTION 'GPS outside specified zone';
    END IF;
    IF NEW.street_id IS NULL THEN
        SELECT id INTO NEW.street_id FROM streets
         WHERE zone_id=NEW.zone_id AND ST_DWithin(line_geom::geography,NEW.geom::geography,30)
         ORDER BY ST_Distance(line_geom::geography,NEW.geom::geography), id LIMIT 1;
    ELSIF NOT EXISTS (SELECT FROM streets WHERE id=NEW.street_id AND zone_id=NEW.zone_id) THEN
        RAISE EXCEPTION 'Street belongs to another zone';
    END IF;
    RETURN NEW;
END $$;
"""

PREVIOUS = import_module("registry.migrations.0012_rename_district_to_zone").LOCATE_REPORT.format(
    column="zone_id", table="zones", noun="zone")


class Migration(migrations.Migration):
    dependencies = [("registry", "0014_custom_prices")]
    operations = [
        migrations.AlterField("roadreport", "zone", models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to="registry.zone")),
        migrations.RunSQL(LOCATE_REPORT, PREVIOUS),
    ]
