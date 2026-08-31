"""Supplier website search: prompts, the pause_turn loop, and alignment."""

from __future__ import annotations

from decimal import Decimal

import pytest

from procurement.catalog import (
    CatalogError,
    CatalogSearcher,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
    browse_prompt,
    to_catalog_items,
)
from procurement.models import CatalogFindings, CatalogMatch, Supplier

from .conftest import material

CEMENT = "Portland cement 42.5N"
REBAR = "Rebar 12mm"


@pytest.fixture
def supplier() -> Supplier:
    return Supplier(
        code="ACME",
        name="Acme Supplies",
        email="a@acme.example",
        website="https://www.acme.example/shop",
        currency="USD",
    )


@pytest.fixture
def two_items():
    return [material(CEMENT, "200", "bag", sku="CEM-425"), material(REBAR, "5", "tonne")]


def match(**kwargs) -> CatalogMatch:
    base = dict(
        requested_item=None,
        found=True,
        product_name=None,
        product_url=None,
        sku=None,
        pack_size=None,
        unit_price=None,
        price_unit=None,
        price_per_requested_unit=None,
        currency=None,
        in_stock=None,
        stock_text=None,
        notes=None,
        confidence=0.9,
    )
    return CatalogMatch(**{**base, **kwargs})


class _Text:
    type = "text"

    def __init__(self, text):
        self.text = text


class _Response:
    def __init__(self, text="", stop_reason="end_turn", parsed_output=None):
        self.content = [_Text(text)] if text else []
        self.stop_reason = stop_reason
        self.parsed_output = parsed_output
        self.stop_details = None


class _FakeMessages:
    def __init__(self, create_responses=None, parse_response=None):
        self.create_responses = list(create_responses or [])
        self.parse_response = parse_response
        self.create_calls: list[dict] = []
        self.parse_calls: list[dict] = []

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return self.create_responses.pop(0)

    def parse(self, **kwargs):
        self.parse_calls.append(kwargs)
        return self.parse_response


class _FakeClient:
    def __init__(self, create_responses=None, parse_response=None):
        self.messages = _FakeMessages(create_responses, parse_response)


# -- prompts ---------------------------------------------------------------


def test_browse_prompt_names_the_site_and_every_item(supplier, two_items):
    prompt = browse_prompt(supplier, two_items)

    assert "Acme Supplies" in prompt
    assert "https://www.acme.example/shop" in prompt
    assert CEMENT in prompt and REBAR in prompt
    assert "needed: 200 bag" in prompt
    assert "SKU: CEM-425" in prompt


# -- the browse call -------------------------------------------------------


def test_search_is_pinned_to_the_supplier_domain(supplier, two_items):
    client = _FakeClient([_Response("findings")])
    CatalogSearcher(client=client, max_searches=5, max_fetches=7).browse(
        supplier, two_items
    )

    tools = {tool["type"]: tool for tool in client.messages.create_calls[0]["tools"]}
    assert set(tools) == {WEB_SEARCH_TOOL, WEB_FETCH_TOOL}
    assert tools[WEB_SEARCH_TOOL]["allowed_domains"] == ["acme.example"]
    assert tools[WEB_FETCH_TOOL]["allowed_domains"] == ["acme.example"]
    assert tools[WEB_SEARCH_TOOL]["max_uses"] == 5
    assert tools[WEB_FETCH_TOOL]["max_uses"] == 7
    # No blocked_domains alongside allowed_domains - the API rejects both.
    assert "blocked_domains" not in tools[WEB_SEARCH_TOOL]


def test_a_supplier_with_no_website_is_never_searched(two_items):
    naked = Supplier(code="X", name="X", email="x@y.example")
    client = _FakeClient([_Response("findings")])

    with pytest.raises(CatalogError, match="no usable website"):
        CatalogSearcher(client=client).browse(naked, two_items)
    assert client.messages.create_calls == []


def test_a_paused_turn_is_resumed_until_it_finishes(supplier, two_items):
    client = _FakeClient(
        [
            _Response("partial", stop_reason="pause_turn"),
            _Response("partial 2", stop_reason="pause_turn"),
            _Response("complete findings"),
        ]
    )
    findings = CatalogSearcher(client=client).browse(supplier, two_items)

    assert findings == "complete findings"
    assert len(client.messages.create_calls) == 3
    # The resume hands the paused assistant turn straight back.
    resumed = client.messages.create_calls[1]["messages"]
    assert resumed[-1]["role"] == "assistant"


def test_endless_pausing_gives_up_rather_than_looping(supplier, two_items):
    client = _FakeClient([_Response("x", stop_reason="pause_turn")] * 20)
    with pytest.raises(CatalogError, match="did not finish"):
        CatalogSearcher(client=client).browse(supplier, two_items)


def test_a_refusal_is_surfaced(supplier, two_items):
    client = _FakeClient([_Response("", stop_reason="refusal")])
    with pytest.raises(CatalogError, match="declined to search"):
        CatalogSearcher(client=client).browse(supplier, two_items)


def test_an_empty_response_is_an_error(supplier, two_items):
    client = _FakeClient([_Response("")])
    with pytest.raises(CatalogError, match="no findings"):
        CatalogSearcher(client=client).browse(supplier, two_items)


# -- structuring and alignment --------------------------------------------


def test_findings_are_aligned_to_the_requested_list_in_order(supplier, two_items):
    findings = CatalogFindings(
        supplier_reachable=True,
        notes=None,
        matches=[
            match(requested_item=REBAR, price_per_requested_unit=1200.0, currency="usd"),
            match(requested_item=CEMENT, price_per_requested_unit=4.5),
        ],
    )
    items = to_catalog_items(findings, supplier, two_items)

    assert [item.requested_item for item in items] == [CEMENT, REBAR]
    assert items[0].price_per_requested_unit == Decimal("4.5")
    assert items[1].currency == "USD"


def test_an_item_the_search_never_mentioned_becomes_a_not_found_row(supplier, two_items):
    findings = CatalogFindings(
        supplier_reachable=True,
        notes=None,
        matches=[match(requested_item=CEMENT, price_per_requested_unit=4.5)],
    )
    items = to_catalog_items(findings, supplier, two_items)

    assert items[1].requested_item == REBAR
    assert items[1].found is False
    assert items[1].notes == "not reported by the search"


def test_a_product_for_an_item_nobody_asked_for_is_dropped(supplier, two_items):
    findings = CatalogFindings(
        supplier_reachable=True,
        notes=None,
        matches=[
            match(requested_item="Wheelbarrow", price_per_requested_unit=80.0),
            match(requested_item=CEMENT, price_per_requested_unit=4.5),
            match(requested_item=REBAR, price_per_requested_unit=1200.0),
        ],
    )
    items = to_catalog_items(findings, supplier, two_items)

    assert len(items) == 2
    assert "Wheelbarrow" not in [item.requested_item for item in items]


def test_the_supplier_currency_fills_in_when_the_page_states_none(supplier, two_items):
    findings = CatalogFindings(
        supplier_reachable=True,
        notes=None,
        matches=[match(requested_item=CEMENT, price_per_requested_unit=4.5, currency=None)],
    )
    assert to_catalog_items(findings, supplier, two_items)[0].currency == "USD"


def test_a_negative_price_is_rejected_rather_than_stored(supplier, two_items):
    findings = CatalogFindings(
        supplier_reachable=True,
        notes=None,
        matches=[match(requested_item=CEMENT, price_per_requested_unit=-5.0)],
    )
    assert to_catalog_items(findings, supplier, two_items)[0].price_per_requested_unit is None


def test_an_unreachable_site_is_an_error_not_an_empty_result(supplier, two_items):
    client = _FakeClient(
        [_Response("could not open the site")],
        parse_response=_Response(
            parsed_output=CatalogFindings(
                supplier_reachable=False, matches=[], notes="site returned 403"
            )
        ),
    )
    with pytest.raises(CatalogError, match="site returned 403"):
        CatalogSearcher(client=client).search_supplier(supplier, two_items)


def test_search_supplier_runs_both_phases(supplier, two_items):
    client = _FakeClient(
        [_Response("found cement at $4.50")],
        parse_response=_Response(
            parsed_output=CatalogFindings(
                supplier_reachable=True,
                notes=None,
                matches=[
                    match(
                        requested_item=CEMENT,
                        product_name="Cement 25kg",
                        price_per_requested_unit=4.5,
                        in_stock=True,
                    )
                ],
            )
        ),
    )
    items = CatalogSearcher(client=client).search_supplier(supplier, two_items)

    assert len(client.messages.create_calls) == 1  # browse
    assert len(client.messages.parse_calls) == 1  # structure
    assert client.messages.parse_calls[0]["output_format"] is CatalogFindings
    assert items[0].product_name == "Cement 25kg"
    assert items[0].in_stock is True
    assert items[1].found is False
