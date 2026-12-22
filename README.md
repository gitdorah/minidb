# MiniDB

[![Tests](https://github.com/gitdorah/minidb/actions/workflows/tests.yml/badge.svg)](https://github.com/gitdorah/minidb/actions/workflows/tests.yml)

A disk-based SQL database engine written from scratch in Python, using only the standard library. It stores
rows in a B+ Tree over 4 KB pages, and uses a write-ahead log to keep committed data safe when the process dies
mid-write.

- **Crash recovery, tested by crashing it.** A harness kills the process at five exact points in the commit
  protocol, and at random moments with `SIGKILL`, then checks that no committed data was lost and no partial
  transaction survived.
- **A real index.** At 100,000 rows, a primary-key lookup is about 8,400x faster than a full scan.
- **Transactions and SQL.** `BEGIN` / `COMMIT` / `ROLLBACK`, a hand-written tokenizer and parser, `EXPLAIN`, and
  an interactive shell.
- **592 tests** covering every layer, from page layout to the shell.

![Point lookup: the full scan slows down as the table grows, the index barely changes](docs/img/exp1_point_lookup.png)

I built MiniDB to answer one question: what is the minimum machinery a database needs to store data, find it
quickly and survive a crash, and what does each piece cost? It favours readable code over speed.

## Try it

You need Python 3.10 or newer, and nothing else.

```bash
git clone https://github.com/gitdorah/minidb.git
cd minidb
python -m minidb demo.db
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

`minidb*>` means a transaction is open. Type `.help` to see the shell commands. You can also pipe in a script:
`python -m minidb demo.db < script.sql`.

## Crash it yourself

Setting `MINIDB_FAILPOINT` makes the process die at an exact step of a commit. These commands (macOS or Linux)
continue from the session above.

**Die after the log is safely on disk, but before the database file is updated:**

```bash
echo "INSERT INTO users VALUES (4, 'dave', 40);" | MINIDB_FAILPOINT=after_wal_fsync python -m minidb demo.db
echo "SELECT * FROM users WHERE id = 4;" | python -m minidb demo.db
```

Dave is there. Reopening the database replayed the insert from the log.

**Die before anything is logged:**

```bash
echo "INSERT INTO users VALUES (5, 'erin', 50);" | MINIDB_FAILPOINT=before_wal_write python -m minidb demo.db
echo "SELECT * FROM users WHERE id = 5;" | python -m minidb demo.db
```

Erin is not, which is correct: that insert never committed.

## How it works

```
SQL text
   |
tokenizer -> parser -> executor     choose an index lookup, range scan or full scan
   |
Database + catalog                  transactions, table schemas
   |
B+ Tree                             rows sorted by primary key, one tree per table
   |
pager  +  write-ahead log           4 KB pages, page cache  |  commit and recovery
   |            |
demo.db      demo.wal
```

A commit happens in this order:

1. Append a full copy of every changed page to the log, followed by a `COMMIT` record.
2. `fsync` the log. **The transaction is now durable.**
3. Write the pages to the database file and `fsync` it.
4. Empty the log.

A crash before step 2 finishes loses only a transaction that was never reported as committed. A crash after it is
repaired the next time the database is opened, by replaying the log. Changed pages never reach the database file
before commit, so rollback just forgets them and no undo log is needed. The cost is that a transaction must fit in
memory.

## Performance

Median of 5 runs on an Apple silicon Mac with a warm cache. Reads use a table of 100,000 rows.

| Operation | MiniDB | SQLite |
|---|---|---|
| Primary-key lookup | 6.8 µs | 1.7 µs |
| Lookup by a column with no index | 57 ms | 2.2 ms |
| Range scan, 100 rows | 66 µs | 26 µs |
| Inserts, one commit per row | 11,600 rows/s | 31,100 rows/s |
| Inserts, 1,000 rows per commit | 107,000 rows/s | 1.4M rows/s |

SQLite is about 2.5x to 25x faster here, as you would expect from mature C code. The useful part is the shape of
the results: index lookups barely slow down as the table grows, and batching commits makes inserts about 9x
faster. The benchmarks call the storage API directly; going through SQL adds about 11 µs per statement. See the
[method and all the charts](docs/design.md#9-benchmarks).

## What it supports

| Area | Supported |
|---|---|
| Statements | `CREATE TABLE`, `INSERT`, `SELECT`, `DELETE`, `BEGIN`, `COMMIT`, `ROLLBACK`, `EXPLAIN` |
| Conditions | One per `WHERE`, using `=`, `!=`, `<`, `<=`, `>` or `>=` |
| Types | `INT` (64-bit) and `TEXT`, with one `INT PRIMARY KEY` per table |
| Query plans | Index lookup or range scan on the primary key, otherwise a full scan |

**Main limitations**

- No joins, `UPDATE`, `AND`/`OR`, `ORDER BY` or NULLs.
- Only the primary key is indexed, and rows are limited to 256 bytes.
- One process at a time. There is no file locking, so opening the same file twice can corrupt it.
- The crash harness tests the B+ Tree, pager and log directly, not through SQL.
- On macOS, `fsync` does not flush the drive's own cache, so a power cut is riskier than a process crash.

The [full list](docs/design.md#11-limitations-and-future-work) gives the reasons and what I would build next.

## Tests and benchmarks

```bash
pip install pytest matplotlib                # only for tests and benchmark charts
pytest -q                                    # all 592 tests
python tests/crash/crash_test.py --runs 200  # crash harness
python benchmarks/run.py                     # results go to benchmarks/out/
```

## Find your way around

| Path | What's there |
|---|---|
| [`minidb/btree.py`](minidb/btree.py) | Insert, search, range scan, and delete with rebalancing |
| [`minidb/wal.py`](minidb/wal.py) | Log format, commit protocol and recovery |
| [`minidb/pager.py`](minidb/pager.py) | Pages, cache and free list |
| [`minidb/txn.py`](minidb/txn.py) | Transactions and the `Database` class |
| [`minidb/catalog.py`](minidb/catalog.py) | Table schemas and row encoding |
| [`minidb/sql/`](minidb/sql) | Tokenizer, parser and executor |
| [`docs/design.md`](docs/design.md) | How every part works, with worked examples |
| [`docs/decisions.md`](docs/decisions.md) | Each design choice, the alternatives and the reasons |
| [`docs/bug_log.md`](docs/bug_log.md) | Notable bugs, their root causes and the tests that catch them |

## Background

MiniDB began as a university database project. It was built with AI assistance.

## License

[MIT](LICENSE)
