"""Import a versioned street snapshot only into the dedicated pilot database."""
import gzip
import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction


class Command(BaseCommand):
    help = "Clip the output of extract_ruse_streets.py to Ruse and load the separate PostGIS pilot."

    def add_arguments(self, parser):
        parser.add_argument("extract", type=Path)

    @transaction.atomic
    def handle(self, *args, **opts):
        with connection.cursor() as c:
            c.execute("SELECT current_database()")
            if c.fetchone()[0] != "patch_ruse_street_pilot":
                raise CommandError("Use DB_NAME=patch_ruse_street_pilot")
            with gzip.open(opts["extract"], "rb") as f:
                raw = f.read()
            snapshot = hashlib.sha256(raw).hexdigest()
            data = json.loads(raw)
            if data["relation"] != 11240822 or not data["segments"]:
                raise CommandError("Expected a non-empty extract for the Ruse city relation")
            c.execute("SELECT pg_advisory_xact_lock(530270916)")
            c.execute("CREATE EXTENSION IF NOT EXISTS postgis")
            c.execute("""
                CREATE TABLE IF NOT EXISTS street_import (
                    snapshot text PRIMARY KEY, source_sha256 text NOT NULL, osm_timestamp timestamptz NOT NULL,
                    relation_id bigint NOT NULL, boundary_version integer NOT NULL, attribution text NOT NULL,
                    boundary geometry(MultiPolygon,4326) NOT NULL CHECK (ST_IsValid(boundary) AND NOT ST_IsEmpty(boundary))
                );
                CREATE TABLE IF NOT EXISTS street_segment (
                    snapshot text REFERENCES street_import NOT NULL, osm_way_id bigint NOT NULL,
                    osm_version integer NOT NULL, highway text NOT NULL, road_group text NOT NULL,
                    name text, name_bg text, service text, access text, ref text,
                    geom geometry(MultiLineString,4326) NOT NULL CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom)),
                    PRIMARY KEY (snapshot, osm_way_id)
                );
                CREATE INDEX IF NOT EXISTS street_segment_distance ON street_segment USING gist ((geom::geography));
            """)
            c.execute("""
                INSERT INTO street_import VALUES (%s,%s,%s,%s,%s,%s,ST_GeomFromGeoJSON(%s))
                ON CONFLICT DO NOTHING RETURNING snapshot
            """, [snapshot, data["source_sha256"], data["osm_timestamp"], data["relation"],
                  data["boundary_version"], data["attribution"], json.dumps(data["boundary"])])
            if c.fetchone() is None:
                self.stdout.write(f"Already imported: {snapshot}")
                return
            c.execute("""
                WITH candidates AS (
                    SELECT value AS s, ST_GeomFromGeoJSON(value->'geometry') AS line
                    FROM jsonb_array_elements(%s::jsonb)
                ), clipped AS (
                    SELECT s, ST_Multi(ST_CollectionExtract(ST_Intersection(line,boundary),2)) AS geom
                    FROM candidates JOIN street_import ON snapshot=%s AND ST_Intersects(line,boundary)
                )
                INSERT INTO street_segment
                SELECT %s,(s->>'id')::bigint,(s->>'version')::integer,s->>'kind',s->>'group',
                       nullif(trim(s->>'name'),''),nullif(trim(s->>'bg'),''),s->>'service',s->>'access',s->>'ref',geom
                FROM clipped WHERE NOT ST_IsEmpty(geom) AND ST_Length(geom)>0
            """, [json.dumps(data["segments"], ensure_ascii=False), snapshot, snapshot])
            if c.rowcount == 0:
                raise CommandError("No linear segments inside the city")
            self.stdout.write(f"Imported {c.rowcount} segments: {snapshot}")
