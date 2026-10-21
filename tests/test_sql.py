"""Tests for minidb.sql (tokenizer, parser, executor end to end).

Grammar (docs/design.md 8.1):

    statement  := create | insert | select | delete | "BEGIN" | "COMMIT" | "ROLLBACK"
    create     := "CREATE" "TABLE" ident "(" coldef { "," coldef } ")"
    coldef     := ident type [ "PRIMARY" "KEY" ]
    type       := "INT" | "TEXT"
    insert     := "INSERT" "INTO" ident "VALUES" "(" literal { "," literal } ")"
    select     := "SELECT" ( "*" | ident { "," ident } ) "FROM" ident [ "WHERE" cond ]
    delete     := "DELETE" "FROM" ident [ "WHERE" cond ]
    cond       := ident op literal
    op         := "=" | "!=" | "<" | "<=" | ">" | ">="
    literal    := integer | 'string'

Lexical rules chosen where the grammar is silent (each pinned by a test):
- keywords are case-insensitive and reserved; identifiers keep their case;
- an integer may start with "-" directly followed by a digit; it must fit in i64;
- strings use single quotes; '' inside a string is one quote;
- ";" is not part of the grammar (the REPL strips it).

Positions in error messages are 1-based character positions.

Executor rules (docs/design.md 8.2), each pinned by a test:
- no WHERE, or WHERE on a non-key column, or "pk != v": full scan (+ filter);
- "pk = v": index point lookup; "pk <, <=, >, >= v": index range scan;
- every WHERE gives exactly the rows a brute-force filter in Python gives;
- an unknown column, or comparing a column with a literal of the other type,
  is an ExecutionError raised before anything is read or written;
- a DELETE that removes many rows is one statement: one transaction in
  auto-commit, all or nothing;
- errors from the catalog, B+ Tree and transaction layer reach the caller
  unchanged (same exception types as the Python API).
"""

from __future__ import annotations

import operator
import random
from pathlib import Path

import pytest

from minidb.btree import DuplicateKeyError, RowTooLargeError
from minidb.catalog import (
    Column,
    InvalidRowError,
    InvalidSchemaError,
    TableExistsError,
    TableNotFoundError,
)
from minidb.sql.executor import FULL_SCAN, INDEX_LOOKUP, INDEX_RANGE_SCAN, ExecutionError, execute
from minidb.sql.parser import (
    Begin,
    ColumnDef,
    Commit,
    Condition,
    CreateTable,
    Delete,
    Explain,
    Insert,
    Rollback,
    Select,
    parse,
)
from minidb.sql.tokenizer import SQLSyntaxError, Token, tokenize
from minidb.txn import Database, TransactionError

I64_MIN = -(2**63)
I64_MAX = 2**63 - 1


# ===========================================================================
# Tokenizer
# ===========================================================================


def kinds_and_values(text: str) -> list[tuple[str, object]]:
    return [(t.kind, t.value) for t in tokenize(text)]


def test_tokenize_simple_statement() -> None:
    assert kinds_and_values("SELECT * FROM users WHERE id >= -5") == [
        ("KEYWORD", "SELECT"),
        ("SYMBOL", "*"),
        ("KEYWORD", "FROM"),
        ("IDENT", "users"),
        ("KEYWORD", "WHERE"),
        ("IDENT", "id"),
        ("SYMBOL", ">="),
        ("INTEGER", -5),
        ("EOF", None),
    ]


def test_token_offsets_are_zero_based_character_offsets() -> None:
    tokens = tokenize("INSERT INTO t VALUES (1, 'a b')")
    assert [(t.value, t.offset) for t in tokens] == [
        ("INSERT", 0),
        ("INTO", 7),
        ("t", 12),
        ("VALUES", 14),
        ("(", 21),
        (1, 22),
        (",", 23),
        ("a b", 25),
        (")", 30),
        (None, 31),  # EOF sits just past the end
    ]


def test_keywords_case_insensitive_identifiers_keep_case() -> None:
    assert kinds_and_values("sElEcT MyTable") == [("KEYWORD", "SELECT"), ("IDENT", "MyTable"), ("EOF", None)]


def test_all_operators() -> None:
    assert [t.value for t in tokenize("= != < <= > >=")][:-1] == ["=", "!=", "<", "<=", ">", ">="]


def test_operators_without_spaces() -> None:
    assert [t.value for t in tokenize("id>=5")][:-1] == ["id", ">=", 5]
    assert [t.value for t in tokenize("id<-5")][:-1] == ["id", "<", -5]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("0", 0),
        ("-0", 0),
        ("007", 7),
        ("-42", -42),
        (str(I64_MAX), I64_MAX),
        (str(I64_MIN), I64_MIN),
    ],
)
def test_integer_literals(text: str, value: int) -> None:
    assert tokenize(text)[0] == Token("INTEGER", value, 0)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("''", ""),
        ("'hello world'", "hello world"),
        ("'it''s'", "it's"),
        ("''''", "'"),
        ("'SELECT, FROM ( ) = -1'", "SELECT, FROM ( ) = -1"),
        ("'ünïcødé ✓'", "ünïcødé ✓"),
        ("'two\nlines'", "two\nlines"),
    ],
)
def test_string_literals(text: str, value: str) -> None:
    assert tokenize(text)[0] == Token("STRING", value, 0)


def test_identifiers_with_digits_and_underscores() -> None:
    assert tokenize("_my_table2")[0] == Token("IDENT", "_my_table2", 0)


@pytest.mark.parametrize(
    ("text", "position", "fragment"),
    [
        ("SELECT 'abc", 8, "unterminated string"),
        ("SELECT # FROM t", 8, "unexpected character '#'"),
        ('SELECT "a"', 8, "single quotes"),
        ("SELECT - 5", 8, "'-' must be followed directly by a digit"),
        ("SELECT * FROM t;", 16, "unexpected character ';'"),
        ("SELECT 9223372036854775808", 8, "64-bit"),
        ("SELECT -9223372036854775809", 8, "64-bit"),
        ("SELECT !5", 8, "unexpected character '!'"),
    ],
)
def test_tokenizer_errors(text: str, position: int, fragment: str) -> None:
    with pytest.raises(SyntaxError) as excinfo:
        tokenize(text)
    error = excinfo.value
    assert isinstance(error, SQLSyntaxError)
    assert fragment in str(error)
    assert f"position {position}" in str(error)
    assert error.position == position


# ===========================================================================
# Parser: valid statements
# ===========================================================================

USERS_COLUMNS = (ColumnDef("id", "INT", primary_key=True), ColumnDef("name", "TEXT", primary_key=False))

VALID = [
    # CREATE TABLE
    ("CREATE TABLE users (id INT PRIMARY KEY, name TEXT)", CreateTable("users", USERS_COLUMNS)),
    ("create table users (id int primary key, name text)", CreateTable("users", USERS_COLUMNS)),
    ("CrEaTe TaBlE Users (Id InT pRiMaRy KeY)", CreateTable("Users", (ColumnDef("Id", "INT", True),))),
    ("CREATE TABLE t (name TEXT, id INT PRIMARY KEY)", CreateTable("t", (ColumnDef("name", "TEXT", False), ColumnDef("id", "INT", True)))),
    ("CREATE TABLE t (a INT)", CreateTable("t", (ColumnDef("a", "INT", False),))),  # PK rule is checked later, by the catalog
    ("CREATE TABLE t(a INT PRIMARY KEY,b TEXT)", CreateTable("t", (ColumnDef("a", "INT", True), ColumnDef("b", "TEXT", False)))),
    # INSERT
    ("INSERT INTO users VALUES (1, 'alice')", Insert("users", (1, "alice"))),
    ("insert into users values (-5, '')", Insert("users", (-5, ""))),
    ("INSERT INTO t VALUES (1, 'it''s', -0)", Insert("t", (1, "it's", 0))),
    ("INSERT INTO t VALUES(1,'a')", Insert("t", (1, "a"))),
    (f"INSERT INTO t VALUES ({I64_MIN}, {I64_MAX})", Insert("t", (I64_MIN, I64_MAX))),
    ("INSERT INTO t VALUES ('SELECT * FROM t')", Insert("t", ("SELECT * FROM t",))),
    # SELECT
    ("SELECT * FROM users", Select("users", None, None)),
    ("select * from users", Select("users", None, None)),
    ("SELECT id FROM users", Select("users", ("id",), None)),
    ("SELECT name, id FROM users", Select("users", ("name", "id"), None)),
    ("SELECT * FROM users WHERE id = 5", Select("users", None, Condition("id", "=", 5))),
    ("SELECT * FROM users WHERE id != 5", Select("users", None, Condition("id", "!=", 5))),
    ("SELECT * FROM users WHERE id < -5", Select("users", None, Condition("id", "<", -5))),
    ("SELECT * FROM users WHERE id <= 5", Select("users", None, Condition("id", "<=", 5))),
    ("SELECT * FROM users WHERE id > 5", Select("users", None, Condition("id", ">", 5))),
    ("SELECT * FROM users WHERE id >= 5", Select("users", None, Condition("id", ">=", 5))),
    ("SELECT id FROM users WHERE name = 'bob'", Select("users", ("id",), Condition("name", "=", "bob"))),
    ("SELECT*FROM users WHERE id>=-3", Select("users", None, Condition("id", ">=", -3))),
    ("  SELECT\n\t*\nFROM users\n WHERE id = 1  ", Select("users", None, Condition("id", "=", 1))),
    # DELETE
    ("DELETE FROM users", Delete("users", None)),
    ("DELETE FROM users WHERE id < 10", Delete("users", Condition("id", "<", 10))),
    ("delete from users where name != 'x'", Delete("users", Condition("name", "!=", "x"))),
    # transaction control
    ("BEGIN", Begin()),
    ("commit", Commit()),
    ("Rollback", Rollback()),
    # EXPLAIN (stretch goal): wraps a SELECT or DELETE
    ("EXPLAIN SELECT * FROM users WHERE id = 1", Explain(Select("users", None, Condition("id", "=", 1)))),
    ("explain delete from users", Explain(Delete("users", None))),
]


@pytest.mark.parametrize(("text", "expected"), VALID, ids=[text for text, _ in VALID])
def test_parse_valid(text: str, expected: object) -> None:
    assert parse(text) == expected


def test_ast_nodes_are_immutable() -> None:
    node = parse("SELECT * FROM t")
    with pytest.raises(AttributeError):
        node.table = "other"  # type: ignore[misc]


# ===========================================================================
# Parser: invalid statements
# ===========================================================================

INVALID = [
    # (text, 1-based position of the offending token, fragment of the message)
    ("", 1, "expected a statement"),
    ("   ", 4, "expected a statement"),
    ("SELEC * FROM t", 1, "expected a statement"),
    ("EXPLAIN", 8, "expected SELECT or DELETE after EXPLAIN, found end of input"),
    ("EXPLAIN INSERT INTO t VALUES (1)", 9, "expected SELECT or DELETE after EXPLAIN, found keyword INSERT"),
    ("EXPLAIN EXPLAIN SELECT * FROM t", 9, "expected SELECT or DELETE after EXPLAIN"),
    ("SELECT explain FROM t", 8, "expected '*' or a column name, found keyword EXPLAIN"),
    ("42", 1, "expected a statement"),
    ("SELECT * FORM t", 10, "expected FROM"),
    ("SELECT FROM t", 8, "expected '*' or a column name"),
    ("SELECT id, FROM t", 12, "expected a column name"),
    ("SELECT id name FROM t", 11, "expected FROM"),
    ("SELECT * FROM", 14, "expected a table name, found end of input"),
    ("SELECT * FROM 5", 15, "expected a table name, found integer 5"),
    ("SELECT * FROM t WHERE", 22, "expected a column name"),
    ("SELECT * FROM t WHERE 5 = id", 23, "expected a column name, found integer 5"),
    ("SELECT * FROM t WHERE id", 25, "expected a comparison operator"),
    ("SELECT * FROM t WHERE id 5", 26, "expected a comparison operator"),
    ("SELECT * FROM t WHERE id =", 27, "expected an integer or a string"),
    ("SELECT * FROM t WHERE id == 5", 27, "expected an integer or a string, found '='"),
    ("SELECT * FROM t WHERE id <> 5", 27, "expected an integer or a string, found '>'"),
    ("SELECT * FROM t WHERE id = name", 28, "expected an integer or a string, found identifier 'name'"),
    ("SELECT * FROM t WHERE id = 1 AND x = 2", 30, "unexpected identifier 'AND' after the end of the statement"),
    ("SELECT * FROM t ORDER BY id", 17, "after the end of the statement"),
    ("SELECT * FROM t extra", 17, "after the end of the statement"),
    ("CREATE t (id INT)", 8, "expected TABLE"),
    ("CREATE TABLE (id INT)", 14, "expected a table name, found '('"),
    ("CREATE TABLE select (id INT)", 14, "expected a table name, found keyword SELECT"),
    ("CREATE TABLE t id INT", 16, "expected '('"),
    ("CREATE TABLE t ()", 17, "expected a column name, found ')'"),
    ("CREATE TABLE t (id INT,)", 24, "expected a column name, found ')'"),
    ("CREATE TABLE t (id)", 19, "expected a column type (INT or TEXT)"),
    ("CREATE TABLE t (id FLOAT)", 20, "expected a column type (INT or TEXT), found identifier 'FLOAT'"),
    ("CREATE TABLE t (id INT PRIMARY)", 31, "expected KEY"),
    ("CREATE TABLE t (id INT KEY)", 24, "expected ',' or ')'"),
    ("CREATE TABLE t (id INT PRIMARY KEY", 35, "expected ',' or ')', found end of input"),
    ("INSERT t VALUES (1)", 8, "expected INTO"),
    ("INSERT INTO t (1)", 15, "expected VALUES"),
    ("INSERT INTO t VALUES 1", 22, "expected '('"),
    ("INSERT INTO t VALUES ()", 23, "expected an integer or a string, found ')'"),
    ("INSERT INTO t VALUES (1 'a')", 25, "expected ',' or ')'"),
    ("INSERT INTO t VALUES (1,)", 25, "expected an integer or a string"),
    ("INSERT INTO t VALUES (abc)", 23, "found identifier 'abc'"),
    ("INSERT INTO t VALUES (1", 24, "expected ',' or ')', found end of input"),
    ("DELETE t", 8, "expected FROM"),
    ("DELETE FROM t WHERE id = 5 6", 28, "after the end of the statement"),
    ("BEGIN TRANSACTION", 7, "after the end of the statement"),
    ("COMMIT COMMIT", 8, "unexpected keyword COMMIT after the end of the statement"),
]


@pytest.mark.parametrize(("text", "position", "fragment"), INVALID, ids=[text or "<empty>" for text, _, _ in INVALID])
def test_parse_invalid(text: str, position: int, fragment: str) -> None:
    with pytest.raises(SyntaxError) as excinfo:
        parse(text)
    error = excinfo.value
    assert isinstance(error, SQLSyntaxError)
    assert fragment in str(error), str(error)
    assert f"at position {position}" in str(error), str(error)
    assert error.position == position


def test_error_message_shows_statement_with_caret() -> None:
    with pytest.raises(SQLSyntaxError) as excinfo:
        parse("SELECT * FORM t")
    assert str(excinfo.value) == (
        "expected FROM, found identifier 'FORM' at position 10\n"
        "  SELECT * FORM t\n"
        "           ^"
    )


def test_error_in_multiline_statement_reports_line_and_column() -> None:
    with pytest.raises(SQLSyntaxError) as excinfo:
        parse("SELECT *\nFROM t\nWHERE id ==\n 5")
    error = excinfo.value
    assert (error.line, error.column) == (3, 11)
    assert "at line 3, column 11" in str(error)
    assert str(error).endswith("  WHERE id ==\n            ^")


def test_uncaught_error_prints_like_a_python_syntax_error() -> None:
    """Python formats SyntaxError tracebacks from msg/text/offset; they must be set right."""
    import traceback

    with pytest.raises(SQLSyntaxError) as excinfo:
        parse("SELECT * FORM t")
    printed = "".join(traceback.format_exception_only(excinfo.value))
    assert "SELECT * FORM t" in printed
    assert "\n             ^\n" in printed  # one caret, under F (Python indents the line by 4)
    assert "expected FROM, found identifier 'FORM' at position 10" in printed
    assert "no detail" not in printed


# ===========================================================================
# Executor (SQL text -> Database, end to end)
# ===========================================================================

# users(id INT PRIMARY KEY, name TEXT, age INT) with ids 1..40, inserted in a
# shuffled order so the tree is built out of order and spans several leaves.
NUM_USERS = 40
USER_ROWS = [(i, f"user{i:02d}", i * 7 % 10) for i in range(1, NUM_USERS + 1)]
USER_COLUMNS = ("id", "name", "age")

OPS = {"=": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def sql_literal(value: object) -> str:
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "sql.db"


@pytest.fixture
def db(db_path: Path):
    database = Database(db_path)
    yield database
    database.close()


@pytest.fixture
def users(db: Database) -> Database:
    execute(db, "CREATE TABLE users (id INT PRIMARY KEY, name TEXT, age INT)")
    rows = USER_ROWS[:]
    random.Random(7).shuffle(rows)
    execute(db, "BEGIN")
    for row in rows:
        execute(db, f"INSERT INTO users VALUES ({', '.join(sql_literal(v) for v in row)})")
    execute(db, "COMMIT")
    return db


# -- CREATE TABLE / INSERT / SELECT -------------------------------------------


def test_create_table(db: Database) -> None:
    result = execute(db, "CREATE TABLE users (id INT PRIMARY KEY, name TEXT)")
    assert result.status == "CREATE TABLE"
    assert result.columns == () and result.rows == ()
    assert db.catalog.get("users").columns == (Column("id", "INT", True), Column("name", "TEXT", False))


def test_insert_then_select(db: Database) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY, name TEXT)")
    assert execute(db, "INSERT INTO t VALUES (2, 'bob')").status == "INSERT 1"
    execute(db, "INSERT INTO t VALUES (1, 'it''s')")
    result = execute(db, "SELECT * FROM t")
    assert result.columns == ("id", "name")
    assert result.rows == ((1, "it's"), (2, "bob"))  # primary key order, not insert order
    assert result.status == "SELECT 2"


def test_select_from_empty_table(db: Database) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY, name TEXT)")
    for where in ("", "WHERE id = 1", "WHERE id > 0", "WHERE name = 'x'"):
        result = execute(db, f"SELECT * FROM t {where}")
        assert result.columns == ("id", "name")
        assert result.rows == ()
        assert result.status == "SELECT 0"


def test_select_columns_in_requested_order(users: Database) -> None:
    result = execute(users, "SELECT age, id FROM users WHERE id <= 2")
    assert result.columns == ("age", "id")
    assert result.rows == ((7, 1), (4, 2))


def test_keywords_are_case_insensitive_end_to_end(users: Database) -> None:
    assert execute(users, "select name from users where id = 3").rows == (("user03",),)


def test_primary_key_need_not_be_the_first_column(db: Database) -> None:
    execute(db, "CREATE TABLE t (name TEXT, id INT PRIMARY KEY)")
    execute(db, "INSERT INTO t VALUES ('b', 2)")
    execute(db, "INSERT INTO t VALUES ('a', 1)")
    result = execute(db, "SELECT * FROM t WHERE id = 2")
    assert result.plan.access == INDEX_LOOKUP
    assert result.rows == (("b", 2),)
    assert execute(db, "DELETE FROM t WHERE id = 1").status == "DELETE 1"
    assert execute(db, "SELECT * FROM t").rows == (("b", 2),)


def test_extreme_keys(db: Database) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY)")
    for key in (I64_MAX, 0, I64_MIN, -1):
        execute(db, f"INSERT INTO t VALUES ({key})")
    assert execute(db, "SELECT * FROM t").rows == ((I64_MIN,), (-1,), (0,), (I64_MAX,))
    assert execute(db, f"SELECT * FROM t WHERE id >= {I64_MAX}").rows == ((I64_MAX,),)
    assert execute(db, f"SELECT * FROM t WHERE id > {I64_MAX}").rows == ()
    assert execute(db, f"SELECT * FROM t WHERE id = {I64_MIN}").rows == ((I64_MIN,),)
    assert execute(db, "SELECT * FROM t WHERE id < -1").rows == ((I64_MIN,),)


# -- WHERE: correctness of every operator on every kind of column -------------


WHERE_CASES = (
    [("id", v) for v in (0, 1, 2, 20, 39, 40, 41, -5)]  # below, at and above both ends
    + [("age", v) for v in (0, 5, 9, 10)]
    + [("name", v) for v in ("user00", "user01", "user20", "user40", "user99", "a", "z", "")]
)


@pytest.mark.parametrize("op", list(OPS))
@pytest.mark.parametrize(("column", "value"), WHERE_CASES, ids=[f"{c}-{v}" for c, v in WHERE_CASES])
def test_where_matches_brute_force(users: Database, column: str, value: object, op: str) -> None:
    index = USER_COLUMNS.index(column)
    expected = tuple(row for row in USER_ROWS if OPS[op](row[index], value))
    result = execute(users, f"SELECT * FROM users WHERE {column} {op} {sql_literal(value)}")
    assert result.rows == expected
    assert result.status == f"SELECT {len(expected)}"


def test_where_on_single_row_table(db: Database) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY, v TEXT)")
    execute(db, "INSERT INTO t VALUES (5, 'x')")
    for op, value in [("=", 5), ("=", 4), ("<", 5), ("<=", 5), (">", 5), (">=", 5), ("!=", 5)]:
        expected = ((5, "x"),) if OPS[op](5, value) else ()
        assert execute(db, f"SELECT * FROM t WHERE id {op} {value}").rows == expected, op


# -- Plan choice (docs/design.md 8.2) -----------------------------------------


PLAN_CASES = [
    ("", FULL_SCAN),
    ("WHERE id = 5", INDEX_LOOKUP),
    ("WHERE id < 5", INDEX_RANGE_SCAN),
    ("WHERE id <= 5", INDEX_RANGE_SCAN),
    ("WHERE id > 5", INDEX_RANGE_SCAN),
    ("WHERE id >= 5", INDEX_RANGE_SCAN),
    ("WHERE id != 5", FULL_SCAN),
    ("WHERE name = 'user05'", FULL_SCAN),
    ("WHERE age >= 3", FULL_SCAN),
]


@pytest.mark.parametrize(("where", "access"), PLAN_CASES, ids=[w or "no-where" for w, _ in PLAN_CASES])
def test_plan_choice(users: Database, where: str, access: str) -> None:
    assert execute(users, f"SELECT * FROM users {where}").plan.access == access


def record_access_paths(monkeypatch) -> list[tuple]:
    """Record every Database.get / Database.scan call the executor makes."""
    calls: list[tuple] = []
    real_get, real_scan = Database.get, Database.scan

    def get(self, table, key):
        calls.append(("get", key))
        return real_get(self, table, key)

    def scan(self, table, low=None, high=None, low_inclusive=True, high_inclusive=True):
        calls.append(("scan", low, high, low_inclusive, high_inclusive))
        return real_scan(self, table, low, high, low_inclusive, high_inclusive)

    monkeypatch.setattr(Database, "get", get)
    monkeypatch.setattr(Database, "scan", scan)
    return calls


@pytest.mark.parametrize(
    ("where", "expected_call"),
    [
        ("id = 5", ("get", 5)),
        ("id < 5", ("scan", None, 5, True, False)),
        ("id <= 5", ("scan", None, 5, True, True)),
        ("id > 5", ("scan", 5, None, False, True)),
        ("id >= 5", ("scan", 5, None, True, True)),
        ("id != 5", ("scan", None, None, True, True)),
        ("name = 'user05'", ("scan", None, None, True, True)),
    ],
)
def test_plan_uses_the_index_it_claims(users: Database, monkeypatch, where: str, expected_call: tuple) -> None:
    """The plan label is not enough: an index plan must not read the whole table."""
    calls = record_access_paths(monkeypatch)
    execute(users, f"SELECT * FROM users WHERE {where}")
    assert calls == [expected_call]


# -- Errors -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "fragment"),
    [
        ("SELECT * FROM users WHERE id = 'abc'", "column 'id' is INT"),
        ("SELECT * FROM users WHERE name = 5", "column 'name' is TEXT"),
        ("SELECT * FROM users WHERE nope = 1", "no such column 'nope'"),
        ("SELECT nope FROM users", "no such column 'nope'"),
        ("SELECT id, nope FROM users", "no such column 'nope'"),
        ("DELETE FROM users WHERE nope = 1", "no such column 'nope'"),
        ("DELETE FROM users WHERE id = 'x'", "column 'id' is INT"),
    ],
)
def test_semantic_errors(users: Database, sql: str, fragment: str) -> None:
    with pytest.raises(ExecutionError) as excinfo:
        execute(users, sql)
    assert fragment in str(excinfo.value)
    assert users.scan("users") == USER_ROWS  # nothing changed


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("INSERT INTO users VALUES (1, 'dup', 0)", DuplicateKeyError),
        ("INSERT INTO users VALUES (100, 'x')", InvalidRowError),
        ("INSERT INTO users VALUES ('x', 'y', 1)", InvalidRowError),
        ("INSERT INTO users VALUES (100, 5, 1)", InvalidRowError),
        ("INSERT INTO users VALUES (100, '" + "x" * 300 + "', 1)", RowTooLargeError),
        ("INSERT INTO nope VALUES (1)", TableNotFoundError),
        ("SELECT * FROM nope", TableNotFoundError),
        ("DELETE FROM nope", TableNotFoundError),
        ("CREATE TABLE users (id INT PRIMARY KEY)", TableExistsError),
        ("CREATE TABLE t (id INT)", InvalidSchemaError),
        ("CREATE TABLE t (id TEXT PRIMARY KEY)", InvalidSchemaError),
        ("CREATE TABLE t (a INT PRIMARY KEY, b INT PRIMARY KEY)", InvalidSchemaError),
        ("CREATE TABLE t (a INT PRIMARY KEY, a TEXT)", InvalidSchemaError),
        ("SELECT * FORM users", SQLSyntaxError),
    ],
)
def test_errors_from_lower_layers_pass_through(users: Database, sql: str, error: type) -> None:
    with pytest.raises(error):
        execute(users, sql)
    assert users.scan("users") == USER_ROWS
    assert users.table_names() == ["users"]


# -- DELETE -------------------------------------------------------------------


def test_delete_by_primary_key(users: Database) -> None:
    result = execute(users, "DELETE FROM users WHERE id = 5")
    assert result.status == "DELETE 1"
    assert result.plan.access == INDEX_LOOKUP
    assert execute(users, "DELETE FROM users WHERE id = 5").status == "DELETE 0"
    assert users.scan("users") == [row for row in USER_ROWS if row[0] != 5]


@pytest.mark.parametrize("where", ["id < 10", "id >= 35", "id != 7", "age = 3", "name > 'user30'", "id = 99"])
def test_delete_removes_exactly_what_select_returns(users: Database, where: str) -> None:
    doomed = execute(users, f"SELECT * FROM users WHERE {where}").rows
    result = execute(users, f"DELETE FROM users WHERE {where}")
    assert result.status == f"DELETE {len(doomed)}"
    assert users.scan("users") == [row for row in USER_ROWS if row not in doomed]
    users.check_invariants()


def test_delete_without_where_empties_the_table(users: Database, db_path: Path) -> None:
    assert execute(users, "DELETE FROM users").status == f"DELETE {NUM_USERS}"
    assert execute(users, "SELECT * FROM users").rows == ()
    users.check_invariants()
    execute(users, "INSERT INTO users VALUES (1, 'again', 1)")  # table still usable
    assert execute(users, "SELECT * FROM users").rows == ((1, "again", 1),)


def test_multi_row_delete_is_one_transaction(users: Database, monkeypatch) -> None:
    import minidb.txn

    commits = []
    real_commit = minidb.txn.wal_commit
    monkeypatch.setattr(minidb.txn, "wal_commit", lambda p, w, t: (commits.append(t), real_commit(p, w, t)))
    assert execute(users, "DELETE FROM users WHERE age < 5").status == "DELETE 20"
    assert len(commits) == 1


# -- Transactions through SQL -------------------------------------------------


def test_commit_through_sql_persists(db: Database, db_path: Path) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY, v TEXT)")
    assert execute(db, "BEGIN").status == "BEGIN"
    execute(db, "INSERT INTO t VALUES (1, 'a')")
    execute(db, "INSERT INTO t VALUES (2, 'b')")
    assert execute(db, "COMMIT").status == "COMMIT"
    db.close()
    with Database(db_path) as reopened:
        assert execute(reopened, "SELECT * FROM t").rows == ((1, "a"), (2, "b"))


def test_rollback_through_sql_discards_everything(users: Database) -> None:
    execute(users, "BEGIN")
    execute(users, "INSERT INTO users VALUES (100, 'x', 0)")
    execute(users, "DELETE FROM users WHERE id < 30")
    execute(users, "CREATE TABLE t2 (id INT PRIMARY KEY)")
    assert execute(users, "SELECT id FROM users WHERE id >= 39").rows == ((39,), (40,), (100,))  # own writes
    assert execute(users, "ROLLBACK").status == "ROLLBACK"
    assert users.scan("users") == USER_ROWS
    assert users.table_names() == ["users"]
    users.check_invariants()


def test_transaction_misuse_through_sql(db: Database) -> None:
    with pytest.raises(TransactionError):
        execute(db, "COMMIT")
    with pytest.raises(TransactionError):
        execute(db, "ROLLBACK")
    execute(db, "BEGIN")
    with pytest.raises(TransactionError):
        execute(db, "BEGIN")
    assert db.in_transaction


def test_failed_statement_inside_transaction_keeps_it_open(users: Database) -> None:
    execute(users, "BEGIN")
    execute(users, "INSERT INTO users VALUES (100, 'x', 0)")
    with pytest.raises(DuplicateKeyError):
        execute(users, "INSERT INTO users VALUES (1, 'dup', 0)")
    with pytest.raises(ExecutionError):
        execute(users, "SELECT nope FROM users")
    assert users.in_transaction
    execute(users, "COMMIT")
    assert execute(users, "SELECT name FROM users WHERE id = 100").rows == (("x",),)


# -- Persistence --------------------------------------------------------------


def test_data_written_through_sql_survives_reopen(db: Database, db_path: Path) -> None:
    execute(db, "CREATE TABLE t (id INT PRIMARY KEY, v TEXT)")
    execute(db, "BEGIN")
    for i in range(300):
        execute(db, f"INSERT INTO t VALUES ({i}, 'v{i}')")
    execute(db, "COMMIT")
    execute(db, "DELETE FROM t WHERE id >= 100")
    db.close()
    with Database(db_path) as reopened:
        result = execute(reopened, "SELECT * FROM t WHERE id > 90")
        assert result.rows == tuple((i, f"v{i}") for i in range(91, 100))
        assert execute(reopened, "SELECT * FROM t").status == "SELECT 100"
        reopened.check_invariants()


# -- EXPLAIN (stretch goal) ---------------------------------------------------


@pytest.mark.parametrize(("where", "access"), PLAN_CASES, ids=[w or "no-where" for w, _ in PLAN_CASES])
def test_explain_shows_the_plan_select_would_use(users: Database, where: str, access: str) -> None:
    result = execute(users, f"EXPLAIN SELECT * FROM users {where}")
    assert result.status == "EXPLAIN"
    assert result.plan == execute(users, f"SELECT * FROM users {where}").plan
    assert result.plan.access == access
    assert result.columns == ("QUERY PLAN",)
    assert result.rows == ((result.plan.describe(),),)


@pytest.mark.parametrize(
    ("sql", "text"),
    [
        ("SELECT * FROM users WHERE id = 5", "INDEX LOOKUP on users using primary key (id = 5)"),
        ("SELECT name FROM users WHERE id > -5", "INDEX RANGE SCAN on users using primary key (id > -5)"),
        ("SELECT * FROM users", "FULL SCAN on users"),
        ("SELECT * FROM users WHERE id != 5", "FULL SCAN on users, filter (id != 5)"),
        ("SELECT * FROM users WHERE name = 'it''s'", "FULL SCAN on users, filter (name = 'it''s')"),
        ("DELETE FROM users WHERE id <= 3", "INDEX RANGE SCAN on users using primary key (id <= 3)"),
    ],
)
def test_explain_text(users: Database, sql: str, text: str) -> None:
    assert execute(users, f"EXPLAIN {sql}").rows == ((text,),)


def test_explain_reads_no_rows(users: Database, monkeypatch) -> None:
    calls = record_access_paths(monkeypatch)
    execute(users, "EXPLAIN SELECT * FROM users WHERE name = 'x'")
    execute(users, "EXPLAIN DELETE FROM users")
    assert calls == []


def test_explain_delete_deletes_nothing(users: Database, db_path: Path) -> None:
    wal_size = db_path.with_suffix(".wal").stat().st_size
    db_bytes = db_path.read_bytes()
    execute(users, "EXPLAIN DELETE FROM users WHERE id < 30")
    assert users.scan("users") == USER_ROWS
    assert db_path.read_bytes() == db_bytes
    assert db_path.with_suffix(".wal").stat().st_size == wal_size


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("EXPLAIN SELECT * FROM nope", TableNotFoundError),
        ("EXPLAIN SELECT nope FROM users", ExecutionError),
        ("EXPLAIN SELECT * FROM users WHERE id = 'x'", ExecutionError),
        ("EXPLAIN DELETE FROM users WHERE nope = 1", ExecutionError),
    ],
)
def test_explain_checks_the_statement_like_running_it(users: Database, sql: str, error: type) -> None:
    with pytest.raises(error):
        execute(users, sql)
