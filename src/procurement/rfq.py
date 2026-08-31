"""RFQ creation, reference tokens, and email body composition."""

from __future__ import annotations

import csv
import html
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from .models import MaterialRequest, RFQ, Supplier, utcnow

REFERENCE_RE = re.compile(
    r"\[RFQ-(?P<stamp>\d{8})-(?P<token>[A-Z0-9]{4})/(?P<supplier>[A-Z0-9_-]{1,32})\]"
)
RFQ_ID_RE = re.compile(r"RFQ-\d{8}-[A-Z0-9]{4}")


class RFQError(RuntimeError):
    """Raised when a materials list cannot be turned into an RFQ."""


def new_rfq_id(now: datetime | None = None) -> str:
    now = now or utcnow()
    token = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    return f"RFQ-{now.strftime('%Y%m%d')}-{token}"


def reference_for(rfq_id: str, supplier_code: str) -> str:
    """The token that ties a reply back to one supplier on one RFQ."""
    return f"[{rfq_id}/{supplier_code.upper()}]"


def parse_reference(text: str) -> Optional[tuple[str, str]]:
    """Pull ``(rfq_id, supplier_code)`` out of a subject or body, if present."""
    match = REFERENCE_RE.search(text or "")
    if not match:
        return None
    rfq_id = f"RFQ-{match.group('stamp')}-{match.group('token')}"
    return rfq_id, match.group("supplier")


def find_rfq_id(text: str) -> Optional[str]:
    """A bare RFQ id anywhere in the text, for replies that mangled the brackets."""
    match = RFQ_ID_RE.search(text or "")
    return match.group(0) if match else None


# --------------------------------------------------------------------------
# Materials list loading
# --------------------------------------------------------------------------


def load_materials(path: str | Path) -> list[MaterialRequest]:
    """Load a materials list from CSV or JSON.

    CSV needs a header with at least ``name``, ``quantity``, ``unit``; optional
    ``sku``, ``spec``, ``notes``. JSON is either a list of objects with those
    keys, or an object with an ``items`` key holding that list.
    """
    path = Path(path)
    if not path.exists():
        raise RFQError(f"Materials list not found: {path}")

    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("items", data) if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise RFQError(f"{path}: expected a list of items")
    else:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise RFQError(f"{path}: no header row")
            rows = [
                {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                for row in reader
            ]

    items: list[MaterialRequest] = []
    for index, row in enumerate(rows, start=2):
        if not isinstance(row, dict):
            raise RFQError(f"{path}: item {index} is not an object")
        row = {str(k).strip().lower(): v for k, v in row.items()}
        if not any(str(value or "").strip() for value in row.values()):
            continue
        try:
            quantity = Decimal(str(row.get("quantity", "")).strip())
        except (InvalidOperation, ValueError) as exc:
            raise RFQError(
                f"{path}: item {index} has a non-numeric quantity {row.get('quantity')!r}"
            ) from exc
        try:
            items.append(
                MaterialRequest(
                    name=str(row.get("name") or "").strip(),
                    quantity=quantity,
                    unit=str(row.get("unit") or "").strip(),
                    sku=(str(row.get("sku")).strip() or None) if row.get("sku") else None,
                    spec=(str(row.get("spec")).strip() or None) if row.get("spec") else None,
                    notes=(str(row.get("notes")).strip() or None) if row.get("notes") else None,
                )
            )
        except ValueError as exc:
            raise RFQError(f"{path}: item {index}: {exc}") from exc

    if not items:
        raise RFQError(f"{path}: no material lines found")
    return items


def build_rfq(
    items: list[MaterialRequest],
    delivery_site: str,
    required_by: date | None = None,
    lead_time_days: int | None = None,
    response_window_hours: int = 48,
    notes: str | None = None,
    now: datetime | None = None,
) -> RFQ:
    """Assemble an RFQ, deriving whichever of date / lead time was not given."""
    now = now or utcnow()
    if required_by is None and lead_time_days is not None:
        required_by = (now + timedelta(days=lead_time_days)).date()
    elif required_by is not None and lead_time_days is None:
        lead_time_days = max((required_by - now.date()).days, 0)

    if required_by is not None and required_by < now.date():
        raise RFQError(f"required-by date {required_by.isoformat()} is in the past")

    return RFQ(
        id=new_rfq_id(now),
        created_at=now,
        items=items,
        delivery_site=delivery_site,
        required_by=required_by,
        lead_time_days=lead_time_days,
        response_deadline=now + timedelta(hours=response_window_hours),
        notes=notes,
        status="open",
    )


# --------------------------------------------------------------------------
# Email composition
# --------------------------------------------------------------------------


def subject_for(rfq: RFQ, supplier: Supplier) -> str:
    return (
        f"Request for quotation {reference_for(rfq.id, supplier.code)} "
        f"- {len(rfq.items)} line(s), delivery to {rfq.delivery_site}"
    )


def _fmt_qty(quantity: Decimal) -> str:
    normalized = quantity.normalize()
    text = format(normalized, "f")
    return text


def text_body(rfq: RFQ, supplier: Supplier, company: str, buyer: str) -> str:
    reference = reference_for(rfq.id, supplier.code)
    greeting = f"Hello {supplier.contact_name}," if supplier.contact_name else "Hello,"

    lines = [
        greeting,
        "",
        f"{company} is requesting a quotation for the materials below.",
        "",
        f"Reference: {reference}",
        f"Delivery site: {rfq.delivery_site}",
        f"Required: {rfq.lead_time_text()}",
    ]
    if rfq.response_deadline:
        lines.append(
            f"Please reply by: {rfq.response_deadline.strftime('%Y-%m-%d %H:%M UTC')}"
        )
    lines += ["", "Materials required:", ""]

    for index, item in enumerate(rfq.items, start=1):
        detail = f"{index}. {item.name} - {_fmt_qty(item.quantity)} {item.unit}"
        if item.sku:
            detail += f" | SKU: {item.sku}"
        if item.spec:
            detail += f" | Spec: {item.spec}"
        if item.notes:
            detail += f" | Note: {item.notes}"
        lines.append(detail)

    if rfq.notes:
        lines += ["", f"Additional notes: {rfq.notes}"]

    lines += [
        "",
        "Please include in your reply:",
        "  - Unit price and line total for each item, excluding tax",
        "  - Currency",
        "  - Delivery charge, tax, and grand total",
        "  - The delivery date you can commit to (or lead time in days from order)",
        "  - How long the quote is valid, and payment terms",
        "  - Any item you cannot supply, marked as unavailable",
        "",
        f"Please keep {reference} in the subject line so your quote is matched",
        "to this request. Attachments (PDF, XLSX, CSV) are fine.",
        "",
        "Thank you,",
        buyer,
        company,
    ]
    return "\n".join(lines)


def html_body(rfq: RFQ, supplier: Supplier, company: str, buyer: str) -> str:
    reference = reference_for(rfq.id, supplier.code)
    esc = html.escape
    greeting = (
        f"Hello {esc(supplier.contact_name)}," if supplier.contact_name else "Hello,"
    )

    rows = []
    for index, item in enumerate(rfq.items, start=1):
        rows.append(
            "<tr>"
            f"<td>{index}</td>"
            f"<td>{esc(item.name)}</td>"
            f"<td>{esc(item.sku or '')}</td>"
            f"<td>{esc(item.spec or '')}</td>"
            f"<td style=\"text-align:right\">{esc(_fmt_qty(item.quantity))}</td>"
            f"<td>{esc(item.unit)}</td>"
            f"<td>{esc(item.notes or '')}</td>"
            "</tr>"
        )

    deadline = (
        f"<p><strong>Please reply by:</strong> "
        f"{rfq.response_deadline.strftime('%Y-%m-%d %H:%M UTC')}</p>"
        if rfq.response_deadline
        else ""
    )
    notes = f"<p><strong>Additional notes:</strong> {esc(rfq.notes)}</p>" if rfq.notes else ""

    return f"""\
<html><body style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#222">
<p>{greeting}</p>
<p>{esc(company)} is requesting a quotation for the materials below.</p>
<p>
  <strong>Reference:</strong> {esc(reference)}<br>
  <strong>Delivery site:</strong> {esc(rfq.delivery_site)}<br>
  <strong>Required:</strong> {esc(rfq.lead_time_text())}
</p>
{deadline}
<table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">
  <thead style="background:#f2f2f2">
    <tr><th>#</th><th>Material</th><th>SKU</th><th>Spec</th>
        <th>Qty</th><th>Unit</th><th>Notes</th></tr>
  </thead>
  <tbody>
    {''.join(rows)}
  </tbody>
</table>
{notes}
<p>Please include in your reply:</p>
<ul>
  <li>Unit price and line total for each item, excluding tax</li>
  <li>Currency</li>
  <li>Delivery charge, tax, and grand total</li>
  <li>The delivery date you can commit to (or lead time in days from order)</li>
  <li>How long the quote is valid, and payment terms</li>
  <li>Any item you cannot supply, marked as unavailable</li>
</ul>
<p>Please keep <strong>{esc(reference)}</strong> in the subject line so your quote is
matched to this request. Attachments (PDF, XLSX, CSV) are fine.</p>
<p>Thank you,<br>{esc(buyer)}<br>{esc(company)}</p>
</body></html>"""


def rfq_summary(rfq: RFQ) -> dict[str, Any]:
    return {
        "id": rfq.id,
        "created_at": rfq.created_at.isoformat(),
        "items": len(rfq.items),
        "delivery_site": rfq.delivery_site,
        "required_by": rfq.required_by.isoformat() if rfq.required_by else None,
        "lead_time_days": rfq.lead_time_days,
        "response_deadline": (
            rfq.response_deadline.isoformat() if rfq.response_deadline else None
        ),
        "status": rfq.status,
    }
