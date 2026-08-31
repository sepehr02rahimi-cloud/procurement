"""Cheapest-per-item and supplier-coverage logic."""

from __future__ import annotations

from decimal import Decimal

import pytest

from procurement.sourcing import (
    cheapest_per_item,
    sourced_total,
    supplier_baskets,
)

from .conftest import catalog_item, catalog_run, material

CEMENT = "Portland cement 42.5N"
REBAR = "Rebar 12mm"


@pytest.fixture
def two_items():
    return [material(CEMENT, "200", "bag"), material(REBAR, "5", "tonne")]


# -- sheet 1: cheapest per item -------------------------------------------


def test_picks_the_lowest_unit_price_and_multiplies_by_quantity(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price="5.00"),
            catalog_item("BUILDCO", CEMENT, price="4.50"),
            catalog_item("ACME", REBAR, price="1200"),
            catalog_item("BUILDCO", REBAR, price="1300"),
        ],
    )
    cement, rebar = cheapest_per_item(run)

    assert cement.best.supplier_code == "BUILDCO"
    assert cement.best.unit_price_base == Decimal("4.50")
    assert cement.best.line_total_base == Decimal("900.00")  # 200 bags
    assert rebar.best.supplier_code == "ACME"
    assert rebar.best.line_total_base == Decimal("6000")
    assert sourced_total([cement, rebar]) == Decimal("6900.00")


def test_alternatives_are_kept_in_price_order(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("A", CEMENT, price="6"),
            catalog_item("B", CEMENT, price="4"),
            catalog_item("C", CEMENT, price="5"),
        ],
    )
    cement = cheapest_per_item(run)[0]

    assert cement.best.supplier_code == "B"
    assert [alt.supplier_code for alt in cement.alternatives] == ["C", "A"]


def test_a_price_tie_goes_to_the_supplier_with_stock(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("OUT", CEMENT, price="4.50", in_stock=False),
            catalog_item("IN", CEMENT, price="4.50", in_stock=True),
        ],
    )
    assert cheapest_per_item(run)[0].best.supplier_code == "IN"


def test_a_price_and_stock_tie_goes_to_the_surer_match(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("VAGUE", CEMENT, price="4.50", confidence=0.4),
            catalog_item("SURE", CEMENT, price="4.50", confidence=0.95),
        ],
    )
    assert cheapest_per_item(run)[0].best.supplier_code == "SURE"


def test_an_item_found_nowhere_is_reported_as_unsourced(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price="4.50"),
            catalog_item("ACME", REBAR, found=False),
            catalog_item("BUILDCO", REBAR, found=False),
        ],
        supplier_codes=["ACME", "BUILDCO"],
    )
    cement, rebar = cheapest_per_item(run)

    assert cement.sourced
    assert not rebar.sourced
    assert rebar.not_found_at == ["ACME", "BUILDCO"]


def test_a_listing_without_a_comparable_price_is_separated_not_dropped(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("NOPRICE", CEMENT, price=None),
            catalog_item("ACME", CEMENT, price="4.50"),
        ],
    )
    cement = cheapest_per_item(run)[0]

    assert cement.best.supplier_code == "ACME"
    assert [m.supplier_code for m in cement.unpriced] == ["NOPRICE"]


def test_an_item_priced_only_in_an_unconvertible_currency_is_not_sourced(two_items):
    run = catalog_run(two_items, [catalog_item("EUCO", CEMENT, price="4", currency="GBP")])
    cement = cheapest_per_item(run)[0]

    assert not cement.sourced
    assert [m.supplier_code for m in cement.unpriced] == ["EUCO"]


def test_a_foreign_price_is_converted_when_a_rate_exists(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("USCO", CEMENT, price="5.00"),
            catalog_item("EUCO", CEMENT, price="4.00", currency="EUR"),
        ],
    )
    cement = cheapest_per_item(run, "USD", {"EUR": Decimal("1.10")})[0]

    assert cement.best.supplier_code == "EUCO"
    assert cement.best.unit_price_base == Decimal("4.40")


def test_sourced_total_is_none_when_nothing_is_priced(two_items):
    run = catalog_run(two_items, [catalog_item("ACME", CEMENT, found=False)])
    assert sourced_total(cheapest_per_item(run)) is None


# -- sheet 2: supplier coverage -------------------------------------------


def test_full_coverage_suppliers_rank_above_partial_ones(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("PARTIAL", CEMENT, price="1.00"),
            catalog_item("PARTIAL", REBAR, found=False),
            catalog_item("FULL", CEMENT, price="5.00"),
            catalog_item("FULL", REBAR, price="1300"),
        ],
        supplier_codes=["PARTIAL", "FULL"],
    )
    baskets = supplier_baskets(run)

    assert [b.supplier_code for b in baskets] == ["FULL", "PARTIAL"]
    assert baskets[0].complete and not baskets[1].complete
    assert baskets[1].missing == [REBAR]


def test_full_coverage_suppliers_are_ordered_by_basket_total(two_items):
    matches = []
    for code, cement_price, rebar_price in [
        ("PRICEY", "6.00", "1400"),
        ("VALUE", "4.00", "1200"),
    ]:
        matches.append(catalog_item(code, CEMENT, price=cement_price))
        matches.append(catalog_item(code, REBAR, price=rebar_price))
    baskets = supplier_baskets(catalog_run(two_items, matches))

    assert [b.supplier_code for b in baskets] == ["VALUE", "PRICEY"]
    # 200 x 4.00 + 5 x 1200
    assert baskets[0].basket_total == Decimal("6800.00")


def test_coverage_counts_and_stock_are_reported(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("ACME", CEMENT, price="4.50", in_stock=True),
            catalog_item("ACME", REBAR, price="1200", in_stock=False),
        ],
    )
    basket = supplier_baskets(run)[0]

    assert basket.found_count == 2
    assert basket.coverage == 1.0
    assert basket.in_stock_count == 1
    assert basket.complete and basket.fully_priced


def test_a_supplier_listing_everything_but_pricing_nothing_still_counts_as_covering(
    two_items,
):
    run = catalog_run(
        two_items,
        [
            catalog_item("NOPRICE", CEMENT, price=None),
            catalog_item("NOPRICE", REBAR, price=None),
        ],
    )
    basket = supplier_baskets(run)[0]

    assert basket.complete
    assert not basket.fully_priced
    assert basket.basket_total is None
    assert basket.unpriced == [CEMENT, REBAR]


def test_a_partly_priced_basket_totals_only_what_it_can(two_items):
    run = catalog_run(
        two_items,
        [
            catalog_item("MIXED", CEMENT, price="4.00"),
            catalog_item("MIXED", REBAR, price=None),
        ],
    )
    basket = supplier_baskets(run)[0]

    assert basket.basket_total == Decimal("800.00")
    assert basket.unpriced == [REBAR]
    assert basket.issues


def test_an_unpriced_basket_sorts_below_a_priced_one_at_equal_coverage(two_items):
    matches = [
        catalog_item("NOPRICE", CEMENT, price=None),
        catalog_item("NOPRICE", REBAR, price=None),
        catalog_item("PRICED", CEMENT, price="9.00"),
        catalog_item("PRICED", REBAR, price="9000"),
    ]
    baskets = supplier_baskets(catalog_run(two_items, matches))
    assert [b.supplier_code for b in baskets] == ["PRICED", "NOPRICE"]


def test_no_supplier_covers_everything(two_items):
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
    baskets = supplier_baskets(run)

    assert not any(basket.complete for basket in baskets)
    assert all(basket.found_count == 1 for basket in baskets)
