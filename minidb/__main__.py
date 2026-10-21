"""REPL entry point: ``python -m minidb mydb.db``.

Reads SQL statements from the user, hands them to the SQL executor, and prints
results. Owns only user interaction; it contains no storage or query logic.

What the REPL decides (and the parser does not):
- When a statement is complete: at a ";" outside a string. A statement may
  span several lines, and several may share a line. The ";" is stripped
  before parsing, because it is not part of the grammar (design.md 8.1).
- How results look: an aligned table and a row count for SELECT, the status
  tag ("INSERT 1") for everything else.
- What Ctrl-C and Ctrl-D mean: Ctrl-C drops the statement being typed, or
  interrupts the one running (Database cleans up its pages); Ctrl-D ends the
  session and rolls back an open transaction, which is what closing the
  database would do anyway, but said out loud.
- Dot commands: .help, .tables, .schema [table], .quit / .exit.

When standard input is not a terminal (``python -m minidb x.db < script.sql``)
there is no banner and no prompts, and the exit status is 1 if any statement
failed, so scripts can be checked.
"""

from __future__ import annotations

import argparse
import sys
from typing import Callable, TextIO

from minidb.catalog import TableSchema
from minidb.sql.executor import Result, execute
from minidb.txn import Database

PROMPT = "minidb> "
TRANSACTION_PROMPT = "minidb*> "  # the * means "inside BEGIN ... COMMIT", as in psql
CONTINUATION_PROMPT = "   ...> "

HELP_TEXT = """\
End every SQL statement with ';'. A statement may span several lines.

SQL:
  CREATE TABLE t (id INT PRIMARY KEY, name TEXT, ...);
  INSERT INTO t VALUES (1, 'text');
  SELECT * FROM t [WHERE column op value];      op: = != < <= > >=
  SELECT col1, col2 FROM t [WHERE ...];
  DELETE FROM t [WHERE column op value];
  EXPLAIN SELECT ...;  EXPLAIN DELETE ...;   show the plan (index or scan)
  BEGIN;  COMMIT;  ROLLBACK;

Commands:
  .help             show this text
  .tables           list the tables
  .schema [table]   show CREATE TABLE statements
  .quit / .exit     leave (an open transaction is rolled back)

Ctrl-C cancels the statement being typed or running; Ctrl-D leaves."""

ReadLine = Callable[[str], str]


# -- input ------------------------------------------------------------------


def split_statements(text: str) -> tuple[list[str], str]:
    """Cut the complete statements off the front of ``text``.

    Returns (statements without their ';', the unfinished rest). A ';' inside
    a quoted string does not end a statement. A doubled quote ('') inside a
    string flips the "in a string" state twice, so it needs no special case.

        "BEGIN; INSERT"  ->  (["BEGIN"], " INSERT")
    """
    statements: list[str] = []
    start = 0
    in_string = False
    for i, char in enumerate(text):
        if char == "'":
            in_string = not in_string
        elif char == ";" and not in_string:
            statement = text[start:i].strip()
            if statement:
                statements.append(statement)
            start = i + 1
    return statements, text[start:]


# -- output -----------------------------------------------------------------


def format_table(columns: tuple[str, ...], rows: tuple[tuple, ...]) -> str:
    """Columns separated by " | ", a dashed line under the header, numbers right-aligned.

        id | name
        ---+------
         1 | alice
        20 | bob
    """
    cells = [[str(value) for value in row] for row in rows]
    widths = [max([len(name)] + [len(row[i]) for row in cells]) for i, name in enumerate(columns)]
    numeric = [bool(rows) and all(isinstance(row[i], int) for row in rows) for i in range(len(columns))]

    def line(values: list[str]) -> str:
        padded = [v.rjust(w) if num else v.ljust(w) for v, w, num in zip(values, widths, numeric)]
        return " | ".join(padded).rstrip()

    header = " | ".join(name.ljust(w) for name, w in zip(columns, widths)).rstrip()
    separator = "-+-".join("-" * w for w in widths)
    return "\n".join([header, separator] + [line(row) for row in cells])


def format_result(result: Result) -> str:
    if not result.columns:
        return result.status
    count = len(result.rows)
    return f"{format_table(result.columns, result.rows)}\n({count} {'row' if count == 1 else 'rows'})"


def format_schema(schema: TableSchema) -> str:
    columns = ", ".join(f"{c.name} {c.type}{' PRIMARY KEY' if c.primary_key else ''}" for c in schema.columns)
    return f"CREATE TABLE {schema.name} ({columns});"


# -- the loop ---------------------------------------------------------------


class Quit(Exception):
    """Raised by .quit / .exit to leave the loop."""


def run_dot_command(db: Database, line: str, out: TextIO) -> None:
    """Run one dot command. Raises Quit, or an exception with a message for the user."""
    command, *args = line.split()
    if command in (".quit", ".exit"):
        raise Quit
    if command == ".help":
        print(HELP_TEXT, file=out)
    elif command == ".tables":
        print("\n".join(db.table_names()) or "(no tables)", file=out)
    elif command == ".schema":
        schemas = [db.catalog.get(name) for name in args] if args else db.catalog.tables()
        for schema in schemas:
            print(format_schema(schema), file=out)
    else:
        raise ValueError(f"unknown command {command!r}; type .help for the list")


def run_statement(db: Database, sql: str, out: TextIO, err: TextIO) -> bool:
    """Execute one statement and print its result or error. Returns True if it succeeded."""
    was_in_transaction = db.in_transaction
    try:
        print(format_result(execute(db, sql)), file=out)
        return True
    except KeyboardInterrupt:
        # Database has already discarded the statement's pages (and, inside
        # BEGIN, the whole transaction if the statement had changed any).
        if was_in_transaction and not db.in_transaction:
            print("Error: interrupted, transaction rolled back", file=err)
        else:
            print("Error: interrupted, statement cancelled", file=err)
        return False
    except Exception as exc:
        print(f"Error: {exc}", file=err)
        return False


def run_repl(db: Database, read_line: ReadLine, out: TextIO, err: TextIO) -> int:
    """Read, execute and print until end of input or .quit. Returns the number of errors.

    ``read_line(prompt)`` returns one line without its newline, raises
    EOFError at the end of input and KeyboardInterrupt on Ctrl-C (exactly
    what the built-in ``input`` does).
    """
    buffer = ""
    errors = 0
    while True:
        if buffer:
            prompt = CONTINUATION_PROMPT
        else:
            prompt = TRANSACTION_PROMPT if db.in_transaction else PROMPT
        try:
            line = read_line(prompt)
        except KeyboardInterrupt:
            buffer = ""  # Ctrl-C while typing: forget the unfinished statement
            print(file=out)
            continue
        except EOFError:
            break

        if not buffer and line.strip().startswith("."):
            try:
                run_dot_command(db, line.strip(), out)
            except Quit:
                break
            except Exception as exc:
                print(f"Error: {exc}", file=err)
                errors += 1
            continue

        statements, buffer = split_statements(buffer + line + "\n")
        if not buffer.strip():
            buffer = ""
        for sql in statements:
            if not run_statement(db, sql, out, err):
                errors += 1

    if buffer.strip():
        print(f"Error: incomplete statement at end of input (missing ';'): {buffer.strip()}", file=err)
        errors += 1
    if db.in_transaction:
        db.rollback()
        print("Open transaction rolled back (no COMMIT before exit).", file=err)
    return errors


# -- entry point ------------------------------------------------------------


def read_terminal_line(prompt: str) -> str:
    """read_line for a terminal: input() with the prompt, plus a newline after Ctrl-D
    so whatever is printed next does not land on the prompt line."""
    try:
        return input(prompt)
    except EOFError:
        print()
        raise


def read_stdin_line(prompt: str) -> str:
    """read_line for piped input: no prompt, EOFError at the end."""
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m minidb", description="MiniDB interactive SQL shell.")
    parser.add_argument("database", help="database file (created if it does not exist); the WAL sits next to it")
    args = parser.parse_args(argv)

    try:
        db = Database(args.database)  # runs crash recovery first
    except Exception as exc:
        print(f"Error: cannot open {args.database}: {exc}", file=sys.stderr)
        return 1

    interactive = sys.stdin.isatty()
    if interactive:
        try:
            import readline  # noqa: F401  (gives input() line editing and history)
        except ImportError:
            pass
        print(f"MiniDB on {args.database}. Type .help for help, .quit to leave.")
        read_line: ReadLine = read_terminal_line
    else:
        read_line = read_stdin_line

    with db:
        errors = run_repl(db, read_line, sys.stdout, sys.stderr)
    if interactive:
        return 0
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
