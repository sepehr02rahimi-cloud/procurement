"""Search supplier websites for the requested materials.

Two phases per supplier, so browsing and structuring stay separate concerns:

1. **Browse** - ``client.messages.create`` with the server-side ``web_search``
   and ``web_fetch`` tools, scoped to that supplier's own domain, looping on
   ``pause_turn`` until Claude is done. Produces free-text findings.
2. **Structure** - ``client.messages.parse`` turns those findings into a strict
   :class:`CatalogFindings` schema.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import anthropic

from .models import (
    CatalogFindings,
    CatalogItem,
    CatalogMatch,
    MaterialRequest,
    Supplier,
)

log = logging.getLogger(__name__)

WEB_SEARCH_TOOL = "web_search_20260209"
WEB_FETCH_TOOL = "web_fetch_20260209"

BROWSE_SYSTEM = """\
You are a procurement assistant searching one building-materials supplier's own \
website for the items on a buyer's materials list.

Method, for each requested item in turn:
- Search the supplier's site for the item, then open the most likely product \
pages to read the real listing.
- Report the price, pack size, product code, and availability wording exactly as \
the page states them.

Rules:
- Stay on the supplier's own domain. Do not price an item from a marketplace, a \
reseller, a comparison site, or a cached copy.
- Never invent or estimate a price, a stock status, or a product code. If a page \
does not show a price, say the price is not listed.
- A near match is still useful: report it and say plainly how it differs from what \
was requested.
- If an item is genuinely not sold on the site, say so for that item and move on. \
Not finding something is a valid, useful answer.
- Finish by listing every requested item with what you found, including the product \
URL you read it from.
"""

STRUCTURE_SYSTEM = """\
You convert a procurement assistant's browsing notes into structured catalogue \
matches.

Rules:
- Include exactly one entry per requested item, in the order given, using the \
requested item's name verbatim in `requested_item`.
- Set `found` false for any item the notes do not place on the supplier's site, \
and leave its other fields null.
- Copy prices, codes, and availability wording from the notes. Never introduce a \
figure the notes do not contain.
- Fill `price_per_requested_unit` only when the notes state enough to convert the \
listed price to the buyer's unit without guessing - put the working in `notes`. \
Leave it null otherwise, even if that means no comparable price.
- Set `in_stock` null, not false, when availability is simply not mentioned.
- Lower `confidence` when the product is a near match rather than the exact item.
"""

MAX_PAUSE_RESUMES = 6


class CatalogError(RuntimeError):
    """Raised when a supplier's site could not be searched."""


def _items_block(items: list[MaterialRequest]) -> str:
    return "\n".join(
        f"- {item.name} | needed: {item.quantity} {item.unit}"
        + (f" | SKU: {item.sku}" if item.sku else "")
        + (f" | spec: {item.spec}" if item.spec else "")
        for item in items
    )


def browse_prompt(supplier: Supplier, items: list[MaterialRequest]) -> str:
    return f"""\
Supplier: {supplier.name}
Website: {supplier.website}

Find each of these materials on that supplier's website:

{_items_block(items)}

For every item report: the product name, the product page URL, the supplier's \
product code, the pack size, the listed price and what it is priced per, and the \
availability wording shown on the page."""


def structure_prompt(items: list[MaterialRequest], findings: str) -> str:
    return f"""\
Requested items, in order:

{_items_block(items)}

Browsing notes to convert:

{findings}"""


def _decimal(value: Optional[float]) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result >= 0 else None


class CatalogSearcher:
    """Searches supplier websites with Claude's server-side web tools."""

    def __init__(
        self,
        client: Optional[anthropic.Anthropic] = None,
        model: str = "claude-opus-5",
        effort: str = "medium",
        max_tokens: int = 16000,
        max_searches: int = 12,
        max_fetches: int = 20,
    ):
        self.client = client or anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.max_searches = max_searches
        self.max_fetches = max_fetches

    def _tools(self, domain: str) -> list[dict[str, Any]]:
        """Web tools pinned to one supplier's domain (subdomains included)."""
        return [
            {
                "type": WEB_SEARCH_TOOL,
                "name": "web_search",
                "max_uses": self.max_searches,
                "allowed_domains": [domain],
            },
            {
                "type": WEB_FETCH_TOOL,
                "name": "web_fetch",
                "max_uses": self.max_fetches,
                "allowed_domains": [domain],
                "citations": {"enabled": False},
            },
        ]

    # -- phase 1 --------------------------------------------------------

    def browse(self, supplier: Supplier, items: list[MaterialRequest]) -> str:
        """Search one supplier's site and return Claude's free-text findings."""
        domain = supplier.domain()
        if domain is None:
            raise CatalogError(f"{supplier.code} has no usable website on file")

        prompt = browse_prompt(supplier, items)
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        tools = self._tools(domain)

        for attempt in range(MAX_PAUSE_RESUMES + 1):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=BROWSE_SYSTEM,
                    thinking={"type": "adaptive"},
                    output_config={"effort": self.effort},
                    tools=tools,
                    messages=messages,
                )
            except anthropic.APIStatusError as exc:
                raise CatalogError(
                    f"Claude API error {exc.status_code} searching {supplier.code}: {exc}"
                ) from exc
            except anthropic.APIConnectionError as exc:
                raise CatalogError(f"Could not reach the Claude API: {exc}") from exc

            if response.stop_reason == "refusal":
                raise CatalogError(
                    f"Claude declined to search {supplier.code}; check the site by hand"
                )

            if response.stop_reason == "pause_turn":
                # The server tools hit their per-turn budget: hand the partial
                # turn straight back so Claude carries on where it stopped.
                log.debug("Resuming paused search of %s (%d)", supplier.code, attempt + 1)
                messages = [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": response.content},
                ]
                continue

            findings = "\n".join(
                block.text for block in response.content if block.type == "text"
            ).strip()
            if not findings:
                raise CatalogError(f"Claude returned no findings for {supplier.code}")
            log.info(
                "Searched %s (%s): %d chars of findings",
                supplier.code,
                domain,
                len(findings),
            )
            return findings

        raise CatalogError(
            f"Search of {supplier.code} did not finish after "
            f"{MAX_PAUSE_RESUMES} resumes"
        )

    # -- phase 2 --------------------------------------------------------

    def structure(
        self, items: list[MaterialRequest], findings: str
    ) -> CatalogFindings:
        """Turn browsing notes into a strict :class:`CatalogFindings`."""
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=self.max_tokens,
                system=STRUCTURE_SYSTEM,
                thinking={"type": "adaptive"},
                output_config={"effort": "low"},
                messages=[
                    {"role": "user", "content": structure_prompt(items, findings)}
                ],
                output_format=CatalogFindings,
            )
        except anthropic.APIStatusError as exc:
            raise CatalogError(f"Claude API error {exc.status_code}: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise CatalogError(f"Could not reach the Claude API: {exc}") from exc

        if response.stop_reason == "refusal":
            raise CatalogError("Claude declined to structure these findings")
        if response.parsed_output is None:
            raise CatalogError("Claude returned no structured findings")
        return response.parsed_output

    # -- both -----------------------------------------------------------

    def search_supplier(
        self, supplier: Supplier, items: list[MaterialRequest]
    ) -> list[CatalogItem]:
        """Search one supplier and return a match per requested item."""
        findings = self.browse(supplier, items)
        structured = self.structure(items, findings)
        if not structured.supplier_reachable:
            raise CatalogError(
                f"{supplier.code}'s site could not be searched"
                + (f": {structured.notes}" if structured.notes else "")
            )
        return to_catalog_items(structured, supplier, items)


def to_catalog_items(
    findings: CatalogFindings, supplier: Supplier, items: list[MaterialRequest]
) -> list[CatalogItem]:
    """Align findings to the requested list, one row per item, in order.

    Anything Claude reports against an item that was not requested is dropped,
    and a requested item Claude omitted becomes an explicit not-found row.
    """
    by_name: dict[str, CatalogMatch] = {}
    for match in findings.matches:
        if not match.requested_item:
            continue
        by_name.setdefault(match.requested_item.strip().lower(), match)

    result: list[CatalogItem] = []
    for item in items:
        match = by_name.get(item.name.strip().lower())
        if match is None:
            result.append(
                CatalogItem(
                    supplier_code=supplier.code,
                    supplier_name=supplier.name,
                    requested_item=item.name,
                    found=False,
                    notes="not reported by the search",
                )
            )
            continue

        currency = (match.currency or supplier.currency or "").strip().upper() or None
        result.append(
            CatalogItem(
                supplier_code=supplier.code,
                supplier_name=supplier.name,
                requested_item=item.name,
                found=match.found,
                product_name=match.product_name,
                product_url=match.product_url,
                sku=match.sku,
                pack_size=match.pack_size,
                unit_price=_decimal(match.unit_price),
                price_unit=match.price_unit,
                price_per_requested_unit=_decimal(match.price_per_requested_unit),
                currency=currency,
                in_stock=match.in_stock,
                stock_text=match.stock_text,
                notes=match.notes,
                confidence=match.confidence,
            )
        )
    return result
