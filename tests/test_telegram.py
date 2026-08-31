"""Rendering and sending the decision brief."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from procurement.comparison import compare
from procurement.config import TelegramConfig
from procurement.models import QuoteLine
from procurement.telegram import (
    MAX_MESSAGE_CHARS,
    TelegramError,
    TelegramNotifier,
    format_comparison,
)

from .conftest import quote


def test_brief_names_both_choices_with_totals_and_dates(rfq):
    result = compare(
        rfq,
        [quote("ACME", "12000", date(2026, 3, 10)), quote("BUILDCO", "8000", date(2026, 3, 28))],
    )
    text = format_comparison(result)

    assert rfq.id in text
    assert "1️⃣ Cheapest" in text and "BUILDCO" in text and "USD 8,000.00" in text
    assert "2️⃣ Earliest delivery" in text and "ACME" in text and "2026-03-10" in text
    assert "18 day(s) sooner for USD 4,000.00 more" in text


def test_brief_says_when_one_supplier_wins_both(rfq):
    result = compare(
        rfq,
        [quote("ACME", "8000", date(2026, 3, 10)), quote("BUILDCO", "9000", date(2026, 3, 28))],
    )
    text = format_comparison(result)

    assert "same supplier is both cheapest and earliest" in text
    assert "18 day(s) sooner" not in text


def test_brief_shows_the_original_currency_alongside_the_converted_total(rfq):
    result = compare(
        rfq,
        [quote("EUCO", "8000", date(2026, 3, 12), currency="EUR")],
        base_currency="USD",
        fx_rates={"EUR": Decimal("1.10")},
    )
    text = format_comparison(result)

    assert "USD 8,800.00" in text
    assert "EUR 8,000.00" in text


def test_brief_carries_warnings_and_per_quote_issues(rfq):
    partial = quote(
        "ACME",
        "3000",
        date(2026, 3, 12),
        lines=[QuoteLine(requested_item="Rebar 12mm", available=True)],
    )
    text = format_comparison(compare(rfq, [partial]))

    assert "Not quoted: Portland cement 42.5N" in text
    assert "not like-for-like" in text


def test_brief_lists_what_was_set_aside(rfq):
    result = compare(
        rfq,
        [quote("ACME", "9000", date(2026, 3, 12)), quote("NOPE", None, None, declined=True)],
    )
    text = format_comparison(result)

    assert "Set aside" in text and "NOPE" in text


def test_brief_handles_having_nothing_to_compare(rfq):
    text = format_comparison(compare(rfq, []))
    assert "No quote could be compared yet" in text


def test_brief_escapes_html_in_supplier_names(rfq):
    q = quote("ACME", "9000", date(2026, 3, 12))
    q.supplier_name = "<b>Acme</b> & Sons"
    text = format_comparison(compare(rfq, [q]))

    assert "<b>Acme</b> & Sons" not in text
    assert "&lt;b&gt;Acme&lt;/b&gt; &amp; Sons" in text


def test_brief_is_truncated_to_the_telegram_limit(rfq):
    quotes = [
        quote(f"SUP{i:03d}", str(9000 + i), date(2026, 3, 12), currency="XYZ")
        for i in range(400)
    ]
    text = format_comparison(compare(rfq, quotes))

    assert len(text) <= MAX_MESSAGE_CHARS
    assert text.endswith("… (truncated)")


class _Response:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}
        self.text = text

    def json(self):
        return self._payload


def test_send_posts_to_the_bot_api(monkeypatch):
    captured = {}

    def fake_post(url, json, timeout):
        captured["url"] = url
        captured["json"] = json
        return _Response()

    monkeypatch.setattr("procurement.telegram.requests.post", fake_post)
    TelegramNotifier(TelegramConfig(bot_token="TOK", chat_id="42")).send("hello")

    assert captured["url"].endswith("/botTOK/sendMessage")
    assert captured["json"]["chat_id"] == "42"
    assert captured["json"]["parse_mode"] == "HTML"


def test_a_non_200_is_raised(monkeypatch):
    monkeypatch.setattr(
        "procurement.telegram.requests.post",
        lambda *a, **k: _Response(status_code=400, text="bad chat_id"),
    )
    with pytest.raises(TelegramError, match="400"):
        TelegramNotifier(TelegramConfig(bot_token="T", chat_id="1")).send("hi")


def test_an_ok_false_payload_is_raised(monkeypatch):
    monkeypatch.setattr(
        "procurement.telegram.requests.post",
        lambda *a, **k: _Response(payload={"ok": False, "description": "blocked"}),
    )
    with pytest.raises(TelegramError, match="blocked"):
        TelegramNotifier(TelegramConfig(bot_token="T", chat_id="1")).send("hi")


def test_a_network_failure_is_wrapped(monkeypatch):
    import requests

    def boom(*args, **kwargs):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr("procurement.telegram.requests.post", boom)
    with pytest.raises(TelegramError, match="Could not reach Telegram"):
        TelegramNotifier(TelegramConfig(bot_token="T", chat_id="1")).send("hi")


def test_dry_run_sends_nothing(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("dry run must not hit the network")

    monkeypatch.setattr("procurement.telegram.requests.post", boom)
    TelegramNotifier(TelegramConfig(bot_token="T", chat_id="1"), dry_run=True).send("hi")
