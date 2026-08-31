"""Telegram notifications: the two-choice decision brief."""

from __future__ import annotations

import html
import logging
from decimal import Decimal
from typing import Optional

import requests

from .comparison import Candidate, Comparison, days_earlier, savings
from .config import TelegramConfig

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
MAX_MESSAGE_CHARS = 4096


class TelegramError(RuntimeError):
    """Raised when Telegram will not accept the notification."""


def _money(amount: Optional[Decimal], currency: str) -> str:
    if amount is None:
        return "not stated"
    return f"{currency} {amount.quantize(Decimal('0.01')):,}"


def _choice_block(title: str, candidate: Candidate, currency: str) -> str:
    esc = html.escape
    delivery = (
        candidate.delivery_date.isoformat() if candidate.delivery_date else "not stated"
    )
    lines = [
        f"<b>{esc(title)}</b>",
        f"  Supplier: {esc(candidate.supplier_name)} ({esc(candidate.supplier_code)})",
        f"  Total: {esc(_money(candidate.total_base, currency))}",
        f"  Delivery: {esc(delivery)}",
    ]
    quote = candidate.quote
    if quote.currency and quote.currency.upper() != currency.upper():
        lines.append(
            f"  Quoted: {esc(_money(quote.effective_total(), quote.currency))}"
        )
    if quote.validity:
        lines.append(f"  Valid: {esc(quote.validity)}")
    if quote.payment_terms:
        lines.append(f"  Terms: {esc(quote.payment_terms)}")
    if candidate.missing_items:
        lines.append(f"  ⚠️ Not quoted: {esc(', '.join(candidate.missing_items))}")
    for issue in candidate.issues:
        lines.append(f"  ⚠️ {esc(issue)}")
    return "\n".join(lines)


def format_comparison(comparison: Comparison) -> str:
    """Render the decision brief as Telegram HTML."""
    esc = html.escape
    rfq = comparison.rfq
    currency = comparison.base_currency

    header = [
        f"🏗 <b>Quotes in for {esc(rfq.id)}</b>",
        f"{len(rfq.items)} line(s) · deliver to {esc(rfq.delivery_site)} · "
        f"{esc(rfq.lead_time_text())}",
        f"{len(comparison.candidates)} comparable quote(s)"
        + (f", {len(comparison.excluded)} set aside" if comparison.excluded else ""),
        "",
    ]

    if not comparison.has_choices:
        body = ["No quote could be compared yet."]
    else:
        body = []
        if comparison.same_supplier:
            body.append(
                "<i>The same supplier is both cheapest and earliest.</i>\n"
            )
        if comparison.cheapest:
            body.append(_choice_block("1️⃣ Cheapest", comparison.cheapest, currency))
            body.append("")
        if comparison.earliest:
            body.append(
                _choice_block("2️⃣ Earliest delivery", comparison.earliest, currency)
            )
            body.append("")

        premium = savings(comparison)
        sooner = days_earlier(comparison)
        if premium is not None and sooner is not None and not comparison.same_supplier:
            if sooner > 0:
                body.append(
                    f"<i>Earliest lands {sooner} day(s) sooner for "
                    f"{esc(_money(premium, currency))} more.</i>"
                )
            elif sooner == 0:
                body.append("<i>Both choices deliver on the same date.</i>")

    warnings = [f"⚠️ {esc(warning)}" for warning in comparison.warnings]
    excluded_note = []
    if comparison.excluded:
        names = ", ".join(
            f"{candidate.supplier_code} ({candidate.issues[0] if candidate.issues else 'not comparable'})"
            for candidate in comparison.excluded
        )
        excluded_note = ["", f"Set aside: {esc(names)}"]

    message = "\n".join(header + body + ([""] if warnings else []) + warnings + excluded_note)
    if len(message) > MAX_MESSAGE_CHARS:
        message = message[: MAX_MESSAGE_CHARS - 20].rstrip() + "\n… (truncated)"
    return message


class TelegramNotifier:
    """Posts messages to a Telegram chat via the Bot API."""

    def __init__(self, config: TelegramConfig, dry_run: bool = False, timeout: int = 20):
        self.config = config
        self.dry_run = dry_run
        self.timeout = timeout

    def send(self, text: str) -> None:
        if self.dry_run:
            log.info("DRY RUN - Telegram message:\n%s", text)
            return

        url = f"{API_BASE}/bot{self.config.bot_token}/sendMessage"
        try:
            response = requests.post(
                url,
                json={
                    "chat_id": self.config.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TelegramError(f"Could not reach Telegram: {exc}") from exc

        if response.status_code != 200:
            raise TelegramError(
                f"Telegram rejected the message ({response.status_code}): {response.text[:300]}"
            )
        payload = response.json()
        if not payload.get("ok"):
            raise TelegramError(f"Telegram returned an error: {payload}")

    def send_comparison(self, comparison: Comparison) -> str:
        text = format_comparison(comparison)
        self.send(text)
        return text
