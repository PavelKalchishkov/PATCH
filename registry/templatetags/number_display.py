from django import template
from django.template.defaultfilters import floatformat
from django.utils import formats, numberformat

register = template.Library()


@register.filter
def group_thousands(value, decimal_places=0):
    if value is None:
        return ""
    if decimal_places:
        value = floatformat(value, f"{decimal_places}u")
    return numberformat.format(
        value, formats.get_format("DECIMAL_SEPARATOR"),
        grouping=3, thousand_sep="\u00a0", force_grouping=True,
    )
