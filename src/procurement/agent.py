"""The procurement agent: send RFQs, read replies, decide, notify."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from .comparison import Comparison, compare
from .config import Config
from .extraction import ExtractionError, QuoteExtractor, to_quote
from .inbox import Inbox, IncomingMessage
from .mailer import MailError, Mailer
from .models import MaterialRequest, RFQ, Supplier, utcnow
from .rfq import (
    build_rfq,
    find_rfq_id,
    html_body,
    parse_reference,
    subject_for,
    text_body,
)
from .storage import Store
from .suppliers import active_suppliers, load_suppliers
from .telegram import TelegramNotifier

log = logging.getLogger(__name__)


@dataclass
class SendReport:
    rfq: RFQ
    sent: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Match:
    """Which RFQ and supplier an incoming reply belongs to."""

    rfq_id: str
    supplier_code: str
    supplier_name: str
    how: str


@dataclass
class PollReport:
    examined: int = 0
    quotes_recorded: int = 0
    unmatched: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notified: list[str] = field(default_factory=list)


class ProcurementAgent:
    """Wires storage, mail, extraction, comparison, and notification together."""

    def __init__(
        self,
        config: Config,
        store: Store,
        mailer: Optional[Mailer] = None,
        notifier: Optional[TelegramNotifier] = None,
        extractor: Optional[QuoteExtractor] = None,
    ):
        self.config = config
        self.store = store
        self.mailer = mailer or Mailer(config.smtp, dry_run=config.dry_run)
        self.notifier = notifier or TelegramNotifier(config.telegram, dry_run=config.dry_run)
        self._extractor = extractor

    @property
    def extractor(self) -> QuoteExtractor:
        """Built on first use, so RFQ sending needs no Anthropic credentials."""
        if self._extractor is None:
            self._extractor = QuoteExtractor(
                model=self.config.anthropic_model,
                effort=self.config.anthropic_effort,
                max_tokens=self.config.anthropic_max_tokens,
            )
        return self._extractor

    # -- Step 1: send the RFQ -------------------------------------------

    def send_rfq(
        self,
        items: list[MaterialRequest],
        delivery_site: str,
        required_by: date | None = None,
        lead_time_days: int | None = None,
        categories: list[str] | None = None,
        notes: str | None = None,
        suppliers: list[Supplier] | None = None,
    ) -> SendReport:
        """Create an RFQ and email it to every supplier on file."""
        if suppliers is None:
            suppliers = load_suppliers(self.config.suppliers_path)
        recipients = active_suppliers(suppliers, categories)
        if not recipients:
            raise ValueError(
                "No active supplier matches this request"
                + (f" for categories {categories}" if categories else "")
            )

        rfq = build_rfq(
            items=items,
            delivery_site=delivery_site,
            required_by=required_by,
            lead_time_days=lead_time_days,
            response_window_hours=self.config.default_response_window_hours,
            notes=notes,
        )
        self.store.save_rfq(rfq)
        report = SendReport(rfq=rfq)

        messages = []
        for supplier in recipients:
            messages.append(
                (
                    supplier,
                    self.mailer.build_message(
                        to_email=supplier.email,
                        to_name=supplier.name,
                        subject=subject_for(rfq, supplier),
                        text=text_body(
                            rfq, supplier, self.config.company_name, self.config.buyer_name
                        ),
                        html=html_body(
                            rfq, supplier, self.config.company_name, self.config.buyer_name
                        ),
                    ),
                )
            )

        for supplier, message in messages:
            try:
                sent = self.mailer.send(message)
            except MailError as exc:
                log.error("RFQ %s to %s failed: %s", rfq.id, supplier.code, exc)
                self.store.record_send(
                    rfq.id, supplier.code, supplier.name, supplier.email, None, None, str(exc)
                )
                report.failed.append((supplier.code, str(exc)))
                continue
            self.store.record_send(
                rfq.id,
                supplier.code,
                supplier.name,
                supplier.email,
                utcnow(),
                sent.message_id,
            )
            report.sent.append(supplier.code)

        if not report.sent:
            self.store.set_rfq_status(rfq.id, "failed")
        return report

    # -- Step 2: read replies -------------------------------------------

    def match_message(self, message: IncomingMessage) -> Optional[Match]:
        """Tie a reply back to an RFQ and a supplier.

        Tried in order: the reference token, the threading headers, a bare RFQ
        id plus a known sender, and finally a sender with exactly one open RFQ.
        """
        reference = parse_reference(message.searchable_text())
        if reference:
            rfq_id, supplier_code = reference
            for row in self.store.sends_for(rfq_id):
                if row["supplier_code"] == supplier_code:
                    return Match(rfq_id, supplier_code, row["supplier_name"], "reference token")

        thread_ids = [message.in_reply_to, *message.references]
        for thread_id in [tid for tid in thread_ids if tid]:
            row = self.store.send_by_message_id(thread_id.strip())
            if row:
                return Match(
                    row["rfq_id"], row["supplier_code"], row["supplier_name"], "thread headers"
                )

        sends = self.store.supplier_for_email(message.from_email)
        rfq_id = find_rfq_id(message.searchable_text())
        if rfq_id:
            for row in sends:
                if row["rfq_id"] == rfq_id:
                    return Match(
                        row["rfq_id"], row["supplier_code"], row["supplier_name"], "RFQ id + sender"
                    )

        if len(sends) == 1:
            row = sends[0]
            return Match(
                row["rfq_id"], row["supplier_code"], row["supplier_name"], "sole open RFQ for sender"
            )

        return None

    def handle_message(self, message: IncomingMessage) -> Optional[str]:
        """Process one reply. Returns the RFQ id if a quote was recorded."""
        match = self.match_message(message)
        if match is None:
            log.info("Unmatched message from %s: %s", message.from_email, message.subject)
            self.store.mark_processed(message.message_id, "unmatched")
            return None

        rfq = self.store.get_rfq(match.rfq_id)
        if rfq is None:
            self.store.mark_processed(message.message_id, "unknown-rfq")
            return None

        extracted = self.extractor.extract(rfq, message)
        if not extracted.is_quote and not extracted.declined:
            log.info(
                "Message from %s on %s prices nothing - skipping",
                match.supplier_code,
                rfq.id,
            )
            self.store.mark_processed(message.message_id, "not-a-quote")
            return None

        quote = to_quote(
            extracted, rfq.id, match.supplier_code, match.supplier_name, message
        )
        self.store.save_quote(quote)
        self.store.mark_processed(message.message_id, f"quote:{rfq.id}")
        log.info(
            "Recorded %s from %s on %s (matched by %s)",
            "decline" if quote.declined else "quote",
            match.supplier_code,
            rfq.id,
            match.how,
        )
        return rfq.id

    def poll_once(self, limit: int = 50) -> PollReport:
        """Read unseen replies, record quotes, then notify any RFQ that is ready."""
        report = PollReport()
        touched: set[str] = set()

        with Inbox(self.config.imap) as inbox:
            for message in inbox.fetch_unseen(limit=limit):
                report.examined += 1
                if self.store.is_processed(message.message_id):
                    inbox.mark_seen(message.uid)
                    continue
                try:
                    rfq_id = self.handle_message(message)
                except ExtractionError as exc:
                    log.error("Extraction failed for %s: %s", message.message_id, exc)
                    report.errors.append(f"{message.from_email}: {exc}")
                    continue  # left unseen so the next poll retries it
                except Exception as exc:  # noqa: BLE001 - one bad reply must not stop the poll
                    log.exception("Unexpected error handling %s", message.message_id)
                    report.errors.append(f"{message.from_email}: {exc}")
                    continue

                inbox.mark_seen(message.uid)
                if rfq_id:
                    report.quotes_recorded += 1
                    touched.add(rfq_id)
                else:
                    report.unmatched.append(f"{message.from_email}: {message.subject}")

        for rfq in self.store.open_rfqs():
            if self.evaluate_and_notify(rfq.id):
                report.notified.append(rfq.id)
        return report

    # -- Step 3: decide and notify --------------------------------------

    def is_ready(self, rfq: RFQ, now: datetime | None = None) -> tuple[bool, str]:
        """Whether an RFQ has enough in to decide on, and why."""
        now = now or utcnow()
        sends = [row for row in self.store.sends_for(rfq.id) if row["sent_at"]]
        quotes = self.store.quotes_for(rfq.id)
        replied = {quote.supplier_code for quote in quotes}
        priced = [quote for quote in quotes if not quote.declined]

        if sends and replied >= {row["supplier_code"] for row in sends}:
            return True, "every supplier has replied"
        if rfq.response_deadline and now >= rfq.response_deadline:
            if priced:
                return True, "response deadline passed"
            return False, "deadline passed with no priced quote"
        return False, f"{len(replied)}/{len(sends)} suppliers have replied"

    def build_comparison(self, rfq_id: str) -> Optional[Comparison]:
        rfq = self.store.get_rfq(rfq_id)
        if rfq is None:
            return None
        return compare(
            rfq,
            self.store.quotes_for(rfq_id),
            base_currency=self.config.base_currency,
            fx_rates=self.config.fx_rates,
        )

    def evaluate_and_notify(self, rfq_id: str, force: bool = False) -> bool:
        """Send the two-choice Telegram brief if the RFQ is ready. Returns True if sent."""
        rfq = self.store.get_rfq(rfq_id)
        if rfq is None:
            return False
        if self.store.notification_sent(rfq_id) and not force:
            return False

        ready, reason = self.is_ready(rfq)
        if not ready and not force:
            log.debug("RFQ %s not ready: %s", rfq_id, reason)
            return False

        comparison = compare(
            rfq,
            self.store.quotes_for(rfq_id),
            base_currency=self.config.base_currency,
            fx_rates=self.config.fx_rates,
        )
        if not comparison.has_choices and not force:
            log.info("RFQ %s is ready (%s) but nothing is comparable yet", rfq_id, reason)
            return False

        text = self.notifier.send_comparison(comparison)
        self.store.record_notification(
            rfq_id, json.dumps({"reason": reason, "text": text})
        )
        self.store.set_rfq_status(rfq_id, "decided")
        log.info("Notified on %s (%s)", rfq_id, reason)
        return True
