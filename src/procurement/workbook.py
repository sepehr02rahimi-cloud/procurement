"""Build the quote workbook the assistant emails out."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .models import CatalogRun
from .sourcing import ItemChoice, SupplierBasket, cheapest_per_item, sourced_total, supplier_baskets

HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
TITLE_FONT = Font(bold=True, size=14)
NOTE_FONT = Font(italic=True, color="666666", size=9)
GOOD_FILL = PatternFill("solid", fgColor="E2EFDA")
BAD_FILL = PatternFill("solid", fgColor="FCE4E4")
WARN_FILL = PatternFill("solid", fgColor="FFF2CC")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

MAX_COLUMN_WIDTH = 52


def _stock_label(in_stock: Optional[bool], text: Optional[str]) -> str:
    """The site's own wording, prefixed only when it adds something."""
    if in_stock is None:
        return text or "Not stated"
    headline = "In stock" if in_stock else "Out of stock"
    detail = (text or "").strip()
    if not detail or detail.lower() == headline.lower():
        return headline
    return f"{headline} - {detail}"


def _stock_fill(in_stock: Optional[bool]) -> Optional[PatternFill]:
    if in_stock is True:
        return GOOD_FILL
    if in_stock is False:
        return BAD_FILL
    return WARN_FILL


def _money_format(currency: str) -> str:
    return f'"{currency} "#,##0.00'


def _num(value: Optional[Decimal]) -> Optional[float]:
    """openpyxl writes floats, not Decimals - convert at the boundary only."""
    return None if value is None else float(value)


def _write_header(sheet: Worksheet, row: int, headers: list[str]) -> None:
    for column, title in enumerate(headers, start=1):
        cell = sheet.cell(row=row, column=column, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = BORDER
    sheet.freeze_panes = sheet.cell(row=row + 1, column=1)


def _autosize(sheet: Worksheet, header_row: int) -> None:
    widths: dict[int, int] = {}
    for row in sheet.iter_rows(min_row=header_row):
        for cell in row:
            if cell.value is None:
                continue
            longest = max(len(part) for part in str(cell.value).split("\n"))
            widths[cell.column] = max(widths.get(cell.column, 10), longest + 2)
    for column, width in widths.items():
        sheet.column_dimensions[get_column_letter(column)].width = min(
            width, MAX_COLUMN_WIDTH
        )


def _title(sheet: Worksheet, text: str, subtitle: str) -> int:
    """Write the two-line preamble and return the header row number."""
    sheet["A1"] = text
    sheet["A1"].font = TITLE_FONT
    sheet["A2"] = subtitle
    sheet["A2"].font = NOTE_FONT
    return 4


# --------------------------------------------------------------------------
# Sheet 1 - cheapest source per item
# --------------------------------------------------------------------------

SHEET1_HEADERS = [
    "Item",
    "Qty",
    "Unit",
    "Cheapest supplier",
    "In stock?",
    "Product",
    "Product code",
    "Pack size",
    "Unit price",
    "Line total",
    "Other sources",
    "Product URL",
    "Notes",
]


def _add_cheapest_sheet(
    workbook: Workbook, run: CatalogRun, choices: list[ItemChoice], currency: str
) -> None:
    sheet = workbook.create_sheet("Cheapest per item")
    header_row = _title(
        sheet,
        "Cheapest source for each item",
        f"Materials list of {len(run.items)} line(s) searched across "
        f"{len(run.supplier_codes)} supplier website(s) on "
        f"{run.created_at.strftime('%Y-%m-%d %H:%M UTC')}. "
        "Prices are as listed on the supplier's own site, not negotiated quotes.",
    )
    _write_header(sheet, header_row, SHEET1_HEADERS)

    money = _money_format(currency)
    row = header_row + 1
    for choice in choices:
        best = choice.best
        match = best.match if best else None
        stock = _stock_label(match.in_stock, match.stock_text) if match else "-"

        notes: list[str] = []
        if match and match.notes:
            notes.append(match.notes)
        if best and best.issue:
            notes.append(best.issue)
        if choice.unpriced:
            notes.append(
                f"{len(choice.unpriced)} match(es) had no comparable price: "
                + ", ".join(m.supplier_code for m in choice.unpriced)
            )
        if choice.not_found_at:
            notes.append("not listed at " + ", ".join(choice.not_found_at))
        if match and match.confidence < 0.6:
            notes.append(f"low match confidence ({match.confidence:.2f}) - verify")

        values = [
            choice.item.name,
            _num(choice.item.quantity),
            choice.item.unit,
            match.supplier_name if match else "NOT SOURCED",
            stock if match else "-",
            match.product_name if match else None,
            match.sku if match else None,
            match.pack_size if match else None,
            _num(best.unit_price_base) if best else None,
            _num(best.line_total_base) if best else None,
            len(choice.alternatives) if best else 0,
            match.product_url if match else None,
            "; ".join(notes) or None,
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=column in (1, 6, 13))

        if match:
            sheet.cell(row=row, column=5).fill = _stock_fill(match.in_stock)
            sheet.cell(row=row, column=9).number_format = money
            sheet.cell(row=row, column=10).number_format = money
        else:
            sheet.cell(row=row, column=4).fill = BAD_FILL
        row += 1

    total = sourced_total(choices)
    if total is not None:
        label = sheet.cell(row=row, column=9, value="Basket total")
        label.font = Font(bold=True)
        label.alignment = Alignment(horizontal="right")
        cell = sheet.cell(row=row, column=10, value=_num(total))
        cell.font = Font(bold=True)
        cell.number_format = money
        cell.border = BORDER

        unsourced = [c.item.name for c in choices if not c.sourced]
        if unsourced:
            note = sheet.cell(
                row=row + 1,
                column=1,
                value=f"Total excludes {len(unsourced)} unsourced item(s): "
                + ", ".join(unsourced),
            )
            note.font = NOTE_FONT

    _autosize(sheet, header_row)


# --------------------------------------------------------------------------
# Sheet 2 - supplier coverage
# --------------------------------------------------------------------------


def _add_coverage_sheet(
    workbook: Workbook, run: CatalogRun, baskets: list[SupplierBasket], currency: str
) -> None:
    sheet = workbook.create_sheet("Supplier coverage")
    complete = [basket for basket in baskets if basket.complete]
    subtitle = (
        f"{len(complete)} supplier(s) can supply all {len(run.items)} item(s)."
        if complete
        else "No single supplier lists every item - suppliers are ranked by how "
        "many they cover, so the closest fit is at the top."
    )
    header_row = _title(sheet, "Supplier coverage of the full list", subtitle)

    headers = [
        "Supplier",
        "All items?",
        "Items found",
        "Coverage",
        "In stock",
        "Basket total",
        "Missing items",
    ] + [f"{item.name}\n({item.quantity} {item.unit})" for item in run.items]
    _write_header(sheet, header_row, headers)
    sheet.row_dimensions[header_row].height = 34

    money = _money_format(currency)
    fixed = 7
    row = header_row + 1
    for basket in baskets:
        values = [
            basket.supplier_name,
            "Yes" if basket.complete else "No",
            f"{basket.found_count} of {basket.total_items}",
            basket.coverage,
            f"{basket.in_stock_count} of {basket.found_count}"
            if basket.found_count
            else "-",
            _num(basket.basket_total),
            ", ".join(basket.missing) or "-",
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=column == 7)

        sheet.cell(row=row, column=2).fill = GOOD_FILL if basket.complete else WARN_FILL
        sheet.cell(row=row, column=4).number_format = "0%"
        sheet.cell(row=row, column=6).number_format = money

        for offset, item in enumerate(run.items):
            column = fixed + offset + 1
            priced = basket.by_item.get(item.name)
            cell = sheet.cell(row=row, column=column)
            cell.border = BORDER
            if priced is None:
                cell.value = "-"
                cell.fill = BAD_FILL
            elif priced.line_total_base is None:
                cell.value = "listed, no price"
                cell.fill = WARN_FILL
            else:
                cell.value = _num(priced.line_total_base)
                cell.number_format = money
                if priced.in_stock is False:
                    cell.fill = BAD_FILL
        row += 1

    if not baskets:
        sheet.cell(row=row, column=1, value="No supplier website could be searched.")

    legend = sheet.cell(
        row=row + 1,
        column=1,
        value=(
            "Item columns show the line total for that supplier "
            f"({currency}, quantity x listed unit price). "
            '"-" means the item is not listed on their site; "listed, no price" '
            "means it is sold but the page shows no comparable price. "
            "A red line total means the item is listed as out of stock."
        ),
    )
    legend.font = NOTE_FONT
    _autosize(sheet, header_row)


# --------------------------------------------------------------------------
# Sheet 3 - every match, as evidence for the two sheets above
# --------------------------------------------------------------------------

SHEET3_HEADERS = [
    "Supplier",
    "Item",
    "Found?",
    "Product",
    "Product code",
    "Pack size",
    "Listed price",
    "Priced per",
    "Price per requested unit",
    "Currency",
    "In stock?",
    "Confidence",
    "Product URL",
    "Notes",
]


def _add_matches_sheet(workbook: Workbook, run: CatalogRun) -> None:
    sheet = workbook.create_sheet("All matches")
    header_row = _title(
        sheet,
        "Every match found, as searched",
        "The raw evidence behind the two sheets above, exactly as read from each "
        "supplier's site. Check a price here before ordering against it.",
    )
    _write_header(sheet, header_row, SHEET3_HEADERS)

    row = header_row + 1
    for match in run.matches:
        values = [
            match.supplier_name,
            match.requested_item,
            "Yes" if match.found else "No",
            match.product_name,
            match.sku,
            match.pack_size,
            _num(match.unit_price),
            match.price_unit,
            _num(match.price_per_requested_unit),
            match.currency,
            _stock_label(match.in_stock, match.stock_text) if match.found else "-",
            round(match.confidence, 2),
            match.product_url,
            match.notes,
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=column in (2, 4, 14))
        sheet.cell(row=row, column=3).fill = GOOD_FILL if match.found else BAD_FILL
        row += 1

    if run.unreachable:
        note = sheet.cell(
            row=row + 1,
            column=1,
            value="Not searched: " + ", ".join(run.unreachable),
        )
        note.font = NOTE_FONT
    _autosize(sheet, header_row)


# --------------------------------------------------------------------------


def build_workbook(
    run: CatalogRun,
    path: str | Path,
    base_currency: str = "USD",
    fx_rates: Optional[dict[str, Decimal]] = None,
) -> Path:
    """Write the quote workbook and return the path it was written to."""
    fx_rates = fx_rates or {}
    choices = cheapest_per_item(run, base_currency, fx_rates)
    baskets = supplier_baskets(run, base_currency, fx_rates)

    workbook = Workbook()
    workbook.remove(workbook.active)  # drop the default empty sheet
    _add_cheapest_sheet(workbook, run, choices, base_currency)
    _add_coverage_sheet(workbook, run, baskets, base_currency)
    _add_matches_sheet(workbook, run)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path
