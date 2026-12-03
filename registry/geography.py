from django.contrib.gis.db.models import MultiLineStringField
from django.contrib.gis.measure import D
from django.db.models.functions import Cast

from registry.models import Street


def nearby_streets(point, district_ids):
    """Match the registry's indexed geography lookup and its 30 metre radius."""
    return Street.objects.filter(district_id__in=district_ids).alias(
        line_metres=Cast("line_geom", MultiLineStringField(srid=4326, geography=True))
    ).filter(line_metres__dwithin=(point, D(m=30))).order_by("name_bg", "street_type", "pk")
