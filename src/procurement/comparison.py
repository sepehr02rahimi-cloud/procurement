"""Pick the cheapest quote and the earliest-delivery quote for an RFQ."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from .models import Quote, RFQ


@dataclass
class Candidate:
    """A quote assessed against the RFQ, with its comparable figures."""

    quote: Quote
    total_base: Optional[Decimal]
    delivery_date: Optional[date]
    covered_items: set[str]
    missing_items: list[str]
    issues: list[str] = field(default_factory=list)

    @property
    def supplier_code(self) -> str:
        return self.quote.supplier_code

    @property
    def supplier_name(self) -> str:
        return self.quote.supplier_name

    @property
    def is_complete(self) -> bool:
        return not self.missing_items

    def meets_required_by(self, required_by: Optional[date]) -> Optional[bool]:
        if required_by is None or self.delivery_date is None:
            return None
        return self.delivery_date <= required_by


@dataclass
class Comparison:
    """The outcome: the two choices, plus everything that informed them."""

    rfq: RFQ
    base_currency: str
    cheapest: Optional[Candidate]
    earliest: Optional[Candidate]
    candidates: list[Candidate]
    excluded: list[Candidate]
    complete_only: bool
    warnings: list[str] = field(default_factory=list)

    @property
    def same_supplier(self) -> bool:
        return (
            self.cheapest is not None
            and self.earliest is not None
            and self.cheapest.supplier_code == self.earliest.supplier_code
        )

    @property
    def has_choices(self) -> bool:
        return self.cheapest is not None or self.earliest is not None


def convert(
    amount: Optional[Decimal],
    currency: Optional[str],
    base_currency: str,
    fx_rates: dict[str, Decimal],
) -> tuple[Optional[Decimal], Optional[str]]:
    """Convert ``amount`` into the base currency.

    Returns ``(converted, issue)``. ``issue`` is a human-readable reason when the
    amount cannot be compared - an unknown currency is never guessed at.
    """
    if amount is None:
        return None, "no total price stated"
    if currency is None:
        # No currency stated at all: assume the base currency but say so.
        return amount, f"currency not stated, assumed {base_currency}"
    currency = currency.upper()
    if currency == base_currency.upper():
        return amount, None
    rate = fx_rates.get(currency)
    if rate is None:
        return None, (
            f"quoted in {currency} with no FX rate configured "
            f"(add it to FX_RATES to compare)"
        )
    return amount * rate, f"converted from {currency} at {rate}"


def assess(
    rfq: RFQ,
    quote: Quote,
    base_currency: str,
    fx_rates: dict[str, Decimal],
) -> Candidate:
    """Work out a quote's comparable total, delivery date, and coverage."""
    issues: list[str] = []

    total, issue = convert(quote.effective_total(), quote.currency, base_currency, fx_rates)
    if issue:
        issues.append(issue)
    if quote.total is None and total is not None:
        issues.append("total derived from line items")

    delivery_date = quote.effective_delivery_date()
    if delivery_date is None:
        issues.append("no delivery date or lead time stated")
    elif quote.delivery_date is None:
        issues.append(f"delivery date derived from {quote.lead_time_days}-day lead time")

    requested = {item.name.strip().lower(): item.name for item in rfq.items}
    covered = {
        (line.requested_item or "").strip().lower()
        for line in quote.lines
        if line.available and line.requested_item
    }
    missing = [name for key, name in requested.items() if key not in covered]
    unavailable = [
        line.requested_item
        for line in quote.lines
        if not line.available and line.requested_item
    ]
    if unavailable:
        issues.append(f"marked unavailable: {', '.join(sorted(set(unavailable)))}")
    if quote.confidence < 0.6:
        issues.append(f"low extraction confidence ({quote.confidence:.2f}) - verify by hand")

    return Candidate(
        quote=quote,
        total_base=total,
        delivery_date=delivery_date,
        covered_items=covered & set(requested),
        missing_items=missing,
        issues=issues,
    )


def _latest_per_supplier(quotes: list[Quote]) -> list[Quote]:
    """Keep only each supplier's most recent quote - a revision supersedes."""
    latest: dict[str, Quote] = {}
    for quote in quotes:
        current = latest.get(quote.supplier_code)
        if current is None or quote.received_at > current.received_at:
            latest[quote.supplier_code] = quote
    return list(latest.values())


def compare(
    rfq: RFQ,
    quotes: list[Quote],
    base_currency: str = "USD",
    fx_rates: Optional[dict[str, Decimal]] = None,
) -> Comparison:
    """Reduce the quotes on an RFQ to the cheapest and earliest choices.

    Only quotes covering every requested line are considered when at least one
    such quote exists; otherwise partial quotes are compared and the shortfall
    is reported. A supplier's newest quote supersedes their earlier ones.
    """
    fx_rates = fx_rates or {}
    warnings: list[str] = []

    assessed = [
        assess(rfq, quote, base_currency, fx_rates)
        for quote in _latest_per_supplier(quotes)
    ]

    priced: list[Candidate] = []
    excluded: list[Candidate] = []
    for candidate in assessed:
        if candidate.quote.declined:
            candidate.issues.append("supplier declined to quote")
            excluded.append(candidate)
        elif candidate.total_base is None:
            excluded.append(candidate)
        else:
            priced.append(candidate)

    complete = [candidate for candidate in priced if candidate.is_complete]
    complete_only = bool(complete)
    pool = complete if complete_only else priced

    if priced and not complete_only:
        warnings.append(
            "No supplier quoted every line - comparing partial quotes, so the "
            "totals below are not like-for-like."
        )
    if not priced:
        warnings.append("No comparable priced quote has come in yet.")

    cheapest = min(
        pool,
        key=lambda c: (c.total_base, c.delivery_date or date.max, c.supplier_code),
        default=None,
    )

    datable = [candidate for candidate in pool if candidate.delivery_date is not None]
    earliest = min(
        datable,
        key=lambda c: (c.delivery_date, c.total_base, c.supplier_code),
        default=None,
    )
    if pool and not datable:
        warnings.append(
            "No quote states a delivery date or lead time, so there is no "
            "earliest-delivery choice."
        )

    if rfq.required_by and datable:
        on_time = [c for c in datable if c.delivery_date <= rfq.required_by]
        if not on_time:
            warnings.append(
                f"No quote meets the required-by date of {rfq.required_by.isoformat()}."
            )

    return Comparison(
        rfq=rfq,
        base_currency=base_currency,
        cheapest=cheapest,
        earliest=earliest,
        candidates=sorted(
            pool, key=lambda c: (c.total_base or Decimal(0), c.supplier_code)
        ),
        excluded=excluded,
        complete_only=complete_only,
        warnings=warnings,
    )


def savings(comparison: Comparison) -> Optional[Decimal]:
    """What the earliest-delivery choice costs on top of the cheapest."""
    if comparison.cheapest is None or comparison.earliest is None:
        return None
    if comparison.cheapest.total_base is None or comparison.earliest.total_base is None:
        return None
    return comparison.earliest.total_base - comparison.cheapest.total_base


def days_earlier(comparison: Comparison) -> Optional[int]:
    """How many days sooner the earliest choice lands than the cheapest one."""
    if comparison.cheapest is None or comparison.earliest is None:
        return None
    if comparison.cheapest.delivery_date is None or comparison.earliest.delivery_date is None:
        return None
    return (comparison.cheapest.delivery_date - comparison.earliest.delivery_date).days
