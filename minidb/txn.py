"""Transactions: BEGIN / COMMIT / ROLLBACK and auto-commit (single writer).

Responsible for running the commit protocol (log dirty pages, fsync WAL, write
pages to the database file, fsync it, truncate WAL) and for rollback, which
simply discards dirty pages from the pager cache.

``Database`` is the object the rest of the engine (and later the SQL
executor) talks to. It opens the files with recovery, owns the catalog, and
wraps every statement in a transaction:

- Explicit:  begin() ... statements ... commit() or rollback().
- Auto-commit: a statement run with no open transaction is its own
  transaction; it commits when it succeeds and is discarded when it fails.

Why this is simple: under no-steal, everything a transaction does exists only
as dirty pages in the pager. COMMIT = wal.commit() makes them durable;
ROLLBACK = pager.discard_changes() forgets them. A table's B+ Tree root
change and the catalog entry that records it are both just dirty pages, so
they always commit or roll back together.

Failed statements inside an explicit transaction:
- If the statement failed before changing any page (bad row, duplicate key,
  unknown table, ...), nothing happened and the transaction continues.
- If it failed after changing pages, there is no way to undo only that
  statement (there is no per-statement undo log), so the whole transaction
  is rolled back and TransactionAbortedError is raised.
The pager's write_count tells the two cases apart.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Iterable, Sequence, TypeVar

from minidb.btree import BTree, KeyNotFoundError
from minidb.catalog import Catalog, Column, TableSchema
from minidb.wal import commit as wal_commit
from minidb.wal import open_with_recovery

T = TypeVar("T")


class TransactionError(Exception):
    """BEGIN inside a transaction, or COMMIT/ROLLBACK outside one."""


class TransactionAbortedError(TransactionError):
    """A statement failed after changing pages, so the transaction was rolled back.

    The original error is chained as ``__cause__``.
    """


class Database:
    """One open database: files, catalog, tables, and transactions."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """Open (or create) the database. Recovery runs first, always."""
        self.path = Path(path)
        self.pager, self.wal = open_with_recovery(self.path)
        self.catalog = Catalog(self.pager)
        self._in_transaction = False
        # Txn ids only need to be unique within one WAL lifetime, and the WAL
        # is empty after recovery, so a per-process counter is enough.
        self._next_txn_id = 1
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        """Close the files. An open transaction is discarded, not committed."""
        if self._closed:
            return
        if self._in_transaction:
            self._discard()
            self._in_transaction = False
        self.wal.close()
        self.pager.close()
        self._closed = True

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- transaction control -----------------------------------------------

    @property
    def in_transaction(self) -> bool:
        return self._in_transaction

    def begin(self) -> None:
        if self._in_transaction:
            raise TransactionError("a transaction is already open (nested transactions are not supported)")
        self._in_transaction = True

    def commit(self) -> None:
        self._require_transaction("COMMIT")
        self._make_durable()
        self._in_transaction = False

    def rollback(self) -> None:
        self._require_transaction("ROLLBACK")
        self._discard()
        self._in_transaction = False

    def _require_transaction(self, command: str) -> None:
        if not self._in_transaction:
            raise TransactionError(f"{command}: no transaction is open")

    def _make_durable(self) -> None:
        """Run the WAL commit protocol (design.md 6.3) on all dirty pages."""
        txn_id = self._next_txn_id
        self._next_txn_id += 1
        wal_commit(self.pager, self.wal, txn_id)

    def _discard(self) -> None:
        """Forget all uncommitted changes, in the pages and in the catalog cache."""
        self.pager.discard_changes()
        self.catalog.reload()

    def _run(self, statement: Callable[[], T]) -> T:
        """Run one statement under the transaction rules in the module docstring.

        BaseException, not Exception: KeyboardInterrupt (Ctrl-C) is not an
        Exception, and an interrupted statement must not leave its dirty
        pages behind for the next commit to make durable.
        """
        if self._in_transaction:
            writes_before = self.pager.write_count
            try:
                return statement()
            except BaseException as exc:
                if self.pager.write_count == writes_before:
                    raise  # nothing changed: the transaction is still intact
                self._discard()
                self._in_transaction = False
                if not isinstance(exc, Exception):
                    raise  # keep KeyboardInterrupt meaning "interrupted", after cleaning up
                raise TransactionAbortedError(
                    f"statement failed after changing pages, transaction rolled back: {exc}"
                ) from exc

        # Auto-commit: the statement is the whole transaction.
        try:
            result = statement()
            self._make_durable()
            return result
        except BaseException:
            self._discard()
            raise

    # -- statements (write) ------------------------------------------------

    def create_table(self, name: str, columns: Sequence[Column]) -> TableSchema:
        return self._run(lambda: self.catalog.create_table(name, columns))

    def insert(self, table: str, values: Sequence[object]) -> None:
        """Insert one row (values in column order). Rejects a duplicate primary key."""

        def statement() -> None:
            schema = self.catalog.get(table)
            row = schema.encode_row(values)  # all validation before any write
            tree = self._tree(schema)
            tree.insert(values[schema.pk_index], row)  # type: ignore[arg-type]
            self._record_root_change(schema, tree)

        self._run(statement)

    def delete(self, table: str, key: int) -> bool:
        """Delete the row with this primary key. Returns False if there was none."""

        def statement() -> bool:
            schema = self.catalog.get(table)
            tree = self._tree(schema)
            try:
                tree.delete(key)
            except KeyNotFoundError:
                return False
            self._record_root_change(schema, tree)
            return True

        return self._run(statement)

    def delete_many(self, table: str, keys: Iterable[int]) -> int:
        """Delete the rows with these primary keys as ONE statement. Returns how many existed.

        SQL ``DELETE ... WHERE`` can match many rows. Calling delete() once
        per key would make each row its own auto-commit transaction, so a
        failure half-way would leave half the rows deleted, and every row
        would pay for a commit. Here the whole batch runs under one _run():
        one commit in auto-commit mode, all or nothing on failure.
        """
        keys = list(keys)  # the caller usually got them from a scan; never iterate a live tree

        def statement() -> int:
            schema = self.catalog.get(table)
            tree = self._tree(schema)  # follows its own root through every delete
            deleted = 0
            for key in keys:
                try:
                    tree.delete(key)
                except KeyNotFoundError:
                    continue
                deleted += 1
            self._record_root_change(schema, tree)  # once, for the final root
            return deleted

        return self._run(statement)

    def _tree(self, schema: TableSchema) -> BTree:
        # A fresh BTree object per statement, built from the catalog entry,
        # so no Python object can hold a stale root id after a rollback.
        return BTree(self.pager, root_page_id=schema.root_page_id)

    def _record_root_change(self, schema: TableSchema, tree: BTree) -> None:
        """If the statement moved the table's root, update the catalog in the same transaction."""
        if tree.root_page_id != schema.root_page_id:
            self.catalog.set_root(schema.name, tree.root_page_id)

    # -- statements (read) -------------------------------------------------
    #
    # Reads change nothing, so they need no transaction handling. Inside an
    # explicit transaction they see that transaction's own uncommitted writes.

    def get(self, table: str, key: int) -> tuple | None:
        schema = self.catalog.get(table)
        row = self._tree(schema).search(key)
        return None if row is None else schema.decode_row(row)

    def scan(
        self,
        table: str,
        low: int | None = None,
        high: int | None = None,
        low_inclusive: bool = True,
        high_inclusive: bool = True,
    ) -> list[tuple]:
        """Rows in primary key order between the bounds (None = unbounded).

        Returns a list rather than an iterator so the caller can modify the
        table while using the result.
        """
        schema = self.catalog.get(table)
        rows = self._tree(schema).range_scan(low, high, low_inclusive, high_inclusive)
        return [schema.decode_row(value) for _, value in rows]

    def table_names(self) -> list[str]:
        return [schema.name for schema in self.catalog.tables()]

    def check_invariants(self) -> None:
        """Check the catalog tree and every table's tree (for tests)."""
        self.catalog.check_invariants()
        for schema in self.catalog.tables():
            self._tree(schema).check_invariants()
