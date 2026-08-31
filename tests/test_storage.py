"""SQLite round-trips."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from procurement.models import QuoteLine
from procurement.storage import Store

from .conftest import NOW, quote


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "test.db") as store:
        yield store


def test_rfq_round_trip(store, rfq):
    store.save_rfq(rfq)
    loaded = store.get_rfq(rfq.id)

    assert loaded.id == rfq.id
    assert loaded.delivery_site == rfq.delivery_site
    assert loaded.required_by == date(2026, 3, 20)
    assert [item.name for item in loaded.items] == [item.name for item in rfq.items]
    assert loaded.items[0].quantity == Decimal("200")
    assert loaded.created_at == NOW


def test_quote_round_trip_preserves_decimals(store, rfq):
    store.save_rfq(rfq)
    original = quote(
        "ACME",
        "9999.99",
        date(2026, 3, 12),
        lines=[
            QuoteLine(
                requested_item="Rebar 12mm",
                quantity=Decimal("5"),
                unit_price=Decimal("1200.50"),
                line_total=Decimal("6002.50"),
                available=True,
            )
        ],
    )
    store.save_quote(original)
    loaded = store.quotes_for(rfq.id)[0]

    assert loaded.total == Decimal("9999.99")
    assert loaded.lines[0].unit_price == Decimal("1200.50")
    assert loaded.delivery_date == date(2026, 3, 12)


def test_resending_the_same_message_does_not_duplicate_the_quote(store, rfq):
    store.save_rfq(rfq)
    store.save_quote(quote("ACME", "9000", date(2026, 3, 12)))
    store.save_quote(quote("ACME", "8000", date(2026, 3, 12)))

    quotes = store.quotes_for(rfq.id)
    assert len(quotes) == 1
    assert quotes[0].total == Decimal("8000")


def test_open_rfqs_excludes_decided_ones(store, rfq):
    store.save_rfq(rfq)
    assert [r.id for r in store.open_rfqs()] == [rfq.id]

    store.set_rfq_status(rfq.id, "decided")
    assert store.open_rfqs() == []
    assert store.get_rfq(rfq.id).status == "decided"


def test_sends_are_recorded_and_looked_up_by_email_and_message_id(store, rfq):
    store.save_rfq(rfq)
    store.record_send(
        rfq.id, "ACME", "Acme", "Sales@Acme.Example", NOW, "<msg-1@local>"
    )

    assert len(store.sends_for(rfq.id)) == 1
    assert store.send_by_message_id("<msg-1@local>")["supplier_code"] == "ACME"
    # Address matching ignores case.
    assert len(store.supplier_for_email("sales@acme.example")) == 1


def test_email_lookup_skips_closed_rfqs(store, rfq):
    store.save_rfq(rfq)
    store.record_send(rfq.id, "ACME", "Acme", "a@b.example", NOW, "<m@local>")
    store.set_rfq_status(rfq.id, "decided")

    assert store.supplier_for_email("a@b.example") == []


def test_failed_sends_keep_the_error(store, rfq):
    store.save_rfq(rfq)
    store.record_send(rfq.id, "ACME", "Acme", "a@b.example", None, None, "SMTP refused")

    row = store.sends_for(rfq.id)[0]
    assert row["sent_at"] is None and row["error"] == "SMTP refused"


def test_processed_messages_are_deduped(store):
    assert not store.is_processed("<x@y>")
    store.mark_processed("<x@y>", "quote:RFQ-1")
    assert store.is_processed("<x@y>")


def test_notifications_are_recorded_once(store, rfq):
    store.save_rfq(rfq)
    assert not store.notification_sent(rfq.id)
    store.record_notification(rfq.id, "{}")
    assert store.notification_sent(rfq.id)


def test_deleting_an_rfq_cascades_to_its_quotes(store, rfq):
    store.save_rfq(rfq)
    store.save_quote(quote("ACME", "9000", date(2026, 3, 12)))
    store.conn.execute("DELETE FROM rfqs WHERE id = ?", (rfq.id,))
    store.conn.commit()

    assert store.quotes_for(rfq.id) == []
