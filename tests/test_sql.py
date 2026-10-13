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
- ";" is not part of the grammar (the REPL will strip a trailing one).

Positions in error messages are 1-based character positions.
"""

from __future__ import annotations

import pytest

from minidb.sql.parser import (
    Begin,
    ColumnDef,
    Commit,
    Condition,
    CreateTable,
    Delete,
    Insert,
    Rollback,
    Select,
    parse,
)
from minidb.sql.tokenizer import SQLSyntaxError, Token, tokenize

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
