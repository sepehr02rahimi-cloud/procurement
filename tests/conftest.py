"""Shared fixtures and builders."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from procurement.models import MaterialRequest, Quote, QuoteLine, RFQ, Supplier

NOW = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)


def material(name: str, quantity: str = "10", unit: str = "each", **kwargs) -> MaterialRequest:
    return MaterialRequest(name=name, quantity=Decimal(quantity), unit=unit, **kwargs)


@pytest.fixture
def items() -> list[MaterialRequest]:
    return [
        material("Portland cement 42.5N", "200", "bag", sku="CEM-425"),
        material("Rebar 12mm", "5", "tonne"),
    ]


@pytest.fixture
def rfq(items) -> RFQ:
    return RFQ(
        id="RFQ-20260302-AB12",
        created_at=NOW,
        items=items,
        delivery_site="Plot 7, Riverside",
        required_by=date(2026, 3, 20),
        lead_time_days=18,
        response_deadline=NOW + timedelta(hours=48),
    )


def quote(
    supplier_code: str,
    total: str | None = None,
    delivery_date: date | None = None,
    *,
    rfq_id: str = "RFQ-20260302-AB12",
    currency: str = "USD",
    lines: list[QuoteLine] | None = None,
    received_at: datetime = NOW,
    lead_time_days: int | None = None,
    declined: bool = False,
    confidence: float = 0.95,
    **kwargs,
) -> Quote:
    if lines is None:
        lines = [
            QuoteLine(requested_item="Portland cement 42.5N", available=True),
            QuoteLine(requested_item="Rebar 12mm", available=True),
        ]
    return Quote(
        rfq_id=rfq_id,
        supplier_code=supplier_code,
        supplier_name=f"{supplier_code} Ltd",
        received_at=received_at,
        currency=currency,
        total=Decimal(total) if total is not None else None,
        delivery_date=delivery_date,
        lead_time_days=lead_time_days,
        lines=lines,
        declined=declined,
        confidence=confidence,
        message_id=f"<{supplier_code}@example.com>",
        **kwargs,
    )


@pytest.fixture
def suppliers() -> list[Supplier]:
    return [
        Supplier(code="ACME", name="Acme Supplies", email="sales@acme.example"),
        Supplier(
            code="BUILDCO",
            name="BuildCo",
            email="quotes@buildco.example",
            categories=["concrete"],
        ),
    ]
