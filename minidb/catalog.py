"""Catalog: table schemas and the root page id of each table's B+ Tree.

Responsible for creating tables, validating schemas (INT and TEXT columns,
exactly one INT PRIMARY KEY), and persisting schema metadata so it survives
reopening the database.

Where the catalog lives: in its own B+ Tree inside the database file, whose
root page id is the ``catalog_root`` field of the pager header.

    catalog tree:  key = table id (1, 2, 3, ...)   value = encoded schema
    schema value:  name_len u8 | name utf-8 | root_page_id u32 | num_columns u8 |
                   num_columns x (name_len u8 | name utf-8 | type u8 | flags u8)
                   type: 1 = INT, 2 = TEXT      flags: bit 0 = PRIMARY KEY

The key is a table id rather than the name because tree keys are 64-bit
integers. Finding a table by name uses an in-memory dict built from the tree
(``reload()``), which is cheap because the number of tables is small.

Row format (the value stored in each table's B+ Tree, key = primary key):
    for each column in declaration order:
        INT  -> i64 little-endian
        TEXT -> u16 byte length + UTF-8 bytes
The primary key is stored in the row as well as being the tree key, so a row
decodes on its own. Every column is required: there are no NULLs.

Everything here only writes pages through the pager. Whether those writes
are committed or thrown away is decided by the transaction layer (txn.py).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, replace
from typing import Sequence

from minidb.btree import I64_MAX, I64_MIN, MAX_ROW_BYTES, BTree, RowTooLargeError
from minidb.pager import NO_PAGE, Pager

INT = "INT"
TEXT = "TEXT"
TYPE_CODES = {INT: 1, TEXT: 2}
TYPES_BY_CODE = {code: name for name, code in TYPE_CODES.items()}
PRIMARY_KEY_FLAG = 0x01

I64 = struct.Struct("<q")
U8 = struct.Struct("<B")
U16 = struct.Struct("<H")
U32 = struct.Struct("<I")


class CatalogError(Exception):
    """Base class for catalog errors."""


class TableNotFoundError(CatalogError):
    """No table with this name exists."""


class TableExistsError(CatalogError):
    """CREATE TABLE with a name that is already taken."""


class InvalidSchemaError(CatalogError, ValueError):
    """The table definition breaks a schema rule."""


class InvalidRowError(CatalogError, ValueError):
    """A row does not match its table's schema (count or types of values)."""


@dataclass(frozen=True)
class Column:
    name: str
    type: str  # "INT" or "TEXT"
    primary_key: bool = False


@dataclass(frozen=True)
class TableSchema:
    """One table: its id, name, columns, and the root page of its B+ Tree."""

    table_id: int
    name: str
    columns: tuple[Column, ...]
    root_page_id: int

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def pk_index(self) -> int:
        """Position of the primary key column in a row."""
        return next(i for i, c in enumerate(self.columns) if c.primary_key)

    # -- rows --------------------------------------------------------------

    def encode_row(self, values: Sequence[object]) -> bytes:
        """Check a row against the schema and serialize it.

        All checks happen before anything is written anywhere, so a bad row
        never leaves a half-done change behind.
        """
        if len(values) != len(self.columns):
            raise InvalidRowError(
                f"table {self.name!r} expects {len(self.columns)} values "
                f"({', '.join(self.column_names)}), got {len(values)}"
            )
        parts = []
        for column, value in zip(self.columns, values):
            if column.type == INT:
                # type() rather than isinstance(): True/False are ints in Python.
                if type(value) is not int:
                    raise InvalidRowError(f"column {column.name!r} is INT, got {type(value).__name__} {value!r}")
                if not I64_MIN <= value <= I64_MAX:
                    raise InvalidRowError(f"column {column.name!r}: {value} does not fit in a 64-bit INT")
                parts.append(I64.pack(value))
            else:
                if not isinstance(value, str):
                    raise InvalidRowError(f"column {column.name!r} is TEXT, got {type(value).__name__} {value!r}")
                encoded = value.encode("utf-8")
                if len(encoded) > 0xFFFF:
                    raise RowTooLargeError(f"column {column.name!r} of table {self.name!r} is too long")
                parts.append(U16.pack(len(encoded)) + encoded)

        row = b"".join(parts)
        if len(row) > MAX_ROW_BYTES:
            raise RowTooLargeError(
                f"row for table {self.name!r} is {len(row)} bytes, the maximum is {MAX_ROW_BYTES} bytes"
            )
        return row

    def decode_row(self, data: bytes) -> tuple:
        values: list[object] = []
        offset = 0
        for column in self.columns:
            if column.type == INT:
                (value,) = I64.unpack_from(data, offset)
                offset += I64.size
                values.append(value)
            else:
                (length,) = U16.unpack_from(data, offset)
                offset += U16.size
                values.append(data[offset : offset + length].decode("utf-8"))
                offset += length
        return tuple(values)


# ---------------------------------------------------------------------------
# Schema validation and encoding
# ---------------------------------------------------------------------------


def _check_name(kind: str, name: str) -> None:
    if not isinstance(name, str) or not name:
        raise InvalidSchemaError(f"{kind} name must be a non-empty string, got {name!r}")
    if len(name.encode("utf-8")) > 255:
        raise InvalidSchemaError(f"{kind} name {name!r} is longer than 255 bytes")


def validate_schema(name: str, columns: Sequence[Column]) -> None:
    """Raise InvalidSchemaError if the definition breaks any schema rule."""
    _check_name("table", name)
    if not columns:
        raise InvalidSchemaError(f"table {name!r} must have at least one column")

    seen: set[str] = set()
    for column in columns:
        _check_name("column", column.name)
        if column.name in seen:
            raise InvalidSchemaError(f"table {name!r}: duplicate column name {column.name!r}")
        seen.add(column.name)
        if column.type not in TYPE_CODES:
            raise InvalidSchemaError(f"column {column.name!r} has unknown type {column.type!r} (use INT or TEXT)")

    primary_keys = [c for c in columns if c.primary_key]
    if len(primary_keys) != 1:
        raise InvalidSchemaError(
            f"table {name!r} needs exactly one PRIMARY KEY column, found {len(primary_keys)}"
        )
    if primary_keys[0].type != INT:
        raise InvalidSchemaError(
            f"PRIMARY KEY column {primary_keys[0].name!r} must be INT, got {primary_keys[0].type}"
        )


def _encode_name(name: str) -> bytes:
    encoded = name.encode("utf-8")
    return U8.pack(len(encoded)) + encoded


def _decode_name(data: bytes, offset: int) -> tuple[str, int]:
    (length,) = U8.unpack_from(data, offset)
    offset += U8.size
    return data[offset : offset + length].decode("utf-8"), offset + length


def encode_schema(schema: TableSchema) -> bytes:
    parts = [_encode_name(schema.name), U32.pack(schema.root_page_id), U8.pack(len(schema.columns))]
    for column in schema.columns:
        flags = PRIMARY_KEY_FLAG if column.primary_key else 0
        parts.append(_encode_name(column.name) + U8.pack(TYPE_CODES[column.type]) + U8.pack(flags))
    return b"".join(parts)


def decode_schema(table_id: int, data: bytes) -> TableSchema:
    name, offset = _decode_name(data, 0)
    (root_page_id,) = U32.unpack_from(data, offset)
    offset += U32.size
    (num_columns,) = U8.unpack_from(data, offset)
    offset += U8.size
    columns = []
    for _ in range(num_columns):
        column_name, offset = _decode_name(data, offset)
        type_code, flags = data[offset], data[offset + 1]
        offset += 2
        columns.append(Column(column_name, TYPES_BY_CODE[type_code], bool(flags & PRIMARY_KEY_FLAG)))
    return TableSchema(table_id, name, tuple(columns), root_page_id)


# ---------------------------------------------------------------------------
# The catalog
# ---------------------------------------------------------------------------


class Catalog:
    """Table schemas, stored in a B+ Tree and cached in a dict by name."""

    def __init__(self, pager: Pager) -> None:
        """Load the catalog. Writes nothing: the catalog tree is only created
        by the first create_table(), inside that statement's transaction."""
        self.pager = pager
        self._tables: dict[str, TableSchema] = {}
        self.reload()

    def _tree(self) -> BTree | None:
        """The catalog's B+ Tree, or None if no table was ever created."""
        if self.pager.catalog_root == NO_PAGE:
            return None
        return BTree(self.pager, root_page_id=self.pager.catalog_root)

    def reload(self) -> None:
        """Rebuild the in-memory dict from the catalog tree.

        Must be called after the pager discards changes (ROLLBACK): the
        pages forget the rolled-back tables and root changes, and this makes
        the dict forget them too.
        """
        self._tables = {}
        tree = self._tree()
        if tree is not None:
            for table_id, value in tree.range_scan():
                schema = decode_schema(table_id, value)
                self._tables[schema.name] = schema

    # -- lookups -----------------------------------------------------------

    def get(self, name: str) -> TableSchema:
        try:
            return self._tables[name]
        except KeyError:
            raise TableNotFoundError(f"no such table: {name!r}") from None

    def tables(self) -> list[TableSchema]:
        """All tables, sorted by name."""
        return [self._tables[name] for name in sorted(self._tables)]

    # -- changes -----------------------------------------------------------

    def create_table(self, name: str, columns: Sequence[Column]) -> TableSchema:
        """Validate, allocate an empty B+ Tree for the table, and record it.

        Every check runs before the first page write, so a rejected
        definition changes nothing.
        """
        columns = tuple(columns)
        validate_schema(name, columns)
        if name in self._tables:
            raise TableExistsError(f"table {name!r} already exists")
        table_id = max((t.table_id for t in self._tables.values()), default=0) + 1
        draft = TableSchema(table_id, name, columns, root_page_id=NO_PAGE)
        entry_size = len(encode_schema(draft))  # the root id is fixed-size, so this is final
        if entry_size > MAX_ROW_BYTES:
            raise InvalidSchemaError(
                f"schema of table {name!r} is {entry_size} bytes when stored, too large "
                f"(max {MAX_ROW_BYTES}); use fewer or shorter column names"
            )

        # From here on pages are written.
        table_tree = BTree.create(self.pager)
        schema = replace(draft, root_page_id=table_tree.root_page_id)
        self._store(schema, replace_existing=False)
        return schema

    def set_root(self, name: str, root_page_id: int) -> None:
        """Record a new root page id for a table after its root split or collapsed.

        The caller does this in the same transaction as the change that
        moved the root, so the table tree and its catalog entry always
        commit (or roll back) together.
        """
        schema = replace(self.get(name), root_page_id=root_page_id)
        self._store(schema, replace_existing=True)

    def _store(self, schema: TableSchema, replace_existing: bool) -> None:
        """Write one schema entry to the catalog tree, creating the tree if needed.

        The catalog tree can split (or collapse) too; its root is kept in the
        pager header, which is just another dirty page in the same transaction.
        """
        tree = self._tree()
        if tree is None:
            tree = BTree.create(self.pager)
        if replace_existing:
            tree.delete(schema.table_id)  # the B+ Tree has no update: delete + insert
        tree.insert(schema.table_id, encode_schema(schema))
        if tree.root_page_id != self.pager.catalog_root:
            self.pager.catalog_root = tree.root_page_id
        self._tables[schema.name] = schema

    def check_invariants(self) -> None:
        tree = self._tree()
        if tree is not None:
            tree.check_invariants()
