"""Supplier list loading and filtering."""

from __future__ import annotations

import pytest

from procurement.suppliers import (
    SupplierError,
    active_suppliers,
    load_suppliers,
    write_example,
)


def write(tmp_path, body: str):
    path = tmp_path / "suppliers.csv"
    path.write_text(body, encoding="utf-8")
    return path


def test_loads_a_supplier_csv(tmp_path):
    path = write(
        tmp_path,
        "code,name,email,contact_name,categories,currency,active\n"
        "ACME,Acme Supplies,sales@acme.example,Dana,concrete;steel,USD,true\n"
        "OLD,Old Co,old@old.example,,,,false\n",
    )
    suppliers = load_suppliers(path)

    assert [s.code for s in suppliers] == ["ACME", "OLD"]
    assert suppliers[0].categories == ["concrete", "steel"]
    assert suppliers[0].currency == "USD"
    assert suppliers[1].active is False


def test_active_defaults_to_true_when_the_column_is_blank(tmp_path):
    path = write(tmp_path, "code,name,email,active\nACME,Acme,a@b.example,\n")
    assert load_suppliers(path)[0].active is True


def test_codes_are_upper_cased(tmp_path):
    path = write(tmp_path, "code,name,email\nacme-1,Acme,a@b.example\n")
    assert load_suppliers(path)[0].code == "ACME-1"


def test_a_missing_required_column_is_reported(tmp_path):
    path = write(tmp_path, "code,name\nACME,Acme\n")
    with pytest.raises(SupplierError, match="missing required column"):
        load_suppliers(path)


def test_a_bad_email_names_the_line(tmp_path):
    path = write(tmp_path, "code,name,email\nACME,Acme,not-an-email\n")
    with pytest.raises(SupplierError, match=r"suppliers\.csv:2"):
        load_suppliers(path)


def test_duplicate_codes_are_rejected(tmp_path):
    path = write(
        tmp_path,
        "code,name,email\nACME,Acme,a@b.example\nacme,Acme Two,c@d.example\n",
    )
    with pytest.raises(SupplierError, match="duplicate supplier code"):
        load_suppliers(path)


def test_an_empty_file_is_rejected(tmp_path):
    path = write(tmp_path, "code,name,email\n")
    with pytest.raises(SupplierError, match="No suppliers found"):
        load_suppliers(path)


def test_a_missing_file_is_reported(tmp_path):
    with pytest.raises(SupplierError, match="not found"):
        load_suppliers(tmp_path / "nope.csv")


def test_active_filter_drops_inactive_suppliers(suppliers):
    suppliers[0].active = False
    assert [s.code for s in active_suppliers(suppliers)] == ["BUILDCO"]


def test_category_filter_keeps_generalists(suppliers):
    # ACME lists no categories, so it is a generalist and always included.
    assert [s.code for s in active_suppliers(suppliers, ["concrete"])] == ["ACME", "BUILDCO"]
    assert [s.code for s in active_suppliers(suppliers, ["timber"])] == ["ACME"]


def test_category_filter_is_case_insensitive(suppliers):
    assert [s.code for s in active_suppliers(suppliers, ["CONCRETE"])] == ["ACME", "BUILDCO"]


def test_write_example_produces_a_loadable_file(tmp_path):
    path = tmp_path / "nested" / "suppliers.csv"
    write_example(path)
    assert load_suppliers(path)[0].code == "ACME"
