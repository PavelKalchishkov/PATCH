"""Prepare city-boundary and road candidates from one Geofabrik Bulgaria PBF (pyosmium 4).

Offline-only helper: requires ``osmium`` (pyosmium >= 4), which is intentionally
not included in ``requirements.txt``. Install separately when regenerating geodata:
    pip install "osmium>=4"
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

import osmium


CITY = 11240822
STREETS = {"motorway", "trunk", "primary", "secondary", "tertiary", "unclassified",
           "residential", "living_street", "pedestrian", "road"}
STREETS.update({f"{kind}_link" for kind in ("motorway", "trunk", "primary", "secondary", "tertiary")})
OTHER = {"track", "footway", "path", "steps", "bridleway", "cycleway", "corridor"}


def extract(pbf):
    reader = osmium.FileProcessor(pbf)
    date = reader.header.get("osmosis_replication_timestamp")
    areas = reader.with_areas(osmium.filter.IdFilter([CITY])).with_filter(osmium.filter.EntityFilter(osmium.osm.AREA))
    city_areas = iter(areas.with_filter(osmium.filter.IdFilter([2 * CITY + 1])))
    area = next(city_areas, None)
    if area is None:
        raise ValueError("Missing Ruse city polygon")
    geometry = json.loads(osmium.geom.GeoJSONFactory().create_multipolygon(area))
    version = area.version
    del area, city_areas
    points = [xy for polygon in geometry["coordinates"] for ring in polygon for xy in ring]
    west, east = min(p[0] for p in points), max(p[0] for p in points)
    south, north = min(p[1] for p in points), max(p[1] for p in points)
    ways = osmium.FileProcessor(pbf).with_locations().with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
    segments = []
    for way in ways.with_filter(osmium.filter.KeyFilter("highway")):
        tags = way.tags
        kind = tags["highway"]
        if tags.get("area") == "yes" or (kind not in STREETS and kind not in OTHER and kind != "service"):
            continue
        coords = [(n.lon, n.lat) for n in way.nodes]
        if len(coords) < 2:
            continue
        # A way may cross the city even when both its endpoints are outside.
        if (all(x < west for x, _ in coords) or all(x > east for x, _ in coords)
                or all(y < south for _, y in coords) or all(y > north for _, y in coords)):
            continue
        segments.append({"id": way.id, "version": way.version, "kind": kind,
                         "group": "street" if kind in STREETS else "service" if kind == "service" else "path",
                         "name": tags.get("name"), "bg": tags.get("name:bg"), "service": tags.get("service"),
                         "access": tags.get("access"), "ref": tags.get("ref"),
                         "geometry": {"type": "LineString", "coordinates": coords}})
    if not segments:
        raise ValueError("No road candidates in the city extent")
    with pbf.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"source_sha256": sha, "osm_timestamp": date, "relation": CITY, "boundary_version": version,
            "attribution": "© OpenStreetMap contributors, ODbL 1.0; Geofabrik Bulgaria",
            "boundary": geometry, "segments": segments}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pbf", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = extract(args.pbf)
    with gzip.open(args.output, "wt", encoding="utf-8") as dest:
        json.dump(data, dest, ensure_ascii=False, separators=(",", ":"))
    print(f"{data['osm_timestamp']} | {data['source_sha256']} | {len(data['segments'])} bounding-box candidates")
