"""Build the full Ruse zones GeoJSON from verified drafts and OSM major roads."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
def _setup_django() -> None:
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "PATCH.settings")
    import django

    django.setup()


MAJOR_ROAD_KINDS = ("trunk", "primary", "secondary", "tertiary")

DRAFT_RENAMES = {
    "osm-node-3206344566": "кв. Ялта",
}

REMAINING_CENTRES = [
    (2364621109, "Център", 25.953457, 43.848704),
    (3051804448, "Старият център", 25.948188, 43.844299),
    (6695539997, "Широк център", 25.948596, 43.840012),
    (2991138617, "ж.к. Хъшове", 25.957555, 43.843199),
    (3078052764, "ж.к. Възраждане", 25.967308, 43.857082),
    (3765260695, "ж.к. Възраждане - Юг", 25.967932, 43.851971),
    (3765269286, "ж.к. Възраждане - Североизток", 25.974832, 43.860383),
    (2991153626, "Студентски град", 25.972748, 43.854120),
    (3131746126, "кв. Родина 4", 25.962031, 43.835584),
    (3131779009, "ж.к. Здравец-изток", 25.992855, 43.850292),
    (4356487054, "ж.к. Здравец-север 1", 25.977886, 43.852198),
    (4356487055, "ж.к. Здравец-север 2", 25.985643, 43.852961),
    (3765270067, "ж.к. Цветница", 25.979543, 43.860118),
    (3085068466, "ж.к. Тракция", 25.986245, 43.864389),
    (5200551817, "ж.к. Захарна фабрика", 25.994184, 43.867945),
    (2991138618, "ж.к. Централен южен район", 25.958624, 43.837960),
    (2991149389, "ж.к. Мидия-Енос", 25.951944, 43.833512),
    (1772996952, "ж.к. Дружба 1", 25.965552, 43.831174),
    (3765273266, "ж.к. Дружба 2", 25.959300, 43.828755),
    (1576720468, "ж.к. Дружба 3", 25.972070, 43.826726),
    (2918433073, "ж.к. Чародейка - Север", 25.972693, 43.836964),
    (2460786909, "ж.к. Чародейка - Юг", 25.977487, 43.831977),
    (2991133426, "кв. Веждата", 25.948687, 43.834615),
    (2991103751, "кв. Новата махала", 25.948321, 43.830813),
    (2991135342, "кв. Сарая", 25.941963, 43.835301),
    (1776979840, "кв. Средна кула", 25.937046, 43.806794),
    (1776978332, "кв. Долапите", 25.931230, 43.797004),
]


def load_streets_extract(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def build_zones(drafts_path: Path, streets_path: Path, output_path: Path) -> list[dict]:
    _setup_django()
    from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon
    from django.db import connection

    drafts = json.loads(drafts_path.read_text(encoding="utf-8"))
    streets = load_streets_extract(streets_path)

    major_roads = {
        "type": "GeometryCollection",
        "geometries": [
            s["geometry"]
            for s in streets["segments"]
            if s.get("kind") in MAJOR_ROAD_KINDS and s.get("geometry")
        ],
    }

    fixed_payload = []
    for feat in drafts["features"]:
        ext_id = feat["id"]
        name = DRAFT_RENAMES.get(ext_id, feat["properties"]["name"])
        osm_node = feat["properties"].get("osm_node")
        if osm_node is None and ext_id.startswith("osm-node-"):
            osm_node = int(ext_id.removeprefix("osm-node-"))
        fixed_payload.append(
            {
                "id": ext_id,
                "name": name,
                "osm_node": osm_node,
                "centre": feat["properties"].get("centre"),
                "geometry": feat["geometry"],
            }
        )

    centres_payload = [
        {"id": f"osm-node-{osm_id}", "osm_node": osm_id, "name": name, "lon": lon, "lat": lat}
        for osm_id, name, lon, lat in REMAINING_CENTRES
    ]

    with connection.cursor() as cur:
        cur.execute(
            """
            WITH city AS (
                SELECT ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)) AS geom
            ),
            fixed_raw AS (
                SELECT
                    f->>'id' AS id,
                    f->>'name' AS name,
                    (f->>'osm_node')::bigint AS osm_node,
                    f->'centre' AS centre,
                    ST_CollectionExtract(
                        ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(f->'geometry'), 4326)),
                        3
                    ) AS geom
                FROM jsonb_array_elements(%s::jsonb) AS f
            ),
            fixed_union AS (
                SELECT ST_UnaryUnion(ST_Collect(geom)) AS geom FROM fixed_raw
            ),
            remaining AS (
                SELECT ST_CollectionExtract(
                    ST_MakeValid(ST_Difference(city.geom, COALESCE(fixed_union.geom, ST_GeomFromText('POLYGON EMPTY', 4326)))),
                    3
                ) AS geom
                FROM city, fixed_union
            ),
            roads AS (
                SELECT ST_CollectionExtract(
                    ST_Intersection(
                        ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326),
                        remaining.geom
                    ),
                    2
                ) AS geom
                FROM remaining
            ),
            noded AS (
                SELECT ST_UnaryUnion(
                    ST_Collect(
                        ST_Boundary(remaining.geom),
                        COALESCE(roads.geom, ST_GeomFromText('MULTILINESTRING EMPTY', 4326))
                    )
                ) AS geom
                FROM remaining, roads
            ),
            faces_all AS (
                SELECT (ST_Dump(ST_Polygonize(ARRAY[geom]))).geom AS geom
                FROM noded
            ),
            faces AS (
                SELECT row_number() OVER () AS face_id, f.geom
                FROM faces_all f, remaining r
                WHERE ST_Area(f.geom::geography) > 10.0
                  AND ST_Contains(r.geom, ST_PointOnSurface(f.geom))
            ),
            centres AS (
                SELECT
                    c->>'id' AS id,
                    (c->>'osm_node')::bigint AS osm_node,
                    c->>'name' AS name,
                    ST_SetSRID(ST_MakePoint((c->>'lon')::float, (c->>'lat')::float), 4326) AS geom
                FROM jsonb_array_elements(%s::jsonb) AS c
            ),
            face_centres AS (
                SELECT f.face_id, f.geom AS face_geom, array_agg(c.id) AS centre_ids
                FROM faces f
                LEFT JOIN centres c ON ST_Covers(f.geom, c.geom)
                GROUP BY f.face_id, f.geom
            ),
            single_faces AS (
                SELECT fc.centre_ids[1] AS centre_id, fc.face_geom AS geom
                FROM face_centres fc
                WHERE cardinality(fc.centre_ids) = 1 AND fc.centre_ids[1] IS NOT NULL
            ),
            zero_faces AS (
                SELECT (
                    SELECT c.id
                    FROM centres c
                    ORDER BY ST_Distance(fc.face_geom::geography, c.geom::geography), c.osm_node
                    LIMIT 1
                ) AS centre_id, fc.face_geom AS geom
                FROM face_centres fc
                WHERE fc.centre_ids = ARRAY[NULL::text] OR cardinality(fc.centre_ids) = 0
            ),
            multi_voronoi AS (
                SELECT
                    fc.face_id,
                    fc.face_geom,
                    (ST_Dump(
                        ST_VoronoiPolygons(
                            (SELECT ST_Collect(c.geom) FROM centres c WHERE c.id = ANY(fc.centre_ids)),
                            0.0,
                            fc.face_geom
                        )
                    )).geom AS cell_geom,
                    fc.centre_ids
                FROM face_centres fc
                WHERE cardinality(fc.centre_ids) > 1
            ),
            multi_faces AS (
                SELECT
                    (
                        SELECT c.id
                        FROM centres c
                        WHERE c.id = ANY(mv.centre_ids) AND ST_Covers(mv.cell_geom, c.geom)
                        ORDER BY c.osm_node
                        LIMIT 1
                    ) AS centre_id,
                    ST_CollectionExtract(ST_MakeValid(ST_Intersection(mv.face_geom, mv.cell_geom)), 3) AS geom
                FROM multi_voronoi mv
            ),
            all_parts AS (
                SELECT centre_id, geom FROM single_faces
                UNION ALL
                SELECT centre_id, geom FROM zero_faces
                UNION ALL
                SELECT centre_id, geom FROM multi_faces WHERE NOT ST_IsEmpty(geom)
            ),
            unioned AS (
                SELECT
                    c.id,
                    c.osm_node,
                    c.name,
                    ST_X(c.geom) AS lon,
                    ST_Y(c.geom) AS lat,
                    ST_CollectionExtract(
                        ST_MakeValid(ST_UnaryUnion(ST_Collect(ap.geom))),
                        3
                    ) AS geom
                FROM centres c
                JOIN all_parts ap ON ap.centre_id = c.id
                GROUP BY c.id, c.osm_node, c.name, c.geom
            ),
            cleaned_parts AS (
                SELECT
                    u.id,
                    u.osm_node,
                    u.name,
                    u.lon,
                    u.lat,
                    d.geom AS part_geom,
                    ST_Area(d.geom::geography) AS area_m2,
                    count(*) OVER (PARTITION BY u.id) AS part_count,
                    max(ST_Area(d.geom::geography)) OVER (PARTITION BY u.id) AS max_area_m2
                FROM unioned u
                CROSS JOIN LATERAL ST_Dump(ST_Multi(u.geom)) AS d
            ),
            rebuilt AS (
                SELECT DISTINCT ON (id)
                    id,
                    osm_node,
                    name,
                    lon,
                    lat,
                    ST_Multi(ST_MakeValid(ST_MakePolygon(ST_ExteriorRing(part_geom)))) AS geom
                FROM cleaned_parts
                ORDER BY id, area_m2 DESC
            ),
            combined AS (
                SELECT
                    id,
                    name,
                    osm_node,
                    centre,
                    'checked_draft'::text AS status,
                    ST_Multi(geom) AS geom
                FROM fixed_raw
                UNION ALL
                SELECT
                    id,
                    name,
                    osm_node,
                    jsonb_build_array(lon, lat) AS centre,
                    'osm_road_partition'::text AS status,
                    geom
                FROM rebuilt
            )
            SELECT
                id,
                name,
                osm_node,
                centre::text,
                status,
                ST_AsGeoJSON(geom),
                ST_IsValid(geom),
                round(ST_Area(geom::geography)::numeric, 1)
            FROM combined
            ORDER BY name
            """,
            [
                json.dumps(streets["boundary"]),
                json.dumps(fixed_payload, ensure_ascii=False),
                json.dumps(major_roads),
                json.dumps(centres_payload, ensure_ascii=False),
            ],
        )
        rows = cur.fetchall()

        features = []
        for ext_id, name, osm_node, centre_json, status, geom_json, is_valid, area_m2 in rows:
            geos_geom = GEOSGeometry(geom_json, srid=4326)
            if not geos_geom.valid:
                geos_geom = geos_geom.buffer(0)
            if isinstance(geos_geom, Polygon):
                geos_geom = MultiPolygon(geos_geom, srid=4326)
            # Re-serialize and re-parse to verify exact GeoJSON round-trip validity in GEOS.
            roundtrip_geom = GEOSGeometry(geos_geom.geojson, srid=4326)
            if not is_valid or not roundtrip_geom.valid or roundtrip_geom.area <= 0:
                raise RuntimeError(f"Generated invalid geometry for zone {name} ({ext_id}): {roundtrip_geom.valid_reason}")
            if len(roundtrip_geom) != 1 or len(roundtrip_geom[0]) != 1:
                raise RuntimeError(f"Zone {name} ({ext_id}) must be a single simple polygon without holes")
            features.append(
                {
                    "type": "Feature",
                    "id": ext_id,
                    "properties": {
                        "name": name,
                        "code": f"RUSE_{osm_node}",
                        "status": status,
                        "osm_node": osm_node,
                        "centre": json.loads(centre_json),
                        "area_m2": float(area_m2),
                    },
                    "geometry": json.loads(roundtrip_geom.geojson),
                }
            )

        # Verify pairwise zero interior overlap (> 1 m²)
        cur.execute(
            """
            WITH z AS (
                SELECT f->>'id' AS id, f->'properties'->>'name' AS name,
                       ST_SetSRID(ST_GeomFromGeoJSON(f->'geometry'), 4326) AS geom
                FROM jsonb_array_elements(%s::jsonb) AS f
            )
            SELECT a.name, b.name, round(ST_Area(ST_Intersection(a.geom, b.geom)::geography)::numeric, 2) AS overlap_m2
            FROM z a
            JOIN z b ON a.id < b.id AND ST_Intersects(a.geom, b.geom)
            WHERE ST_Area(ST_Intersection(a.geom, b.geom)::geography) > 1.0
            """,
            [json.dumps(features, ensure_ascii=False)],
        )
        overlaps = cur.fetchall()
        if overlaps:
            raise RuntimeError(f"Unexpected zone overlaps: {overlaps}")

    result = {
        "type": "FeatureCollection",
        "attribution": streets["attribution"],
        "license": "https://www.openstreetmap.org/copyright",
        "source": "Geofabrik Bulgaria PBF + ruse-zone-drafts.geojson",
        "relation_id": streets["relation"],
        "boundary_version": streets["boundary_version"],
        "osm_timestamp": streets["osm_timestamp"],
        "features": features,
    }
    output_path.write_text(format_compact_geojson(result), encoding="utf-8")
    return features


def format_compact_geojson(doc: dict) -> str:
    """Write top-level GeoJSON metadata cleanly and keep one compact line per feature."""
    lines = ["{"]
    for key, value in doc.items():
        if key == "features":
            continue
        lines.append(f'  {json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)},')
    lines.append('  "features": [')
    features = doc["features"]
    for idx, feat in enumerate(features):
        comma = "," if idx < len(features) - 1 else ""
        lines.append(f'    {json.dumps(feat, ensure_ascii=False, separators=(",", ":"))}{comma}')
    lines.append("  ]")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drafts", type=Path, default=BASE_DIR / "docs/reference/ruse-zone-drafts.geojson")
    parser.add_argument("--streets", type=Path, default=BASE_DIR / "docs/reference/ruse-streets.json.gz")
    parser.add_argument("--output", type=Path, default=BASE_DIR / "docs/reference/ruse-zones.geojson")
    args = parser.parse_args()
    features = build_zones(args.drafts, args.streets, args.output)
    print(f"Generated {len(features)} valid non-overlapping Ruse zones -> {args.output}")
    for f in features:
        p = f["properties"]
        print(f"  - {p['name']} ({p['code']}, {p['status']}, {p['area_m2'] / 10000:.1f} ha)")


if __name__ == "__main__":
    main()
