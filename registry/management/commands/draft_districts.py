"""Generate review polygons from OSM road lines and named place nodes."""
import json
from pathlib import Path
from xml.etree import ElementTree

from django.core.management.base import BaseCommand, CommandError
from django.db import connection


class Command(BaseCommand):
    help = "Export provisional neighbourhoods enclosed by major roads in a local OSM XML extract."

    def add_arguments(self, parser):
        parser.add_argument("osm", type=Path)
        parser.add_argument("--centres", type=int, nargs="+", required=True, help="OSM place node IDs")
        parser.add_argument("--output", type=Path, required=True)

    def handle(self, *args, **opts):
        root = ElementTree.parse(opts["osm"]).getroot()
        bounds = root.find("bounds")
        if bounds is None:
            raise CommandError("Expected OSM map XML with bounds.")
        bbox = [float(bounds.get(key)) for key in ("minlon", "minlat", "maxlon", "maxlat")]
        nodes = {}
        places = {}
        for node in root.findall("node"):
            xy = [float(node.get("lon")), float(node.get("lat"))]
            nodes[node.get("id")] = xy
            tags = {tag.get("k"): tag.get("v") for tag in node.findall("tag")}
            if tags.get("place") in {"suburb", "neighbourhood", "quarter"} and tags.get("name"):
                places[int(node.get("id"))] = (tags["name"], xy)
        wanted = set(opts["centres"])
        if not wanted <= places.keys():
            raise CommandError("Every requested centre must be a named neighbourhood node in the extract.")
        lines = []
        for way in root.findall("way"):
            tags = {tag.get("k"): tag.get("v") for tag in way.findall("tag")}
            if tags.get("highway") in {"primary", "secondary", "tertiary", "trunk"} and tags.get("area") != "yes":
                lines.append([nodes[n.get("ref")] for n in way.findall("nd")])
        network = json.dumps({"type": "MultiLineString", "coordinates": lines})
        with connection.cursor() as cursor:
            cursor.execute("""
                WITH extent AS (SELECT ST_MakeEnvelope(%s,%s,%s,%s,4326) AS box),
                edges AS (
                    SELECT ST_UnaryUnion(ST_Collect(ST_Boundary(box),
                        ST_CollectionExtract(ST_Intersection(box, ST_GeomFromGeoJSON(%s)),2))) AS geom FROM extent
                ), faces AS (
                    SELECT (ST_Dump(ST_Polygonize(ARRAY[geom]))).geom AS geom FROM edges
                ), centres AS (
                    SELECT key::bigint AS id, ST_SetSRID(ST_Point((value->>0)::float,(value->>1)::float),4326) AS geom
                    FROM jsonb_each(%s::jsonb)
                )
                SELECT array_agg(c.id ORDER BY c.id), ST_AsGeoJSON(f.geom), ST_Intersects(f.geom, ST_Boundary(e.box))
                FROM faces f CROSS JOIN extent e JOIN centres c ON ST_Contains(f.geom,c.geom)
                GROUP BY f.geom,e.box
            """, [*bbox, network, json.dumps({key: xy for key, (_, xy) in places.items()})])
            rows = cursor.fetchall()
        features = []
        for ids, geometry, clipped in rows:
            for key in wanted.intersection(ids):
                if len(ids) != 1 or clipped:
                    self.stderr.write(f"{places[key][0]}: skipped (shared road enclosure or extract edge)")
                    continue
                features.append({"type": "Feature", "id": f"osm-node-{key}", "properties": {
                    "name": places[key][0], "status": "draft", "method": "osm_major_road_enclosure",
                    "osm_node": key, "centre": places[key][1],
                }, "geometry": json.loads(geometry)})
        if not features:
            raise CommandError("No unambiguous enclosed candidates. Choose a wider extract or draw manually.")
        result = {"type": "FeatureCollection", "attribution": "© OpenStreetMap contributors",
                  "license": "https://www.openstreetmap.org/copyright", "source_bbox": bbox,
                  "features": sorted(features, key=lambda f: f["id"])}
        opts["output"].write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
        self.stdout.write(f"Generated {len(features)} of {len(wanted)} requested drafts.")
