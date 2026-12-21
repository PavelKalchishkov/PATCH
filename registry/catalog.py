from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

CATEGORY_NAMES = {
    "road_surface": _("Road surface"),
    "sidewalk_curb": _("Sidewalks and curbs"),
    "street_lighting": _("Street lighting"),
    "traffic_signaling": _("Traffic signals"),
    "trees_greenery": _("Trees and green spaces"),
    "public_facilities": _("Public facilities"),
}

# Full catalog definition: (damage_code, issue_category, name_bg, unit_of_measure, requires_area_calc, repair_method_bg).
CATALOG_ITEMS = (
    ("POTHOLE", "road_surface", "Дупка", "м²", True,
     "Фрезоване/почистване, битумен разлив, ръчно полагане на плътен асфалтобетон и уплътняване"),
    ("CRACK", "road_surface", "Пукнатина", "м²", True,
     "Почистване и саниране с битумна емулсия / малки кърпежи"),
    ("ROAD_MARKING", "road_surface", "Изтрита пътна маркировка", "м²", True,
     "Почистване на основата и полагане на хоризонтална пътна маркировка с боя"),
    ("GUARDRAIL", "road_surface", "Повредена мантинела", "м", False,
     "Демонтаж на деформирания елемент и монтаж на стоманена мантинела клас H2 W4"),
    ("MANHOLE_ROAD", "road_surface", "Повреден капак на шахта (платно)", "бр.", False,
     "Подмяна с чугунен капак Ø600, клас D400 и нивелиране с настилката"),
    ("BROKEN_CURB", "sidewalk_curb", "Счупен бордюр", "м", False,
     "Демонтаж на разрушен участък, доставка и полагане на бетонов бордюр 15/25"),
    ("SIDEWALK_TILES", "sidewalk_curb", "Повредени тротоарни плочки", "м²", True,
     "Демонтаж на компрометирани плочки, изравняване на подложката и пренареждане"),
    ("PAVING_BLOCKS", "sidewalk_curb", "Повредени уни павета", "м²", True,
     "Подравняване на пясъчна основа, подмяна/пренареждане на уни павета и фугиране"),
    ("MANHOLE_SIDEWALK", "sidewalk_curb", "Повреден капак на шахта (тротоар)", "бр.", False,
     "Подмяна с чугунен капак Ø600, клас B125 / C250"),
    ("ROAD_SIGN", "traffic_signaling", "Повреден или липсващ пътен знак", "бр.", False,
     "Демонтаж на повредения знак и монтаж на нов светлоотразителен пътен знак"),
    ("TRAFFIC_LIGHT_FAULT", "traffic_signaling", "Повреден светофар", "бр.", False,
     "Диагностика на контролер/кабел и подмяна на светлинна секция или модул"),
    ("STREETLIGHT_OUT", "street_lighting", "Неработеща лампа", "бр.", False,
     "Проверка на захранване и подмяна на LED осветително тяло / дросел / предпазител"),
    ("FALLEN_TREE", "trees_greenery", "Паднало дърво", "бр.", False,
     "Обезопасяване, рязане на клони и ствол, извозване на дървесната маса"),
    ("BUS_STOP", "public_facilities", "Повредена спирка", "бр.", False,
     "Демонтаж на счупени елементи, възстановяване на навес/стъкло и пейка"),
)

NEW_CATALOG_CODES = (
    "ROAD_MARKING", "GUARDRAIL", "MANHOLE_ROAD", "SIDEWALK_TILES",
    "PAVING_BLOCKS", "MANHOLE_SIDEWALK", "ROAD_SIGN",
)

DAMAGE_NAMES = {
    "POTHOLE": _("Pothole"),
    "CRACK": _("Crack"),
    "ROAD_MARKING": _("Faded road marking"),
    "GUARDRAIL": _("Damaged guardrail"),
    "MANHOLE_ROAD": _("Damaged road manhole cover"),
    "BROKEN_CURB": _("Broken curb"),
    "SIDEWALK_TILES": _("Damaged sidewalk tiles"),
    "PAVING_BLOCKS": _("Damaged paving blocks"),
    "MANHOLE_SIDEWALK": _("Damaged sidewalk manhole cover"),
    "ROAD_SIGN": _("Damaged or missing road sign"),
    "TRAFFIC_LIGHT_FAULT": _("Faulty traffic light"),
    "STREETLIGHT_OUT": _("Streetlight out"),
    "FALLEN_TREE": _("Fallen tree"),
    "BUS_STOP": _("Damaged bus stop"),
}

REPAIR_METHODS = {
    "POTHOLE": _("Milling/cleaning, tack coat, hand-laid dense asphalt concrete and compaction"),
    "CRACK": _("Cleaning and sealing with bitumen emulsion / small patches"),
    "ROAD_MARKING": _("Surface cleaning and horizontal road marking paint application"),
    "GUARDRAIL": _("Removal of deformed section and installation of class H2 W4 steel guardrail"),
    "MANHOLE_ROAD": _("Replacement with Ø600 class D400 cast-iron cover and leveling with pavement"),
    "BROKEN_CURB": _("Removal of damaged section, supply and laying of 15/25 concrete curb"),
    "SIDEWALK_TILES": _("Removal of damaged tiles, bedding leveling and relaying"),
    "PAVING_BLOCKS": _("Sand bed leveling, replacement/relaying of interlocking pavers and jointing"),
    "MANHOLE_SIDEWALK": _("Replacement with Ø600 class B125 / C250 cast-iron cover"),
    "ROAD_SIGN": _("Removal of damaged sign and installation of new reflective road sign"),
    "TRAFFIC_LIGHT_FAULT": _("Controller/wiring diagnostics and replacement of signal head or module"),
    "STREETLIGHT_OUT": _("Power check and replacement of LED luminaire / driver / fuse"),
    "FALLEN_TREE": _("Site securing, limbing and trunk cutting, and timber/debris haulage"),
    "BUS_STOP": _("Removal of broken parts and restoration of shelter roof/glazing and bench"),
}

DEFAULT_METHOD_BG = {row[0]: row[5] for row in CATALOG_ITEMS}

# Mapping from catalog damage codes to item numbers in Ceni_Remont_Patishta_BG_2026.xlsx ("Ценоразпис").
PRICE_LIST_MAPPING = {
    "POTHOLE": (16,),
    "CRACK": (15,),
    "ROAD_MARKING": (28,),
    "GUARDRAIL": (30,),
    "MANHOLE_ROAD": (32,),
    "BROKEN_CURB": (23, 25),
    "SIDEWALK_TILES": (26,),
    "PAVING_BLOCKS": (27,),
    "MANHOLE_SIDEWALK": (31,),
    "ROAD_SIGN": (29,),
}

# Fallback EUR per unit excluding VAT from the 2026 reference workbook when no PriceBook is imported yet.
BASE_PRICES = {
    "POTHOLE": Decimal("36.50"),
    "CRACK": Decimal("14.55"),
    "ROAD_MARKING": Decimal("19.50"),
    "GUARDRAIL": Decimal("282.00"),
    "MANHOLE_ROAD": Decimal("93.88"),
    "BROKEN_CURB": Decimal("23.03"),
    "SIDEWALK_TILES": Decimal("62.50"),
    "PAVING_BLOCKS": Decimal("75.00"),
    "MANHOLE_SIDEWALK": Decimal("74.85"),
    "ROAD_SIGN": Decimal("81.81"),
}


def price_list_details(book):
    """Return price-book min/middle/max sums and item labels keyed by catalog damage_code."""
    if book is None:
        return {}
    needed = {number for numbers in PRICE_LIST_MAPPING.values() for number in numbers}
    entries = {entry.number: entry for entry in book.priceentry_set.filter(number__in=needed)}
    details = {}
    for code, numbers in PRICE_LIST_MAPPING.items():
        if all(number in entries for number in numbers):
            picked = [entries[number] for number in numbers]
            details[code] = {
                "low": sum((entry.low for entry in picked), Decimal("0.00")),
                "rate": sum((entry.rate for entry in picked), Decimal("0.00")),
                "high": sum((entry.high for entry in picked), Decimal("0.00")),
                "label": " + ".join(f"№{number}" for number in numbers),
            }
    return details


def _catalog_qs(catalog_model=None, using=None):
    if catalog_model is None:
        from registry.models import DamageCatalog
        catalog_model = DamageCatalog
    qs = catalog_model.objects
    return qs.using(using) if using else qs


def sync_base_prices(book, catalog_model=None, using=None):
    """Update base_price_per_unit on mapped catalog rows from a PriceBook without touching custom_price."""
    details = price_list_details(book)
    if not details:
        return 0
    qs = _catalog_qs(catalog_model, using)
    updated = 0
    with transaction.atomic(using=using):
        for code, info in details.items():
            updated += qs.filter(damage_code=code).exclude(base_price_per_unit=info["rate"]).update(
                base_price_per_unit=info["rate"]
            )
    return updated


def sync_catalog(catalog_model=None, book=None, using=None):
    """Ensure all 14 catalog items and default repair methods exist and match the active PriceBook."""
    with transaction.atomic(using=using):
        qs = _catalog_qs(catalog_model, using)
        for code, category, name_bg, unit, requires_area, method_bg in CATALOG_ITEMS:
            qs.get_or_create(
                damage_code=code,
                defaults={
                    "category": category,
                    "name_bg": name_bg,
                    "unit_of_measure": unit,
                    "requires_area_calc": requires_area,
                    "base_price_per_unit": BASE_PRICES.get(code),
                    "default_repair_method": method_bg,
                },
            )
            qs.filter(damage_code=code).filter(
                Q(default_repair_method__isnull=True) | Q(default_repair_method="")
            ).update(default_repair_method=method_bg)
        if book is None and catalog_model is None:
            from registry.models import PriceBook
            pb_qs = PriceBook.objects.using(using) if using else PriceBook.objects
            book = pb_qs.order_by("-pk").first()
        if book is not None:
            sync_base_prices(book, catalog_model=catalog_model, using=using)
