"""SQL executor: runs AST statements against the catalog, B+ Tree, and txn layer.

Responsible for choosing a plan (index point lookup, index range scan, or full
scan with filter) and for producing result rows. This is MiniDB's entire
"query optimizer": use the primary key index if the WHERE clause allows it,
otherwise scan.

The plan is one rule on the shape of the WHERE clause (docs/design.md 8.2):

    WHERE clause                    plan               Database call
    none                            FULL SCAN          scan(table)
    pk = v                          INDEX LOOKUP       get(table, v)
    pk < v, pk <= v, pk > v, pk >= v INDEX RANGE SCAN   scan(table, low/high bounds)
    pk != v, or any non-key column  FULL SCAN          scan(table) + filter in Python

``EXPLAIN SELECT ...`` / ``EXPLAIN DELETE ...`` returns the chosen plan as text
without reading or deleting a row, so the rule above can be seen from SQL.

The executor never touches pages or the WAL. Every write goes through one
Database method, so the transaction rules (auto-commit, abort on a half-done
statement) live in one place, txn.py.

Errors: a statement that names an unknown column, or compares a column with
a literal of the other type, raises ExecutionError before anything is read
or written. Everything else (unknown table, duplicate key, bad row, schema
rules, transaction misuse) is raised by the layer that knows about it, with
its own exception type, and passes through unchanged.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Callable

from minidb.catalog import Column, TableSchema
from minidb.sql.parser import (
    Begin,
    Commit,
    Condition,
    CreateTable,
    Delete,
    Explain,
    Insert,
    Literal,
    Rollback,
    Select,
    Statement,
    parse,
)
from minidb.txn import Database

INDEX_LOOKUP = "INDEX LOOKUP"
INDEX_RANGE_SCAN = "INDEX RANGE SCAN"
FULL_SCAN = "FULL SCAN"

RANGE_OPS = ("<", "<=", ">", ">=")

COMPARE: dict[str, Callable[[object, object], bool]] = {
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


class ExecutionError(Exception):
    """A well-formed statement that does not fit the table's schema
    (unknown column, or a column compared with a literal of the other type)."""


@dataclass(frozen=True)
class Plan:
    """How a SELECT or DELETE finds its rows.

    ``condition`` is the WHERE clause (already checked against the schema),
    or None. For INDEX LOOKUP and INDEX RANGE SCAN it is a condition on the
    primary key; for FULL SCAN it is the filter applied to every row.
    """

    access: str  # INDEX_LOOKUP, INDEX_RANGE_SCAN or FULL_SCAN
    table: str
    condition: Condition | None

    def describe(self) -> str:
        """One line for EXPLAIN, e.g. "INDEX LOOKUP on users using primary key (id = 42)"."""
        if self.access == FULL_SCAN:
            text = f"FULL SCAN on {self.table}"
            if self.condition is not None:
                text += f", filter ({format_condition(self.condition)})"
            return text
        return f"{self.access} on {self.table} using primary key ({format_condition(self.condition)})"


@dataclass(frozen=True)
class Result:
    """What one statement produced.

    ``status`` is a short tag in the style of PostgreSQL's command tags:
    "CREATE TABLE", "INSERT 1", "SELECT 3", "DELETE 2", "BEGIN", "COMMIT",
    "ROLLBACK", "EXPLAIN". ``columns`` and ``rows`` are filled for SELECT and EXPLAIN.
    ``plan`` is set for SELECT, DELETE and EXPLAIN (which returns its
    description as a one-row, one-column table).
    """

    status: str
    columns: tuple[str, ...] = ()
    rows: tuple[tuple, ...] = ()
    plan: Plan | None = None


# -- entry points ---------------------------------------------------------------


def execute(db: Database, sql: str) -> Result:
    """Parse one SQL statement (no trailing ';') and run it."""
    return execute_statement(db, parse(sql))


def execute_statement(db: Database, statement: Statement) -> Result:
    if isinstance(statement, CreateTable):
        return run_create(db, statement)
    if isinstance(statement, Insert):
        return run_insert(db, statement)
    if isinstance(statement, Select):
        return run_select(db, statement)
    if isinstance(statement, Delete):
        return run_delete(db, statement)
    if isinstance(statement, Begin):
        db.begin()
        return Result("BEGIN")
    if isinstance(statement, Commit):
        db.commit()
        return Result("COMMIT")
    if isinstance(statement, Rollback):
        db.rollback()
        return Result("ROLLBACK")
    if isinstance(statement, Explain):
        return run_explain(db, statement)
    raise TypeError(f"not a statement: {statement!r}")


# -- statements ---------------------------------------------------------------


def run_create(db: Database, statement: CreateTable) -> Result:
    # All schema rules (one INT PRIMARY KEY, unique names, ...) are checked by
    # the catalog, so they are written down in exactly one place.
    columns = [Column(c.name, c.type, c.primary_key) for c in statement.columns]
    db.create_table(statement.table, columns)
    return Result("CREATE TABLE")


def run_insert(db: Database, statement: Insert) -> Result:
    # Value count and types are checked by TableSchema.encode_row.
    db.insert(statement.table, statement.values)
    return Result("INSERT 1")


def run_select(db: Database, statement: Select) -> Result:
    schema = db.catalog.get(statement.table)
    names, positions = select_list(schema, statement)
    plan = choose_plan(schema, statement.where)
    rows = tuple(tuple(row[i] for i in positions) for row in fetch_rows(db, schema, plan))
    return Result(f"SELECT {len(rows)}", names, rows, plan)


def select_list(schema: TableSchema, statement: Select) -> tuple[tuple[str, ...], list[int]]:
    """The output column names and their positions in a stored row (* = all, in table order)."""
    names = statement.columns if statement.columns is not None else schema.column_names
    return tuple(names), [column_position(schema, name) for name in names]


def run_delete(db: Database, statement: Delete) -> Result:
    """Find the matching rows with the same plan as SELECT, then delete them by key.

    The keys are collected first and deleted afterwards, because deleting
    while walking the leaf chain would change the leaves under the walk.
    """
    schema = db.catalog.get(statement.table)
    plan = choose_plan(schema, statement.where)
    keys = [row[schema.pk_index] for row in fetch_rows(db, schema, plan)]
    deleted = db.delete_many(statement.table, keys)
    return Result(f"DELETE {deleted}", plan=plan)


def run_explain(db: Database, statement: Explain) -> Result:
    """The plan the inner SELECT or DELETE would use, without reading or deleting any row.

    The inner statement is checked exactly as if it were run (table, columns,
    types), so EXPLAIN never describes a statement that would fail. The
    result is a one-column table, like PostgreSQL's EXPLAIN ("QUERY PLAN").
    """
    inner = statement.statement
    schema = db.catalog.get(inner.table)
    if isinstance(inner, Select):
        select_list(schema, inner)
    plan = choose_plan(schema, inner.where)
    return Result("EXPLAIN", ("QUERY PLAN",), ((plan.describe(),),), plan)


# -- planning -------------------------------------------------------------------


def choose_plan(schema: TableSchema, where: Condition | None) -> Plan:
    """Pick the access path from the shape of the WHERE clause (table at the top)."""
    if where is None:
        return Plan(FULL_SCAN, schema.name, None)
    check_condition(schema, where)
    on_primary_key = where.column == schema.columns[schema.pk_index].name
    if on_primary_key and where.op == "=":
        return Plan(INDEX_LOOKUP, schema.name, where)
    if on_primary_key and where.op in RANGE_OPS:
        return Plan(INDEX_RANGE_SCAN, schema.name, where)
    # A non-key column has no index. "pk != v" matches almost every row, so
    # the index would not save anything.
    return Plan(FULL_SCAN, schema.name, where)


def check_condition(schema: TableSchema, where: Condition) -> None:
    """The column must exist and the literal must have the column's type.

    Comparing an INT with a TEXT would raise a TypeError half-way through a
    scan in Python (for < and >), or silently match nothing (for =), so it is
    rejected up front with a message that names the column.
    """
    column = schema.columns[column_position(schema, where.column)]
    if column.type == "INT" and not isinstance(where.value, int):
        raise ExecutionError(f"column {column.name!r} is INT, cannot compare it with the string {where.value!r}")
    if column.type == "TEXT" and not isinstance(where.value, str):
        raise ExecutionError(f"column {column.name!r} is TEXT, cannot compare it with the integer {where.value}")


def column_position(schema: TableSchema, name: str) -> int:
    try:
        return schema.column_names.index(name)
    except ValueError:
        raise ExecutionError(
            f"no such column {name!r} in table {schema.name!r} (columns: {', '.join(schema.column_names)})"
        ) from None


def range_bounds(op: str, value: int) -> dict[str, object]:
    """Turn "pk op value" into Database.scan() bounds; the other side stays open.

    Example: "id > 5" -> low=5, low_inclusive=False, high=None (no upper bound).
    """
    if op in ("<", "<="):
        return {"high": value, "high_inclusive": op == "<="}
    return {"low": value, "low_inclusive": op == ">="}


# -- execution ------------------------------------------------------------------


def fetch_rows(db: Database, schema: TableSchema, plan: Plan) -> list[tuple]:
    """Run a plan: the full rows (all columns) that satisfy its condition, in key order."""
    condition = plan.condition
    if plan.access == INDEX_LOOKUP:
        row = db.get(plan.table, condition.value)  # type: ignore[union-attr, arg-type]
        return [] if row is None else [row]
    if plan.access == INDEX_RANGE_SCAN:
        return db.scan(plan.table, **range_bounds(condition.op, condition.value))  # type: ignore[union-attr, arg-type]

    rows = db.scan(plan.table)
    if condition is None:
        return rows
    position = column_position(schema, condition.column)
    compare = COMPARE[condition.op]
    return [row for row in rows if compare(row[position], condition.value)]


# -- formatting -----------------------------------------------------------------


def format_literal(value: Literal) -> str:
    """A value written back as SQL: 42, 'bob', 'it''s'."""
    if isinstance(value, int):
        return str(value)
    return "'" + value.replace("'", "''") + "'"


def format_condition(condition: Condition) -> str:
    return f"{condition.column} {condition.op} {format_literal(condition.value)}"
