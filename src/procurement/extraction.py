"""Turn a supplier's reply into a structured quote using the Claude API."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

import anthropic

from .inbox import IncomingMessage
from .models import ExtractedQuote, Quote, QuoteLine, RFQ

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You read supplier replies to construction-material requests for quotation and \
extract the commercial terms exactly as written.

Rules:
- Report only figures the supplier actually states. Never invent, estimate, or \
interpolate a price, quantity, or date. Use null when something is not stated.
- Do not compute a grand total the supplier did not give; leave `total` null and \
fill in the line figures you can see.
- Prices are exclusive of tax unless the supplier says otherwise. If a price is \
stated as tax-inclusive, put the tax-inclusive figure in `total` and say so in \
`extraction_notes`.
- Match every priced line to a requested item by copying that item's name into \
`requested_item` verbatim. Leave it null if a line answers no requested item.
- If the supplier offers a substitution, still match it to the requested item and \
describe the substitution in that line's `notes`.
- Convert a stated delivery window into a single ISO date using the latest date \
the supplier commits to. A duration such as "3-4 weeks" belongs in \
`lead_time_days` as the longest value in calendar days (28 here), not as a date.
- Set `is_quote` false for out-of-office replies, acknowledgements, and questions \
that price nothing.
- Set `confidence` below 0.6 whenever figures are ambiguous, conflicting, or spread \
across an attachment you could only partly read, and explain in `extraction_notes`.
"""

MAX_CONTENT_CHARS = 60_000


class ExtractionError(RuntimeError):
    """Raised when a reply could not be turned into a structured quote."""


def build_prompt(rfq: RFQ, message: IncomingMessage) -> str:
    """The user turn: what was asked for, and what the supplier sent back."""
    requested = "\n".join(
        f"- {item.name} | quantity: {item.quantity} {item.unit}"
        + (f" | SKU: {item.sku}" if item.sku else "")
        + (f" | spec: {item.spec}" if item.spec else "")
        for item in rfq.items
    )

    attachments = ""
    for attachment in message.attachments:
        attachments += (
            f"\n--- attachment: {attachment.filename} ({attachment.content_type}) ---\n"
            f"{attachment.text}\n"
        )

    prompt = f"""\
Requested items on RFQ {rfq.id} (delivery to {rfq.delivery_site}, required \
{rfq.lead_time_text()}):
{requested}

The supplier's reply follows. Extract their quote.

From: {message.from_name} <{message.from_email}>
Subject: {message.subject}
Date: {message.received_at.isoformat()}

--- message body ---
{message.body}
{attachments}"""
    return prompt[:MAX_CONTENT_CHARS]


class QuoteExtractor:
    """Extracts structured quotes with `client.messages.parse`."""

    def __init__(
        self,
        client: Optional[anthropic.Anthropic] = None,
        model: str = "claude-opus-5",
        effort: str = "medium",
        max_tokens: int = 16000,
    ):
        self.client = client or anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens

    def extract(self, rfq: RFQ, message: IncomingMessage) -> ExtractedQuote:
        """Read one supplier reply into an :class:`ExtractedQuote`."""
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=self.max_tokens,
                system=SYSTEM_PROMPT,
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort},
                messages=[{"role": "user", "content": build_prompt(rfq, message)}],
                output_format=ExtractedQuote,
            )
        except anthropic.APIStatusError as exc:
            raise ExtractionError(f"Claude API error {exc.status_code}: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise ExtractionError(f"Could not reach the Claude API: {exc}") from exc

        if response.stop_reason == "refusal":
            detail = getattr(response.stop_details, "explanation", None)
            raise ExtractionError(
                f"Claude declined to process this reply ({detail or 'no explanation'}); "
                "the message needs a human read."
            )
        if response.parsed_output is None:
            raise ExtractionError("Claude returned no parsed output for this reply")
        return response.parsed_output


# --------------------------------------------------------------------------
# Extracted -> stored quote
# --------------------------------------------------------------------------


def _decimal(value: Optional[float]) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def parse_iso_date(value: Optional[str]) -> Optional[date]:
    """Parse an ISO date, tolerating a full timestamp or a slashed date."""
    if not value:
        return None
    value = value.strip()
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    match = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})", value)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    log.warning("Could not parse delivery date %r", value)
    return None


def to_quote(
    extracted: ExtractedQuote,
    rfq_id: str,
    supplier_code: str,
    supplier_name: str,
    message: IncomingMessage,
) -> Quote:
    """Convert an extraction into the persisted :class:`Quote` shape."""
    lines = [
        QuoteLine(
            requested_item=line.requested_item,
            supplier_description=line.supplier_description,
            quantity=_decimal(line.quantity),
            unit=line.unit,
            unit_price=_decimal(line.unit_price),
            line_total=_decimal(line.line_total)
            if line.line_total is not None
            else _implied_line_total(line.quantity, line.unit_price),
            available=line.available,
            notes=line.notes,
        )
        for line in extracted.lines
    ]

    currency = (extracted.currency or "").strip().upper() or None

    return Quote(
        rfq_id=rfq_id,
        supplier_code=supplier_code,
        supplier_name=extracted.supplier_name_stated or supplier_name,
        received_at=message.received_at,
        message_id=message.message_id,
        subject=message.subject,
        currency=currency,
        lines=lines,
        subtotal=_decimal(extracted.subtotal),
        tax=_decimal(extracted.tax),
        delivery_charge=_decimal(extracted.delivery_charge),
        total=_decimal(extracted.total),
        delivery_date=parse_iso_date(extracted.delivery_date),
        lead_time_days=extracted.lead_time_days,
        validity=extracted.validity,
        payment_terms=extracted.payment_terms,
        declined=extracted.declined,
        confidence=extracted.confidence,
        extraction_notes=extracted.extraction_notes,
    )


def _implied_line_total(
    quantity: Optional[float], unit_price: Optional[float]
) -> Optional[Decimal]:
    """Quantity x unit price, when the supplier gave both but no line total."""
    if quantity is None or unit_price is None:
        return None
    q = _decimal(quantity)
    p = _decimal(unit_price)
    if q is None or p is None:
        return None
    return q * p
