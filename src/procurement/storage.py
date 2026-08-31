"""SQLite persistence for RFQs, sends, and quotes."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import CatalogItem, CatalogRun, MaterialRequest, Quote, QuoteLine, RFQ

SCHEMA = """
CREATE TABLE IF NOT EXISTS rfqs (
    id                TEXT PRIMARY KEY,
    created_at        TEXT NOT NULL,
    delivery_site     TEXT NOT NULL,
    required_by       TEXT,
    lead_time_days    INTEGER,
    response_deadline TEXT,
    notes             TEXT,
    status            TEXT NOT NULL DEFAULT 'open',
    items_json        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rfq_sends (
    rfq_id         TEXT NOT NULL,
    supplier_code  TEXT NOT NULL,
    supplier_name  TEXT NOT NULL,
    supplier_email TEXT NOT NULL,
    sent_at        TEXT,
    message_id     TEXT,
    error          TEXT,
    PRIMARY KEY (rfq_id, supplier_code),
    FOREIGN KEY (rfq_id) REFERENCES rfqs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS quotes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    rfq_id           TEXT NOT NULL,
    supplier_code    TEXT NOT NULL,
    supplier_name    TEXT NOT NULL,
    received_at      TEXT NOT NULL,
    message_id       TEXT,
    subject          TEXT,
    currency         TEXT,
    subtotal         TEXT,
    tax              TEXT,
    delivery_charge  TEXT,
    total            TEXT,
    delivery_date    TEXT,
    lead_time_days   INTEGER,
    validity         TEXT,
    payment_terms    TEXT,
    declined         INTEGER NOT NULL DEFAULT 0,
    confidence       REAL NOT NULL DEFAULT 0,
    extraction_notes TEXT,
    lines_json       TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY (rfq_id) REFERENCES rfqs(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_quotes_message
    ON quotes (rfq_id, supplier_code, message_id);

CREATE TABLE IF NOT EXISTS processed_messages (
    message_id   TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    outcome      TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    rfq_id  TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL,
    payload TEXT
);

CREATE TABLE IF NOT EXISTS catalog_runs (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    items_json      TEXT NOT NULL,
    suppliers_json  TEXT NOT NULL DEFAULT '[]',
    matches_json    TEXT NOT NULL DEFAULT '[]',
    unreachable_json TEXT NOT NULL DEFAULT '[]',
    notes           TEXT
);
"""


def _dec(value: Optional[str]) -> Optional[Decimal]:
    return None if value is None else Decimal(value)


def _txt(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value)


def _dt(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class Store:
    """Thin SQLite wrapper. Safe to use from a single process."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- RFQs ------------------------------------------------------------

    def save_rfq(self, rfq: RFQ) -> None:
        items = json.dumps([json.loads(item.model_dump_json()) for item in rfq.items])
        self.conn.execute(
            """INSERT OR REPLACE INTO rfqs
               (id, created_at, delivery_site, required_by, lead_time_days,
                response_deadline, notes, status, items_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                rfq.id,
                rfq.created_at.isoformat(),
                rfq.delivery_site,
                rfq.required_by.isoformat() if rfq.required_by else None,
                rfq.lead_time_days,
                rfq.response_deadline.isoformat() if rfq.response_deadline else None,
                rfq.notes,
                rfq.status,
                items,
            ),
        )
        self.conn.commit()

    def get_rfq(self, rfq_id: str) -> Optional[RFQ]:
        row = self.conn.execute("SELECT * FROM rfqs WHERE id = ?", (rfq_id,)).fetchone()
        return self._row_to_rfq(row) if row else None

    def open_rfqs(self) -> list[RFQ]:
        rows = self.conn.execute(
            "SELECT * FROM rfqs WHERE status = 'open' ORDER BY created_at"
        ).fetchall()
        return [self._row_to_rfq(row) for row in rows]

    def all_rfqs(self) -> list[RFQ]:
        rows = self.conn.execute("SELECT * FROM rfqs ORDER BY created_at DESC").fetchall()
        return [self._row_to_rfq(row) for row in rows]

    def set_rfq_status(self, rfq_id: str, status: str) -> None:
        self.conn.execute("UPDATE rfqs SET status = ? WHERE id = ?", (status, rfq_id))
        self.conn.commit()

    @staticmethod
    def _row_to_rfq(row: sqlite3.Row) -> RFQ:
        return RFQ(
            id=row["id"],
            created_at=_dt(row["created_at"]),
            delivery_site=row["delivery_site"],
            required_by=date.fromisoformat(row["required_by"]) if row["required_by"] else None,
            lead_time_days=row["lead_time_days"],
            response_deadline=_dt(row["response_deadline"]),
            notes=row["notes"],
            status=row["status"],
            items=[MaterialRequest(**item) for item in json.loads(row["items_json"])],
        )

    # -- Sends -----------------------------------------------------------

    def record_send(
        self,
        rfq_id: str,
        supplier_code: str,
        supplier_name: str,
        supplier_email: str,
        sent_at: Optional[datetime],
        message_id: Optional[str],
        error: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO rfq_sends
               (rfq_id, supplier_code, supplier_name, supplier_email, sent_at, message_id, error)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                rfq_id,
                supplier_code,
                supplier_name,
                supplier_email,
                sent_at.isoformat() if sent_at else None,
                message_id,
                error,
            ),
        )
        self.conn.commit()

    def sends_for(self, rfq_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM rfq_sends WHERE rfq_id = ? ORDER BY supplier_code", (rfq_id,)
        ).fetchall()

    def supplier_for_email(self, email: str) -> list[sqlite3.Row]:
        """Open RFQs this address was sent, newest first."""
        return self.conn.execute(
            """SELECT s.* FROM rfq_sends s
               JOIN rfqs r ON r.id = s.rfq_id
               WHERE lower(s.supplier_email) = lower(?) AND r.status = 'open'
               ORDER BY s.sent_at DESC""",
            (email,),
        ).fetchall()

    def send_by_message_id(self, message_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM rfq_sends WHERE message_id = ?", (message_id,)
        ).fetchone()

    # -- Quotes ----------------------------------------------------------

    def save_quote(self, quote: Quote) -> int:
        lines = json.dumps([json.loads(line.model_dump_json()) for line in quote.lines])
        cursor = self.conn.execute(
            """INSERT OR REPLACE INTO quotes
               (rfq_id, supplier_code, supplier_name, received_at, message_id, subject,
                currency, subtotal, tax, delivery_charge, total, delivery_date,
                lead_time_days, validity, payment_terms, declined, confidence,
                extraction_notes, lines_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                quote.rfq_id,
                quote.supplier_code,
                quote.supplier_name,
                quote.received_at.isoformat(),
                quote.message_id,
                quote.subject,
                quote.currency,
                _txt(quote.subtotal),
                _txt(quote.tax),
                _txt(quote.delivery_charge),
                _txt(quote.total),
                quote.delivery_date.isoformat() if quote.delivery_date else None,
                quote.lead_time_days,
                quote.validity,
                quote.payment_terms,
                int(quote.declined),
                quote.confidence,
                quote.extraction_notes,
                lines,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def quotes_for(self, rfq_id: str) -> list[Quote]:
        rows = self.conn.execute(
            "SELECT * FROM quotes WHERE rfq_id = ? ORDER BY received_at", (rfq_id,)
        ).fetchall()
        return [self._row_to_quote(row) for row in rows]

    @staticmethod
    def _row_to_quote(row: sqlite3.Row) -> Quote:
        return Quote(
            id=row["id"],
            rfq_id=row["rfq_id"],
            supplier_code=row["supplier_code"],
            supplier_name=row["supplier_name"],
            received_at=_dt(row["received_at"]),
            message_id=row["message_id"],
            subject=row["subject"],
            currency=row["currency"],
            subtotal=_dec(row["subtotal"]),
            tax=_dec(row["tax"]),
            delivery_charge=_dec(row["delivery_charge"]),
            total=_dec(row["total"]),
            delivery_date=(
                date.fromisoformat(row["delivery_date"]) if row["delivery_date"] else None
            ),
            lead_time_days=row["lead_time_days"],
            validity=row["validity"],
            payment_terms=row["payment_terms"],
            declined=bool(row["declined"]),
            confidence=row["confidence"],
            extraction_notes=row["extraction_notes"],
            lines=[QuoteLine(**line) for line in json.loads(row["lines_json"])],
        )

    # -- Message dedupe --------------------------------------------------

    def is_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def mark_processed(self, message_id: str, outcome: str) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO processed_messages (message_id, processed_at, outcome)
               VALUES (?, ?, ?)""",
            (message_id, datetime.now(timezone.utc).isoformat(), outcome),
        )
        self.conn.commit()

    # -- Notifications ---------------------------------------------------

    def notification_sent(self, rfq_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE rfq_id = ?", (rfq_id,)
        ).fetchone()
        return row is not None

    def record_notification(self, rfq_id: str, payload: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO notifications (rfq_id, sent_at, payload) VALUES (?, ?, ?)",
            (rfq_id, datetime.now(timezone.utc).isoformat(), payload),
        )
        self.conn.commit()

    # -- Catalogue runs (the procurement assistant) ------------------------

    def save_catalog_run(self, run: CatalogRun) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO catalog_runs
               (id, created_at, items_json, suppliers_json, matches_json,
                unreachable_json, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                run.id,
                run.created_at.isoformat(),
                json.dumps([json.loads(item.model_dump_json()) for item in run.items]),
                json.dumps(run.supplier_codes),
                json.dumps([json.loads(m.model_dump_json()) for m in run.matches]),
                json.dumps(run.unreachable),
                run.notes,
            ),
        )
        self.conn.commit()

    def get_catalog_run(self, run_id: str) -> Optional[CatalogRun]:
        row = self.conn.execute(
            "SELECT * FROM catalog_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        return CatalogRun(
            id=row["id"],
            created_at=_dt(row["created_at"]),
            items=[MaterialRequest(**item) for item in json.loads(row["items_json"])],
            supplier_codes=json.loads(row["suppliers_json"]),
            matches=[CatalogItem(**m) for m in json.loads(row["matches_json"])],
            unreachable=json.loads(row["unreachable_json"]),
            notes=row["notes"],
        )

    def all_catalog_runs(self) -> list[CatalogRun]:
        rows = self.conn.execute(
            "SELECT id FROM catalog_runs ORDER BY created_at DESC"
        ).fetchall()
        return [self.get_catalog_run(row["id"]) for row in rows]
