"""Show text the app itself saved to the database in the reader's language.

History reasons, notification titles and estimate lines are stored as plain text, in whichever
language the code or the writer used. Known phrases are translated when shown. Anything a person
typed is left exactly as written.
"""
from functools import lru_cache

from django import template
from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext_lazy as _

register = template.Library()

# The Bulgarian translation of each phrase must match what older records already hold.
PHRASES = (
    _("Report submitted"), _("Repair assigned"), _("Task accepted"), _("Task changed"),
    _("Contractor report"), _("Municipal inspection"), _("Report update"),
    _("Approved after review"), _("Damage and estimate confirmed after review."),
    _("Measured asphalt repair estimate confirmed."), _("Repair estimate confirmed."),
    _("Reserved by contractor"), _("Contractor released the reservation"), _("Assigned to contractor team"),
    _("Repair approved"), _("Repair sent back"), _("Inspector verified"), _("Rejected after review"),
    _("Computer vision pipeline started"), _("Reservation cancelled"),
    # Cost estimate lines
    _("Repair at the custom price"), _("Dense asphalt concrete"), _("Labour for a local patch"),
    _("Machine compaction"), _("Concrete road kerb 15/25"), _("Kerb installation"),
    _("Dense asphalt concrete (material)"), _("Vibratory roller compaction (labour)"),
)
ENGLISH_UNITS = {"т": "t", "тон": "t", "ч": "h", "м": "m", "л.м": "m", "л.м.": "m", "м²": "m²", "кв.м": "m²", "бр.": "pcs"}


@lru_cache(maxsize=1)
def _known():
    known = {}
    for phrase in PHRASES:
        for language, _name in settings.LANGUAGES:
            with translation.override(language):
                known[str(phrase)] = phrase
    return known


@register.filter
def app_text(value):
    return str(_known().get(value, value)) if value else value


@register.filter
def unit_text(value):
    if (translation.get_language() or "").startswith("bg"):
        return value
    return ENGLISH_UNITS.get(value, value)
