# Design Decisions

Format: `## YYYY-MM-DD: <decision>` then **Alternatives:** ... **Reason:** ...

## 2026-10-13: B+ Tree delete uses full rebalancing (borrow, then merge)
**Alternatives:** lazy delete (remove the key, never rebalance). **Reason:** keeps occupancy bounds as a checkable invariant and the tree height logarithmic after heavy deletes; lazy delete would leave empty leaves and wasted pages. Costs more code (borrow/merge for leaves and internal nodes).

## 2026-10-13: Deleting a missing key raises `KeyNotFoundError`
**Alternatives:** return `False`. **Reason:** symmetric with `DuplicateKeyError` on insert; errors cannot be silently ignored. The executor must catch it or search first.

## 2026-10-13: Insert/delete find parents via a root-to-leaf path, not parent pointers
**Alternatives:** store a parent page id in each node. **Reason:** a split would have to rewrite the parent pointer of every moved child (many extra dirty pages). The path is already known from the descent.

## 2026-10-13: `MAX_VALUE_BYTES = 256`, `DEFAULT_ORDER = 16` (provisional)
**Alternatives:** a larger row limit (lower fan-out), or separate leaf/internal orders. **Reason:** one order is simpler to explain; 15 cells of up to 266 bytes fit in a 4096-byte page. To revisit when the row format is designed.

## 2026-10-13: Minimal pager written ahead of its own tests
**Alternatives:** do the pager test-first before the B+ Tree. **Reason:** the B+ Tree was requested first and needs page storage. Only allocate/free/read/write/flush/close exist; `tests/test_pager.py` is still owed.

## 2026-10-13: "Order" means maximum children per node (max keys = order - 1)
**Alternatives:** order = maximum keys per node, or Knuth-style minimum degree. **Reason:** textbooks disagree; this matches Korth's `n` (max pointers per node). Stated once in `btree.py` and design.md 5.2 so the tests and code agree.

## 2026-10-13: A key equal to a separator lives in the right child
**Alternatives:** the left child (`key <= separator` goes left). **Reason:** follows from copying the right leaf's first key up on a leaf split, so the separator is always the smallest key that was in the right subtree. Search uses `bisect_right`.

## 2026-10-13: Delete does not refresh a separator that equals the deleted key
**Alternatives:** replace it with the right subtree's new smallest key. **Reason:** the rule is only "left < separator <= right"; removing a key cannot break it, so the extra page writes buy nothing. `check_invariants()` checks bounds, not that separators equal an existing key.

## 2026-10-13: Underflow fix order: borrow left, borrow right, merge left, merge right
**Alternatives:** merge first; consider right sibling first. **Reason:** borrowing touches three pages and never shrinks the parent, so it avoids cascading merges. Left-first is an arbitrary but fixed convention. Only siblings under the same parent are used, because their shared separator is the one that must change.

## 2026-10-13: `check_invariants()` raises `BTreeInvariantError` instead of using `assert`
**Alternatives:** plain `assert` statements. **Reason:** `python -O` strips asserts, which would silently turn the checker off.

## 2026-10-13: The tree stores only its root page id; order is passed in by the caller
**Alternatives:** store the order (and root) in a tree metadata page. **Reason:** the catalog will already persist one root page id per table, so the tree needs no extra page. Cost: the caller must persist `root_page_id` after every insert/delete (it changes when the root splits or collapses) and must reopen with the same order. A mismatched order is not detected.

## 2026-10-13: Pager now implemented test-first (follows up "Minimal pager written ahead of its own tests")
**Alternatives:** none. **Reason:** `tests/test_pager.py` now exists (34 tests). The pager gained `catalog_root`, `dirty_page_ids`, header-page protection, use-after-close errors and stricter header validation.

## 2026-10-13: `close()` discards unflushed changes instead of flushing
**Alternatives:** `close()` flushes dirty pages. **Reason:** under no-steal only a commit may write pages to the file, and a commit must log them to the WAL first. A flushing `close()` would bypass the WAL and make "close without commit" act like a commit. So "close and reopen preserves all data" means all *flushed* data.

## 2026-10-13: A new database writes nothing to disk until the first `flush()`
**Alternatives:** write the header page immediately on create. **Reason:** keeps the rule "only `flush()` writes the file" with no exceptions. A zero-length file is therefore treated as a new, empty database.

## 2026-10-13: Page 0 cannot be written through `write_page`
**Alternatives:** allow it. **Reason:** the header fields are cached as attributes; a raw write would make the bytes and the attributes disagree. Header changes go through `allocate_page`, `free_page` and the `catalog_root` setter.

## 2026-10-13: Free list is a LIFO stack threaded through the free pages
**Alternatives:** a bitmap page; never reuse pages. **Reason:** costs no extra pages and one header field. Double-free is not detected (documented limitation).

## 2026-10-13: No file-size check against `num_pages` on open
**Alternatives:** reject the file if it is shorter than `num_pages * 4096`. **Reason:** WAL recovery may need to open a file left short by a crash during `flush()`. A missing page is reported as "truncated" when it is read instead.

## 2026-10-13: `MAX_ROW_BYTES = 256` (final; replaces the provisional `MAX_VALUE_BYTES = 256` entry)
**Alternatives:** 128 bytes (order 30, 29 rows per leaf); 512 bytes (order 8, 7 rows per leaf); separate leaf and internal capacities so the internal fan-out is not limited by row size. **Reason:** with one order for every node, the worst-case row size sets the fan-out of the whole tree. 256 bytes still fits a demo row such as (INT id, a name, an email) several times over, and keeps 15 rows per leaf (3997 of 4096 bytes when every row is maximum size). 512 would halve the fan-out and make the tree noticeably taller; 128 is tight for TEXT columns. Larger rows raise `RowTooLargeError` (subclass of `BTreeError` and `ValueError`), whose message gives the actual size and the limit. Renamed to `MAX_ROW_BYTES` to match the project plan.

## 2026-10-13: No in-memory B+ Tree variant
**Alternatives:** keep an object-reference tree alongside the page-backed one and parametrize the tests over both. **Reason:** the tree was page-backed from the first implementation (children are page ids, nodes are `struct`-encoded pages read and written through the pager), so there was no in-memory version to refactor from. Writing one only to test it would add code with no other use. The page layout is pinned instead by tests that decode raw page bytes.

## 2026-10-13: `recover()` lives in wal.py and writes the .db file directly, not through the Pager
**Alternatives:** recovery in txn.py (proposed earlier); recovery via `Pager.write_page` + `flush`. **Reason:** after a crash at `mid_db_write`, page 0 may be stale or the file shorter than `num_pages` says, and the Pager may refuse to open it or misread it. Raw page-offset writes need nothing from the file. wal.py's responsibility already included recovery. `open_with_recovery(db_path)` is the single safe entry point: recover, then open Pager and WAL.

## 2026-10-13: `commit()` is a function in wal.py taking (pager, wal, txn_id)
**Alternatives:** `Pager.commit()` owning the WAL; commit inside txn.py. **Reason:** keeps both halves of the protocol (6.3 and 6.4) in one file, keeps the pager free of WAL knowledge, and avoids a pager <-> wal import cycle (wal needs `PAGE_SIZE`). txn.py will call it and add BEGIN/ROLLBACK and txn ids.

## 2026-10-13: Opening a WAL cuts off a torn tail
**Alternatives:** leave the tail and append after it. **Reason:** the reader stops at the garbage, so anything appended after it, including fsynced COMMITs, would be lost. The cut is not fsynced; if lost, the next open cuts again.

## 2026-10-13: Each record type has exactly one legal `payload_len`; type codes 1 and 2, 0 unused
**Alternatives:** trust `payload_len` and rely on the CRC alone. **Reason:** a corrupt length could otherwise make the reader try to read gigabytes before the CRC check. Code 0 unused so zero-filled (never written) space can never parse.

## 2026-10-13: `mid_wal_write` fires between the two halves of a record; `mid_db_write` after the first page
**Alternatives:** fire between whole records / between whole pages. **Reason:** produces a genuinely torn WAL record and a genuinely mixed old/new database, the hardest cases recovery must handle. Both flush Python's buffer before the failpoint so the bytes reach the OS and survive `os._exit`.

## 2026-10-13: WAL truncate is not fsynced; a commit with no dirty pages writes nothing
**Alternatives:** fsync after truncate; always log a COMMIT. **Reason:** an undone truncate only causes a harmless repeat of idempotent redo, so the extra fsync buys nothing. A read-only transaction has nothing to make durable.

## 2026-10-13: `failpoint()` rejects unknown names with ValueError
**Alternatives:** exactly the planned behaviour (compare and exit) with no check. **Reason:** a misspelled failpoint never fires, and a crash test using it would pass while testing nothing. The documented behaviour for the five known names is unchanged.

## 2026-10-13: Crash harness design choices
**Decision:** failpoint children disarm `MINIDB_FAILPOINT` at start and re-arm it after a random 0-4 commits; one database is reused across all runs; `--runs` is the total, split round-robin across 5 failpoints + SIGKILL; batch ids are never reused (the parent passes the next id); the tree root is stored in the header's `catalog_root` until the catalog exists. **Alternatives:** die on the first commit of every run; a fresh database per run; `--runs` per mode. **Reason:** dying on the first commit would leave check (3) ("reported commits are present") with nothing to check in failpoint runs; reusing the database means crashes also hit a large, already-recovered tree and catch damage that only shows up in a later run.

## 2026-10-13: Catalog is a B+ Tree keyed by table id, cached in a dict by name
**Alternatives:** a dedicated catalog page with a fixed table array; keying by a hash of the name. **Reason:** reuses the B+ Tree (no new page format), grows past one page, and root changes of the catalog itself use the same mechanism as table trees. Integer table ids avoid hash collisions; name lookup goes through an in-memory dict rebuilt by `reload()`. Entries share the 256-byte row limit, which caps schema size.

## 2026-10-13: `Database` lives in txn.py
**Alternatives:** a new `minidb/database.py`. **Reason:** the repo layout has no such file and txn.py is responsible for BEGIN/COMMIT/ROLLBACK and auto-commit, which is what `Database` mostly does. The SQL executor will call its table operations.

## 2026-10-13: Rollback via `Pager.discard_changes()`; failed statements decided by `Pager.write_count`
**Alternatives:** per-statement savepoints (an in-memory undo log of page before-images, SQLite-like); abort the whole transaction on any error (PostgreSQL-like). **Reason:** with no-steal, rollback is "drop the dirty pages and restore the header fields", with no I/O. Validation runs before the first write, so comparing `write_count` before and after a failed statement tells "nothing happened, keep the transaction" from "partly happened, roll back". This keeps user errors in the REPL cheap without building an undo log. Cost: a statement that fails half-way aborts the whole transaction.

## 2026-10-13: Primary key stored in the row as well as as the tree key
**Alternatives:** store only the non-key columns in the value. **Reason:** a row decodes on its own and `encode_row`/`decode_row` treat every column the same way. Costs 8 bytes of the 256-byte row limit.

## 2026-10-13: Txn ids are a per-process counter starting at 1
**Alternatives:** persist the next txn id in the header. **Reason:** txn ids only need to be unique within one WAL lifetime, and recovery empties the WAL on every open.

## 2026-10-13: SQL lexical rules: reserved case-insensitive keywords, signed integer literals, `''` escapes, no `;`
**Alternatives:** unary minus in the parser; allowing keywords as identifiers; accepting an optional trailing `;` in the parser. **Reason:** the grammar has no arithmetic, so reading `-5` as one token keeps the parser to the grammar exactly. Reserved keywords keep the parser to one token of lookahead. `;` is a statement terminator, which is the REPL's concern (it decides when input is complete); the parser handles exactly one statement. Identifiers keep their case because the catalog is case-sensitive.

## 2026-10-13: `SQLSyntaxError` subclasses Python's `SyntaxError` and sets its standard fields
**Alternatives:** an unrelated exception class. **Reason:** matches the requirement ("raise a SyntaxError") and `except SyntaxError` works. The standard fields must be filled consistently (`offset` is a 1-based column in Python's convention), otherwise Python's own traceback printing shows `<no detail available>` and a misplaced caret. Our own `position` attribute is the 1-based character position used in messages.

## 2026-10-13: Parser checks syntax only; AST uses its own `ColumnDef`
**Alternatives:** validate PRIMARY KEY rules in the parser; reuse `catalog.Column`. **Reason:** the catalog already enforces schema rules with messages that know the schema; doing it twice would let the two drift apart. A separate `ColumnDef` keeps `minidb/sql/parser.py` independent of storage modules.

## 2026-10-14: Benchmark "fsync off" for MiniDB patches `os.fsync` in the benchmark process
**Alternatives:** add a `durable=False` option to the engine. **Reason:** the engine should not have a switch that silently breaks durability; the benchmark only needs it for one measurement. `wal.py` and `pager.py` both call `os.fsync` through the `os` module, so `mock.patch("os.fsync")` covers both. SQLite uses its own `PRAGMA synchronous=OFF`.

## 2026-10-14: SQLite baseline configuration
**Decision:** WAL mode, `synchronous=FULL` (durable at every commit, like MiniDB), `id INTEGER PRIMARY KEY` (the rowid B-tree, the closest match to MiniDB's clustered primary-key tree), no index on `name`, one `execute()` per row. **Alternatives:** default rollback journal; `executemany()`; a separate `CREATE INDEX` on `id`. **Reason:** closest like-for-like comparison. An extra index on an `INTEGER PRIMARY KEY` would be redundant. `executemany()` would measure a faster bulk API that MiniDB does not have.

## 2026-10-14: Benchmarks measure a warm cache and report the median of 5 repeats
**Alternatives:** cold cache (drop OS caches between runs); mean with standard deviation. **Reason:** MiniDB's page cache never evicts, so a cold MiniDB run would only be cold for the first touch of each page; warm measures what the experiments are about (cost of each access path). The median ignores one-off spikes (GC, OS scheduling); min and max are kept in the CSV.

## 2026-10-21: Multi-row `DELETE` runs through a new `Database.delete_many()` (one statement)
**Alternatives:** the executor calls `delete()` once per matching key (each row its own auto-commit transaction); the executor wraps the loop in its own `begin()`/`commit()`. **Reason:** one row per transaction breaks atomicity of the statement (a failure half-way leaves half the rows deleted) and pays a full commit per row. Wrapping in the executor would duplicate the statement rules of txn.py and get them wrong inside an explicit transaction (a later delete failing before it writes would leave the earlier deletes applied). `delete_many` runs the whole batch under `Database._run`, so it gets one commit and the existing all-or-nothing rules. This is an edit to txn.py made while building the executor.

## 2026-10-21: A `WHERE` literal of the wrong type is an error, not "no rows"
**Alternatives:** SQLite-style comparison across types (every INT sorts before every TEXT); silently return no rows. **Reason:** MiniDB has exactly two types and no implicit conversion anywhere else (`INSERT` rejects a wrong type too). In Python, `<` between int and str raises `TypeError` half-way through a scan, and `=` is always false, which would hide a typo such as `WHERE id = '5'`. Checking before any read gives one clear message that names the column.

## 2026-10-21: The executor returns a `Result`; the REPL formats it
**Alternatives:** the executor prints rows itself. **Reason:** tests can compare values instead of text, the benchmark and any other caller can use the rows, and all display decisions (alignment, `(3 rows)`) stay in the REPL. `status` uses PostgreSQL-style command tags (`INSERT 1`, `DELETE 3`) because they say what happened in one short string.

## 2026-10-21: REPL statement handling: `;` ends a statement, an unfinished one at end of input is an error
**Alternatives:** one statement per line (no `;`); run whatever is left at end of input. **Reason:** `;` lets a statement span lines and several share a line, the same convention as sqlite3 and psql, and keeps the parser free of terminators (2026-10-13 decision). Running a half-typed statement on Ctrl-D would be surprising (for example `DELETE FROM t` before the `WHERE` was typed), so it is reported instead. The splitter tracks only "inside a quote or not", which is enough for the tokenizer's string rules.

## 2026-10-21: REPL extras: `minidb*>` prompt inside a transaction, dot commands, exit status for scripts
**Alternatives:** a bare prompt; no meta commands; always exit 0. **Reason:** each costs a few lines and helps explain the engine during a demo: the `*` makes "am I inside BEGIN?" visible, `.schema` shows what the catalog stored, and a non-zero exit status lets a piped script be checked. Kept to `.help`, `.tables`, `.schema`, `.quit`/`.exit`. REPL tests live in a new `tests/test_repl.py` (not in the planned layout), for the same reason `test_catalog.py` was added: one test file per module.

## 2026-10-21: `Database._run` cleans up on `BaseException`, and re-raises Ctrl-C as itself
**Alternatives:** leave `except Exception` and have the REPL roll back after an interrupt; turn `KeyboardInterrupt` into `TransactionAbortedError` like other failures. **Reason:** the leak (bug log: "Ctrl-C in the middle of a statement...") is in `Database`, so any caller, not just the REPL, would hit it. Converting the interrupt into an ordinary exception would hide it from Python programs that rely on Ctrl-C stopping them, so it is re-raised unchanged after the cleanup.

## 2026-10-21: `EXPLAIN` built (stretch goal): SELECT and DELETE only, result is a one-row `QUERY PLAN` table
**Alternatives:** `EXPLAIN` of any statement; print the plan from the executor; `EXPLAIN ANALYZE` with row and page counts. **Reason:** the project plan lists `EXPLAIN` as the stretch goal to do first, once the MVP is done, because it is cheap and makes index-vs-scan visible from SQL. Only SELECT and DELETE have a plan, so only they can be explained (the grammar enforces it). Returning a normal `Result` (column `QUERY PLAN`, as in PostgreSQL) means the REPL prints it with no special case. The inner statement is checked as if it ran, so a plan is never shown for a statement that would fail. `EXPLAIN` becomes a reserved keyword. Counting pages read (`EXPLAIN ANALYZE`) would need instrumentation in the pager and is left out.
