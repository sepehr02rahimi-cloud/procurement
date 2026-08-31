"""Configuration parsing."""

from __future__ import annotations

from decimal import Decimal

import pytest

from procurement.config import Config, ConfigError, parse_fx_rates

REQUIRED = {
    "SMTP_HOST": "smtp.example",
    "SMTP_USERNAME": "buyer@corp.example",
    "SMTP_PASSWORD": "secret",
    "IMAP_HOST": "imap.example",
    "TELEGRAM_BOT_TOKEN": "token",
    "TELEGRAM_CHAT_ID": "42",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for key in list(REQUIRED) + [
        "MAIL_FROM_EMAIL",
        "IMAP_USERNAME",
        "IMAP_PASSWORD",
        "FX_RATES",
        "BASE_CURRENCY",
        "ANTHROPIC_MODEL",
        "SMTP_PORT",
        "DRY_RUN",
    ]:
        monkeypatch.delenv(key, raising=False)
    for key, value in REQUIRED.items():
        monkeypatch.setenv(key, value)
    # Point python-dotenv at an empty file so a stray .env cannot leak in.
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    return empty


def test_defaults_are_sensible(env):
    config = Config.from_env(env)

    assert config.smtp.port == 587
    assert config.smtp.use_starttls is True
    assert config.smtp.from_email == "buyer@corp.example"
    assert config.imap.username == "buyer@corp.example"  # falls back to SMTP
    assert config.imap.password == "secret"
    assert config.anthropic_model == "claude-opus-5"
    assert config.base_currency == "USD"
    assert config.dry_run is False


def test_a_missing_required_variable_is_named(monkeypatch, env):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        Config.from_env(env)


def test_a_blank_value_counts_as_missing(monkeypatch, env):
    monkeypatch.setenv("SMTP_HOST", "   ")
    with pytest.raises(ConfigError, match="SMTP_HOST"):
        Config.from_env(env)


def test_a_non_numeric_port_is_rejected(monkeypatch, env):
    monkeypatch.setenv("SMTP_PORT", "not-a-port")
    with pytest.raises(ConfigError, match="SMTP_PORT must be an integer"):
        Config.from_env(env)


def test_dry_run_reads_as_a_boolean(monkeypatch, env):
    monkeypatch.setenv("DRY_RUN", "yes")
    assert Config.from_env(env).dry_run is True


def test_fx_rates_are_parsed_and_upper_cased(monkeypatch, env):
    monkeypatch.setenv("FX_RATES", '{"eur": 1.08, "GBP": "1.27"}')
    rates = Config.from_env(env).fx_rates

    assert rates == {"EUR": Decimal("1.08"), "GBP": Decimal("1.27")}


@pytest.mark.parametrize(
    "raw,match",
    [
        ("not json", "not valid JSON"),
        ("[1,2]", "must be a JSON object"),
        ('{"EUR": "abc"}', "is not a number"),
        ('{"EUR": -1}', "must be positive"),
    ],
)
def test_bad_fx_rates_are_rejected(raw, match):
    with pytest.raises(ConfigError, match=match):
        parse_fx_rates(raw)


def test_no_fx_rates_is_an_empty_map():
    assert parse_fx_rates(None) == {} and parse_fx_rates("") == {}
