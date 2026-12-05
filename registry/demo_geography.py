"""Synthetic adjacent districts near Ruse for the local demo."""
from django.contrib.gis.geos import LineString, MultiLineString, MultiPolygon, Point, Polygon

from registry.models import CityDistrict, DamageCatalog, Street


CATALOG = [
    ("POTHOLE", "road_surface", "Дупка", "м²", True),
    ("CRACK", "road_surface", "Пукнатина", "м", True),
    ("BROKEN_CURB", "sidewalk_curb", "Счупен бордюр", "м", False),
    ("STREETLIGHT_OUT", "street_lighting", "Неработеща лампа", "бр.", False),
    ("TRAFFIC_LIGHT_FAULT", "traffic_signaling", "Повреден светофар", "бр.", False),
    ("FALLEN_TREE", "trees_greenery", "Паднало дърво", "бр.", False),
    ("BUS_STOP", "public_facilities", "Повредена спирка", "бр.", False),
]


def seed_geography():
    for code, name, west, east in (
        ("DEMO_RUSE", "Русе – демонстрационен район", 25.94, 25.96),
        ("DEMO_RUSE_EAST", "Русе – демонстрационен изток", 25.96, 25.98),
    ):
        district, _ = CityDistrict.objects.get_or_create(code=code, defaults={
            "name_bg": name,
            "boundary_geom": MultiPolygon(Polygon.from_bbox((west, 43.83, east, 43.85)), srid=4326),
            "center_geom": Point((west + east) / 2, 43.84, srid=4326),
        })
        Street.objects.get_or_create(district=district, name_bg="Демонстрационна", street_type="ул.", defaults={
            "line_geom": MultiLineString(LineString((west, 43.84), (east, 43.84)), srid=4326),
        })
    for code, category, name, unit, area in CATALOG:
        DamageCatalog.objects.get_or_create(damage_code=code, defaults={
            "category": category, "name_bg": name, "unit_of_measure": unit,
            "requires_area_calc": area, "base_price_per_unit": 25,
        })
