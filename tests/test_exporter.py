"""Regression tests for src/excel_exporter/exporter.py."""
from pathlib import Path

import openpyxl

from src.excel_exporter.exporter import export_to_excel
from src.ocr_engine.field_extractor import ExtractedInvoice, LineItem


def _load(path):
    return openpyxl.load_workbook(path)


def test_amounts_written_as_numeric_cells(tmp_path):
    inv = ExtractedInvoice(
        source_file=Path("a.pdf"),
        invoice_number="INV-1",
        subtotal="1000.00", tax_amount="180.00", total_amount="1180.00",
    )
    out = export_to_excel([inv], output_path=tmp_path / "out.xlsx")
    ws = _load(out)["Invoice Summary"]
    headers = [c.value for c in ws[1]]
    total_col = headers.index("Grand Total") + 1
    cell = ws.cell(row=2, column=total_col)
    assert isinstance(cell.value, (int, float))
    assert cell.value == 1180.0


def test_unverified_values_are_tinted_but_proven_ones_are_not(tmp_path):
    # A field the extractor could not prove (confidence < 1.0) is tinted so a
    # reviewer can find it; a reconciled field and an empty cell are left alone.
    inv = ExtractedInvoice(
        source_file=Path("a.pdf"),
        invoice_number="INV-1",
        total_amount="1180.00",
        purchase_order="PO-9",
        extraction_confidence={
            "total_amount": 1.0,      # reconciled
            "purchase_order": 0.5,    # guessed from value shape
            "due_date": 0.0,          # absent entirely
        },
    )
    out = export_to_excel([inv], output_path=tmp_path / "out.xlsx")
    ws = _load(out)["Invoice Summary"]
    headers = [c.value for c in ws[1]]

    def fill_of(label):
        return ws.cell(row=2, column=headers.index(label) + 1).fill.fgColor.rgb

    assert fill_of("PO Number") == "00FFEB9C"
    assert fill_of("Grand Total") != "00FFEB9C"


def test_line_items_use_unified_schema_no_scatter(tmp_path):
    # One invoice with canonical LineItem attrs, another whose extra_fields carry
    # raw header synonyms. They must land in the SAME columns, not scatter.
    inv1 = ExtractedInvoice(
        source_file=Path("a.pdf"), invoice_number="A",
        line_items=[LineItem(description="Widget", quantity="2", line_total="20.00")],
    )
    inv2 = ExtractedInvoice(
        source_file=Path("b.pdf"), invoice_number="B",
        line_items=[LineItem(
            description="Gadget", quantity="1", line_total="10.00",
            extra_fields={"Description": "Gadget", "Quantity": "1", "Line Total": "10.00"},
        )],
    )
    out = export_to_excel([inv1, inv2], output_path=tmp_path / "out.xlsx")
    ws = _load(out)["Line Items"]
    headers = [c.value for c in ws[1]]
    # No duplicate "Quantity"/"Qty" style scatter.
    assert "Quantity" not in headers
    assert headers.count("Qty") == 1
    assert headers.count("Description") == 1


def test_extra_column_order_is_deterministic(tmp_path):
    invoices = [
        ExtractedInvoice(source_file=Path(f"{i}.pdf"), invoice_number=str(i),
                         extra_fields={"Alpha": "1", "Bravo": "2", "Charlie": "3"})
        for i in range(3)
    ]
    orders = []
    for run in range(3):
        out = export_to_excel(invoices, output_path=tmp_path / f"out{run}.xlsx")
        headers = [c.value for c in _load(out)["Invoice Summary"][1]]
        orders.append([h for h in headers if h in ("Alpha", "Bravo", "Charlie")])
    assert orders[0] == orders[1] == orders[2] == ["Alpha", "Bravo", "Charlie"]


def test_hostile_text_from_a_pdf_is_not_written_as_a_formula(tmp_path):
    # openpyxl types any string starting with "=" as a formula, so an invoice
    # carrying "=cmd|'/C calc'!A0" in its number field would land in the
    # reviewer's workbook as an executable cell. The text must survive verbatim
    # as text.
    payload = "=cmd|'/C calc'!A0"
    inv = ExtractedInvoice(
        source_file=Path("hostile.pdf"),
        invoice_number=payload,
        total_amount="100.00",
        line_items=[LineItem(description='=HYPERLINK("http://evil","click")',
                             quantity="1", unit_price="1.00", line_total="1.00")],
    )
    out = export_to_excel([inv], output_path=tmp_path / "out.xlsx")
    wb = _load(out)

    formulas = [(ws.title, cell.coordinate, cell.value)
                for ws in wb for row in ws.iter_rows() for cell in row
                if cell.data_type == "f"]
    assert not formulas, f"live formulas reached the workbook: {formulas}"

    ws = wb["Invoice Summary"]
    headers = [c.value for c in ws[1]]
    cell = ws.cell(row=2, column=headers.index("Invoice #") + 1)
    assert cell.value == payload, "the text itself must not be mangled"
