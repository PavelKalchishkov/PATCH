from django.contrib.gis.db.models import MultiLineStringField
from django.contrib.gis.measure import D
from django.db.models.functions import Cast

from registry.models import Street


OSM_ROAD_GROUPS = frozenset({"street", "service"})


def nearby_streets(point, zone_ids):
    """Match the registry's indexed geography lookup and its 30 metre radius."""
    return Street.objects.filter(zone_id__in=zone_ids, is_active=True).alias(
        line_metres=Cast("line_geom", MultiLineStringField(srid=4326, geography=True))
    ).filter(line_metres__dwithin=(point, D(m=30))).order_by("name_bg", "street_type", "pk")
