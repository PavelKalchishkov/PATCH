import hashlib
import math
import re
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from openpyxl import load_workbook

from registry.catalog import sync_base_prices
from registry.models import PriceBook, PriceEntry


DEFAULT_FILE = settings.BASE_DIR / "docs/reference/Ceni_Remont_Patishta_BG_2026.xlsx"
MAX_AMOUNT = Decimal("100000000")


def _is_number(value):
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def amount(value, row):
    if not _is_number(value):
        raise CommandError(f"Ценоразпис: невалидна цена на ред {row}.")
    if isinstance(value, float) and not math.isfinite(value):
        raise CommandError(f"Ценоразпис: невалидна цена на ред {row}.")
    if isinstance(value, Decimal) and not value.is_finite():
        raise CommandError(f"Ценоразпис: невалидна цена на ред {row}.")
    dec = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not Decimal("0") <= dec < MAX_AMOUNT:
        raise CommandError(f"Ценоразпис: невалидна цена на ред {row}.")
    return dec


def _is_midpoint_formula(formula, index):
    normalized = re.sub(r"[\s$]+", "", formula).upper()
    return normalized in {
        f"=AVERAGE(E{index},G{index})",
        f"=AVERAGE(G{index},E{index})",
        f"=(E{index}+G{index})/2",
        f"=(G{index}+E{index})/2",
    }


class Command(BaseCommand):
    help = "Import an immutable EUR price book from the PATCH workbook layout."

    def add_arguments(self, parser):
        parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_FILE)

    @transaction.atomic
    def handle(self, *args, **options):
        path = options["path"]
        data = path.read_bytes()
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False)
        cached_workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
        try:
            if "Ценоразпис" not in workbook.sheetnames:
                raise CommandError("Липсва лист Ценоразпис.")
            rows = iter(workbook["Ценоразпис"].values)
            cached_rows = iter(cached_workbook["Ценоразпис"].values)
            next(rows)
            next(cached_rows, None)
            vat_basis = next(rows)[0]
            next(cached_rows, None)
            next(rows)
            next(cached_rows, None)
            header = next(rows)
            next(cached_rows, None)
            if ("EUR" not in str(vat_basis) or "без ДДС" not in str(vat_basis)
                    or tuple(header[:7]) != ("№", "Категория", "Позиция / Дейност", "Мярка",
                                             "Мин. цена (€)", "Медиана / Средна (€)", "Макс. цена (€)")):
                raise CommandError("Непозната структура, валута или основание за ДДС.")
            book, created = PriceBook.objects.get_or_create(sha256=hashlib.sha256(data).hexdigest(),
                defaults={"filename": path.name, "currency": "EUR", "vat_basis": vat_basis})
            if not created:
                synced = sync_base_prices(book)
                self.stdout.write(f"Price book {book.pk} already imported (synced {synced} catalog items).")
                return
            entries = []
            seen = set()
            for index, row in enumerate(rows, 5):
                cached_row = next(cached_rows, None)
                number, category, name, unit, low, middle, high, _, _, source, note = row[:11]
                if number is None and (not any(row) or str(name or "").strip().upper().startswith("=COUNTA(")):
                    continue
                if (isinstance(number, bool) or not isinstance(number, int) or number <= 0
                        or number in seen or not all((category, name, unit, source))):
                    raise CommandError(f"Непълна или повторена позиция на ред {index}.")
                seen.add(number)
                low, high = amount(low, index), amount(high, index)
                if isinstance(middle, str) and middle.strip().startswith("="):
                    cached_middle = cached_row[5] if cached_row and len(cached_row) > 5 else None
                    if _is_number(cached_middle):
                        middle = cached_middle
                    elif _is_midpoint_formula(middle, index):
                        middle = (low + high) / 2
                    else:
                        raise CommandError(f"Ценоразпис: неподдържана формула на ред {index}.")
                rate = amount(middle, index)
                if not low <= rate <= high:
                    raise CommandError(f"Цената е извън диапазона на ред {index}.")
                wording = f"{name} {note}".lower()
                entries.append(PriceEntry(book=book, number=number, category=category, name=name, unit=unit,
                    low=low, rate=rate, high=high, source=source, note=note or "",
                    includes_labor_and_materials="труд + материали" in wording or "пълен цикъл" in wording))
            if not entries:
                raise CommandError("Ценоразписът е празен.")
            PriceEntry.objects.bulk_create(entries)
            synced = sync_base_prices(book)
            self.stdout.write(f"Imported {len(entries)} prices, book {book.pk} (synced {synced} catalog items).")
        finally:
            workbook.close()
            cached_workbook.close()
