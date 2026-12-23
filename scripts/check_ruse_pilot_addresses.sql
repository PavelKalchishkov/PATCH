-- Historical offline PostGIS verification query for the one-off Ruse pilot import.
-- Not used by the running web application; expects the temporary pilot staging tables
-- (street_import, street_segment) and the checked-in zone GeoJSON passed as :drafts.
-- Coordinates are longitude, latitude (EPSG:4326). Distances are in metres.
\set snapshot '89fff3ed3f65952e9c70c459466bdbad305dabe79da34c10569336df3580c7ca'
SELECT EXISTS (SELECT FROM street_import WHERE snapshot = :'snapshot') AS snapshot_loaded \gset
\if :snapshot_loaded
\else
    \echo 'Missing reference snapshot for the Ruse pilot'
    \quit 1
\endif
WITH samples(place, lon, lat) AS (
    VALUES
        ('Дирекция на ПП', 25.95016405, 43.84355978),
        ('Туристически център', 25.95414940, 43.85019578),
        ('Shell България 9', 25.958259, 43.833046),
        ('бл. Лисец', 25.9704097, 43.8445567),
        ('бл. Клисура', 25.9694010, 43.8422477),
        ('бл. Брацигово', 25.9690635, 43.8416440),
        ('Чипровци × Тича', 25.9754207, 43.8454665),
        ('Общ връх Родина 1 и 2', 25.9714606, 43.8444115)
), points AS (
    SELECT place, ST_SetSRID(ST_MakePoint(lon, lat), 4326) AS geom FROM samples
), zones AS (
    SELECT feature->'properties'->>'name' AS name, ST_GeomFromGeoJSON(feature->'geometry') AS geom
    FROM jsonb_array_elements(:'drafts'::jsonb->'features') AS feature
)
SELECT p.place, nearby.candidates, covered.zones
FROM points p
LEFT JOIN LATERAL (
    SELECT string_agg(concat(label, ' ', round(metres::numeric, 2), ' m'), ', ' ORDER BY metres, label) AS candidates
    FROM (
        SELECT coalesce(s.name_bg, s.name, 'без име') AS label,
               min(ST_Distance(s.geom::geography, p.geom::geography)) AS metres
        FROM street_segment s
        WHERE s.snapshot = :'snapshot'
          AND s.road_group = 'street' AND ST_DWithin(s.geom::geography, p.geom::geography, 30)
        GROUP BY 1
    ) AS by_label
) AS nearby ON true
LEFT JOIN LATERAL (
    SELECT string_agg(d.name, ', ' ORDER BY d.name) AS zones
    FROM zones d WHERE ST_Covers(d.geom, p.geom)
) AS covered ON true
ORDER BY p.place;
