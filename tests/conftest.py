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


def catalog_item(
    supplier_code: str,
    item_name: str,
    *,
    found: bool = True,
    price: str | None = "10",
    currency: str = "USD",
    in_stock: bool | None = True,
    confidence: float = 0.9,
    **kwargs,
) -> "CatalogItem":
    from procurement.models import CatalogItem

    return CatalogItem(
        supplier_code=supplier_code,
        supplier_name=f"{supplier_code} Ltd",
        requested_item=item_name,
        found=found,
        product_name=f"{item_name} at {supplier_code}" if found else None,
        product_url=f"https://{supplier_code.lower()}.example/p/1" if found else None,
        price_per_requested_unit=Decimal(price) if (found and price) else None,
        unit_price=Decimal(price) if (found and price) else None,
        currency=currency if found else None,
        in_stock=in_stock if found else None,
        confidence=confidence,
        **kwargs,
    )


def catalog_run(items, matches, supplier_codes=None, **kwargs) -> "CatalogRun":
    from procurement.models import CatalogRun

    if supplier_codes is None:
        seen: list[str] = []
        for match in matches:
            if match.supplier_code not in seen:
                seen.append(match.supplier_code)
        supplier_codes = seen
    return CatalogRun(
        id="CAT-20260302-AB12",
        created_at=NOW,
        items=items,
        supplier_codes=supplier_codes,
        matches=matches,
        **kwargs,
    )
