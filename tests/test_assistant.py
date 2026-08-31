"""The assistant end to end, with search and mail faked."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook

from procurement.assistant import ProcurementAssistant, new_run_id
from procurement.catalog import CatalogError
from procurement.mailer import MailError
from procurement.models import Supplier
from procurement.storage import Store

from .conftest import NOW, catalog_item, material
from .test_agent import FakeMailer, config  # noqa: F401 - `config` is a fixture

CEMENT = "Portland cement 42.5N"
REBAR = "Rebar 12mm"


@pytest.fixture
def two_items():
    return [material(CEMENT, "200", "bag"), material(REBAR, "5", "tonne")]


@pytest.fixture
def suppliers_with_sites() -> list[Supplier]:
    return [
        Supplier(
            code="ACME",
            name="Acme Supplies",
            email="a@acme.example",
            website="https://acme.example",
        ),
        Supplier(
            code="BUILDCO",
            name="BuildCo",
            email="b@buildco.example",
            website="https://buildco.example",
            categories=["concrete"],
        ),
    ]


class FakeSearcher:
    """Returns canned matches per supplier, or raises for that supplier."""

    def __init__(self, by_supplier: dict, errors: dict | None = None):
        self.by_supplier = by_supplier
        self.errors = errors or {}
        self.searched: list[str] = []

    def search_supplier(self, supplier, items):
        self.searched.append(supplier.code)
        if supplier.code in self.errors:
            raise CatalogError(self.errors[supplier.code])
        return self.by_supplier.get(supplier.code, [])


@pytest.fixture
def store(config):  # noqa: F811
    with Store(config.database_path) as store:
        yield store


def make_assistant(config, store, searcher, mailer=None):  # noqa: F811
    return ProcurementAssistant(
        config, store, mailer=mailer or FakeMailer(), searcher=searcher
    )


def both_suppliers():
    return {
        "ACME": [
            catalog_item("ACME", CEMENT, price="5.00", in_stock=True),
            catalog_item("ACME", REBAR, price="1200", in_stock=False),
        ],
        "BUILDCO": [
            catalog_item("BUILDCO", CEMENT, price="4.50", in_stock=True),
            catalog_item("BUILDCO", REBAR, found=False),
        ],
    }


# -- run ids ---------------------------------------------------------------


def test_run_ids_are_dated_and_unique():
    assert new_run_id(NOW).startswith("CAT-20260302-")
    assert len({new_run_id(NOW) for _ in range(50)}) > 1


# -- search ----------------------------------------------------------------


def test_search_visits_every_supplier_with_a_website(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    searcher = FakeSearcher(both_suppliers())
    report = make_assistant(config, store, searcher).search(
        two_items, suppliers=suppliers_with_sites
    )

    assert searcher.searched == ["ACME", "BUILDCO"]
    assert report.run.supplier_codes == ["ACME", "BUILDCO"]
    assert len(report.run.matches) == 4


def test_a_supplier_without_a_website_is_skipped_not_searched(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    suppliers_with_sites[1].website = None
    searcher = FakeSearcher(both_suppliers())
    report = make_assistant(config, store, searcher).search(
        two_items, suppliers=suppliers_with_sites
    )

    assert searcher.searched == ["ACME"]
    assert report.skipped == [("BUILDCO", "no website on file")]
    assert "BUILDCO (no website on file)" in report.run.unreachable


def test_one_unreachable_site_does_not_stop_the_others(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    searcher = FakeSearcher(both_suppliers(), errors={"ACME": "site returned 403"})
    report = make_assistant(config, store, searcher).search(
        two_items, suppliers=suppliers_with_sites
    )

    assert report.searched == ["BUILDCO"]
    assert report.skipped[0][0] == "ACME"
    assert any("403" in entry for entry in report.run.unreachable)


def test_the_category_filter_narrows_which_sites_are_searched(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    suppliers_with_sites[0].categories = ["timber"]
    searcher = FakeSearcher(both_suppliers())
    make_assistant(config, store, searcher).search(
        two_items, categories=["concrete"], suppliers=suppliers_with_sites
    )
    assert searcher.searched == ["BUILDCO"]


def test_the_run_is_persisted_and_reloadable(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    report = make_assistant(config, store, FakeSearcher(both_suppliers())).search(
        two_items, suppliers=suppliers_with_sites
    )
    loaded = store.get_catalog_run(report.run.id)

    assert loaded is not None
    assert len(loaded.matches) == 4
    assert loaded.matches[0].price_per_requested_unit is not None
    assert [item.name for item in loaded.items] == [CEMENT, REBAR]


def test_no_supplier_matching_the_filter_is_an_error(
    config, store, two_items, suppliers_with_sites  # noqa: F811
):
    for supplier in suppliers_with_sites:
        supplier.active = False
    with pytest.raises(ValueError, match="No active supplier"):
        make_assistant(config, store, FakeSearcher({})).search(
            two_items, suppliers=suppliers_with_sites
        )


# -- workbook and email ----------------------------------------------------


def test_run_quote_builds_a_workbook_and_emails_it(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    mailer = FakeMailer()
    assistant = make_assistant(config, store, FakeSearcher(both_suppliers()), mailer)

    report = assistant.run_quote(
        two_items,
        to_email="me@corp.example",
        output_dir=tmp_path,
        suppliers=suppliers_with_sites,
    )

    assert report.workbook_path.is_file()
    assert report.workbook_path.name.endswith("-supplier-quote.xlsx")
    assert report.emailed_to == "me@corp.example"

    sent = mailer.sent[0]
    assert sent["To"] == "me@corp.example"
    assert report.run.id in sent["Subject"]
    assert [report.workbook_path] == sent["attachments"]

    book = load_workbook(report.workbook_path)
    assert book.sheetnames == ["Cheapest per item", "Supplier coverage", "All matches"]


def test_the_email_body_carries_the_headline_numbers(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    mailer = FakeMailer()
    assistant = make_assistant(config, store, FakeSearcher(both_suppliers()), mailer)
    assistant.run_quote(
        two_items, to_email="me@corp.example", output_dir=tmp_path,
        suppliers=suppliers_with_sites,
    )
    body = mailer.sent[0]["text"]

    # 200 x 4.50 (BUILDCO) + 5 x 1200 (ACME)
    assert "USD 6,900.00" in body
    assert "Cheapest single supplier for the whole list: ACME Ltd at USD 7,000.00" in body
    assert "listed website prices, not negotiated quotes" in body


def test_the_body_says_when_no_supplier_covers_the_whole_list(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    partial = {
        "ACME": [
            catalog_item("ACME", CEMENT, price="5.00"),
            catalog_item("ACME", REBAR, found=False),
        ],
        "BUILDCO": [
            catalog_item("BUILDCO", CEMENT, found=False),
            catalog_item("BUILDCO", REBAR, price="1200"),
        ],
    }
    mailer = FakeMailer()
    make_assistant(config, store, FakeSearcher(partial), mailer).run_quote(
        two_items, to_email="me@corp.example", output_dir=tmp_path,
        suppliers=suppliers_with_sites,
    )

    assert "No single supplier lists every item" in mailer.sent[0]["text"]


def test_the_body_names_items_found_nowhere(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    nothing = {
        code: [
            catalog_item(code, CEMENT, price="5.00"),
            catalog_item(code, REBAR, found=False),
        ]
        for code in ("ACME", "BUILDCO")
    }
    mailer = FakeMailer()
    make_assistant(config, store, FakeSearcher(nothing), mailer).run_quote(
        two_items, to_email="me@corp.example", output_dir=tmp_path,
        suppliers=suppliers_with_sites,
    )

    assert f"Not found anywhere (1): {REBAR}" in mailer.sent[0]["text"]


def test_no_email_still_builds_the_workbook(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    mailer = FakeMailer()
    report = make_assistant(config, store, FakeSearcher(both_suppliers()), mailer).run_quote(
        two_items, output_dir=tmp_path, suppliers=suppliers_with_sites, send=False
    )

    assert report.workbook_path.is_file()
    assert report.emailed_to is None
    assert mailer.sent == []


def test_a_run_that_reached_no_site_produces_no_workbook(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    searcher = FakeSearcher({}, errors={"ACME": "403", "BUILDCO": "timeout"})
    with pytest.raises(CatalogError, match="No supplier website could be searched"):
        make_assistant(config, store, searcher).run_quote(
            two_items, output_dir=tmp_path, suppliers=suppliers_with_sites
        )


def test_the_recipient_falls_back_to_the_configured_address(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    mailer = FakeMailer()
    report = make_assistant(config, store, FakeSearcher(both_suppliers()), mailer).run_quote(
        two_items, output_dir=tmp_path, suppliers=suppliers_with_sites
    )
    assert report.emailed_to == config.assistant_email_to


def test_no_recipient_anywhere_is_an_error(
    config, store, two_items, suppliers_with_sites, tmp_path  # noqa: F811
):
    import dataclasses

    config = dataclasses.replace(config, assistant_email_to=None)
    assistant = make_assistant(config, store, FakeSearcher(both_suppliers()))

    with pytest.raises(MailError, match="No recipient"):
        assistant.run_quote(
            two_items, output_dir=tmp_path, suppliers=suppliers_with_sites
        )
