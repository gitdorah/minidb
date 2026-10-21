"""SQL parser: turns a token list into an AST.

Responsible for the mini SQL grammar (CREATE TABLE, INSERT, SELECT ... WHERE,
DELETE, BEGIN, COMMIT, ROLLBACK, and EXPLAIN) and for clear syntax errors. Produces plain
AST objects; does not touch storage.

Recursive descent: one method per grammar rule (docs/design.md 8.1), each
consuming exactly the tokens its rule describes:

    statement  := explain | create | insert | select | delete | "BEGIN" | "COMMIT" | "ROLLBACK"
    explain    := "EXPLAIN" ( select | delete )
    create     := "CREATE" "TABLE" ident "(" coldef { "," coldef } ")"
    coldef     := ident type [ "PRIMARY" "KEY" ]
    type       := "INT" | "TEXT"
    insert     := "INSERT" "INTO" ident "VALUES" "(" literal { "," literal } ")"
    select     := "SELECT" ( "*" | ident { "," ident } ) "FROM" ident [ "WHERE" cond ]
    delete     := "DELETE" "FROM" ident [ "WHERE" cond ]
    cond       := ident op literal
    op         := "=" | "!=" | "<" | "<=" | ">" | ">="
    literal    := integer | 'string'

The grammar needs only one token of lookahead: the first keyword decides
the statement, and every optional part ("PRIMARY KEY", "WHERE", another
"," item) is announced by its first token.

The parser checks syntax only. Rules about meaning (exactly one INT PRIMARY
KEY, does the table exist, do the value types match) belong to the catalog
and executor, which can give better messages because they know the schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Union

from minidb.sql.tokenizer import SQLSyntaxError, Token, tokenize

Literal = Union[int, str]

# -- AST --------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnDef:
    name: str
    type: str  # "INT" or "TEXT"
    primary_key: bool


@dataclass(frozen=True)
class CreateTable:
    table: str
    columns: tuple[ColumnDef, ...]


@dataclass(frozen=True)
class Insert:
    table: str
    values: tuple[Literal, ...]


@dataclass(frozen=True)
class Condition:
    column: str
    op: str  # one of = != < <= > >=
    value: Literal


@dataclass(frozen=True)
class Select:
    table: str
    columns: tuple[str, ...] | None  # None means *
    where: Condition | None


@dataclass(frozen=True)
class Delete:
    table: str
    where: Condition | None


@dataclass(frozen=True)
class Begin:
    pass


@dataclass(frozen=True)
class Commit:
    pass


@dataclass(frozen=True)
class Rollback:
    pass


@dataclass(frozen=True)
class Explain:
    """Show the plan ``statement`` would use, without running it."""

    statement: Union[Select, Delete]


Statement = Union[CreateTable, Insert, Select, Delete, Begin, Commit, Rollback, Explain]

COMPARISON_OPS = ("=", "!=", "<", "<=", ">", ">=")
STATEMENT_KEYWORDS = ("CREATE", "INSERT", "SELECT", "DELETE", "BEGIN", "COMMIT", "ROLLBACK", "EXPLAIN")


def parse(text: str) -> Statement:
    """Parse exactly one statement. Raises SQLSyntaxError (a SyntaxError)."""
    return Parser(text).parse_statement()


# -- parser -----------------------------------------------------------------


def describe(token: Token) -> str:
    """How a token is named in an error message: "identifier 'FORM'", "end of input", ..."""
    if token.kind == "EOF":
        return "end of input"
    if token.kind == "KEYWORD":
        return f"keyword {token.value}"
    if token.kind == "IDENT":
        return f"identifier {token.value!r}"
    if token.kind == "INTEGER":
        return f"integer {token.value}"
    if token.kind == "STRING":
        return f"string {token.value!r}"
    return repr(token.value)  # a symbol such as '('


class Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = tokenize(text)
        self.pos = 0

    # -- token helpers -----------------------------------------------------

    @property
    def current(self) -> Token:
        return self.tokens[self.pos]

    def advance(self) -> Token:
        token = self.current
        if token.kind != "EOF":
            self.pos += 1
        return token

    def at_keyword(self, keyword: str) -> bool:
        return self.current.kind == "KEYWORD" and self.current.value == keyword

    def at_symbol(self, symbol: str) -> bool:
        return self.current.kind == "SYMBOL" and self.current.value == symbol

    def error(self, expected: str) -> SQLSyntaxError:
        """Build "expected X, found Y" pointing at the current token."""
        return SQLSyntaxError(f"expected {expected}, found {describe(self.current)}", self.text, self.current.offset)

    def expect_keyword(self, keyword: str) -> None:
        if not self.at_keyword(keyword):
            raise self.error(keyword)
        self.advance()

    def expect_symbol(self, symbol: str) -> None:
        if not self.at_symbol(symbol):
            raise self.error(repr(symbol))
        self.advance()

    def expect_ident(self, what: str) -> str:
        """An identifier; ``what`` says which kind ("a table name", "a column name")."""
        if self.current.kind != "IDENT":
            raise self.error(what)
        return str(self.advance().value)

    # -- grammar rules -----------------------------------------------------

    def parse_statement(self) -> Statement:
        """statement := explain | create | insert | select | delete | BEGIN | COMMIT | ROLLBACK, then end of input."""
        token = self.current
        if token.kind != "KEYWORD" or token.value not in STATEMENT_KEYWORDS:
            raise self.error(f"a statement ({', '.join(STATEMENT_KEYWORDS)})")

        rules = {
            "CREATE": self.parse_create,
            "INSERT": self.parse_insert,
            "SELECT": self.parse_select,
            "DELETE": self.parse_delete,
            "BEGIN": lambda: self._single_keyword(Begin()),
            "COMMIT": lambda: self._single_keyword(Commit()),
            "ROLLBACK": lambda: self._single_keyword(Rollback()),
            "EXPLAIN": self.parse_explain,
        }
        statement = rules[str(token.value)]()

        if self.current.kind != "EOF":
            # Stopping here instead of ignoring the rest catches typos such as
            # "WHERE id = 1 AND ..." that would otherwise silently drop a filter.
            raise SQLSyntaxError(
                f"unexpected {describe(self.current)} after the end of the statement",
                self.text,
                self.current.offset,
            )
        return statement

    def _single_keyword(self, node: Statement) -> Statement:
        self.advance()
        return node

    def parse_explain(self) -> Explain:
        """explain := EXPLAIN ( select | delete )

        Only statements that have a plan can be explained. EXPLAIN EXPLAIN is
        rejected by the same check, since EXPLAIN is neither SELECT nor DELETE.
        """
        self.expect_keyword("EXPLAIN")
        if self.at_keyword("SELECT"):
            return Explain(self.parse_select())
        if self.at_keyword("DELETE"):
            return Explain(self.parse_delete())
        raise self.error("SELECT or DELETE after EXPLAIN")

    def parse_create(self) -> CreateTable:
        """create := CREATE TABLE ident "(" coldef { "," coldef } ")" """
        self.expect_keyword("CREATE")
        self.expect_keyword("TABLE")
        table = self.expect_ident("a table name")
        self.expect_symbol("(")
        columns = [self.parse_coldef()]
        while self.at_symbol(","):
            self.advance()
            columns.append(self.parse_coldef())
        self.expect_list_end()
        return CreateTable(table, tuple(columns))

    def parse_coldef(self) -> ColumnDef:
        """coldef := ident type [ PRIMARY KEY ]"""
        name = self.expect_ident("a column name")
        column_type = self.parse_type()
        primary_key = False
        if self.at_keyword("PRIMARY"):
            self.advance()
            self.expect_keyword("KEY")
            primary_key = True
        return ColumnDef(name, column_type, primary_key)

    def parse_type(self) -> str:
        """type := INT | TEXT"""
        if self.at_keyword("INT") or self.at_keyword("TEXT"):
            return str(self.advance().value)
        raise self.error("a column type (INT or TEXT)")

    def parse_insert(self) -> Insert:
        """insert := INSERT INTO ident VALUES "(" literal { "," literal } ")" """
        self.expect_keyword("INSERT")
        self.expect_keyword("INTO")
        table = self.expect_ident("a table name")
        self.expect_keyword("VALUES")
        self.expect_symbol("(")
        values = [self.parse_literal()]
        while self.at_symbol(","):
            self.advance()
            values.append(self.parse_literal())
        self.expect_list_end()
        return Insert(table, tuple(values))

    def expect_list_end(self) -> None:
        """After a list item only "," (another item) or ")" (the end) may follow."""
        if not self.at_symbol(")"):
            raise self.error("',' or ')'")
        self.advance()

    def parse_select(self) -> Select:
        """select := SELECT ( "*" | ident { "," ident } ) FROM ident [ WHERE cond ]"""
        self.expect_keyword("SELECT")
        columns: tuple[str, ...] | None
        if self.at_symbol("*"):
            self.advance()
            columns = None
        else:
            names = [self.expect_ident("'*' or a column name")]
            while self.at_symbol(","):
                self.advance()
                names.append(self.expect_ident("a column name"))
            columns = tuple(names)
        self.expect_keyword("FROM")
        table = self.expect_ident("a table name")
        return Select(table, columns, self.parse_optional_where())

    def parse_delete(self) -> Delete:
        """delete := DELETE FROM ident [ WHERE cond ]"""
        self.expect_keyword("DELETE")
        self.expect_keyword("FROM")
        table = self.expect_ident("a table name")
        return Delete(table, self.parse_optional_where())

    def parse_optional_where(self) -> Condition | None:
        if not self.at_keyword("WHERE"):
            return None
        self.advance()
        return self.parse_condition()

    def parse_condition(self) -> Condition:
        """cond := ident op literal"""
        column = self.expect_ident("a column name")
        if self.current.kind != "SYMBOL" or self.current.value not in COMPARISON_OPS:
            raise self.error(f"a comparison operator ({' '.join(COMPARISON_OPS)})")
        op = str(self.advance().value)
        return Condition(column, op, self.parse_literal())

    def parse_literal(self) -> Literal:
        """literal := integer | 'string'"""
        if self.current.kind in ("INTEGER", "STRING"):
            return self.advance().value  # type: ignore[return-value]
        raise self.error("an integer or a string")
