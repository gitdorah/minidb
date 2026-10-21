"""Tests for minidb.txn (begin, commit, rollback, auto-commit).

``Database`` ties the pieces together: recovery on open, the catalog, one
B+ Tree per table, and transactions on top of the no-steal pager and WAL.

Rules under test:
- Outside BEGIN ... COMMIT every statement is its own transaction (auto-commit).
- ROLLBACK discards everything since BEGIN: rows, new tables, and B+ Tree
  root changes, including the catalog entries that recorded them.
- A failed statement that changed nothing leaves the transaction usable.
  A statement that fails after changing pages rolls the whole transaction
  back and raises TransactionAbortedError.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from minidb.btree import BTree, DuplicateKeyError, RowTooLargeError
from minidb.catalog import Catalog, Column, InvalidRowError, TableExistsError, TableNotFoundError
from minidb.txn import Database, TransactionAbortedError, TransactionError
from minidb.wal import wal_path_for

USERS = [Column("id", "INT", primary_key=True), Column("name", "TEXT")]
ROWS_TO_SPLIT_ROOT = 40  # well over one leaf at the default order (15 keys)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "txn.db"


@pytest.fixture
def db(db_path: Path):
    database = Database(db_path)
    database.create_table("users", USERS)
    yield database
    database.close()


def reopen(db: Database, db_path: Path) -> Database:
    db.close()
    return Database(db_path)


def user(i: int) -> tuple:
    return (i, f"user{i}")


def all_rows(db: Database, table: str = "users") -> list[tuple]:
    return db.scan(table)


# ---------------------------------------------------------------------------
# Auto-commit
# ---------------------------------------------------------------------------


def test_auto_commit_insert_is_durable(db: Database, db_path: Path) -> None:
    assert not db.in_transaction
    db.insert("users", user(1))
    assert wal_path_for(db_path).stat().st_size == 0  # committed and checkpointed
    db = reopen(db, db_path)
    assert db.get("users", 1) == user(1)
    db.close()


def test_auto_commit_create_table_is_durable(db: Database, db_path: Path) -> None:
    db.create_table("orders", [Column("id", "INT", primary_key=True)])
    db = reopen(db, db_path)
    assert db.table_names() == ["orders", "users"]
    db.close()


def test_auto_commit_each_statement_is_separate(db: Database, db_path: Path) -> None:
    db.insert("users", user(1))
    with pytest.raises(DuplicateKeyError):
        db.insert("users", user(1))
    db.insert("users", user(2))  # the failure did not affect later statements
    db = reopen(db, db_path)
    assert all_rows(db) == [user(1), user(2)]
    db.close()


def test_auto_commit_root_split_updates_catalog_in_same_commit(db: Database, db_path: Path) -> None:
    """Root splits change the table's root page id; the catalog must record it.

    If the catalog update were missed or committed separately, the reopened
    database would look for rows under the old root page.
    """
    old_root = db.catalog.get("users").root_page_id
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
    assert db.catalog.get("users").root_page_id != old_root
    db = reopen(db, db_path)
    assert all_rows(db) == [user(i) for i in range(ROWS_TO_SPLIT_ROOT)]
    db.check_invariants()
    db.close()


# ---------------------------------------------------------------------------
# BEGIN / COMMIT
# ---------------------------------------------------------------------------


def test_commit_persists_across_reopen(db: Database, db_path: Path) -> None:
    db.begin()
    assert db.in_transaction
    db.create_table("orders", [Column("id", "INT", primary_key=True), Column("item", "TEXT")])
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
        db.insert("orders", (i * 10, f"item{i}"))
    db.delete("users", 0)
    db.commit()
    assert not db.in_transaction

    db = reopen(db, db_path)
    assert all_rows(db) == [user(i) for i in range(1, ROWS_TO_SPLIT_ROOT)]
    assert len(all_rows(db, "orders")) == ROWS_TO_SPLIT_ROOT
    db.check_invariants()
    db.close()


def test_nothing_reaches_disk_before_commit(db: Database, db_path: Path) -> None:
    db_bytes = db_path.read_bytes()
    db.begin()
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
    assert db_path.read_bytes() == db_bytes  # no-steal
    assert wal_path_for(db_path).stat().st_size == 0  # nothing logged yet either
    db.commit()
    assert db_path.read_bytes() != db_bytes


def test_reads_inside_transaction_see_own_writes(db: Database) -> None:
    db.begin()
    db.insert("users", user(5))
    assert db.get("users", 5) == user(5)
    assert all_rows(db) == [user(5)]
    db.rollback()


def test_empty_transaction_commit(db: Database, db_path: Path) -> None:
    db.begin()
    db.commit()
    assert wal_path_for(db_path).stat().st_size == 0


def test_transaction_misuse(db: Database) -> None:
    with pytest.raises(TransactionError, match="no transaction"):
        db.commit()
    with pytest.raises(TransactionError, match="no transaction"):
        db.rollback()
    db.begin()
    with pytest.raises(TransactionError, match="already"):
        db.begin()
    assert db.in_transaction  # the failed BEGIN did not end the open transaction
    db.rollback()


# ---------------------------------------------------------------------------
# ROLLBACK
# ---------------------------------------------------------------------------


def test_rollback_discards_inserts(db: Database, db_path: Path) -> None:
    db.insert("users", user(1))
    db.begin()
    db.insert("users", user(2))
    db.insert("users", user(3))
    db.rollback()
    assert not db.in_transaction
    assert all_rows(db) == [user(1)]
    assert db.get("users", 2) is None
    db = reopen(db, db_path)
    assert all_rows(db) == [user(1)]
    db.close()


def test_rollback_discards_root_changes(db: Database, db_path: Path) -> None:
    db.insert("users", user(1000))
    root_before = db.catalog.get("users").root_page_id
    pages_before = db.pager.num_pages

    db.begin()
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
    assert db.catalog.get("users").root_page_id != root_before  # root split inside the txn
    db.rollback()

    assert db.catalog.get("users").root_page_id == root_before
    assert db.pager.num_pages == pages_before  # allocated pages are gone too
    assert all_rows(db) == [user(1000)]
    db.check_invariants()

    # Still fully usable, and the same split can happen again for real.
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
    db = reopen(db, db_path)
    assert len(all_rows(db)) == ROWS_TO_SPLIT_ROOT + 1
    db.check_invariants()
    db.close()


def test_rollback_discards_deletes_and_root_collapse(db: Database, db_path: Path) -> None:
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))
    root_before = db.catalog.get("users").root_page_id
    db.begin()
    for i in range(ROWS_TO_SPLIT_ROOT):
        assert db.delete("users", i) is True
    assert db.catalog.get("users").root_page_id != root_before  # tree shrank to a leaf
    db.rollback()
    assert db.catalog.get("users").root_page_id == root_before
    assert all_rows(db) == [user(i) for i in range(ROWS_TO_SPLIT_ROOT)]
    db.check_invariants()


def test_rollback_discards_create_table(db: Database, db_path: Path) -> None:
    db.begin()
    db.create_table("orders", [Column("id", "INT", primary_key=True)])
    db.insert("orders", (1,))
    db.rollback()
    assert db.table_names() == ["users"]
    with pytest.raises(TableNotFoundError):
        db.get("orders", 1)
    db.create_table("orders", [Column("id", "INT", primary_key=True)])  # name is free again
    db = reopen(db, db_path)
    assert db.table_names() == ["orders", "users"]
    db.close()


def test_close_with_open_transaction_discards_it(db: Database, db_path: Path) -> None:
    db.begin()
    db.insert("users", user(1))
    db = reopen(db, db_path)
    assert all_rows(db) == []
    db.close()


# ---------------------------------------------------------------------------
# Errors inside a transaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_statement", "error"),
    [
        (lambda db: db.insert("users", user(1)), DuplicateKeyError),
        (lambda db: db.insert("users", (2, 3)), InvalidRowError),
        (lambda db: db.insert("users", (2, "x" * 1000)), RowTooLargeError),
        (lambda db: db.insert("nope", (2,)), TableNotFoundError),
        (lambda db: db.create_table("users", USERS), TableExistsError),
    ],
    ids=["duplicate", "wrong-type", "too-large", "no-table", "table-exists"],
)
def test_failed_statement_without_changes_keeps_transaction(
    db: Database, db_path: Path, bad_statement, error
) -> None:
    db.begin()
    db.insert("users", user(1))
    with pytest.raises(error):
        bad_statement(db)
    assert db.in_transaction
    assert all_rows(db) == [user(1)]  # earlier work in the txn is intact
    db.insert("users", user(2))
    db.commit()
    db = reopen(db, db_path)
    assert all_rows(db) == [user(1), user(2)]
    db.close()


class InjectedFailure(Exception):
    pass


def fail_on_set_root(monkeypatch) -> None:
    """Make the catalog update after a root split fail.

    By then the table's B+ Tree has already split (pages changed), so the
    statement cannot simply be abandoned: the tree and catalog disagree.
    """

    def boom(self, name, root_page_id):
        raise InjectedFailure("disk full (simulated)")

    monkeypatch.setattr(Catalog, "set_root", boom)


def fill_one_leaf(db: Database, start: int, end: int) -> None:
    """Insert keys until the next insert will split the root leaf."""
    for i in range(start, end):
        db.insert("users", user(i))


def test_failure_after_changes_aborts_whole_transaction(db: Database, db_path: Path, monkeypatch) -> None:
    db.insert("users", user(100))  # committed before the txn
    db.begin()
    fill_one_leaf(db, 0, 14)  # 15 keys in the root leaf: full at order 16
    fail_on_set_root(monkeypatch)
    with pytest.raises(TransactionAbortedError) as excinfo:
        db.insert("users", user(14))  # splits the root -> set_root -> failure
    assert isinstance(excinfo.value.__cause__, InjectedFailure)
    monkeypatch.undo()

    assert not db.in_transaction
    assert all_rows(db) == [user(100)]  # everything since BEGIN is gone
    db.check_invariants()
    db.insert("users", user(1))  # usable again
    db = reopen(db, db_path)
    assert all_rows(db) == [user(1), user(100)]
    db.check_invariants()
    db.close()


def test_failure_after_changes_in_auto_commit_undoes_statement(db: Database, db_path: Path, monkeypatch) -> None:
    fill_one_leaf(db, 0, 15)  # auto-committed one by one
    fail_on_set_root(monkeypatch)
    with pytest.raises(InjectedFailure):
        db.insert("users", user(15))
    monkeypatch.undo()
    assert all_rows(db) == [user(i) for i in range(15)]
    db.check_invariants()
    db = reopen(db, db_path)
    assert all_rows(db) == [user(i) for i in range(15)]
    db.close()


# ---------------------------------------------------------------------------
# delete_many: one statement that removes many rows (SQL DELETE ... WHERE)
# ---------------------------------------------------------------------------


def fail_on_nth_delete(monkeypatch, n: int) -> None:
    """Make the nth B+ Tree delete fail, after the first n - 1 have changed pages."""
    real_delete = BTree.delete
    calls = 0

    def flaky_delete(self, key):
        nonlocal calls
        calls += 1
        if calls == n:
            raise InjectedFailure("disk full (simulated)")
        real_delete(self, key)

    monkeypatch.setattr(BTree, "delete", flaky_delete)


def test_delete_many_returns_number_of_rows_removed(db: Database) -> None:
    for i in range(10):
        db.insert("users", user(i))
    assert db.delete_many("users", [2, 3, 4, 99]) == 3  # 99 does not exist
    assert all_rows(db) == [user(i) for i in (0, 1, 5, 6, 7, 8, 9)]


def test_delete_many_with_no_keys_writes_nothing(db: Database, db_path: Path) -> None:
    db.insert("users", user(1))
    db_bytes = db_path.read_bytes()
    assert db.delete_many("users", []) == 0
    assert db_path.read_bytes() == db_bytes


def test_delete_many_is_one_auto_commit_transaction(db: Database, db_path: Path, monkeypatch) -> None:
    for i in range(ROWS_TO_SPLIT_ROOT):
        db.insert("users", user(i))

    import minidb.txn

    commits = []
    real_commit = minidb.txn.wal_commit

    def counting_commit(pager, wal, txn_id):
        commits.append(txn_id)
        real_commit(pager, wal, txn_id)

    monkeypatch.setattr(minidb.txn, "wal_commit", counting_commit)
    assert db.delete_many("users", range(ROWS_TO_SPLIT_ROOT)) == ROWS_TO_SPLIT_ROOT
    assert len(commits) == 1  # not one commit per row
    monkeypatch.undo()

    db = reopen(db, db_path)
    assert all_rows(db) == []
    db.check_invariants()
    db.close()


def test_delete_many_failing_part_way_in_auto_commit_deletes_nothing(
    db: Database, db_path: Path, monkeypatch
) -> None:
    for i in range(20):
        db.insert("users", user(i))
    fail_on_nth_delete(monkeypatch, 5)  # 4 rows already gone from the pages
    with pytest.raises(InjectedFailure):
        db.delete_many("users", range(20))
    monkeypatch.undo()
    assert all_rows(db) == [user(i) for i in range(20)]
    db = reopen(db, db_path)
    assert all_rows(db) == [user(i) for i in range(20)]
    db.check_invariants()
    db.close()


def test_delete_many_failing_part_way_in_transaction_aborts_it(db: Database, monkeypatch) -> None:
    for i in range(20):
        db.insert("users", user(i))
    db.begin()
    db.insert("users", user(100))
    fail_on_nth_delete(monkeypatch, 3)
    with pytest.raises(TransactionAbortedError):
        db.delete_many("users", range(20))
    monkeypatch.undo()
    assert not db.in_transaction
    assert all_rows(db) == [user(i) for i in range(20)]  # user 100 rolled back too


# ---------------------------------------------------------------------------
# Table operations
# ---------------------------------------------------------------------------


def test_delete_returns_whether_a_row_was_removed(db: Database) -> None:
    db.insert("users", user(1))
    assert db.delete("users", 1) is True
    assert db.delete("users", 1) is False
    assert db.get("users", 1) is None


def test_scan_with_bounds(db: Database) -> None:
    for i in range(10):
        db.insert("users", user(i))
    assert db.scan("users", low=3, high=6) == [user(i) for i in range(3, 7)]
    assert db.scan("users", low=3, high=6, low_inclusive=False, high_inclusive=False) == [user(4), user(5)]


def test_tables_are_independent(db: Database) -> None:
    db.create_table("orders", [Column("id", "INT", primary_key=True), Column("item", "TEXT")])
    db.insert("users", user(1))
    db.insert("orders", (1, "book"))
    assert db.get("users", 1) == user(1)
    assert db.get("orders", 1) == (1, "book")


def test_context_manager_closes(db_path: Path) -> None:
    with Database(db_path) as database:
        database.create_table("t", [Column("id", "INT", primary_key=True)])
        database.insert("t", (1,))
    with Database(db_path) as database:
        assert database.get("t", 1) == (1,)


def test_table_tree_is_a_normal_btree(db: Database) -> None:
    # Sanity check that rows really live in the B+ Tree named by the catalog.
    db.insert("users", user(7))
    schema = db.catalog.get("users")
    tree = BTree(db.pager, schema.root_page_id)
    assert schema.decode_row(tree.search(7)) == user(7)


# ---------------------------------------------------------------------------
# Interrupts (Ctrl-C) in the middle of a statement
# ---------------------------------------------------------------------------


def interrupt_after_insert(monkeypatch) -> None:
    """The next B+ Tree insert changes its pages, then KeyboardInterrupt arrives."""
    real_insert = BTree.insert

    def insert_then_interrupt(self, key, value):
        real_insert(self, key, value)
        monkeypatch.setattr(BTree, "insert", real_insert)
        raise KeyboardInterrupt

    monkeypatch.setattr(BTree, "insert", insert_then_interrupt)


def test_interrupted_auto_commit_statement_is_not_committed_by_the_next_one(
    db: Database, db_path: Path, monkeypatch
) -> None:
    """KeyboardInterrupt is not an Exception. If only Exception is caught, the
    interrupted statement's dirty pages stay in the cache and the next
    statement's commit makes them durable."""
    interrupt_after_insert(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        db.insert("users", user(1))
    db.insert("users", user(2))
    db = reopen(db, db_path)
    assert all_rows(db) == [user(2)]
    db.close()


def test_interrupted_statement_in_transaction_rolls_it_back(db: Database, monkeypatch) -> None:
    db.begin()
    db.insert("users", user(1))
    interrupt_after_insert(monkeypatch)
    with pytest.raises(KeyboardInterrupt):  # not turned into TransactionAbortedError
        db.insert("users", user(2))
    assert not db.in_transaction
    assert all_rows(db) == []
