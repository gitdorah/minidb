"""Tests for minidb.catalog (schemas, row encoding, catalog B+ Tree).

The catalog is itself a B+ Tree in the database file: key = table id,
value = encoded schema (name, root page id, columns). The pager header's
catalog_root points at it. These tests drive the Catalog directly through a
Pager; transactional behaviour (commit, rollback) is tested in test_txn.py.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from minidb.btree import I64_MAX, I64_MIN, MAX_ROW_BYTES, RowTooLargeError
from minidb.catalog import (
    Catalog,
    Column,
    InvalidRowError,
    InvalidSchemaError,
    TableExistsError,
    TableNotFoundError,
)
from minidb.pager import NO_PAGE, Pager

USERS = [Column("id", "INT", primary_key=True), Column("name", "TEXT"), Column("age", "INT")]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "catalog.db"


@pytest.fixture
def pager(db_path: Path):
    p = Pager(db_path)
    yield p
    p.close()


# ---------------------------------------------------------------------------
# Creating and finding tables
# ---------------------------------------------------------------------------


def test_empty_catalog(pager: Pager) -> None:
    catalog = Catalog(pager)
    assert catalog.tables() == []
    with pytest.raises(TableNotFoundError, match="users"):
        catalog.get("users")
    assert pager.catalog_root == NO_PAGE  # nothing allocated until the first table
    assert pager.dirty_page_ids == [0]  # only the never-written header of a new file


def test_create_and_get_table(pager: Pager) -> None:
    catalog = Catalog(pager)
    schema = catalog.create_table("users", USERS)
    assert schema.name == "users"
    assert schema.columns == tuple(USERS)
    assert schema.column_names == ("id", "name", "age")
    assert schema.pk_index == 0
    assert schema.root_page_id != NO_PAGE
    assert catalog.get("users") == schema
    assert [t.name for t in catalog.tables()] == ["users"]
    assert pager.catalog_root != NO_PAGE


def test_primary_key_need_not_be_first_column(pager: Pager) -> None:
    schema = Catalog(pager).create_table("t", [Column("name", "TEXT"), Column("k", "INT", primary_key=True)])
    assert schema.pk_index == 1


def test_table_ids_are_unique_and_increasing(pager: Pager) -> None:
    catalog = Catalog(pager)
    ids = [catalog.create_table(f"t{i}", USERS).table_id for i in range(5)]
    assert ids == sorted(set(ids))


def test_duplicate_table_name_rejected(pager: Pager) -> None:
    catalog = Catalog(pager)
    catalog.create_table("users", USERS)
    with pytest.raises(TableExistsError, match="users"):
        catalog.create_table("users", USERS)


def test_catalog_survives_flush_and_reopen(db_path: Path) -> None:
    pager = Pager(db_path)
    catalog = Catalog(pager)
    created = {catalog.create_table(f"table_{i}", USERS).name: i for i in range(40)}
    before = {t.name: t for t in catalog.tables()}
    pager.flush()
    pager.close()

    reopened = Pager(db_path)
    try:
        catalog = Catalog(reopened)
        after = {t.name: t for t in catalog.tables()}
        assert after == before
        assert set(after) == set(created)
        catalog.check_invariants()  # 40 entries: the catalog tree itself has split
    finally:
        reopened.close()


def test_set_root_updates_entry_and_persists(db_path: Path) -> None:
    pager = Pager(db_path)
    catalog = Catalog(pager)
    catalog.create_table("users", USERS)
    other = pager.allocate_page()
    catalog.set_root("users", other)
    assert catalog.get("users").root_page_id == other
    pager.flush()
    pager.close()

    reopened = Pager(db_path)
    try:
        assert Catalog(reopened).get("users").root_page_id == other
    finally:
        reopened.close()


def test_reload_rereads_pages(pager: Pager) -> None:
    catalog = Catalog(pager)
    catalog.create_table("users", USERS)
    pager.flush()
    catalog.create_table("orders", USERS)
    pager.discard_changes()  # the pages forget "orders" ...
    catalog.reload()  # ... and so must the in-memory cache
    assert [t.name for t in catalog.tables()] == ["users"]


# ---------------------------------------------------------------------------
# Schema validation: every error is raised before any page is written
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "columns", "match"),
    [
        ("", USERS, "name"),
        ("t", [], "at least one column"),
        ("t", [Column("id", "INT", primary_key=True), Column("id", "TEXT")], "duplicate column"),
        ("t", [Column("id", "INT"), Column("x", "TEXT")], "PRIMARY KEY"),
        ("t", [Column("a", "INT", primary_key=True), Column("b", "INT", primary_key=True)], "PRIMARY KEY"),
        ("t", [Column("id", "TEXT", primary_key=True)], "INT"),
        ("t", [Column("id", "INT", primary_key=True), Column("x", "FLOAT")], "FLOAT"),
        ("t", [Column("", "INT", primary_key=True)], "name"),
        ("t", [Column("id", "INT", primary_key=True)] + [Column(f"column_{i:03d}", "TEXT") for i in range(30)], "too large"),
    ],
    ids=["empty-name", "no-columns", "dup-column", "no-pk", "two-pks", "text-pk", "bad-type", "empty-col-name", "too-large"],
)
def test_invalid_schema_rejected_without_writing(pager: Pager, name: str, columns: list, match: str) -> None:
    catalog = Catalog(pager)
    writes_before = pager.write_count
    with pytest.raises(InvalidSchemaError, match=match):
        catalog.create_table(name, columns)
    assert pager.write_count == writes_before
    assert catalog.tables() == []


def test_invalid_schema_is_a_value_error(pager: Pager) -> None:
    with pytest.raises(ValueError):
        Catalog(pager).create_table("t", [])


# ---------------------------------------------------------------------------
# Row encoding
# ---------------------------------------------------------------------------


@pytest.fixture
def users(pager: Pager):
    return Catalog(pager).create_table("users", USERS)


@pytest.mark.parametrize(
    "row",
    [
        (1, "alice", 30),
        (-5, "", 0),
        (I64_MIN, "ünïcødé ✓", I64_MAX),
        (I64_MAX, "x" * 200, -1),
    ],
)
def test_row_round_trip(users, row: tuple) -> None:
    assert users.decode_row(users.encode_row(row)) == row


def test_row_byte_layout(users) -> None:
    # INT = i64 little-endian; TEXT = u16 byte length + UTF-8 bytes; columns in order.
    raw = users.encode_row((7, "hé", -2))
    assert raw == struct.pack("<q", 7) + struct.pack("<H", 3) + "hé".encode() + struct.pack("<q", -2)


def test_row_accepts_list(users) -> None:
    assert users.decode_row(users.encode_row([1, "a", 2])) == (1, "a", 2)


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ((1, "a"), "3 values"),
        ((1, "a", 2, 3), "3 values"),
        (("1", "a", 2), "id"),
        ((1, 2, 3), "name"),
        ((1, "a", True), "age"),  # bool is an int subclass in Python, but not an INT here
        ((1, "a", 2**63), "age"),
        ((1, None, 2), "name"),  # no NULLs
    ],
)
def test_invalid_rows_rejected(users, row: tuple, match: str) -> None:
    with pytest.raises(InvalidRowError, match=match):
        users.encode_row(row)


def test_row_too_large(users) -> None:
    with pytest.raises(RowTooLargeError, match="users"):
        users.encode_row((1, "x" * MAX_ROW_BYTES, 1))
