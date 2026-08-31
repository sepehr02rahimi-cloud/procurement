"""The generated workbook, verified by reading the file back."""

from __future__ import annotations

from decimal import Decimal

import pytest
from openpyxl import load_workbook

from procurement.workbook import build_workbook

from .conftest import catalog_item, catalog_run, material

CEMENT = "Portland cement 42.5N"
REBAR = "Rebar 12mm"


@pytest.fixture
def two_items():
    return [material(CEMENT, "200", "bag"), material(REBAR, "5", "tonne")]


@pytest.fixture
def run(two_items):
    return catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price="5.00", in_stock=True),
            catalog_item("ACME", REBAR, price="1200", in_stock=False),
            catalog_item("BUILDCO", CEMENT, price="4.50", in_stock=True),
            catalog_item("BUILDCO", REBAR, found=False),
        ],
        supplier_codes=["ACME", "BUILDCO"],
    )


def rows(sheet, header_row=4):
    """Header row plus the data rows beneath it, as plain lists."""
    return [list(row) for row in sheet.iter_rows(min_row=header_row, values_only=True)]


def test_workbook_has_the_three_sheets_in_order(run, tmp_path):
    path = build_workbook(run, tmp_path / "quote.xlsx")
    book = load_workbook(path)

    assert book.sheetnames == ["Cheapest per item", "Supplier coverage", "All matches"]


def test_sheet1_shows_the_cheapest_source_and_stock_for_each_item(run, tmp_path):
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Cheapest per item"]
    header, cement, rebar, *rest = rows(sheet)

    assert header[:5] == ["Item", "Qty", "Unit", "Cheapest supplier", "In stock?"]

    assert cement[0] == CEMENT
    assert cement[1] == 200
    assert cement[3] == "BUILDCO Ltd"  # 4.50 beats ACME's 5.00
    assert cement[4] == "In stock"
    assert cement[8] == 4.5
    assert cement[9] == 900.0  # 200 bags

    assert rebar[3] == "ACME Ltd"  # only source
    assert rebar[4] == "Out of stock"
    assert rebar[9] == 6000.0
    assert "not listed at BUILDCO" in rebar[12]


def test_sheet1_totals_only_the_sourced_lines(run, tmp_path):
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Cheapest per item"]
    values = [row[9] for row in rows(sheet) if isinstance(row[9], (int, float))]

    assert values[-1] == pytest.approx(6900.0)  # 900 + 6000, on the totals row


def test_sheet1_flags_an_item_found_nowhere(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price="5.00"),
            catalog_item("ACME", REBAR, found=False),
        ],
    )
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Cheapest per item"]
    _, _, rebar, *rest = rows(sheet)

    assert rebar[3] == "NOT SOURCED"
    assert rebar[9] is None
    assert any("excludes 1 unsourced item(s)" in str(cell) for row in rest for cell in row if cell)


def test_sheet2_ranks_suppliers_by_coverage_with_a_column_per_item(run, tmp_path):
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Supplier coverage"]
    header, first, second, *_ = rows(sheet)

    assert header[:4] == ["Supplier", "All items?", "Items found", "Coverage"]
    assert header[7].startswith(CEMENT)
    assert header[8].startswith(REBAR)

    # ACME covers both items, BUILDCO only one.
    assert first[0] == "ACME Ltd"
    assert first[1] == "Yes"
    assert first[2] == "2 of 2"
    assert first[3] == 1.0
    assert first[4] == "1 of 2"  # one line in stock
    assert first[5] == pytest.approx(7000.0)  # 200x5 + 5x1200
    assert first[7] == 1000.0 and first[8] == 6000.0

    assert second[0] == "BUILDCO Ltd"
    assert second[1] == "No"
    assert second[6] == REBAR  # missing items
    assert second[8] == "-"  # no rebar listing


def test_sheet2_says_so_when_nobody_covers_the_whole_list(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [
            catalog_item("A", CEMENT, price="4"),
            catalog_item("A", REBAR, found=False),
            catalog_item("B", CEMENT, found=False),
            catalog_item("B", REBAR, price="1200"),
        ],
        supplier_codes=["A", "B"],
    )
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Supplier coverage"]

    assert "No single supplier lists every item" in sheet["A2"].value
    assert all(row[1] == "No" for row in rows(sheet)[1:3])


def test_sheet2_marks_a_listing_that_carries_no_comparable_price(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price=None),
            catalog_item("ACME", REBAR, price="1200"),
        ],
    )
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["Supplier coverage"]
    _, acme, *_ = rows(sheet)

    assert acme[1] == "Yes"  # still lists both
    assert acme[7] == "listed, no price"
    assert acme[5] == pytest.approx(6000.0)  # only the priced line


def test_sheet3_records_every_match_including_the_misses(run, tmp_path):
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["All matches"]
    data = rows(sheet)[1:]

    assert len(data) == 4
    assert [row[2] for row in data] == ["Yes", "Yes", "Yes", "No"]
    assert data[0][12].startswith("https://acme.example/")


def test_sheet3_names_the_sites_that_could_not_be_searched(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [catalog_item("ACME", CEMENT, price="5")],
        unreachable=["BUILDCO (403)"],
    )
    path = build_workbook(run, tmp_path / "quote.xlsx")
    sheet = load_workbook(path)["All matches"]

    assert any(
        "BUILDCO (403)" in str(cell)
        for row in sheet.iter_rows(values_only=True)
        for cell in row
        if cell
    )


def test_currency_formatting_follows_the_base_currency(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [
            catalog_item("EUCO", CEMENT, price="4.00", currency="EUR"),
            catalog_item("EUCO", REBAR, price="1000", currency="EUR"),
        ],
    )
    path = build_workbook(run, tmp_path / "quote.xlsx", base_currency="EUR")
    sheet = load_workbook(path)["Cheapest per item"]

    assert "EUR " in sheet.cell(row=5, column=10).number_format
    assert "EUR " in load_workbook(path)["Supplier coverage"].cell(
        row=5, column=6
    ).number_format


def test_foreign_prices_are_converted_before_they_reach_the_sheet(two_items, tmp_path):
    run = catalog_run(
        two_items,
        [
            catalog_item("EUCO", CEMENT, price="4.00", currency="EUR"),
            catalog_item("EUCO", REBAR, price="1000", currency="EUR"),
        ],
    )
    path = build_workbook(
        run, tmp_path / "quote.xlsx", base_currency="USD", fx_rates={"EUR": Decimal("1.10")}
    )
    sheet = load_workbook(path)["Cheapest per item"]
    cement = rows(sheet)[1]

    assert cement[8] == pytest.approx(4.40)
    assert cement[9] == pytest.approx(880.0)


def test_the_workbook_directory_is_created_if_missing(run, tmp_path):
    path = build_workbook(run, tmp_path / "nested" / "deep" / "quote.xlsx")
    assert path.is_file()


@pytest.mark.parametrize(
    "in_stock,text,expected",
    [
        (True, "In stock", "In stock"),
        (True, "in stock", "In stock"),
        (True, "3 left in Leeds", "In stock - 3 left in Leeds"),
        (True, None, "In stock"),
        (False, "Back in 2 weeks", "Out of stock - Back in 2 weeks"),
        (False, None, "Out of stock"),
        (None, "Call for availability", "Call for availability"),
        (None, None, "Not stated"),
    ],
)
def test_stock_label_does_not_repeat_itself(in_stock, text, expected):
    from procurement.workbook import _stock_label

    assert _stock_label(in_stock, text) == expected
