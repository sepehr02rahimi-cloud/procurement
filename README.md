# Procurement Agent — Construction Materials

An agent that runs the quote cycle for construction materials end to end:

1. **Takes a materials list** (CSV or JSON: item, quantity, unit, spec).
2. **Emails an RFQ to every supplier on file** with the items, quantities, and
   the lead time / required-by date.
3. **Watches the mailbox** for replies, and reads each one with Claude —
   including PDF, XLSX, and CSV attachments — into structured prices and dates.
4. **Sends you a Telegram brief with two choices**: the cheapest quote, and the
   quote with the earliest delivery date.

Everything is stored in SQLite so the agent can be restarted at any point in a
cycle without losing state or double-counting a reply.

---

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env                       # fill in credentials
cp data/suppliers.example.csv data/suppliers.csv   # your suppliers
```

Check what the agent would do before letting it near real suppliers:

```bash
procurement --dry-run send-rfq data/materials.example.csv \
    --site "Plot 7, Riverside" --required-by 2026-09-25
```

Then, for real:

```bash
# 1. Send the RFQ
procurement send-rfq materials.csv --site "Plot 7, Riverside" --required-by 2026-09-25

# 2. Watch for quotes and notify when ready (runs until stopped)
procurement run
```

---

## Commands

| Command | What it does |
|---|---|
| `send-rfq <materials> --site ...` | Creates an RFQ and emails it to every active supplier |
| `poll` | Reads unseen replies once, records quotes, notifies any ready RFQ |
| `run` | The unattended service — `poll` on a loop with backoff |
| `status [RFQ-ID]` | Lists RFQs, or shows one RFQ's sends, quotes, and current brief |
| `notify <RFQ-ID> [--force]` | Sends the decision brief for one RFQ now |
| `suppliers [--init]` | Lists suppliers, or writes a starter CSV |

Global flags: `--dry-run` (compose everything, send nothing), `--verbose`,
`--env-file PATH`.

### `send-rfq` options

- `--site` *(required)* — delivery site or address.
- `--required-by YYYY-MM-DD` — the date materials must be on site.
- `--lead-time-days N` — acceptable lead time instead of a date.
  Give either one and the other is derived; give both and both are stated.
- `--category CAT` — repeatable; only mail suppliers serving that category.
  A supplier with no categories listed is treated as a generalist and always
  included.
- `--notes "..."` — free text appended to the RFQ.

---

## Input files

**Suppliers** (`data/suppliers.csv`) — `code`, `name`, `email` are required;
`contact_name`, `categories` (semicolon-separated), `currency`, `active` are
optional:

```csv
code,name,email,contact_name,categories,currency,active
ACME,Acme Building Supplies,sales@acme.example,Dana Reed,concrete;cement,USD,true
```

**Materials** (CSV or JSON) — `name`, `quantity`, `unit` required; `sku`,
`spec`, `notes` optional:

```csv
name,quantity,unit,sku,spec,notes
Portland cement 42.5N,200,bag,CEM-425,EN 197-1 CEM I 42.5N - 25kg bags,Palletised
Rebar 12mm,5,tonne,RB-12,BS 4449 B500B - 12m lengths,
```

---

## How replies get matched to suppliers

Each supplier's RFQ carries a unique token — `[RFQ-20260302-AB12/ACME]` — in the
subject and body. Incoming mail is matched in this order:

1. **Reference token** anywhere in the subject, body, or an attachment.
2. **Threading headers** (`In-Reply-To` / `References`) against the sent RFQ.
3. **A bare RFQ id plus a known sender address.**
4. **A sender with exactly one open RFQ.**

If none of these fit, the message is left alone and reported as unmatched rather
than guessed at — a reply from an address with two open RFQs is never assigned to
one of them arbitrarily.

---

## How the two choices are picked

- A supplier's **newest quote supersedes** their earlier ones.
- Quotes that **cover every requested line** are compared on their own; partial
  quotes are only used when nobody quoted the full list, and the brief says so.
- **Cheapest** — lowest total in the base currency. Ties break on the earlier
  delivery date.
- **Earliest** — earliest delivery date. Ties break on the lower price.
- A quote with **no stated total** falls back to subtotal + tax + delivery, then
  to the sum of its line totals; quantity × unit price fills in a missing line
  total.
- A quote with **no delivery date** uses `received date + quoted lead time`.
- **Currency** — a quote in a currency with no rate in `FX_RATES` is set aside
  and reported, never silently converted. A quote with no stated currency is
  assumed to be in the base currency and flagged as such.
- Declined quotes and quotes with nothing priced are set aside with the reason.

Every derived figure is labelled in the Telegram brief, so you can see which
numbers the supplier stated and which the agent worked out.

### When the brief is sent

An RFQ is decided once **every supplier has replied**, or once the
**response deadline passes** (`RESPONSE_WINDOW_HOURS`, default 48) with at
least one priced quote. The brief goes out once per RFQ; `notify --force`
overrides both the readiness check and the once-only rule.

---

## Running unattended

```bash
docker compose up -d --build
docker compose logs -f
```

`docker-compose.yml` mounts `./data` at `/data` for the SQLite database and the
supplier list, and reads credentials from `.env`. The container runs
`procurement run`, polling every `POLL_INTERVAL_SECONDS` (default 300) and
backing off exponentially — up to an hour — while the mailbox is unreachable.

Send RFQs into the running service with:

```bash
docker compose exec agent python -m procurement send-rfq /data/materials.csv \
    --site "Plot 7" --required-by 2026-09-25
```

---

## Configuration

All settings come from the environment or a `.env` file — see `.env.example`
for the annotated list. The essentials:

| Variable | Purpose |
|---|---|
| `SMTP_HOST` / `SMTP_USERNAME` / `SMTP_PASSWORD` | Sending RFQs. Gmail and Workspace need an **App Password**. |
| `IMAP_HOST` (+ optional `IMAP_USERNAME` / `IMAP_PASSWORD`) | Reading quotes; defaults to the SMTP credentials. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | From `@BotFather`; get the chat id from `getUpdates` after messaging your bot. |
| `ANTHROPIC_API_KEY` | Quote extraction. |
| `BASE_CURRENCY` / `FX_RATES` | Comparison currency, e.g. `FX_RATES={"EUR": 1.08}` — one EUR is 1.08 USD. |
| `RESPONSE_WINDOW_HOURS` | How long suppliers get before the agent decides on what it has. |
| `DRY_RUN` | Compose everything, send nothing. |

---

## Quote extraction

Replies are read by `claude-opus-5` via `client.messages.parse()` against a
strict Pydantic schema, with adaptive thinking and configurable effort
(`ANTHROPIC_EFFORT`, default `medium`). The prompt gives Claude the requested
items so it can map each priced line back to an RFQ line, and it is instructed
to report only figures the supplier actually states — never to estimate a price
or invent a total the supplier did not give. Anything ambiguous lands in
`extraction_notes` and drops `confidence`; a quote under 0.6 confidence is
flagged in the brief for a human read.

Attachments are converted to text before extraction: PDF via `pypdf` (first 20
pages), XLSX via `openpyxl`, and CSV/TXT directly.

**Costs.** One API call per supplier reply. At Opus 5 rates and a typical quote
email, that is a fraction of a cent per reply — but it is a real API call, so a
mailbox receiving unrelated mail costs more than one receiving only quotes.
Narrow `IMAP_FOLDER` to a filtered folder if that matters.

**Failure handling.** If extraction fails (API error, or Claude declines the
content), the message is left **unread** so the next poll retries it, and the
error is reported in the poll output rather than silently dropped.

---

## Development

```bash
pip install -e ".[dev]"
pytest
```

145 tests cover the comparison rules, reply matching, RFQ composition, storage
round-trips, email and attachment parsing, config validation, and the scheduler's
backoff. Network, mail, and model calls are faked — the suite makes no API calls
and needs no credentials.

---

## Limitations worth knowing

- **The agent does not place orders.** It surfaces two choices; buying is yours.
- **One mailbox, one process.** The poller is single-process; running two against
  the same mailbox will race on the `\Seen` flag.
- **Attachment coverage** is PDF/XLSX/CSV/TXT. Scanned-image PDFs and `.doc`
  files extract nothing, and the reply body alone is used.
- **FX rates are static**, read from `FX_RATES` at startup. There is no live rate
  feed; a stale rate silently produces a stale comparison.
- **Docker image build is unverified** — no Docker daemon was available where
  this was written. The Compose file and Dockerfile are written to the standard
  patterns but have not been run.
