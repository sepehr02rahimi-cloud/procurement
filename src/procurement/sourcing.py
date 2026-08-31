"""Reduce catalogue matches to the two views the quote workbook shows."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from .comparison import convert
from .models import CatalogItem, CatalogRun, MaterialRequest


@dataclass
class PricedMatch:
    """A catalogue match with its price restated in the base currency."""

    match: CatalogItem
    unit_price_base: Optional[Decimal]
    line_total_base: Optional[Decimal]
    issue: Optional[str] = None

    @property
    def supplier_code(self) -> str:
        return self.match.supplier_code

    @property
    def in_stock(self) -> Optional[bool]:
        return self.match.in_stock


@dataclass
class ItemChoice:
    """The cheapest source for one requested item, and the runners-up."""

    item: MaterialRequest
    best: Optional[PricedMatch]
    alternatives: list[PricedMatch] = field(default_factory=list)
    unpriced: list[CatalogItem] = field(default_factory=list)
    not_found_at: list[str] = field(default_factory=list)

    @property
    def sourced(self) -> bool:
        return self.best is not None


@dataclass
class SupplierBasket:
    """One supplier's coverage of the whole materials list."""

    supplier_code: str
    supplier_name: str
    by_item: dict[str, PricedMatch]
    found: list[str]
    missing: list[str]
    unpriced: list[str]
    in_stock_count: int
    basket_total: Optional[Decimal]
    total_items: int
    issues: list[str] = field(default_factory=list)

    @property
    def found_count(self) -> int:
        return len(self.found)

    @property
    def coverage(self) -> float:
        return self.found_count / self.total_items if self.total_items else 0.0

    @property
    def complete(self) -> bool:
        return not self.missing

    @property
    def fully_priced(self) -> bool:
        return self.complete and not self.unpriced


def _price(
    match: CatalogItem,
    quantity: Decimal,
    base_currency: str,
    fx_rates: dict[str, Decimal],
) -> PricedMatch:
    """Restate one match's unit price and line total in the base currency."""
    if not match.found or match.price_per_requested_unit is None:
        reason = (
            "not found on this site"
            if not match.found
            else "listed price is not comparable to the requested unit"
        )
        return PricedMatch(match=match, unit_price_base=None, line_total_base=None, issue=reason)

    unit_price, issue = convert(
        match.price_per_requested_unit, match.currency, base_currency, fx_rates
    )
    if unit_price is None:
        return PricedMatch(match=match, unit_price_base=None, line_total_base=None, issue=issue)
    return PricedMatch(
        match=match,
        unit_price_base=unit_price,
        line_total_base=unit_price * quantity,
        issue=issue,
    )


def _rank_key(priced: PricedMatch) -> tuple:
    """Cheapest first; a tie goes to stock on hand, then to the surer match."""
    return (
        priced.unit_price_base,
        0 if priced.in_stock else 1,
        -priced.match.confidence,
        priced.supplier_code,
    )


def cheapest_per_item(
    run: CatalogRun,
    base_currency: str = "USD",
    fx_rates: Optional[dict[str, Decimal]] = None,
) -> list[ItemChoice]:
    """For each requested item, the cheapest supplier that lists it."""
    fx_rates = fx_rates or {}
    choices: list[ItemChoice] = []

    for item in run.items:
        priced: list[PricedMatch] = []
        unpriced: list[CatalogItem] = []
        not_found_at: list[str] = []

        for match in run.matches_for(item.name):
            if not match.found:
                not_found_at.append(match.supplier_code)
                continue
            candidate = _price(match, item.quantity, base_currency, fx_rates)
            if candidate.unit_price_base is None:
                unpriced.append(match)
            else:
                priced.append(candidate)

        priced.sort(key=_rank_key)
        choices.append(
            ItemChoice(
                item=item,
                best=priced[0] if priced else None,
                alternatives=priced[1:],
                unpriced=unpriced,
                not_found_at=sorted(not_found_at),
            )
        )
    return choices


def supplier_baskets(
    run: CatalogRun,
    base_currency: str = "USD",
    fx_rates: Optional[dict[str, Decimal]] = None,
) -> list[SupplierBasket]:
    """Every supplier as a basket, ranked by coverage then by basket total.

    Suppliers that can fill the whole list sort to the top; when none can, the
    ranking still shows who comes closest and exactly what they would miss.
    """
    fx_rates = fx_rates or {}
    quantities = {item.name.strip().lower(): item.quantity for item in run.items}
    total_items = len(run.items)
    baskets: list[SupplierBasket] = []

    for code in run.supplier_codes:
        matches = [m for m in run.matches if m.supplier_code == code]
        if not matches:
            continue

        by_item: dict[str, PricedMatch] = {}
        found: list[str] = []
        missing: list[str] = []
        unpriced: list[str] = []
        issues: list[str] = []
        in_stock_count = 0
        running_total = Decimal(0)
        any_priced = False

        for item in run.items:
            key = item.name.strip().lower()
            match = next(
                (m for m in matches if m.requested_item.strip().lower() == key), None
            )
            if match is None or not match.found:
                missing.append(item.name)
                continue

            found.append(item.name)
            if match.in_stock:
                in_stock_count += 1
            priced = _price(match, quantities[key], base_currency, fx_rates)
            by_item[item.name] = priced
            if priced.line_total_base is None:
                unpriced.append(item.name)
                if priced.issue:
                    issues.append(f"{item.name}: {priced.issue}")
            else:
                running_total += priced.line_total_base
                any_priced = True

        baskets.append(
            SupplierBasket(
                supplier_code=code,
                supplier_name=matches[0].supplier_name,
                by_item=by_item,
                found=found,
                missing=missing,
                unpriced=unpriced,
                in_stock_count=in_stock_count,
                basket_total=running_total if any_priced else None,
                total_items=total_items,
                issues=issues,
            )
        )

    baskets.sort(
        key=lambda b: (
            -b.found_count,
            b.basket_total if b.basket_total is not None else Decimal("Infinity"),
            b.supplier_code,
        )
    )
    return baskets


def sourced_total(choices: list[ItemChoice]) -> Optional[Decimal]:
    """What the whole list costs when each item is bought from its cheapest source."""
    totals = [
        choice.best.line_total_base
        for choice in choices
        if choice.best and choice.best.line_total_base is not None
    ]
    return sum(totals, Decimal(0)) if totals else None
