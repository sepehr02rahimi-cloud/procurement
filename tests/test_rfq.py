"""RFQ assembly, reference tokens, and materials loading."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from procurement.models import Supplier
from procurement.rfq import (
    RFQError,
    build_rfq,
    find_rfq_id,
    html_body,
    load_materials,
    new_rfq_id,
    parse_reference,
    reference_for,
    subject_for,
    text_body,
)

from .conftest import NOW, material


def test_reference_round_trips():
    reference = reference_for("RFQ-20260302-AB12", "acme")
    assert reference == "[RFQ-20260302-AB12/ACME]"
    assert parse_reference(f"Re: quote {reference} thanks") == ("RFQ-20260302-AB12", "ACME")


def test_reference_survives_a_quoted_reply_chain():
    body = "See below.\n\n> Subject: RFQ [RFQ-20260302-AB12/BUILD_CO-1] - 2 lines"
    assert parse_reference(body) == ("RFQ-20260302-AB12", "BUILD_CO-1")


def test_no_reference_returns_none():
    assert parse_reference("just a normal email") is None
    assert parse_reference("") is None


def test_find_bare_rfq_id_when_brackets_are_mangled():
    assert find_rfq_id("our quote for RFQ-20260302-AB12 attached") == "RFQ-20260302-AB12"
    assert find_rfq_id("nothing here") is None


def test_new_rfq_id_is_dated_and_unique():
    first = new_rfq_id(NOW)
    assert first.startswith("RFQ-20260302-")
    assert parse_reference(f"[{first}/X]") is not None
    assert len({new_rfq_id(NOW) for _ in range(50)}) > 1


def test_lead_time_derives_the_required_by_date(items):
    rfq = build_rfq(items, "Site A", lead_time_days=14, now=NOW)
    assert rfq.required_by == (NOW + timedelta(days=14)).date()


def test_required_by_derives_the_lead_time(items):
    rfq = build_rfq(items, "Site A", required_by=date(2026, 3, 20), now=NOW)
    assert rfq.lead_time_days == 18


def test_a_past_required_by_date_is_rejected(items):
    with pytest.raises(RFQError, match="in the past"):
        build_rfq(items, "Site A", required_by=date(2026, 1, 1), now=NOW)


def test_response_deadline_follows_the_window(items):
    rfq = build_rfq(items, "Site A", lead_time_days=10, response_window_hours=24, now=NOW)
    assert rfq.response_deadline == NOW + timedelta(hours=24)


def test_an_empty_materials_list_is_rejected():
    with pytest.raises(ValueError):
        build_rfq([], "Site A", lead_time_days=10, now=NOW)


def test_lead_time_text_covers_each_combination(items):
    both = build_rfq(items, "S", required_by=date(2026, 3, 20), now=NOW)
    assert "2026-03-20" in both.lead_time_text() and "18 days" in both.lead_time_text()

    neither = build_rfq(items, "S", now=NOW)
    assert neither.lead_time_text() == "as soon as available"


def test_load_materials_from_csv(tmp_path):
    path = tmp_path / "materials.csv"
    path.write_text(
        "name,quantity,unit,sku,spec\n"
        "Portland cement 42.5N,200,bag,CEM-425,EN 197-1\n"
        "Rebar 12mm,5,tonne,,B500B\n"
        "\n",
        encoding="utf-8",
    )
    items = load_materials(path)

    assert len(items) == 2
    assert items[0].quantity == Decimal("200")
    assert items[0].sku == "CEM-425"
    assert items[1].sku is None


def test_load_materials_from_json(tmp_path):
    path = tmp_path / "materials.json"
    path.write_text(
        json.dumps({"items": [{"name": "Sand", "quantity": 12, "unit": "m3"}]}),
        encoding="utf-8",
    )
    items = load_materials(path)
    assert items[0].name == "Sand" and items[0].quantity == Decimal("12")


def test_load_materials_rejects_a_bad_quantity(tmp_path):
    path = tmp_path / "materials.csv"
    path.write_text("name,quantity,unit\nSand,lots,m3\n", encoding="utf-8")
    with pytest.raises(RFQError, match="non-numeric quantity"):
        load_materials(path)


def test_load_materials_rejects_a_zero_quantity(tmp_path):
    path = tmp_path / "materials.csv"
    path.write_text("name,quantity,unit\nSand,0,m3\n", encoding="utf-8")
    with pytest.raises(RFQError, match="greater than zero"):
        load_materials(path)


def test_load_materials_rejects_a_missing_file(tmp_path):
    with pytest.raises(RFQError, match="not found"):
        load_materials(tmp_path / "nope.csv")


def test_email_bodies_carry_the_reference_quantities_and_lead_time(rfq):
    supplier = Supplier(code="ACME", name="Acme", email="a@b.example", contact_name="Dana")

    subject = subject_for(rfq, supplier)
    text = text_body(rfq, supplier, "BuildCorp", "Sam")
    html = html_body(rfq, supplier, "BuildCorp", "Sam")

    for rendered in (subject, text, html):
        assert "[RFQ-20260302-AB12/ACME]" in rendered
    assert "Dana" in text and "Dana" in html
    assert "200 bag" in text
    assert "Rebar 12mm" in text and "Rebar 12mm" in html
    assert "2026-03-20" in text and "2026-03-20" in html
    assert "Plot 7, Riverside" in text


def test_html_body_escapes_supplier_and_site_text(items):
    supplier = Supplier(code="X", name="<script>", email="a@b.example")
    rfq = build_rfq(items, "Site <b>7</b>", lead_time_days=5, now=NOW)
    html = html_body(rfq, supplier, "Corp & Co", "Sam")

    assert "<script>" not in html
    assert "Corp &amp; Co" in html
