from django.db import migrations


UP = """
CREATE TABLE outside_streets_state (
    id smallint PRIMARY KEY CHECK (id = 1),
    source_hash text NOT NULL DEFAULT '',
    zones_hash text NOT NULL DEFAULT '',
    city_boundary geometry(Geometry, 4326),
    zones_union geometry(Geometry, 4326),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);

CREATE TABLE outside_streets (
    id text PRIMARY KEY,
    name text,
    geom geometry(LineString, 4326) NOT NULL
);

CREATE INDEX idx_outside_streets_geom ON outside_streets USING GIST (geom);
CREATE INDEX idx_outside_streets_geog ON outside_streets USING GIST ((geom::geography));

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE outside_streets, outside_streets_state TO patch_app;
GRANT SELECT ON TABLE outside_streets, outside_streets_state TO patch_reader;

CREATE OR REPLACE VIEW patch_heat_cells AS
WITH bounded AS (
    SELECT m.geom, m.official_priority, d.estimated_repair_cost
    FROM patch_public_map m
    LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
    WHERE ST_X(m.geom) BETWEEN 21.0 AND 30.0
      AND ST_Y(m.geom) BETWEEN 40.0 AND 46.0
), points AS (
    SELECT CASE
               WHEN ST_X(geom) BETWEEN 21.0 AND 30.0 AND ST_Y(geom) BETWEEN 40.0 AND 46.0
               THEN ST_Transform(geom, 32635)
           END AS point,
           official_priority,
           estimated_repair_cost
    FROM bounded
), cells AS (
    SELECT floor(ST_X(point) / 100)::integer AS x, floor(ST_Y(point) / 100)::integer AS y,
           count(*) AS reports, max(official_priority) AS highest_priority,
           count(estimated_repair_cost) AS estimated_reports, sum(estimated_repair_cost) AS estimated_eur
    FROM points
    WHERE point IS NOT NULL
    GROUP BY 1, 2
)
SELECT ST_Transform(ST_MakeEnvelope(x*100, y*100, (x+1)*100, (y+1)*100, 32635), 4326) AS geom,
       reports, highest_priority, estimated_reports, estimated_eur
FROM cells;
"""

DOWN = """
CREATE OR REPLACE VIEW patch_heat_cells AS
WITH points AS (
    SELECT ST_Transform(m.geom, 32635) AS point, m.official_priority, d.estimated_repair_cost
    FROM patch_public_map m
    LEFT JOIN damage_detections d ON d.report_id = m.id AND d.is_selected
), cells AS (
    SELECT floor(ST_X(point) / 100)::integer AS x, floor(ST_Y(point) / 100)::integer AS y,
           count(*) AS reports, max(official_priority) AS highest_priority,
           count(estimated_repair_cost) AS estimated_reports, sum(estimated_repair_cost) AS estimated_eur
    FROM points GROUP BY 1, 2
)
SELECT ST_Transform(ST_MakeEnvelope(x*100, y*100, (x+1)*100, (y+1)*100, 32635), 4326) AS geom,
       reports, highest_priority, estimated_reports, estimated_eur FROM cells;

REVOKE SELECT ON TABLE outside_streets, outside_streets_state FROM patch_reader;
REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE outside_streets, outside_streets_state FROM patch_app;
DROP TABLE outside_streets, outside_streets_state;
"""


class Migration(migrations.Migration):
    dependencies = [("registry", "0026_detection_length_nonnegative")]
    operations = [migrations.RunSQL(UP, DOWN)]
