"""Configuration loaded from environment / .env."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, default)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _require(name: str) -> str:
    value = _env(name)
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


class ConfigError(RuntimeError):
    """Raised when configuration is missing or malformed."""


@dataclass(frozen=True)
class SMTPConfig:
    host: str
    port: int
    username: str
    password: str
    use_ssl: bool
    use_starttls: bool
    from_name: str
    from_email: str
    reply_to: str | None


@dataclass(frozen=True)
class IMAPConfig:
    host: str
    port: int
    username: str
    password: str
    folder: str
    use_ssl: bool


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    chat_id: str


@dataclass(frozen=True)
class Config:
    smtp: SMTPConfig
    imap: IMAPConfig
    telegram: TelegramConfig
    anthropic_model: str
    anthropic_effort: str
    anthropic_max_tokens: int
    database_path: Path
    suppliers_path: Path
    company_name: str
    buyer_name: str
    base_currency: str
    assistant_email_to: str | None = None
    catalog_output_dir: Path = Path("data/quotes")
    catalog_max_searches: int = 12
    catalog_max_fetches: int = 20
    fx_rates: dict[str, Decimal] = field(default_factory=dict)
    poll_interval_seconds: int = 300
    default_response_window_hours: int = 48
    dry_run: bool = False

    @classmethod
    def from_env(cls, dotenv_path: str | os.PathLike[str] | None = None) -> "Config":
        load_dotenv(dotenv_path, override=False)

        smtp = SMTPConfig(
            host=_require("SMTP_HOST"),
            port=_int("SMTP_PORT", 587),
            username=_require("SMTP_USERNAME"),
            password=_require("SMTP_PASSWORD"),
            use_ssl=_bool("SMTP_USE_SSL", False),
            use_starttls=_bool("SMTP_USE_STARTTLS", True),
            from_name=_env("MAIL_FROM_NAME") or "Procurement",
            from_email=_env("MAIL_FROM_EMAIL") or _require("SMTP_USERNAME"),
            reply_to=_env("MAIL_REPLY_TO"),
        )
        imap = IMAPConfig(
            host=_require("IMAP_HOST"),
            port=_int("IMAP_PORT", 993),
            username=_env("IMAP_USERNAME") or smtp.username,
            password=_env("IMAP_PASSWORD") or smtp.password,
            folder=_env("IMAP_FOLDER") or "INBOX",
            use_ssl=_bool("IMAP_USE_SSL", True),
        )
        telegram = TelegramConfig(
            bot_token=_require("TELEGRAM_BOT_TOKEN"),
            chat_id=_require("TELEGRAM_CHAT_ID"),
        )
        return cls(
            smtp=smtp,
            imap=imap,
            telegram=telegram,
            anthropic_model=_env("ANTHROPIC_MODEL") or "claude-opus-5",
            anthropic_effort=_env("ANTHROPIC_EFFORT") or "medium",
            anthropic_max_tokens=_int("ANTHROPIC_MAX_TOKENS", 16000),
            database_path=Path(_env("DATABASE_PATH") or "data/procurement.db"),
            suppliers_path=Path(_env("SUPPLIERS_PATH") or "data/suppliers.csv"),
            company_name=_env("COMPANY_NAME") or "Our Company",
            buyer_name=_env("BUYER_NAME") or "Procurement Team",
            base_currency=(_env("BASE_CURRENCY") or "USD").upper(),
            assistant_email_to=_env("ASSISTANT_EMAIL_TO") or smtp.reply_to or smtp.from_email,
            catalog_output_dir=Path(_env("CATALOG_OUTPUT_DIR") or "data/quotes"),
            catalog_max_searches=_int("CATALOG_MAX_SEARCHES", 12),
            catalog_max_fetches=_int("CATALOG_MAX_FETCHES", 20),
            fx_rates=parse_fx_rates(_env("FX_RATES")),
            poll_interval_seconds=_int("POLL_INTERVAL_SECONDS", 300),
            default_response_window_hours=_int("RESPONSE_WINDOW_HOURS", 48),
            dry_run=_bool("DRY_RUN", False),
        )


def parse_fx_rates(raw: str | None) -> dict[str, Decimal]:
    """Parse ``FX_RATES`` - a JSON object of ``{"EUR": 1.08}``.

    A rate is the value of one unit of that currency expressed in the base
    currency, so ``{"EUR": 1.08}`` with ``BASE_CURRENCY=USD`` means EUR 1 = USD 1.08.
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"FX_RATES is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("FX_RATES must be a JSON object of currency -> rate")
    rates: dict[str, Decimal] = {}
    for code, value in data.items():
        try:
            rate = Decimal(str(value))
        except (InvalidOperation, TypeError) as exc:
            raise ConfigError(f"FX_RATES[{code}] is not a number: {value!r}") from exc
        if rate <= 0:
            raise ConfigError(f"FX_RATES[{code}] must be positive, got {rate}")
        rates[code.upper()] = rate
    return rates
