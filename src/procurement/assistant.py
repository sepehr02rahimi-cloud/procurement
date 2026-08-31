"""The procurement assistant: search supplier sites, build a quote, email it."""

from __future__ import annotations

import html as html_escape
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from .catalog import CatalogError, CatalogSearcher
from .config import Config
from .mailer import MailError, Mailer
from .models import CatalogItem, CatalogRun, MaterialRequest, Supplier, utcnow
from .sourcing import cheapest_per_item, sourced_total, supplier_baskets
from .storage import Store
from .suppliers import active_suppliers, load_suppliers
from .workbook import build_workbook

log = logging.getLogger(__name__)


def new_run_id(now: datetime | None = None) -> str:
    now = now or utcnow()
    token = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    return f"CAT-{now.strftime('%Y%m%d')}-{token}"


@dataclass
class AssistantReport:
    run: CatalogRun
    workbook_path: Optional[Path] = None
    emailed_to: Optional[str] = None
    searched: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


class ProcurementAssistant:
    """Prices a materials list off supplier websites and mails the workbook out."""

    def __init__(
        self,
        config: Config,
        store: Optional[Store] = None,
        mailer: Optional[Mailer] = None,
        searcher: Optional[CatalogSearcher] = None,
    ):
        self.config = config
        self.store = store
        self.mailer = mailer or Mailer(config.smtp, dry_run=config.dry_run)
        self._searcher = searcher

    @property
    def searcher(self) -> CatalogSearcher:
        """Built on first use, so a re-send needs no Anthropic credentials."""
        if self._searcher is None:
            self._searcher = CatalogSearcher(
                model=self.config.anthropic_model,
                effort=self.config.anthropic_effort,
                max_tokens=self.config.anthropic_max_tokens,
                max_searches=self.config.catalog_max_searches,
                max_fetches=self.config.catalog_max_fetches,
            )
        return self._searcher

    # -- step 1: search --------------------------------------------------

    def search(
        self,
        items: list[MaterialRequest],
        categories: list[str] | None = None,
        suppliers: list[Supplier] | None = None,
    ) -> AssistantReport:
        """Search each supplier's website for every item on the list."""
        if suppliers is None:
            suppliers = load_suppliers(self.config.suppliers_path)
        candidates = active_suppliers(suppliers, categories)
        if not candidates:
            raise ValueError(
                "No active supplier matches this request"
                + (f" for categories {categories}" if categories else "")
            )

        run = CatalogRun(id=new_run_id(), created_at=utcnow(), items=items)
        report = AssistantReport(run=run)

        for supplier in candidates:
            if supplier.domain() is None:
                log.info("Skipping %s - no website on file", supplier.code)
                report.skipped.append((supplier.code, "no website on file"))
                run.unreachable.append(f"{supplier.code} (no website on file)")
                continue

            try:
                matches = self.searcher.search_supplier(supplier, items)
            except CatalogError as exc:
                log.warning("Could not search %s: %s", supplier.code, exc)
                report.skipped.append((supplier.code, str(exc)))
                run.unreachable.append(f"{supplier.code} ({exc})")
                continue

            run.supplier_codes.append(supplier.code)
            run.matches.extend(matches)
            report.searched.append(supplier.code)
            log.info(
                "%s: %d of %d item(s) found",
                supplier.code,
                sum(1 for match in matches if match.found),
                len(items),
            )

        if self.store is not None:
            self.store.save_catalog_run(run)
        return report

    # -- step 2: workbook ------------------------------------------------

    def build(self, run: CatalogRun, output_dir: str | Path | None = None) -> Path:
        directory = Path(output_dir or self.config.catalog_output_dir)
        path = directory / f"{run.id}-supplier-quote.xlsx"
        return build_workbook(
            run,
            path,
            base_currency=self.config.base_currency,
            fx_rates=self.config.fx_rates,
        )

    # -- step 3: email ---------------------------------------------------

    def email(self, run: CatalogRun, path: Path, to_email: str | None = None) -> str:
        """Mail the workbook, with the headline numbers in the message body."""
        recipient = to_email or self.config.assistant_email_to
        if not recipient:
            raise MailError(
                "No recipient for the quote workbook - set ASSISTANT_EMAIL_TO "
                "or pass --to"
            )

        subject = (
            f"Supplier quote {run.id} - {len(run.items)} item(s) across "
            f"{len(run.supplier_codes)} supplier(s)"
        )
        text, html = self._summary(run)
        message = self.mailer.build_message(
            to_email=recipient,
            to_name=None,
            subject=subject,
            text=text,
            html=html,
            attachments=[path],
        )
        self.mailer.send(message)
        log.info("Emailed %s to %s", path.name, recipient)
        return recipient

    def _summary(self, run: CatalogRun) -> tuple[str, str]:
        currency = self.config.base_currency
        choices = cheapest_per_item(run, currency, self.config.fx_rates)
        baskets = supplier_baskets(run, currency, self.config.fx_rates)
        total = sourced_total(choices)
        complete = [basket for basket in baskets if basket.complete]
        unsourced = [choice.item.name for choice in choices if not choice.sourced]

        lines = [
            f"Supplier quote {run.id}",
            f"{len(run.items)} item(s) searched across {len(run.supplier_codes)} "
            f"supplier website(s) on {run.created_at.strftime('%Y-%m-%d %H:%M UTC')}.",
            "",
            "Sheet 1 - Cheapest per item: the lowest listed price for each item, "
            "with its stock status.",
            "Sheet 2 - Supplier coverage: every supplier ranked by how much of the "
            "list they can fill.",
            "Sheet 3 - All matches: the product pages behind those numbers.",
            "",
        ]
        if total is not None:
            lines.append(f"Buying each item at its cheapest source: {currency} {total:,.2f}")
        if complete:
            best = complete[0]
            basket = (
                f"{currency} {best.basket_total:,.2f}"
                if best.basket_total is not None
                else "no comparable total"
            )
            lines.append(
                f"Cheapest single supplier for the whole list: "
                f"{best.supplier_name} at {basket}"
            )
        else:
            lines.append(
                "No single supplier lists every item; sheet 2 ranks them by coverage."
            )
        if unsourced:
            lines.append(
                f"Not found anywhere ({len(unsourced)}): " + ", ".join(unsourced)
            )
        if run.unreachable:
            lines.append("Sites not searched: " + ", ".join(run.unreachable))
        lines += [
            "",
            "These are listed website prices, not negotiated quotes - confirm "
            "before ordering.",
            "",
            self.config.buyer_name,
            self.config.company_name,
        ]

        text = "\n".join(lines)
        body = "".join(
            f"<p>{html_escape.escape(line)}</p>" if line else "" for line in lines
        )
        html = (
            '<html><body style="font-family:Arial,Helvetica,sans-serif;'
            f'font-size:14px;color:#222">{body}</body></html>'
        )
        return text, html

    # -- all three -------------------------------------------------------

    def run_quote(
        self,
        items: list[MaterialRequest],
        categories: list[str] | None = None,
        to_email: str | None = None,
        output_dir: str | Path | None = None,
        suppliers: list[Supplier] | None = None,
        send: bool = True,
    ) -> AssistantReport:
        """Search, build the workbook, and email it."""
        report = self.search(items, categories=categories, suppliers=suppliers)
        if not report.run.supplier_codes:
            raise CatalogError(
                "No supplier website could be searched - nothing to put in a quote"
            )

        report.workbook_path = self.build(report.run, output_dir)
        if send:
            report.emailed_to = self.email(report.run, report.workbook_path, to_email)
        return report
