"""The decision logic: cheapest and earliest."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from procurement.comparison import assess, compare, convert, days_earlier, savings
from procurement.models import QuoteLine

from .conftest import NOW, quote


def test_picks_cheapest_and_earliest_from_different_suppliers(rfq):
    quotes = [
        quote("ACME", "10000", date(2026, 3, 18)),
        quote("BUILDCO", "8500", date(2026, 3, 30)),
        quote("FASTSHIP", "12000", date(2026, 3, 10)),
    ]
    result = compare(rfq, quotes)

    assert result.cheapest.supplier_code == "BUILDCO"
    assert result.earliest.supplier_code == "FASTSHIP"
    assert not result.same_supplier
    assert savings(result) == Decimal("3500")
    assert days_earlier(result) == 20


def test_one_supplier_can_win_both(rfq):
    quotes = [
        quote("ACME", "8000", date(2026, 3, 10)),
        quote("BUILDCO", "9000", date(2026, 3, 25)),
    ]
    result = compare(rfq, quotes)

    assert result.cheapest.supplier_code == "ACME"
    assert result.earliest.supplier_code == "ACME"
    assert result.same_supplier


def test_price_tie_breaks_on_earlier_delivery(rfq):
    quotes = [
        quote("SLOW", "9000", date(2026, 3, 28)),
        quote("QUICK", "9000", date(2026, 3, 12)),
    ]
    assert compare(rfq, quotes).cheapest.supplier_code == "QUICK"


def test_date_tie_breaks_on_lower_price(rfq):
    quotes = [
        quote("PRICEY", "11000", date(2026, 3, 15)),
        quote("VALUE", "9000", date(2026, 3, 15)),
    ]
    assert compare(rfq, quotes).earliest.supplier_code == "VALUE"


def test_declined_and_unpriced_quotes_are_set_aside(rfq):
    quotes = [
        quote("ACME", "9000", date(2026, 3, 18)),
        quote("NOPE", None, date(2026, 3, 11), declined=True),
        quote("SILENT", None, date(2026, 3, 9)),
    ]
    result = compare(rfq, quotes)

    assert result.cheapest.supplier_code == "ACME"
    assert result.earliest.supplier_code == "ACME"
    assert {c.supplier_code for c in result.excluded} == {"NOPE", "SILENT"}


def test_complete_quotes_beat_cheaper_partial_ones(rfq):
    partial = quote(
        "PARTIAL",
        "3000",
        date(2026, 3, 5),
        lines=[QuoteLine(requested_item="Rebar 12mm", available=True)],
    )
    full = quote("FULL", "9500", date(2026, 3, 19))
    result = compare(rfq, [partial, full])

    assert result.complete_only
    assert result.cheapest.supplier_code == "FULL"
    assert result.earliest.supplier_code == "FULL"
    assert [c.supplier_code for c in result.candidates] == ["FULL"]


def test_partial_quotes_are_compared_when_nothing_is_complete(rfq):
    quotes = [
        quote(
            "A",
            "3000",
            date(2026, 3, 5),
            lines=[QuoteLine(requested_item="Rebar 12mm", available=True)],
        ),
        quote(
            "B",
            "4000",
            date(2026, 3, 4),
            lines=[QuoteLine(requested_item="Rebar 12mm", available=True)],
        ),
    ]
    result = compare(rfq, quotes)

    assert not result.complete_only
    assert result.cheapest.supplier_code == "A"
    assert result.earliest.supplier_code == "B"
    assert any("not like-for-like" in warning for warning in result.warnings)
    assert result.cheapest.missing_items == ["Portland cement 42.5N"]


def test_unavailable_line_does_not_count_as_coverage(rfq):
    partial = quote(
        "ACME",
        "5000",
        date(2026, 3, 10),
        lines=[
            QuoteLine(requested_item="Portland cement 42.5N", available=True),
            QuoteLine(requested_item="Rebar 12mm", available=False),
        ],
    )
    candidate = assess(rfq, partial, "USD", {})

    assert candidate.missing_items == ["Rebar 12mm"]
    assert any("unavailable" in issue for issue in candidate.issues)


def test_lead_time_stands_in_for_a_missing_delivery_date(rfq):
    by_lead_time = quote("ACME", "9000", None, lead_time_days=7)
    result = compare(rfq, [by_lead_time])

    expected = (NOW + timedelta(days=7)).date()
    assert result.earliest.delivery_date == expected
    assert any("derived from 7-day lead time" in i for i in result.earliest.issues)


def test_no_delivery_date_anywhere_leaves_no_earliest_choice(rfq):
    result = compare(rfq, [quote("ACME", "9000", None)])

    assert result.cheapest.supplier_code == "ACME"
    assert result.earliest is None
    assert any("no earliest-delivery choice" in w for w in result.warnings)


def test_total_falls_back_to_line_items(rfq):
    lines = [
        QuoteLine(requested_item="Portland cement 42.5N", line_total=Decimal("2000"), available=True),
        QuoteLine(requested_item="Rebar 12mm", line_total=Decimal("4000"), available=True),
    ]
    q = quote("ACME", None, date(2026, 3, 12), lines=lines, delivery_charge=Decimal("250"))
    result = compare(rfq, [q])

    assert result.cheapest.total_base == Decimal("6250")
    assert any("derived from line items" in i for i in result.cheapest.issues)


def test_foreign_currency_is_converted_with_a_configured_rate(rfq):
    quotes = [
        quote("USDCO", "10000", date(2026, 3, 18)),
        quote("EUCO", "8000", date(2026, 3, 18), currency="EUR"),
    ]
    result = compare(rfq, quotes, base_currency="USD", fx_rates={"EUR": Decimal("1.10")})

    assert result.cheapest.supplier_code == "EUCO"
    assert result.cheapest.total_base == Decimal("8800.0")


def test_unconvertible_currency_is_set_aside_not_guessed(rfq):
    quotes = [
        quote("USDCO", "10000", date(2026, 3, 18)),
        quote("GBPCO", "500", date(2026, 3, 18), currency="GBP"),
    ]
    result = compare(rfq, quotes, base_currency="USD", fx_rates={})

    assert result.cheapest.supplier_code == "USDCO"
    assert [c.supplier_code for c in result.excluded] == ["GBPCO"]
    assert any("no FX rate configured" in i for i in result.excluded[0].issues)


def test_missing_currency_is_assumed_to_be_base_and_flagged(rfq):
    result = compare(rfq, [quote("ACME", "9000", date(2026, 3, 12), currency=None)])

    assert result.cheapest.total_base == Decimal("9000")
    assert any("assumed USD" in i for i in result.cheapest.issues)


def test_a_revised_quote_supersedes_the_earlier_one(rfq):
    first = quote("ACME", "12000", date(2026, 3, 18))
    revised = quote(
        "ACME", "9000", date(2026, 3, 18), received_at=NOW + timedelta(hours=5)
    )
    result = compare(rfq, [first, revised])

    assert len(result.candidates) == 1
    assert result.cheapest.total_base == Decimal("9000")


def test_low_confidence_extraction_is_flagged_for_review(rfq):
    result = compare(rfq, [quote("ACME", "9000", date(2026, 3, 12), confidence=0.4)])
    assert any("low extraction confidence" in i for i in result.cheapest.issues)


def test_warns_when_nothing_meets_the_required_by_date(rfq):
    result = compare(rfq, [quote("ACME", "9000", date(2026, 4, 15))])
    assert any("No quote meets the required-by date" in w for w in result.warnings)


def test_no_quotes_at_all(rfq):
    result = compare(rfq, [])
    assert result.cheapest is None and result.earliest is None
    assert not result.has_choices


@pytest.mark.parametrize(
    "amount,currency,rates,expected",
    [
        (Decimal("100"), "USD", {}, Decimal("100")),
        (Decimal("100"), "usd", {}, Decimal("100")),
        (Decimal("100"), "EUR", {"EUR": Decimal("2")}, Decimal("200")),
        (None, "USD", {}, None),
        (Decimal("100"), "JPY", {}, None),
    ],
)
def test_convert(amount, currency, rates, expected):
    assert convert(amount, currency, "USD", rates)[0] == expected
