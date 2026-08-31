"""End-to-end agent behaviour with fake mail, extraction, and Telegram."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from procurement.agent import ProcurementAgent
from procurement.config import Config, IMAPConfig, SMTPConfig, TelegramConfig
from procurement.extraction import ExtractionError
from procurement.inbox import IncomingMessage
from procurement.models import ExtractedLine, ExtractedQuote, Supplier
from procurement.storage import Store

from .conftest import NOW, material


# -- doubles ---------------------------------------------------------------


class FakeMailer:
    def __init__(self, fail_for: set[str] | None = None):
        self.sent: list = []
        self.fail_for = fail_for or set()
        self.counter = 0

    def build_message(self, to_email, to_name, subject, text, html=None, attachments=None):
        self.counter += 1
        return {
            "To": to_email,
            "Subject": subject,
            "text": text,
            "html": html,
            "attachments": list(attachments or []),
            "Message-ID": f"<out-{self.counter}@corp.example>",
        }

    def send(self, message):
        from procurement.mailer import MailError, SentMessage

        if message["To"] in self.fail_for:
            raise MailError(f"mailbox unavailable: {message['To']}")
        self.sent.append(message)
        return SentMessage(
            to=message["To"], subject=message["Subject"], message_id=message["Message-ID"]
        )


class FakeNotifier:
    def __init__(self):
        self.messages: list[str] = []
        self.comparisons: list = []

    def send_comparison(self, comparison):
        from procurement.telegram import format_comparison

        text = format_comparison(comparison)
        self.messages.append(text)
        self.comparisons.append(comparison)
        return text


class FakeExtractor:
    def __init__(self, result=None, error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls = 0

    def extract(self, rfq, message):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


def quote_payload(total=9000.0, delivery_date="2026-03-15", **kwargs) -> ExtractedQuote:
    def line(name):
        return ExtractedLine(
            requested_item=name,
            supplier_description=name,
            quantity=1.0,
            unit="lot",
            unit_price=None,
            line_total=None,
            available=True,
            notes=None,
        )

    base = dict(
        is_quote=True,
        declined=False,
        currency="USD",
        lines=[line("Portland cement 42.5N"), line("Rebar 12mm")],
        subtotal=None,
        tax=None,
        delivery_charge=None,
        total=total,
        delivery_date=delivery_date,
        lead_time_days=None,
        validity=None,
        payment_terms=None,
        supplier_name_stated=None,
        confidence=0.95,
        extraction_notes=None,
    )
    return ExtractedQuote(**{**base, **kwargs})


def incoming(subject="Re: RFQ", body="quote attached", **kwargs) -> IncomingMessage:
    defaults = dict(
        uid="1",
        message_id="<reply-1@acme.example>",
        from_email="sales@acme.example",
        from_name="Dana",
        subject=subject,
        received_at=NOW,
        body=body,
    )
    return IncomingMessage(**{**defaults, **kwargs})


# -- fixtures --------------------------------------------------------------


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        smtp=SMTPConfig(
            host="smtp.example",
            port=587,
            username="buyer@corp.example",
            password="x",
            use_ssl=False,
            use_starttls=True,
            from_name="Procurement",
            from_email="buyer@corp.example",
            reply_to=None,
        ),
        imap=IMAPConfig(
            host="imap.example",
            port=993,
            username="buyer@corp.example",
            password="x",
            folder="INBOX",
            use_ssl=True,
        ),
        telegram=TelegramConfig(bot_token="t", chat_id="1"),
        anthropic_model="claude-opus-5",
        anthropic_effort="medium",
        anthropic_max_tokens=16000,
        database_path=tmp_path / "test.db",
        suppliers_path=tmp_path / "suppliers.csv",
        company_name="BuildCorp",
        buyer_name="Sam",
        base_currency="USD",
        assistant_email_to="buyer@corp.example",
        catalog_output_dir=tmp_path / "quotes",
        fx_rates={},
        default_response_window_hours=48,
    )


@pytest.fixture
def store(config):
    with Store(config.database_path) as store:
        yield store


def make_agent(config, store, extractor=None, mailer=None, notifier=None):
    return ProcurementAgent(
        config,
        store,
        mailer=mailer or FakeMailer(),
        notifier=notifier or FakeNotifier(),
        extractor=extractor or FakeExtractor(quote_payload()),
    )


# -- sending ---------------------------------------------------------------


def test_send_rfq_mails_every_active_supplier(config, store, items, suppliers):
    mailer = FakeMailer()
    agent = make_agent(config, store, mailer=mailer)

    report = agent.send_rfq(
        items, "Plot 7", required_by=date(2026, 12, 1), suppliers=suppliers
    )

    assert report.sent == ["ACME", "BUILDCO"]
    assert {m["To"] for m in mailer.sent} == {"sales@acme.example", "quotes@buildco.example"}
    assert store.get_rfq(report.rfq.id).status == "open"
    assert len(store.sends_for(report.rfq.id)) == 2
    # Each supplier's mail carries its own reference token.
    assert any("/ACME]" in m["Subject"] for m in mailer.sent)
    assert any("/BUILDCO]" in m["Subject"] for m in mailer.sent)


def test_a_failed_send_is_recorded_and_the_rest_still_go(config, store, items, suppliers):
    mailer = FakeMailer(fail_for={"sales@acme.example"})
    agent = make_agent(config, store, mailer=mailer)

    report = agent.send_rfq(items, "Plot 7", lead_time_days=20, suppliers=suppliers)

    assert report.sent == ["BUILDCO"]
    assert report.failed[0][0] == "ACME"
    rows = {row["supplier_code"]: row for row in store.sends_for(report.rfq.id)}
    assert rows["ACME"]["error"] is not None and rows["ACME"]["sent_at"] is None


def test_an_rfq_nobody_received_is_marked_failed(config, store, items, suppliers):
    mailer = FakeMailer(fail_for={"sales@acme.example", "quotes@buildco.example"})
    agent = make_agent(config, store, mailer=mailer)

    report = agent.send_rfq(items, "Plot 7", lead_time_days=20, suppliers=suppliers)
    assert store.get_rfq(report.rfq.id).status == "failed"


def test_category_filter_narrows_the_recipients(config, store, items, suppliers):
    suppliers[0].categories = ["timber"]
    mailer = FakeMailer()
    agent = make_agent(config, store, mailer=mailer)

    report = agent.send_rfq(
        items, "Plot 7", lead_time_days=20, categories=["concrete"], suppliers=suppliers
    )
    assert report.sent == ["BUILDCO"]


def test_no_matching_supplier_is_an_error(config, store, items, suppliers):
    for supplier in suppliers:
        supplier.active = False
    with pytest.raises(ValueError, match="No active supplier"):
        make_agent(config, store).send_rfq(
            items, "Plot 7", lead_time_days=20, suppliers=suppliers
        )


# -- matching --------------------------------------------------------------


def sent_rfq(config, store, items, suppliers, mailer=None):
    mailer = mailer or FakeMailer()
    agent = make_agent(config, store, mailer=mailer)
    report = agent.send_rfq(items, "Plot 7", lead_time_days=20, suppliers=suppliers)
    return agent, report.rfq, mailer


def test_matches_on_the_reference_token(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    message = incoming(subject=f"Re: RFQ [{rfq.id}/BUILDCO]", from_email="someone-else@x.example")

    match = agent.match_message(message)
    assert (match.rfq_id, match.supplier_code, match.how) == (rfq.id, "BUILDCO", "reference token")


def test_matches_on_thread_headers_when_the_token_is_stripped(config, store, items, suppliers):
    agent, rfq, mailer = sent_rfq(config, store, items, suppliers)
    original_id = mailer.sent[0]["Message-ID"]
    message = incoming(subject="Re: your enquiry", in_reply_to=original_id)

    match = agent.match_message(message)
    assert match.supplier_code == "ACME" and match.how == "thread headers"


def test_matches_on_a_bare_rfq_id_plus_a_known_sender(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    message = incoming(subject=f"quote for {rfq.id}", from_email="sales@acme.example")

    match = agent.match_message(message)
    assert match.supplier_code == "ACME" and match.how == "RFQ id + sender"


def test_matches_a_sender_with_exactly_one_open_rfq(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    match = agent.match_message(incoming(subject="our price", from_email="sales@acme.example"))

    assert match.supplier_code == "ACME" and match.how == "sole open RFQ for sender"


def test_an_ambiguous_sender_with_two_open_rfqs_is_not_guessed(config, store, items, suppliers):
    agent, first, _ = sent_rfq(config, store, items, suppliers)
    agent.send_rfq(items, "Plot 8", lead_time_days=20, suppliers=suppliers)

    assert agent.match_message(incoming(subject="our price")) is None


def test_a_stranger_is_not_matched(config, store, items, suppliers):
    agent, _, _ = sent_rfq(config, store, items, suppliers)
    assert agent.match_message(incoming(from_email="spam@nowhere.example")) is None


def test_the_reference_is_found_in_an_attachment_too(config, store, items, suppliers):
    from procurement.inbox import Attachment

    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    message = incoming(
        subject="quote",
        from_email="unknown@x.example",
        attachments=[Attachment("q.txt", "text/plain", f"Ref [{rfq.id}/BUILDCO]")],
    )
    assert agent.match_message(message).supplier_code == "BUILDCO"


# -- handling replies ------------------------------------------------------


def test_a_matched_reply_becomes_a_stored_quote(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(quote_payload(total=9100.0))

    assert agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]")) == rfq.id

    quotes = store.quotes_for(rfq.id)
    assert len(quotes) == 1
    assert quotes[0].supplier_code == "ACME"
    assert quotes[0].total == Decimal("9100.0")
    assert store.is_processed("<reply-1@acme.example>")


def test_an_out_of_office_reply_is_not_stored_as_a_quote(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(quote_payload(is_quote=False, total=None, lines=[]))

    assert agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]")) is None
    assert store.quotes_for(rfq.id) == []
    assert store.is_processed("<reply-1@acme.example>")


def test_an_explicit_decline_is_stored(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(
        quote_payload(is_quote=False, declined=True, total=None, lines=[])
    )

    agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]"))
    assert store.quotes_for(rfq.id)[0].declined


def test_an_unmatched_reply_is_marked_processed_and_skipped(config, store, items, suppliers):
    agent, _, _ = sent_rfq(config, store, items, suppliers)
    extractor = FakeExtractor(quote_payload())
    agent._extractor = extractor

    assert agent.handle_message(incoming(from_email="spam@nowhere.example")) is None
    assert extractor.calls == 0
    assert store.is_processed("<reply-1@acme.example>")


# -- readiness and notification -------------------------------------------


def test_not_ready_until_everyone_replies(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(quote_payload())

    agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]"))
    ready, reason = agent.is_ready(store.get_rfq(rfq.id))
    assert not ready and "1/2" in reason


def test_ready_once_everyone_replies(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(quote_payload())
    agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]"))
    agent._extractor = FakeExtractor(quote_payload(total=8000.0))
    agent.handle_message(
        incoming(subject=f"Re: [{rfq.id}/BUILDCO]", message_id="<reply-2@buildco.example>")
    )

    ready, reason = agent.is_ready(store.get_rfq(rfq.id))
    assert ready and reason == "every supplier has replied"


def test_ready_when_the_deadline_passes_with_one_quote(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    agent._extractor = FakeExtractor(quote_payload())
    agent.handle_message(incoming(subject=f"Re: [{rfq.id}/ACME]"))

    loaded = store.get_rfq(rfq.id)
    past_deadline = loaded.response_deadline + timedelta(hours=1)
    ready, reason = agent.is_ready(loaded, now=past_deadline)
    assert ready and reason == "response deadline passed"


def test_not_ready_when_the_deadline_passes_with_no_quotes(config, store, items, suppliers):
    agent, rfq, _ = sent_rfq(config, store, items, suppliers)
    loaded = store.get_rfq(rfq.id)

    ready, reason = agent.is_ready(loaded, now=loaded.response_deadline + timedelta(hours=1))
    assert not ready and "no priced quote" in reason


def test_notification_carries_both_choices_and_closes_the_rfq(config, store, items, suppliers):
    notifier = FakeNotifier()
    mailer = FakeMailer()
    agent = make_agent(config, store, mailer=mailer, notifier=notifier)
    report = agent.send_rfq(items, "Plot 7", lead_time_days=60, suppliers=suppliers)
    rfq_id = report.rfq.id

    agent._extractor = FakeExtractor(quote_payload(total=12000.0, delivery_date="2026-03-10"))
    agent.handle_message(incoming(subject=f"Re: [{rfq_id}/ACME]"))
    agent._extractor = FakeExtractor(quote_payload(total=8000.0, delivery_date="2026-03-28"))
    agent.handle_message(
        incoming(subject=f"Re: [{rfq_id}/BUILDCO]", message_id="<reply-2@buildco.example>")
    )

    assert agent.evaluate_and_notify(rfq_id) is True

    comparison = notifier.comparisons[0]
    assert comparison.cheapest.supplier_code == "BUILDCO"
    assert comparison.earliest.supplier_code == "ACME"
    assert store.get_rfq(rfq_id).status == "decided"

    text = notifier.messages[0]
    assert "Cheapest" in text and "Earliest delivery" in text
    assert "BUILDCO" in text and "ACME" in text


def test_the_brief_is_not_sent_twice(config, store, items, suppliers):
    notifier = FakeNotifier()
    agent = make_agent(config, store, notifier=notifier)
    report = agent.send_rfq(items, "Plot 7", lead_time_days=60, suppliers=suppliers)

    agent._extractor = FakeExtractor(quote_payload())
    agent.handle_message(incoming(subject=f"Re: [{report.rfq.id}/ACME]"))
    agent.handle_message(
        incoming(subject=f"Re: [{report.rfq.id}/BUILDCO]", message_id="<r2@b.example>")
    )

    assert agent.evaluate_and_notify(report.rfq.id) is True
    assert agent.evaluate_and_notify(report.rfq.id) is False
    assert len(notifier.messages) == 1


def test_force_sends_even_when_nothing_is_ready(config, store, items, suppliers):
    notifier = FakeNotifier()
    agent = make_agent(config, store, notifier=notifier)
    report = agent.send_rfq(items, "Plot 7", lead_time_days=60, suppliers=suppliers)

    assert agent.evaluate_and_notify(report.rfq.id) is False
    assert agent.evaluate_and_notify(report.rfq.id, force=True) is True
    assert "No quote could be compared yet" in notifier.messages[0]


def test_notify_on_an_unknown_rfq_is_a_no_op(config, store):
    assert make_agent(config, store).evaluate_and_notify("RFQ-19990101-XXXX") is False
