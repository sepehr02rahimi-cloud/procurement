"""Supplier list on file, backed by a CSV."""

from __future__ import annotations

import csv
from pathlib import Path

from .models import Supplier

FIELDNAMES = [
    "code",
    "name",
    "email",
    "contact_name",
    "categories",
    "currency",
    "website",
    "active",
]

TRUTHY = {"1", "true", "yes", "y", "on"}


class SupplierError(RuntimeError):
    """Raised when the supplier file is missing or malformed."""


def load_suppliers(path: str | Path) -> list[Supplier]:
    """Read suppliers from a CSV with a header row.

    Columns: code, name, email, contact_name, categories, currency, website,
    active.
    ``categories`` is a semicolon-separated list; ``active`` accepts 1/true/yes.
    """
    path = Path(path)
    if not path.exists():
        raise SupplierError(f"Supplier file not found: {path}")

    suppliers: list[Supplier] = []
    seen: set[str] = set()
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise SupplierError(f"Supplier file has no header row: {path}")
        missing = {"code", "name", "email"} - {
            (name or "").strip().lower() for name in reader.fieldnames
        }
        if missing:
            raise SupplierError(
                f"Supplier file {path} is missing required column(s): {', '.join(sorted(missing))}"
            )
        for lineno, row in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            if not row.get("code") and not row.get("email"):
                continue  # blank line
            active_raw = row.get("active", "")
            try:
                supplier = Supplier(
                    code=row["code"],
                    name=row.get("name") or row["code"],
                    email=row["email"],
                    contact_name=row.get("contact_name") or None,
                    categories=[
                        part.strip()
                        for part in (row.get("categories") or "").split(";")
                        if part.strip()
                    ],
                    currency=row.get("currency") or None,
                    website=row.get("website") or None,
                    active=(active_raw.lower() in TRUTHY) if active_raw else True,
                )
            except (KeyError, ValueError) as exc:
                raise SupplierError(f"{path}:{lineno}: {exc}") from exc
            if supplier.code in seen:
                raise SupplierError(f"{path}:{lineno}: duplicate supplier code {supplier.code}")
            seen.add(supplier.code)
            suppliers.append(supplier)

    if not suppliers:
        raise SupplierError(f"No suppliers found in {path}")
    return suppliers


def active_suppliers(
    suppliers: list[Supplier], categories: list[str] | None = None
) -> list[Supplier]:
    """Active suppliers, optionally narrowed to those serving any given category.

    A supplier with no categories listed is treated as a generalist and always kept.
    """
    result = [supplier for supplier in suppliers if supplier.active]
    if not categories:
        return result
    wanted = {category.strip().lower() for category in categories if category.strip()}
    return [
        supplier
        for supplier in result
        if not supplier.categories
        or wanted & {category.lower() for category in supplier.categories}
    ]


def write_example(path: str | Path) -> None:
    """Write a starter supplier CSV."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerow(
            {
                "code": "ACME",
                "name": "Acme Building Supplies",
                "email": "sales@example.com",
                "contact_name": "Sales Desk",
                "categories": "concrete;aggregate",
                "currency": "USD",
                "website": "https://www.example.com",
                "active": "true",
            }
        )
