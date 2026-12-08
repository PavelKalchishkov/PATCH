"""Synthetic adjacent zones near Ruse for the local demo."""
from django.contrib.gis.geos import LineString, MultiLineString, MultiPolygon, Point, Polygon

from registry.catalog import CATALOG_ITEMS, sync_catalog
from registry.models import Zone, Street


CATALOG = [row[:5] for row in CATALOG_ITEMS]


def seed_geography():
    for code, name, west, east in (
        ("DEMO_RUSE", "Русе – демонстрационна зона", 25.94, 25.96),
        ("DEMO_RUSE_EAST", "Русе – демонстрационен изток", 25.96, 25.98),
    ):
        zone, _ = Zone.objects.get_or_create(code=code, defaults={
            "name_bg": name,
            "boundary_geom": MultiPolygon(Polygon.from_bbox((west, 43.83, east, 43.85)), srid=4326),
            "center_geom": Point((west + east) / 2, 43.84, srid=4326),
        })
        Street.objects.get_or_create(zone=zone, name_bg="Демонстрационна", street_type="ул.", defaults={
            "line_geom": MultiLineString(LineString((west, 43.84), (east, 43.84)), srid=4326),
        })
    sync_catalog()
