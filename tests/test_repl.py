"""Tests for the REPL (minidb/__main__.py).

The REPL owns only user interaction:
- a statement ends at a ";" outside a string, and may span several lines;
  several statements may share a line; the ";" is stripped before parsing;
- results are printed as an aligned table with a row count, other statements
  print their status ("INSERT 1");
- errors are printed and the loop goes on; Ctrl-C clears the line being typed
  or interrupts the running statement; Ctrl-D (end of input) exits and rolls
  back an open transaction;
- dot commands (.help, .tables, .schema, .quit) at the start of a statement.

Most tests drive run_repl() with a fake terminal; the last ones run
``python -m minidb`` as a real process.
"""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from minidb.__main__ import (
    CONTINUATION_PROMPT,
    PROMPT,
    TRANSACTION_PROMPT,
    format_result,
    format_table,
    run_repl,
    split_statements,
)
from minidb.btree import BTree
from minidb.sql.executor import Result
from minidb.txn import Database

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeTerminal:
    """Feeds scripted lines to run_repl and records the prompts it shows.

    A line equal to KeyboardInterrupt simulates Ctrl-C while typing; the end
    of the script simulates Ctrl-D.
    """

    def __init__(self, lines) -> None:
        self.lines = list(lines)
        self.prompts: list[str] = []

    def read_line(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        line = self.lines.pop(0)
        if line is KeyboardInterrupt:
            raise KeyboardInterrupt
        return line


def run(db: Database, *lines) -> tuple[str, str, int, FakeTerminal]:
    terminal = FakeTerminal(lines)
    out, err = io.StringIO(), io.StringIO()
    errors = run_repl(db, terminal.read_line, out, err)
    return out.getvalue(), err.getvalue(), errors, terminal


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "repl.db"


@pytest.fixture
def db(db_path: Path):
    database = Database(db_path)
    yield database
    database.close()


@pytest.fixture
def users(db: Database) -> Database:
    run(
        db,
        "CREATE TABLE users (id INT PRIMARY KEY, name TEXT);",
        "INSERT INTO users VALUES (1, 'alice'); INSERT INTO users VALUES (20, 'bob');",
    )
    return db


# ---------------------------------------------------------------------------
# Splitting input into statements
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "statements", "rest"),
    [
        ("", [], ""),
        ("SELECT * FROM t", [], "SELECT * FROM t"),
        ("SELECT * FROM t;", ["SELECT * FROM t"], ""),
        ("BEGIN; COMMIT;", ["BEGIN", "COMMIT"], ""),
        ("BEGIN; INSERT", ["BEGIN"], " INSERT"),
        ("SELECT *\nFROM t\n;", ["SELECT *\nFROM t"], ""),
        ("INSERT INTO t VALUES (1, 'a;b');", ["INSERT INTO t VALUES (1, 'a;b')"], ""),
        ("INSERT INTO t VALUES (1, 'it''s;');", ["INSERT INTO t VALUES (1, 'it''s;')"], ""),
        ("INSERT INTO t VALUES (1, 'abc;", [], "INSERT INTO t VALUES (1, 'abc;"),  # string still open
        (";; ;", [], ""),
    ],
    ids=["empty", "no-semicolon", "one", "two", "one-and-a-half", "multi-line", "semicolon-in-string",
         "escaped-quote", "open-string", "empty-statements"],
)  # fmt: skip
def test_split_statements(text: str, statements: list[str], rest: str) -> None:
    assert split_statements(text) == (statements, rest)


# ---------------------------------------------------------------------------
# Formatting results
# ---------------------------------------------------------------------------


def test_format_table_aligns_columns_and_right_aligns_numbers() -> None:
    assert format_table(("id", "name"), ((1, "alice"), (20, "bob"))) == (
        "id | name\n"
        "---+------\n"
        " 1 | alice\n"
        "20 | bob"
    )  # fmt: skip


def test_format_table_with_no_rows_shows_header() -> None:
    assert format_table(("id", "name"), ()) == "id | name\n---+-----"


def test_format_result_for_select_counts_rows() -> None:
    one = Result("SELECT 1", ("id",), ((7,),))
    assert format_result(one) == "id\n--\n 7\n(1 row)"
    none = Result("SELECT 0", ("id",), ())
    assert format_result(none) == "id\n--\n(0 rows)"


def test_format_result_for_other_statements_is_the_status() -> None:
    assert format_result(Result("INSERT 1")) == "INSERT 1"
    assert format_result(Result("DELETE 3")) == "DELETE 3"


# ---------------------------------------------------------------------------
# The read-eval-print loop
# ---------------------------------------------------------------------------


def test_session_create_insert_select(db: Database) -> None:
    out, err, errors, _ = run(
        db,
        "CREATE TABLE users (id INT PRIMARY KEY, name TEXT);",
        "INSERT INTO users VALUES (2, 'bob');",
        "INSERT INTO users VALUES (1, 'alice');",
        "SELECT * FROM users;",
    )
    assert err == "" and errors == 0
    assert out == (
        "CREATE TABLE\n"
        "INSERT 1\n"
        "INSERT 1\n"
        "id | name\n"
        "---+------\n"
        " 1 | alice\n"
        " 2 | bob\n"
        "(2 rows)\n"
    )  # fmt: skip


def test_statement_over_several_lines(users: Database) -> None:
    out, _, errors, terminal = run(users, "SELECT name", "FROM users", "WHERE id = 20;")
    assert errors == 0
    assert "bob" in out and "alice" not in out
    # The first prompt asks for a statement, the next two continue it, then a new one.
    assert terminal.prompts[:4] == [PROMPT, CONTINUATION_PROMPT, CONTINUATION_PROMPT, PROMPT]


def test_several_statements_on_one_line(users: Database) -> None:
    out, _, errors, _ = run(users, "DELETE FROM users WHERE id = 1; SELECT id FROM users;")
    assert errors == 0
    assert out == "DELETE 1\nid\n--\n20\n(1 row)\n"


def test_blank_lines_are_ignored(users: Database) -> None:
    out, err, errors, terminal = run(users, "", "   ", "SELECT id FROM users WHERE id = 1;")
    assert errors == 0 and err == ""
    assert terminal.prompts[:3] == [PROMPT, PROMPT, PROMPT]


def test_errors_are_reported_and_the_loop_continues(users: Database) -> None:
    out, err, errors, _ = run(
        users,
        "SELECT * FORM users;",
        "INSERT INTO users VALUES (1, 'dup');",
        "SELECT nope FROM users;",
        "SELECT name FROM users WHERE id = 1;",
    )
    assert errors == 3
    assert "Error: expected FROM, found identifier 'FORM' at position 10\n  SELECT * FORM users\n           ^" in err
    assert "Error: duplicate key 1" in err
    assert "Error: no such column 'nope'" in err
    assert "alice" in out  # the last statement still ran


def test_prompt_shows_open_transaction(users: Database) -> None:
    _, _, errors, terminal = run(users, "BEGIN;", "INSERT INTO users VALUES (3, 'c');", "COMMIT;")
    assert errors == 0
    assert terminal.prompts[:4] == [PROMPT, TRANSACTION_PROMPT, TRANSACTION_PROMPT, PROMPT]


def test_end_of_input_rolls_back_open_transaction(users: Database, db_path: Path) -> None:
    out, err, _, _ = run(users, "BEGIN;", "INSERT INTO users VALUES (3, 'c');")
    assert "rolled back" in err
    assert not users.in_transaction
    users.close()
    with Database(db_path) as reopened:
        assert reopened.get("users", 3) is None


def test_incomplete_statement_at_end_of_input_is_an_error_not_executed(users: Database) -> None:
    _, err, errors, _ = run(users, "DELETE FROM users")
    assert errors == 1
    assert "incomplete statement" in err
    assert len(users.scan("users")) == 2


def test_ctrl_c_while_typing_discards_the_partial_statement(users: Database) -> None:
    out, err, errors, terminal = run(users, "SELECT *", KeyboardInterrupt, "SELECT id FROM users WHERE id = 1;")
    assert errors == 0 and err == ""
    assert "\n 1\n(1 row)" in out
    assert terminal.prompts[:3] == [PROMPT, CONTINUATION_PROMPT, PROMPT]


def interrupt_after_inserting(monkeypatch, doomed_key: int) -> None:
    """Simulate Ctrl-C right after the B+ Tree insert of ``doomed_key`` changed its pages."""
    real_insert = BTree.insert

    def insert(self, key, value):
        real_insert(self, key, value)
        if key == doomed_key:
            raise KeyboardInterrupt

    monkeypatch.setattr(BTree, "insert", insert)


def test_ctrl_c_during_a_statement_interrupts_only_that_statement(
    users: Database, db_path: Path, monkeypatch
) -> None:
    interrupt_after_inserting(monkeypatch, 5)
    _, err, errors, _ = run(users, "INSERT INTO users VALUES (5, 'half');", "INSERT INTO users VALUES (6, 'f');")
    assert errors == 1
    assert "interrupted" in err
    users.close()
    with Database(db_path) as reopened:
        assert [row[0] for row in reopened.scan("users")] == [1, 6, 20]  # 5 was never committed


def test_ctrl_c_inside_transaction_reports_rollback(users: Database, monkeypatch) -> None:
    interrupt_after_inserting(monkeypatch, 4)
    _, err, _, terminal = run(
        users,
        "BEGIN;",
        "INSERT INTO users VALUES (3, 'c');",
        "INSERT INTO users VALUES (4, 'd');",  # interrupted: the whole transaction goes
        "SELECT id FROM users;",
    )
    assert "interrupted, transaction rolled back" in err
    assert not users.in_transaction
    assert terminal.prompts[3] == PROMPT  # back to auto-commit
    assert [row[0] for row in users.scan("users")] == [1, 20]


# ---------------------------------------------------------------------------
# Dot commands
# ---------------------------------------------------------------------------


def test_tables_command(users: Database) -> None:
    run(users, "CREATE TABLE orders (id INT PRIMARY KEY);")
    out, _, errors, _ = run(users, ".tables")
    assert errors == 0
    assert out == "orders\nusers\n"


def test_tables_command_on_empty_database(db: Database) -> None:
    out, _, _, _ = run(db, ".tables")
    assert out == "(no tables)\n"


def test_schema_command(users: Database) -> None:
    run(users, "CREATE TABLE orders (item TEXT, id INT PRIMARY KEY);")
    out, _, _, _ = run(users, ".schema")
    assert out == (
        "CREATE TABLE orders (item TEXT, id INT PRIMARY KEY);\n"
        "CREATE TABLE users (id INT PRIMARY KEY, name TEXT);\n"
    )
    out, _, _, _ = run(users, ".schema users")
    assert out == "CREATE TABLE users (id INT PRIMARY KEY, name TEXT);\n"
    _, err, errors, _ = run(users, ".schema nope")
    assert errors == 1 and "no such table" in err


def test_help_command_lists_commands_and_statements(db: Database) -> None:
    out, _, _, _ = run(db, ".help")
    for word in (".tables", ".schema", ".quit", "CREATE TABLE", "SELECT", "BEGIN", "EXPLAIN"):
        assert word in out


@pytest.mark.parametrize("command", [".quit", ".exit"])
def test_quit_stops_reading(users: Database, command: str) -> None:
    out, _, _, terminal = run(users, command, "DELETE FROM users;")
    assert out == ""
    assert len(terminal.prompts) == 1
    assert len(users.scan("users")) == 2


def test_unknown_dot_command(db: Database) -> None:
    _, err, errors, _ = run(db, ".frobnicate")
    assert errors == 1
    assert "unknown command '.frobnicate'" in err


# ---------------------------------------------------------------------------
# python -m minidb, as a real process
# ---------------------------------------------------------------------------


def run_minidb(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "minidb", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        timeout=30,
    )


def test_script_from_stdin_and_data_survives_between_processes(db_path: Path) -> None:
    first = run_minidb(
        str(db_path),
        stdin="CREATE TABLE t (id INT PRIMARY KEY, v TEXT);\nINSERT INTO t VALUES (1, 'one');\n",
    )
    assert first.returncode == 0, first.stderr
    assert first.stdout == "CREATE TABLE\nINSERT 1\n"  # no prompts or banner when not interactive

    second = run_minidb(str(db_path), stdin="SELECT * FROM t;\n")
    assert second.returncode == 0, second.stderr
    assert second.stdout == "id | v\n---+----\n 1 | one\n(1 row)\n"


def test_script_with_an_error_exits_with_status_1(db_path: Path) -> None:
    result = run_minidb(str(db_path), stdin="SELECT * FROM nope;\n")
    assert result.returncode == 1
    assert "Error: no such table" in result.stderr


def test_missing_argument_prints_usage() -> None:
    result = run_minidb()
    assert result.returncode == 2
    assert "usage" in result.stderr


def test_unopenable_database_is_reported(tmp_path: Path) -> None:
    result = run_minidb(str(tmp_path))  # a directory, not a database file
    assert result.returncode == 1
    assert "Error: cannot open" in result.stderr
