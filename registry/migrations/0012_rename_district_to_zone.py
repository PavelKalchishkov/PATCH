from django.db import migrations, models

# The location trigger's body is stored as text, so PostgreSQL does not follow the renames inside it.
LOCATE_REPORT = """
CREATE OR REPLACE FUNCTION patch_report_location() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE matched integer[];
BEGIN
    IF ST_IsEmpty(NEW.geom) OR abs(ST_X(NEW.geom)) > 180 OR abs(ST_Y(NEW.geom)) > 90 THEN
        RAISE EXCEPTION 'Expected valid longitude and latitude';
    END IF;
    IF NEW.{column} IS NULL THEN
        SELECT array_agg(id ORDER BY id) INTO matched FROM {table}
          WHERE ST_Covers(boundary_geom, NEW.geom);
        IF COALESCE(cardinality(matched), 0) <> 1 THEN
            RAISE EXCEPTION 'GPS needs exactly one covering {noun}, or an explicit covering {noun}';
        END IF;
        NEW.{column} := matched[1];
    ELSIF NOT EXISTS (SELECT FROM {table} WHERE id=NEW.{column} AND ST_Covers(boundary_geom,NEW.geom)) THEN
        RAISE EXCEPTION 'GPS outside specified {noun}';
    END IF;
    IF NEW.street_id IS NULL THEN
        SELECT id INTO NEW.street_id FROM streets
         WHERE {column}=NEW.{column} AND ST_DWithin(line_geom::geography,NEW.geom::geography,30)
         ORDER BY ST_Distance(line_geom::geography,NEW.geom::geography), id LIMIT 1;
    ELSIF NOT EXISTS (SELECT FROM streets WHERE id=NEW.street_id AND {column}=NEW.{column}) THEN
        RAISE EXCEPTION 'Street belongs to another {noun}';
    END IF;
    RETURN NEW;
END $$;
"""

VIEWS = ("patch_public_map", "patch_zone_stats", "patch_street_budget")


class Migration(migrations.Migration):
    """Rename "district" to "zone" in the registry, keeping every row, grant and trigger."""

    dependencies = [("registry", "0011_allow_zone_delete")]
    operations = [
        migrations.RenameModel("CityDistrict", "Zone"),
        migrations.AlterModelTable("zone", "zones"),
        migrations.RenameField("street", "district", "zone"),
        migrations.RenameField("roadreport", "district", "zone"),
        migrations.RunSQL(
            "ALTER INDEX reports_district_street_status RENAME TO reports_zone_street_status",
            "ALTER INDEX reports_zone_street_status RENAME TO reports_district_street_status",
            state_operations=[
                migrations.RemoveIndex("roadreport", "reports_district_street_status"),
                migrations.AddIndex("roadreport", models.Index(
                    fields=["zone", "street", "status"], name="reports_zone_street_status")),
            ],
        ),
        migrations.RunSQL(
            "ALTER TABLE streets RENAME CONSTRAINT street_unique_per_district TO street_unique_per_zone",
            "ALTER TABLE streets RENAME CONSTRAINT street_unique_per_zone TO street_unique_per_district",
            state_operations=[
                migrations.RemoveConstraint("street", "street_unique_per_district"),
                migrations.AddConstraint("street", models.UniqueConstraint(
                    fields=["zone", "street_type", "name_bg"], name="street_unique_per_zone")),
            ],
        ),
        migrations.RunSQL(
            ["ALTER SEQUENCE city_districts_id_seq RENAME TO zones_id_seq",
             "ALTER VIEW patch_district_stats RENAME TO patch_zone_stats",
             *[f"ALTER VIEW {view} RENAME COLUMN district_id TO zone_id" for view in VIEWS],
             LOCATE_REPORT.format(column="zone_id", table="zones", noun="zone")],
            [LOCATE_REPORT.format(column="district_id", table="city_districts", noun="district"),
             *[f"ALTER VIEW {view} RENAME COLUMN zone_id TO district_id" for view in VIEWS],
             "ALTER VIEW patch_zone_stats RENAME TO patch_district_stats",
             "ALTER SEQUENCE zones_id_seq RENAME TO city_districts_id_seq"],
        ),
    ]
