"""Domain models: materials, suppliers, RFQs, and quotes."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field, field_validator

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


class MaterialRequest(BaseModel):
    """One line on the requested materials list."""

    name: str
    quantity: Decimal
    unit: str
    sku: Optional[str] = None
    spec: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("name", "unit")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("quantity")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("quantity must be greater than zero")
        return value

    def describe(self) -> str:
        parts = [self.name]
        if self.sku:
            parts.append(f"(SKU {self.sku})")
        if self.spec:
            parts.append(f"- {self.spec}")
        return " ".join(parts)


class Supplier(BaseModel):
    """A supplier on file."""

    code: str
    name: str
    email: str
    contact_name: Optional[str] = None
    categories: list[str] = Field(default_factory=list)
    currency: Optional[str] = None
    website: Optional[str] = None
    active: bool = True

    @field_validator("code")
    @classmethod
    def _code_shape(cls, value: str) -> str:
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{1,32}", value):
            raise ValueError(
                "supplier code must be 1-32 chars of A-Z, 0-9, underscore or hyphen"
            )
        return value

    @field_validator("email")
    @classmethod
    def _email_shape(cls, value: str) -> str:
        value = value.strip()
        if not EMAIL_RE.match(value):
            raise ValueError(f"not a valid email address: {value!r}")
        return value

    @field_validator("currency")
    @classmethod
    def _currency_shape(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip().upper()
        return value or None

    @field_validator("website")
    @classmethod
    def _website_shape(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        return value.strip()

    def domain(self) -> Optional[str]:
        """The bare hostname of the supplier's site, for scoping a web search.

        Returns None when no website is on file, so the caller can skip the
        supplier rather than search the open web under its name.
        """
        if not self.website:
            return None
        raw = self.website.strip()
        if "//" in raw:
            raw = raw.split("//", 1)[1]
        host = raw.split("/", 1)[0].split("?", 1)[0].strip().lower()
        host = host.removeprefix("www.")
        if not host or "." not in host or " " in host:
            return None
        return host


class RFQ(BaseModel):
    """A request for quotation sent to suppliers."""

    id: str
    created_at: datetime
    items: list[MaterialRequest]
    delivery_site: str
    required_by: Optional[date] = None
    lead_time_days: Optional[int] = None
    response_deadline: Optional[datetime] = None
    notes: Optional[str] = None
    status: str = "open"

    @field_validator("items")
    @classmethod
    def _at_least_one(cls, value: list[MaterialRequest]) -> list[MaterialRequest]:
        if not value:
            raise ValueError("an RFQ needs at least one material line")
        return value

    def lead_time_text(self) -> str:
        if self.required_by and self.lead_time_days is not None:
            return (
                f"on site by {self.required_by.isoformat()} "
                f"(max {self.lead_time_days} days from order)"
            )
        if self.required_by:
            return f"on site by {self.required_by.isoformat()}"
        if self.lead_time_days is not None:
            return f"within {self.lead_time_days} days of order"
        return "as soon as available"


# --------------------------------------------------------------------------
# Extraction output (the schema Claude fills in from a supplier reply)
# --------------------------------------------------------------------------


class ExtractedLine(BaseModel):
    """One priced line as read out of a supplier reply."""

    requested_item: Optional[str] = Field(
        description=(
            "The exact name of the RFQ line this priced line answers, copied from "
            "the requested items list. Null if it matches no requested line."
        )
    )
    supplier_description: Optional[str] = Field(
        description="How the supplier described the item, verbatim."
    )
    quantity: Optional[float] = Field(description="Quantity the supplier priced.")
    unit: Optional[str] = Field(description="Unit of measure for the quantity.")
    unit_price: Optional[float] = Field(description="Price per unit, excluding tax.")
    line_total: Optional[float] = Field(
        description="Total for this line, excluding tax. Null if not stated."
    )
    available: bool = Field(
        description="False if the supplier says this item is unavailable or out of stock."
    )
    notes: Optional[str] = Field(
        description="Anything qualifying this line, e.g. a substitution or MOQ."
    )


class ExtractedQuote(BaseModel):
    """Structured form of a supplier's emailed quote."""

    is_quote: bool = Field(
        description=(
            "True only if this message actually prices the requested materials. "
            "False for out-of-office replies, acknowledgements, and questions."
        )
    )
    declined: bool = Field(
        description="True if the supplier explicitly declines to quote."
    )
    currency: Optional[str] = Field(
        description="ISO 4217 code of the quoted prices, e.g. USD, EUR, GBP."
    )
    lines: list[ExtractedLine] = Field(description="One entry per priced line.")
    subtotal: Optional[float] = Field(description="Stated subtotal excluding tax.")
    tax: Optional[float] = Field(description="Stated tax or VAT amount.")
    delivery_charge: Optional[float] = Field(
        description="Stated delivery, freight, or haulage charge."
    )
    total: Optional[float] = Field(
        description="Stated grand total. Null if the supplier gives no total."
    )
    delivery_date: Optional[str] = Field(
        description=(
            "Promised delivery date as an ISO date (YYYY-MM-DD). If the supplier "
            "gives a range, use the latest date they commit to. Null if not stated."
        )
    )
    lead_time_days: Optional[int] = Field(
        description=(
            "Lead time in calendar days from order, if stated as a duration rather "
            "than a date. Use the longest number in a range."
        )
    )
    validity: Optional[str] = Field(
        description="How long the quote stands, verbatim, e.g. '30 days'."
    )
    payment_terms: Optional[str] = Field(
        description="Payment terms, verbatim, e.g. 'net 30'."
    )
    supplier_name_stated: Optional[str] = Field(
        description="Company name as it appears in the message."
    )
    confidence: float = Field(
        description="0.0-1.0 confidence that these figures are read correctly."
    )
    extraction_notes: Optional[str] = Field(
        description="Anything ambiguous a human should check."
    )


# --------------------------------------------------------------------------
# Stored quotes
# --------------------------------------------------------------------------


class QuoteLine(BaseModel):
    requested_item: Optional[str] = None
    supplier_description: Optional[str] = None
    quantity: Optional[Decimal] = None
    unit: Optional[str] = None
    unit_price: Optional[Decimal] = None
    line_total: Optional[Decimal] = None
    available: bool = True
    notes: Optional[str] = None


class Quote(BaseModel):
    """A supplier's quote against an RFQ, as persisted."""

    id: Optional[int] = None
    rfq_id: str
    supplier_code: str
    supplier_name: str
    received_at: datetime
    message_id: Optional[str] = None
    subject: Optional[str] = None
    currency: Optional[str] = None
    lines: list[QuoteLine] = Field(default_factory=list)
    subtotal: Optional[Decimal] = None
    tax: Optional[Decimal] = None
    delivery_charge: Optional[Decimal] = None
    total: Optional[Decimal] = None
    delivery_date: Optional[date] = None
    lead_time_days: Optional[int] = None
    validity: Optional[str] = None
    payment_terms: Optional[str] = None
    declined: bool = False
    confidence: float = 0.0
    extraction_notes: Optional[str] = None

    def effective_total(self) -> Optional[Decimal]:
        """The comparable total: the stated total, else what the lines add up to.

        Falls back to subtotal + tax + delivery, and finally to the sum of line
        totals plus delivery. Returns None when nothing usable is priced.
        """
        if self.total is not None:
            return self.total
        if self.subtotal is not None:
            return self.subtotal + (self.tax or 0) + (self.delivery_charge or 0)
        line_totals = [line.line_total for line in self.lines if line.line_total is not None]
        if not line_totals:
            return None
        return sum(line_totals, Decimal(0)) + (self.delivery_charge or 0)

    def effective_delivery_date(self) -> Optional[date]:
        """Promised date, or the received date plus the quoted lead time."""
        if self.delivery_date is not None:
            return self.delivery_date
        if self.lead_time_days is not None:
            from datetime import timedelta

            return (self.received_at + timedelta(days=self.lead_time_days)).date()
        return None


# --------------------------------------------------------------------------
# Catalogue search (the procurement assistant)
# --------------------------------------------------------------------------


class CatalogMatch(BaseModel):
    """One requested item as found (or not found) on one supplier's website."""

    requested_item: Optional[str] = Field(
        description=(
            "The exact name of the requested material this match answers, copied "
            "verbatim from the requested items list."
        )
    )
    found: bool = Field(
        description="True only if a real product page for this item was located."
    )
    product_name: Optional[str] = Field(
        description="The product title as it appears on the supplier's site."
    )
    product_url: Optional[str] = Field(
        description="Direct URL of the product page. Null if you did not open one."
    )
    sku: Optional[str] = Field(description="Supplier's product or catalogue code.")
    pack_size: Optional[str] = Field(
        description="Pack or unit size as listed, e.g. '25kg bag' or '3m length'."
    )
    unit_price: Optional[float] = Field(
        description="The listed price, exactly as shown, excluding tax where stated."
    )
    price_unit: Optional[str] = Field(
        description=(
            "What that price is per, verbatim from the site, e.g. 'per bag', "
            "'per m2', 'each'."
        )
    )
    price_per_requested_unit: Optional[float] = Field(
        description=(
            "The price for ONE of the unit the buyer asked for. Fill this in only "
            "when the site states enough to convert without guessing; explain the "
            "conversion in notes. Null whenever the conversion is uncertain."
        )
    )
    currency: Optional[str] = Field(description="ISO 4217 code of the listed price.")
    in_stock: Optional[bool] = Field(
        description=(
            "True if the page says the item is in stock or available, false if it "
            "says out of stock or backordered, null if the page says nothing."
        )
    )
    stock_text: Optional[str] = Field(
        description="The availability wording on the page, verbatim."
    )
    notes: Optional[str] = Field(
        description="Substitutions, minimum order quantities, or conversion working."
    )
    confidence: float = Field(
        description="0.0-1.0 confidence that this product really matches the request."
    )


class CatalogFindings(BaseModel):
    """Everything found on one supplier's website for one materials list."""

    supplier_reachable: bool = Field(
        description="False if the site could not be searched or opened at all."
    )
    matches: list[CatalogMatch] = Field(
        description="One entry per requested item, found or not."
    )
    notes: Optional[str] = Field(
        description="Anything about the site as a whole a buyer should know."
    )


class CatalogItem(BaseModel):
    """A stored catalogue match, with prices as exact decimals."""

    supplier_code: str
    supplier_name: str
    requested_item: str
    found: bool = False
    product_name: Optional[str] = None
    product_url: Optional[str] = None
    sku: Optional[str] = None
    pack_size: Optional[str] = None
    unit_price: Optional[Decimal] = None
    price_unit: Optional[str] = None
    price_per_requested_unit: Optional[Decimal] = None
    currency: Optional[str] = None
    in_stock: Optional[bool] = None
    stock_text: Optional[str] = None
    notes: Optional[str] = None
    confidence: float = 0.0

    def is_priced(self) -> bool:
        """Whether this match can carry a comparable per-unit price."""
        return self.found and self.price_per_requested_unit is not None


class CatalogRun(BaseModel):
    """One sweep of a materials list across supplier websites."""

    id: str
    created_at: datetime
    items: list[MaterialRequest]
    supplier_codes: list[str] = Field(default_factory=list)
    matches: list[CatalogItem] = Field(default_factory=list)
    unreachable: list[str] = Field(default_factory=list)
    notes: Optional[str] = None

    def matches_for(self, item_name: str) -> list[CatalogItem]:
        key = item_name.strip().lower()
        return [m for m in self.matches if m.requested_item.strip().lower() == key]
