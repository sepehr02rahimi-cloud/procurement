"""Extraction prompt building and the extracted -> stored quote conversion."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from procurement.extraction import (
    ExtractionError,
    QuoteExtractor,
    build_prompt,
    parse_iso_date,
    to_quote,
)
from procurement.inbox import Attachment, IncomingMessage
from procurement.models import ExtractedLine, ExtractedQuote

from .conftest import NOW


def message(body: str = "our quote", attachments=None) -> IncomingMessage:
    return IncomingMessage(
        uid="1",
        message_id="<m1@acme.example>",
        from_email="dana@acme.example",
        from_name="Dana",
        subject="Re: RFQ [RFQ-20260302-AB12/ACME]",
        received_at=NOW,
        body=body,
        attachments=attachments or [],
    )


def line(**kwargs) -> ExtractedLine:
    base = dict(
        requested_item=None,
        supplier_description=None,
        quantity=None,
        unit=None,
        unit_price=None,
        line_total=None,
        available=True,
        notes=None,
    )
    return ExtractedLine(**{**base, **kwargs})


def extracted(**kwargs) -> ExtractedQuote:
    base = dict(
        is_quote=True,
        declined=False,
        currency="USD",
        lines=[],
        subtotal=None,
        tax=None,
        delivery_charge=None,
        total=None,
        delivery_date=None,
        lead_time_days=None,
        validity=None,
        payment_terms=None,
        supplier_name_stated=None,
        confidence=0.9,
        extraction_notes=None,
    )
    return ExtractedQuote(**{**base, **kwargs})


def test_prompt_lists_the_requested_items_and_the_reply(rfq):
    prompt = build_prompt(rfq, message("We can do 200 bags at $4.50"))

    assert "RFQ-20260302-AB12" in prompt
    assert "Portland cement 42.5N" in prompt
    assert "quantity: 200 bag" in prompt
    assert "SKU: CEM-425" in prompt
    assert "We can do 200 bags at $4.50" in prompt
    assert "dana@acme.example" in prompt


def test_prompt_includes_attachment_text(rfq):
    prompt = build_prompt(
        rfq,
        message(
            "See attached",
            [Attachment("quote.csv", "text/csv", "cement,4.50\nrebar,1200")],
        ),
    )
    assert "attachment: quote.csv" in prompt
    assert "cement,4.50" in prompt


def test_prompt_is_capped(rfq):
    prompt = build_prompt(rfq, message("x" * 200_000))
    assert len(prompt) <= 60_000


def test_to_quote_maps_every_field(rfq):
    result = to_quote(
        extracted(
            currency="eur",
            total=12500.5,
            subtotal=12000.0,
            tax=500.5,
            delivery_charge=250.0,
            delivery_date="2026-03-14",
            validity="30 days",
            payment_terms="net 30",
            supplier_name_stated="Acme Supplies Ltd",
            confidence=0.88,
            lines=[
                line(
                    requested_item="Rebar 12mm",
                    quantity=5.0,
                    unit="tonne",
                    unit_price=1200.0,
                    line_total=6000.0,
                )
            ],
        ),
        rfq.id,
        "ACME",
        "Acme",
        message(),
    )

    assert result.supplier_name == "Acme Supplies Ltd"
    assert result.currency == "EUR"
    assert result.total == Decimal("12500.5")
    assert result.delivery_date == date(2026, 3, 14)
    assert result.lines[0].line_total == Decimal("6000.0")
    assert result.message_id == "<m1@acme.example>"
    assert result.confidence == 0.88


def test_a_line_total_is_implied_from_quantity_and_unit_price(rfq):
    result = to_quote(
        extracted(lines=[line(requested_item="Rebar 12mm", quantity=5.0, unit_price=1200.0)]),
        rfq.id,
        "ACME",
        "Acme",
        message(),
    )
    assert result.lines[0].line_total == Decimal("6000.0")


def test_no_line_total_when_a_figure_is_missing(rfq):
    result = to_quote(
        extracted(lines=[line(requested_item="Rebar 12mm", quantity=5.0)]),
        rfq.id,
        "ACME",
        "Acme",
        message(),
    )
    assert result.lines[0].line_total is None


def test_an_unparseable_delivery_date_becomes_none(rfq):
    result = to_quote(
        extracted(delivery_date="sometime in spring"), rfq.id, "ACME", "Acme", message()
    )
    assert result.delivery_date is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-03-14", date(2026, 3, 14)),
        ("2026-03-14T00:00:00Z", date(2026, 3, 14)),
        ("2026/3/4", date(2026, 3, 4)),
        ("14 March 2026", date(2026, 3, 14)),
        ("March 14, 2026", date(2026, 3, 14)),
        ("next Tuesday", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_iso_date(value, expected):
    assert parse_iso_date(value) == expected


class _FakeMessages:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class _FakeClient:
    def __init__(self, response):
        self.messages = _FakeMessages(response)


class _Response:
    def __init__(self, parsed_output, stop_reason="end_turn", stop_details=None):
        self.parsed_output = parsed_output
        self.stop_reason = stop_reason
        self.stop_details = stop_details


def test_extractor_sends_the_configured_model_and_returns_the_parse(rfq):
    expected = extracted(total=9000.0)
    client = _FakeClient(_Response(expected))
    extractor = QuoteExtractor(client=client, model="claude-opus-5", effort="medium")

    assert extractor.extract(rfq, message()) is expected

    call = client.messages.calls[0]
    assert call["model"] == "claude-opus-5"
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"] == {"effort": "medium"}
    assert call["output_format"] is ExtractedQuote


def test_a_refusal_is_surfaced_for_a_human_to_read(rfq):
    class _Details:
        explanation = "declined"

    client = _FakeClient(_Response(None, stop_reason="refusal", stop_details=_Details()))
    with pytest.raises(ExtractionError, match="needs a human read"):
        QuoteExtractor(client=client).extract(rfq, message())


def test_an_empty_parse_is_an_error_not_a_silent_none(rfq):
    client = _FakeClient(_Response(None))
    with pytest.raises(ExtractionError, match="no parsed output"):
        QuoteExtractor(client=client).extract(rfq, message())
