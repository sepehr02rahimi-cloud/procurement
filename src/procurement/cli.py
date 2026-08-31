"""Command line interface."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from datetime import date, datetime
from decimal import Decimal

from .agent import ProcurementAgent
from .comparison import compare
from .config import Config, ConfigError
from .mailer import MailError
from .rfq import RFQError, load_materials, rfq_summary
from .scheduler import Scheduler
from .storage import Store
from .suppliers import SupplierError, active_suppliers, load_suppliers, write_example
from .telegram import TelegramError, format_comparison


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="procurement",
        description="Procurement manager agent for construction materials.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--env-file", help="path to a .env file", default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="compose everything but send no email and no Telegram message",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    send = sub.add_parser("send-rfq", help="email an RFQ to every supplier on file")
    send.add_argument("materials", help="materials list (.csv or .json)")
    send.add_argument("--site", required=True, help="delivery site or address")
    send.add_argument("--required-by", type=_parse_date, help="date materials must be on site")
    send.add_argument("--lead-time-days", type=int, help="acceptable lead time in days")
    send.add_argument(
        "--category",
        action="append",
        dest="categories",
        help="only suppliers serving this category (repeatable)",
    )
    send.add_argument("--notes", help="free-text note appended to the RFQ")

    poll = sub.add_parser("poll", help="read supplier replies once and notify if ready")
    poll.add_argument("--limit", type=int, default=50, help="max messages per cycle")

    run = sub.add_parser("run", help="poll continuously (the unattended service)")
    run.add_argument("--interval", type=int, help="seconds between cycles")
    run.add_argument("--max-cycles", type=int, help="stop after this many cycles")

    status = sub.add_parser("status", help="show RFQs and their quotes")
    status.add_argument("rfq_id", nargs="?", help="a single RFQ to detail")

    notify = sub.add_parser("notify", help="send the decision brief for one RFQ now")
    notify.add_argument("rfq_id")
    notify.add_argument(
        "--force", action="store_true", help="send even if not ready or already sent"
    )

    sup = sub.add_parser("suppliers", help="inspect the supplier list")
    sup.add_argument("--init", action="store_true", help="write a starter CSV and exit")

    return parser


def _load(args: argparse.Namespace) -> tuple[Config, Store]:
    config = Config.from_env(args.env_file)
    if args.dry_run:
        config = dataclasses.replace(config, dry_run=True)
    return config, Store(config.database_path)


def cmd_send_rfq(args: argparse.Namespace) -> int:
    config, store = _load(args)
    try:
        items = load_materials(args.materials)
        agent = ProcurementAgent(config, store)
        report = agent.send_rfq(
            items=items,
            delivery_site=args.site,
            required_by=args.required_by,
            lead_time_days=args.lead_time_days,
            categories=args.categories,
            notes=args.notes,
        )
    finally:
        store.close()

    print(f"RFQ {report.rfq.id} - {len(items)} line(s)")
    print(f"  sent to {len(report.sent)} supplier(s): {', '.join(report.sent) or '-'}")
    if report.rfq.response_deadline:
        print(f"  replies due by {report.rfq.response_deadline.strftime('%Y-%m-%d %H:%M UTC')}")
    for code, error in report.failed:
        print(f"  FAILED {code}: {error}", file=sys.stderr)
    return 1 if not report.sent else 0


def cmd_poll(args: argparse.Namespace) -> int:
    config, store = _load(args)
    try:
        report = ProcurementAgent(config, store).poll_once(limit=args.limit)
    finally:
        store.close()

    print(f"Examined {report.examined} message(s), recorded {report.quotes_recorded} quote(s)")
    for line in report.unmatched:
        print(f"  unmatched: {line}")
    for line in report.errors:
        print(f"  error: {line}", file=sys.stderr)
    for rfq_id in report.notified:
        print(f"  notified: {rfq_id}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config, store = _load(args)
    try:
        scheduler = Scheduler(
            ProcurementAgent(config, store),
            interval_seconds=args.interval or config.poll_interval_seconds,
        )
        scheduler.install_signal_handlers()
        scheduler.run(max_cycles=args.max_cycles)
    finally:
        store.close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config, store = _load(args)
    try:
        if args.rfq_id:
            rfq = store.get_rfq(args.rfq_id)
            if rfq is None:
                print(f"No such RFQ: {args.rfq_id}", file=sys.stderr)
                return 1
            summary = rfq_summary(rfq)
            print(f"{rfq.id}  status={summary['status']}  site={summary['delivery_site']}")
            print(f"  required: {rfq.lead_time_text()}")
            for row in store.sends_for(rfq.id):
                state = "sent" if row["sent_at"] else f"FAILED ({row['error']})"
                print(f"  -> {row['supplier_code']:<12} {row['supplier_email']:<32} {state}")
            comparison = compare(
                rfq, store.quotes_for(rfq.id), config.base_currency, config.fx_rates
            )
            print()
            print(format_comparison(comparison))
        else:
            rfqs = store.all_rfqs()
            if not rfqs:
                print("No RFQs yet. Start one with: procurement send-rfq <materials.csv> --site ...")
                return 0
            for rfq in rfqs:
                quotes = store.quotes_for(rfq.id)
                sends = store.sends_for(rfq.id)
                print(
                    f"{rfq.id}  {rfq.status:<8} {len(rfq.items)} line(s)  "
                    f"{len(quotes)}/{len(sends)} replied  site={rfq.delivery_site}"
                )
    finally:
        store.close()
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    config, store = _load(args)
    try:
        agent = ProcurementAgent(config, store)
        sent = agent.evaluate_and_notify(args.rfq_id, force=args.force)
    finally:
        store.close()
    if sent:
        print(f"Decision brief sent for {args.rfq_id}")
        return 0
    print(
        f"Nothing sent for {args.rfq_id} - it is not ready, or the brief already went out. "
        "Use --force to send anyway.",
        file=sys.stderr,
    )
    return 1


def cmd_suppliers(args: argparse.Namespace) -> int:
    if args.init:
        config = Config.from_env(args.env_file)
        write_example(config.suppliers_path)
        print(f"Wrote a starter supplier list to {config.suppliers_path}")
        return 0
    config = Config.from_env(args.env_file)
    suppliers = load_suppliers(config.suppliers_path)
    for supplier in suppliers:
        state = "active" if supplier.active else "inactive"
        categories = ";".join(supplier.categories) or "-"
        print(f"{supplier.code:<12} {supplier.email:<34} {state:<9} {categories}")
    print(f"\n{len(active_suppliers(suppliers))} active of {len(suppliers)} on file")
    return 0


COMMANDS = {
    "send-rfq": cmd_send_rfq,
    "poll": cmd_poll,
    "run": cmd_run,
    "status": cmd_status,
    "notify": cmd_notify,
    "suppliers": cmd_suppliers,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.verbose)
    try:
        return COMMANDS[args.command](args)
    except (ConfigError, SupplierError, RFQError, MailError, TelegramError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
