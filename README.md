# Procurement Agents — Construction Materials

Two agents that share one supplier list, one materials-list format, and one
SQLite store.

### The manager — `send-rfq` / `run`

Runs the quote cycle by email, end to end:

1. **Takes a materials list** (CSV or JSON: item, quantity, unit, spec).
2. **Emails an RFQ to every supplier on file** with the items, quantities, and
   the lead time / required-by date.
3. **Watches the mailbox** for replies, and reads each one with Claude —
   including PDF, XLSX, and CSV attachments — into structured prices and dates.
4. **Sends you a Telegram brief with two choices**: the cheapest quote, and the
   quote with the earliest delivery date.

### The assistant — `catalog-quote`

Prices the same list off supplier websites, without waiting for anyone to reply:

1. **Takes the same materials list.**
2. **Searches each supplier's own website** with Claude's server-side web
   search and fetch, pinned to that supplier's domain.
3. **Builds an Excel workbook** — cheapest source per item with stock status,
   then every supplier ranked by how much of the list they can fill.
4. **Emails you the workbook** with the headline numbers in the message body.

Use the assistant for a same-day price picture, and the manager when you need
real quotes with committed delivery dates. Everything is stored in SQLite so
either agent can be restarted mid-cycle without losing state or double-counting
a reply.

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

Or, for website prices now rather than quotes later:

```bash
procurement catalog-quote materials.csv --to you@corp.example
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
| `catalog-quote <materials>` | **Assistant** — searches supplier sites, builds the workbook, emails it |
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

### `catalog-quote` options

- `--to EMAIL` — who receives the workbook. Defaults to `ASSISTANT_EMAIL_TO`,
  then `MAIL_REPLY_TO`, then `MAIL_FROM_EMAIL`.
- `--category CAT` — repeatable; only search suppliers serving that category.
- `--output-dir DIR` — where to write the `.xlsx` (default `CATALOG_OUTPUT_DIR`).
- `--no-email` — build the workbook and stop, without sending it.

---

## Input files

**Suppliers** (`data/suppliers.csv`) — `code`, `name`, `email` are required;
`contact_name`, `categories` (semicolon-separated), `currency`, `website`, and
`active` are optional:

```csv
code,name,email,contact_name,categories,currency,website,active
ACME,Acme Building Supplies,sales@acme.example,Dana Reed,concrete;cement,USD,https://www.acme.example,true
```

`website` is what the assistant searches. A supplier without one still receives
RFQs from the manager; the assistant skips them and says so in the workbook.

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

## The assistant: how the workbook is built

### Searching a supplier's site

One pass per supplier, in two phases:

1. **Browse** — `client.messages.create` with the server-side `web_search` and
   `web_fetch` tools, `allowed_domains` pinned to that supplier's own hostname
   (subdomains included), capped by `CATALOG_MAX_SEARCHES` / `CATALOG_MAX_FETCHES`.
   Claude searches and opens product pages, and a `pause_turn` is resumed until
   the sweep finishes. The prompt forbids pricing an item from a marketplace,
   reseller, or comparison site.
2. **Structure** — `client.messages.parse` turns those browsing notes into a
   strict schema, one row per requested item, at `low` effort since no browsing
   is involved.

Splitting the two keeps the pinned-domain browse honest: the structuring step
can only reformat what the browse actually read, never add to it.

Findings are then aligned back to the requested list — an item Claude never
mentioned becomes an explicit not-found row, and a product for something nobody
asked for is dropped.

### The three sheets

**1. Cheapest per item** — one row per requested material: the cheapest supplier
that lists it, whether it's in stock, product code, pack size, unit price, line
total (quantity × unit price), the product URL, and how many other sources exist.
A ties on price goes to the supplier with stock, then to the surer match. The
sheet totals what the list costs buying each item at its cheapest source.

**2. Supplier coverage** — every supplier as a row, with a column per requested
item showing that supplier's line total. Ranked by how many items they cover,
then by basket total, so a supplier that can fill the whole list sorts to the
top. When none can, the ranking still shows who comes closest and exactly what
they'd miss.

**3. All matches** — every match as read, including the misses, with the product
URLs behind sheets 1 and 2. Check a price here before ordering against it.

### What the assistant will not do

- **It will not price an item it could not find.** A listing with no comparable
  price is shown as `listed, no price`, never estimated.
- **It will not convert a pack price to your unit on a guess.** Claude fills in
  a per-requested-unit price only when the page states enough to convert, and
  shows the working; otherwise the line carries no comparable price.
- **It will not silently convert currencies.** Same rule as the manager: no
  `FX_RATES` entry means the price is reported but excluded from comparison.
- **It will not treat a near match as the real thing.** Substitutions are
  reported with the difference noted, and a confidence under 0.6 is flagged in
  the notes column.

**Costs.** Two API calls per supplier, plus the web searches and page fetches
inside the first one — so a sweep of 8 suppliers is 16 calls, not 16 per item.
Narrow with `--category` when the list is specialised.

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

Send RFQs, or run a catalogue sweep, into the running service with:

```bash
docker compose exec agent python -m procurement send-rfq /data/materials.csv \
    --site "Plot 7" --required-by 2026-09-25

docker compose exec agent python -m procurement catalog-quote /data/materials.csv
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
| `ANTHROPIC_API_KEY` | Quote extraction and supplier-site search. |
| `ASSISTANT_EMAIL_TO` | Where `catalog-quote` sends the workbook. |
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

210 tests cover both agents: the comparison rules, reply matching, RFQ
composition, catalogue search and its `pause_turn` loop, the cheapest-per-item
and coverage logic, the generated workbook (verified by reading the `.xlsx`
back), storage round-trips, email and attachment parsing, config validation, and
the scheduler's backoff. Network, mail, and model calls are faked — the suite
makes no API calls and needs no credentials.

---

## Limitations worth knowing

- **Neither agent places orders.** They surface choices; buying is yours.
- **Website prices are not quotes.** The assistant reads public list prices —
  they exclude trade discounts, account pricing, and delivery to your site.
  The manager exists for the numbers you can actually order against.
- **The assistant can only find what is indexed and readable.** A supplier whose
  catalogue sits behind a login or renders entirely in JavaScript will come back
  sparse or empty; it is reported as unreachable rather than silently skipped.
- **One mailbox, one process.** The poller is single-process; running two against
  the same mailbox will race on the `\Seen` flag.
- **Attachment coverage** is PDF/XLSX/CSV/TXT. Scanned-image PDFs and `.doc`
  files extract nothing, and the reply body alone is used.
- **FX rates are static**, read from `FX_RATES` at startup. There is no live rate
  feed; a stale rate silently produces a stale comparison.
- **Docker image build is unverified** — no Docker daemon was available where
  this was written. The Compose file and Dockerfile are written to the standard
  patterns but have not been run.
