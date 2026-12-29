import csv
import io
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal

from django.test import RequestFactory, SimpleTestCase
from openpyxl import load_workbook

from PATCH.exports import (
    ExportColumn,
    ExportDocument,
    ExportSection,
    export_response,
    render_csv,
    render_pdf,
    render_xlsx,
    vat_breakdown,
)


def _sample_doc(*, csv_flat=False, landscape=False, multi_section=False):
    cols = [
        ExportColumn("№", kind="int", width=0.5),
        ExportColumn("Описание", width=2.5),
        ExportColumn("Количество", kind="decimal", width=1.0),
        ExportColumn("Стойност (EUR)", kind="money", width=1.2),
        ExportColumn("Дата", kind="date", width=1.0),
        ExportColumn("Създадено", kind="datetime", width=1.4),
        ExportColumn("Ширина", kind="coord", width=1.0),
    ]
    rows = [
        [1, "Дупка на бул. Липник & кръстовище <тест>", Decimal("2.500"), Decimal("125.50"),
         date(2026, 12, 1), datetime(2026, 12, 1, 10, 30, tzinfo=dt_timezone.utc), 43.840123],
        [2, "=SUM(A1:A2)", Decimal("1.000"), Decimal("-10.00"),
         date(2026, 12, 2), datetime(2026, 12, 2, 14, 15, tzinfo=dt_timezone.utc), 43.841234],
        [3, "+cmd|'/C calc'!A0", Decimal("0.250"), None,
         None, None, None],
    ]
    sections = [
        ExportSection(
            title="Основна таблица: [тест/1] * ?",
            columns=cols,
            rows=rows,
            totals=[3, "Общо", Decimal("3.750"), Decimal("115.50"), "", "", ""],
            summary_rows=[
                ("Сума без ДДС", Decimal("115.50"), "money"),
                ("ДДС (20%)", Decimal("23.10"), "money"),
                ("Общо с ДДС", Decimal("138.60"), "money"),
            ],
        )
    ]
    if multi_section:
        sections.append(
            ExportSection(
                title="Основна таблица: [тест/1] * ?",
                columns=[ExportColumn("Категория", width=2.0), ExportColumn("Брой", kind="int", width=1.0)],
                rows=[["Пътна настилка", 5]],
                totals=["Общо", 5],
            )
        )
    return ExportDocument(
        filename="patch-test-2026-12-23",
        title="Справка PATCH — тест & <Escape>",
        subtitle="Подзаглавие на кирилица €",
        metadata=[("Генерирано от", "@admin"), ("Зона", "Църковна независимост")],
        sections=sections,
        landscape=landscape,
        csv_flat=csv_flat,
    )


class ExportEngineTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_vat_breakdown_rounds_half_up(self):
        self.assertEqual(vat_breakdown(None), (Decimal("0.00"), Decimal("0.00"), Decimal("0.00")))
        self.assertEqual(vat_breakdown(Decimal("100")), (Decimal("100.00"), Decimal("20.00"), Decimal("120.00")))
        self.assertEqual(vat_breakdown(Decimal("10.025")), (Decimal("10.03"), Decimal("2.01"), Decimal("12.04")))

    def test_render_csv_flat_and_formula_neutralization(self):
        raw = render_csv(_sample_doc(csv_flat=True))
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(parsed[0][0], "№")
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[1][1], "Дупка на бул. Липник & кръстовище <тест>")
        self.assertEqual(parsed[2][1], "'=SUM(A1:A2)")
        self.assertEqual(parsed[2][3], "-10.00")
        self.assertEqual(parsed[3][1], "'+cmd|'/C calc'!A0")
        self.assertEqual(parsed[3][3], "")

    def test_render_csv_with_metadata_and_summaries(self):
        raw = render_csv(_sample_doc(csv_flat=False, multi_section=True))
        text = raw.decode("utf-8-sig")
        self.assertIn("Справка PATCH — тест & <Escape>", text)
        self.assertIn("'@admin", text)
        self.assertIn("Сума без ДДС,115.50", text)
        self.assertIn("Общо с ДДС,138.60", text)

    def test_render_xlsx_preserves_types_cyrillic_and_unique_sheet_names(self):
        raw = render_xlsx(_sample_doc(multi_section=True))
        wb = load_workbook(io.BytesIO(raw))
        self.assertEqual(len(wb.sheetnames), 2)
        for name in wb.sheetnames:
            self.assertLessEqual(len(name), 31)
            for bad in "[]:*?/\\":
                self.assertNotIn(bad, name)
        self.assertNotEqual(wb.sheetnames[0].lower(), wb.sheetnames[1].lower())

        ws = wb.worksheets[0]
        values = [[cell.value for cell in row] for row in ws.iter_rows()]
        flat = [v for row in values for v in row if v is not None]
        self.assertIn("Дупка на бул. Липник & кръстовище <тест>", flat)
        self.assertIn("'=SUM(A1:A2)", flat)
        self.assertIn("'@admin", flat)
        self.assertIn(-10.0, flat)
        self.assertIn(125.5, flat)
        self.assertIn(138.6, flat)
        # Header row should have freeze panes below it
        self.assertIsNotNone(ws.freeze_panes)

    def test_render_pdf_cyrillic_portrait_and_landscape(self):
        portrait_pdf = render_pdf(_sample_doc(landscape=False, multi_section=True))
        self.assertTrue(portrait_pdf.startswith(b"%PDF-"))
        self.assertGreater(len(portrait_pdf), 1000)

        landscape_pdf = render_pdf(_sample_doc(landscape=True))
        self.assertTrue(landscape_pdf.startswith(b"%PDF-"))
        self.assertGreater(len(landscape_pdf), 1000)

        # Multi-page PDF stress test
        many_rows = [
            [i, f"Повреда №{i} — бул. Цар Освободител & ул. Александровска <{i}>",
             Decimal("1.5"), Decimal("42.00"), date(2026, 12, 1),
             datetime(2026, 12, 1, 9, 0, tzinfo=dt_timezone.utc), 43.84]
            for i in range(1, 80)
        ]
        big_doc = ExportDocument(
            filename="patch-big",
            title="Голяма справка",
            sections=[ExportSection(title="Данни", columns=_sample_doc().sections[0].columns, rows=many_rows)],
            landscape=True,
        )
        big_pdf = render_pdf(big_doc)
        self.assertTrue(big_pdf.startswith(b"%PDF-"))
        self.assertGreater(big_pdf.count(b"/Type /Page\n") + big_pdf.count(b"/Type/Page"), 1)

    def test_export_response_headers_and_invalid_format(self):
        doc = _sample_doc(csv_flat=True)
        expectations = {
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "csv": "text/csv; charset=utf-8",
            "pdf": "application/pdf",
        }
        for fmt, content_type in expectations.items():
            req = self.factory.get(f"/export/?format={fmt}")
            resp = export_response(req, doc)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["Content-Type"], content_type)
            self.assertEqual(resp["Content-Disposition"], f'attachment; filename="patch-test-2026-12-23.{fmt}"')
            self.assertEqual(resp["Cache-Control"], "no-store")
            self.assertEqual(resp["X-Content-Type-Options"], "nosniff")

        self.assertEqual(export_response(self.factory.get("/export/?format=xml"), doc).status_code, 400)
        self.assertEqual(export_response(self.factory.get("/export/"), doc).status_code, 400)
