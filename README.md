# MiniDB

A small, educational, disk-based database engine in pure Python: a B+ Tree index over 4 KB pages, a
write-ahead log with crash recovery, transactions, a mini SQL dialect and an interactive shell.
Built for CECS202 Database Management Systems (Fast Learner Assignment) to answer one question
concretely: *what is the minimum machinery a database needs to store data in pages, find it through an
index, and keep committed data correct across crashes, and what does each piece cost?*

The engine uses the Python standard library only. Every component is small enough to read in one
sitting, tested on its own, and the crash guarantees are checked by actually killing the process.

## Quick start

Python 3.10+. Nothing to install to run it; `pytest` for the tests, `matplotlib` for the benchmark charts.

```
python -m minidb mydb.db        # creates mydb.db and mydb.wal if they do not exist
```

```
MiniDB on demo.db. Type .help for help, .quit to leave.
minidb> CREATE TABLE users (id INT PRIMARY KEY, name TEXT, age INT);
CREATE TABLE
minidb> INSERT INTO users VALUES (1, 'alice', 30);
INSERT 1
minidb> INSERT INTO users VALUES (2, 'bob', 25);
INSERT 1
minidb> INSERT INTO users VALUES (3, 'carol', 35);
INSERT 1
minidb> SELECT * FROM users WHERE id >= 2;
id | name  | age
---+-------+----
 2 | bob   |  25
 3 | carol |  35
(2 rows)
minidb> EXPLAIN SELECT * FROM users WHERE id = 2;
QUERY PLAN
------------------------------------------------
INDEX LOOKUP on users using primary key (id = 2)
(1 row)
minidb> EXPLAIN SELECT name FROM users WHERE age > 28;
QUERY PLAN
-------------------------------------
FULL SCAN on users, filter (age > 28)
(1 row)
minidb> BEGIN;
BEGIN
minidb*> DELETE FROM users WHERE age > 28;
DELETE 2
minidb*> SELECT * FROM users;
id | name | age
---+------+----
 2 | bob  |  25
(1 row)
minidb*> ROLLBACK;
ROLLBACK
minidb> SELECT name FROM users;
name
-----
alice
bob
carol
(3 rows)
minidb> .quit
```

End each statement with `;` (a statement may span lines). `minidb*>` means a transaction is open.
`.help`, `.tables`, `.schema [table]` and `.quit` are shell commands. Piped input works too:
`python -m minidb mydb.db < script.sql` (exit status 1 if any statement failed).

## What it supports

| Area | As built |
|---|---|
| SQL | `CREATE TABLE`, `INSERT`, `SELECT cols FROM t [WHERE col op value]`, `DELETE FROM t [WHERE ...]`, `BEGIN`, `COMMIT`, `ROLLBACK`, `EXPLAIN SELECT/DELETE`. Operators `= != < <= > >=`, one condition per `WHERE`. |
| Types | `INT` (64-bit) and `TEXT`; exactly one `INT PRIMARY KEY` per table; no NULLs; rows up to 256 bytes. |
| Query plans | `pk = v`: index lookup. `pk <, <=, >, >= v`: index range scan. Anything else: full scan with a filter. |
| Storage | One `.db` file of 4096-byte pages; one B+ Tree per table, keyed by the primary key; the catalog is a B+ Tree too. |
| Durability | No-steal, redo-only WAL of full page images. `COMMIT` returns after the WAL is fsynced; recovery runs on every open. |
| Transactions | Explicit `BEGIN ... COMMIT/ROLLBACK`, otherwise every statement auto-commits. Single process, single writer. |

## Commands

```
pytest -q                                    # all tests (592)
python -m minidb mydb.db                     # the SQL shell
python tests/crash/crash_test.py --runs 200  # kill the process at every commit step, check consistency
python benchmarks/run.py                     # index vs scan, range scans, commit cost, vs SQLite
                                             # (writes CSV + PNG charts to benchmarks/out/)
```

## Demo (about 10 minutes)

1. **Tests (30 s).** `pytest -q`: 592 tests across pager, B+ Tree, WAL, transactions, catalog, SQL and the shell.
2. **SQL and plans (3 min).** Run the session above. Point at `EXPLAIN`: `id = 2` uses the B+ Tree, `age > 28`
   reads every leaf. Then `BEGIN`, `DELETE`, `ROLLBACK` shows that rollback just forgets the dirty pages.
3. **Kill it mid-commit (3 min).** The `MINIDB_FAILPOINT` variable makes the process die at an exact step of the
   commit protocol (`docs/design.md` 6.3, 6.5):

   ```
   echo "INSERT INTO users VALUES (4, 'dave', 40);" | MINIDB_FAILPOINT=after_wal_fsync python -m minidb demo.db
   echo "SELECT * FROM users WHERE id = 4;" | python -m minidb demo.db    # dave is there: redone from the WAL

   echo "INSERT INTO users VALUES (5, 'erin', 50);" | MINIDB_FAILPOINT=before_wal_write python -m minidb demo.db
   echo "SELECT * FROM users WHERE id = 5;" | python -m minidb demo.db    # (0 rows): it never committed
   ```

   The first process dies after the WAL (with the COMMIT record) is fsynced but before the database file is
   written; opening the database again replays it. The second dies before anything is logged, so the insert is
   lost, as it should be: `COMMIT` had not returned. Then run the harness, which does this hundreds of times
   at all five failpoints plus random `SIGKILL`s: `python tests/crash/crash_test.py --runs 60`.
4. **Benchmarks (2 min).** The charts in [`docs/img/`](docs/img/) (`docs/design.md` section 9): at 100,000 rows a
   primary-key lookup is about 8,400x faster than a full scan; batching 1000 rows per commit inserts about 9x
   faster than committing every row; and the same workloads on SQLite, with the reasons for the gap.
5. **Trade-offs (1-2 min).** No-steal + redo-only means no undo code at all, at the price that a transaction must
   fit in memory. `docs/design.md` sections 7.2 and 11 list every limitation.

## Layout

```
minidb/
  __main__.py      the SQL shell (REPL)
  sql/             tokenizer.py -> parser.py (AST) -> executor.py (plans, Result)
  txn.py           Database: open with recovery, BEGIN/COMMIT/ROLLBACK, auto-commit
  catalog.py       table schemas (in a B+ Tree), row encoding
  btree.py         B+ Tree over page ids: insert, search, range scan, delete with rebalancing
  wal.py           log records, the commit protocol, recovery
  pager.py         4 KB pages, page cache, dirty set, free list
  failpoints.py    crash injection for the crash tests
tests/             one test file per module, plus crash/crash_test.py
benchmarks/run.py  five experiments, MiniDB and SQLite
docs/
  design.md        how everything works, worked examples, limitations, what I learned
  decisions.md     every design decision with alternatives and reasons
  bug_log.md       every non-trivial bug: symptom, root cause, fix, the test that now catches it
```

## Limitations

This is a teaching engine, not a production one: no concurrency or file locking, a transaction must fit in
memory, only the primary key is indexed, no `UPDATE`/`AND`/`ORDER BY`/NULLs, rows are at most 256 bytes, and it
is 2.5x to 25x slower than SQLite. The full list, with reasons, is in `docs/design.md` section 11.
