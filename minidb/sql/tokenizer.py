"""SQL tokenizer: turns SQL text into a list of tokens.

Responsible for recognising keywords, identifiers, integer and quoted string
literals, operators, and punctuation, with positions for error messages.
Knows nothing about grammar or execution.

Token kinds:
    KEYWORD  value = the keyword in upper case ("SELECT")
    IDENT    value = the name exactly as written (case is kept)
    INTEGER  value = int; "-" directly followed by a digit is part of the number
    STRING   value = str; single quotes, '' inside a string means one quote
    SYMBOL   value = one of  ( ) , * = != < <= > >=
    EOF      value = None; always the last token, offset = len(text)

Every token records its 0-based character ``offset`` in the text, so the
parser can point at the exact place where a statement goes wrong.
"""

from __future__ import annotations

from dataclasses import dataclass

KEYWORDS = frozenset(
    {
        "BEGIN", "COMMIT", "CREATE", "DELETE", "EXPLAIN", "FROM", "INSERT", "INT", "INTO", "KEY",
        "PRIMARY", "ROLLBACK", "SELECT", "TABLE", "TEXT", "VALUES", "WHERE",
    }
)  # fmt: skip

# Two-character symbols are listed first so "<=" is never read as "<" then "=".
SYMBOLS = ("!=", "<=", ">=", "(", ")", ",", "*", "=", "<", ">")

I64_MIN = -(2**63)
I64_MAX = 2**63 - 1


@dataclass(frozen=True)
class Token:
    kind: str
    value: object
    offset: int


class SQLSyntaxError(SyntaxError):
    """A statement does not follow the grammar. Points at the offending character.

    A subclass of Python's SyntaxError, so ``except SyntaxError`` catches it.
    ``str(error)`` names the position and repeats the line with a caret:

        expected FROM, found identifier 'FORM' at position 10
          SELECT * FORM t
                   ^

    Attributes: ``position`` (1-based character position in the statement),
    ``line`` and ``column`` (1-based), ``reason`` (message without position).
    The standard SyntaxError fields are filled in the way Python expects
    (``msg``, ``lineno``, ``offset`` = 1-based column, ``text`` = the line),
    so an uncaught error also prints with a correct caret.
    """

    def __init__(self, message: str, text: str, offset: int) -> None:
        line_start = text.rfind("\n", 0, offset) + 1
        line_end = text.find("\n", offset)
        if line_end == -1:
            line_end = len(text)
        line = text.count("\n", 0, offset) + 1
        column = offset - line_start + 1
        source_line = text[line_start:line_end]
        where = f"position {offset + 1}" if "\n" not in text else f"line {line}, column {column}"

        # (filename, lineno, offset, text, end_lineno, end_offset): marking a
        # one-character span gives a single caret in Python's own traceback.
        super().__init__(f"{message} at {where}", (None, line, column, source_line, line, column + 1))
        self.reason = message
        self.position = offset + 1
        self.line = line
        self.column = column
        self._display = f"{message} at {where}\n  {source_line}\n  {' ' * (column - 1)}^"

    def __str__(self) -> str:
        return self._display


def tokenize(text: str) -> list[Token]:
    """Split ``text`` into tokens, ending with an EOF token."""
    tokens: list[Token] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char.isspace():
            i += 1
        elif char.isalpha() or char == "_":
            token, i = _read_word(text, i)
            tokens.append(token)
        elif char.isdigit() or char == "-":
            token, i = _read_integer(text, i)
            tokens.append(token)
        elif char == "'":
            token, i = _read_string(text, i)
            tokens.append(token)
        else:
            token, i = _read_symbol(text, i)
            tokens.append(token)
    tokens.append(Token("EOF", None, len(text)))
    return tokens


def _read_word(text: str, start: int) -> tuple[Token, int]:
    """A keyword or an identifier: a letter or _, then letters, digits or _."""
    end = start
    while end < len(text) and (text[end].isalnum() or text[end] == "_"):
        end += 1
    word = text[start:end]
    if word.upper() in KEYWORDS:
        return Token("KEYWORD", word.upper(), start), end
    return Token("IDENT", word, start), end


def _read_integer(text: str, start: int) -> tuple[Token, int]:
    """An integer, optionally with a leading "-".

    The grammar has no subtraction, so "-5" can only mean the number minus
    five; reading it here keeps the parser simple. A "-" that is not directly
    followed by a digit is an error.
    """
    end = start + 1 if text[start] == "-" else start
    if end >= len(text) or not text[end].isdigit():
        raise SQLSyntaxError("'-' must be followed directly by a digit", text, start)
    while end < len(text) and text[end].isdigit():
        end += 1
    value = int(text[start:end])
    if not I64_MIN <= value <= I64_MAX:
        raise SQLSyntaxError(f"integer {text[start:end]} does not fit in a 64-bit INT", text, start)
    return Token("INTEGER", value, start), end


def _read_string(text: str, start: int) -> tuple[Token, int]:
    """A single-quoted string. Two quotes in a row stand for one quote character."""
    chars: list[str] = []
    i = start + 1
    while i < len(text):
        if text[i] == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                chars.append("'")
                i += 2
                continue
            return Token("STRING", "".join(chars), start), i + 1
        chars.append(text[i])
        i += 1
    raise SQLSyntaxError("unterminated string (missing closing ')", text, start)


def _read_symbol(text: str, start: int) -> tuple[Token, int]:
    for symbol in SYMBOLS:
        if text.startswith(symbol, start):
            return Token("SYMBOL", symbol, start), start + len(symbol)
    char = text[start]
    hint = " (strings use single quotes)" if char == '"' else ""
    raise SQLSyntaxError(f"unexpected character {char!r}{hint}", text, start)
