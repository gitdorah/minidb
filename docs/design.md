# MiniDB Design Document

> **How to use this file.** Sections 3 to 8 are pre-filled with a *proposed* design so you have something
> concrete to build against. As you build, update each section to match what the code actually does.
> Anything marked `TODO` is for you to fill in, in your own words. That is where your understanding
> shows, and it is what you will be asked about in the viva.

- **Author:** Siddhesh K
- **Course:** CECS202 Database Management Systems (Fast Learner Assignment)
- **Date:** 14/10/26
- **Repo:** TODO

---

## 1. Overview and goals

**Problem statement.** TODO: one paragraph. Why build a database engine from scratch? What question are you trying to answer for yourself?

**Goals.**
1. Understand how a DBMS stores data on disk and finds it quickly (pages, B+ Trees).
2. Understand how a DBMS survives crashes (write-ahead logging, fsync, recovery).
3. Understand how transactions are given atomicity and durability.
4. Measure the effect of indexing and durability on performance.

**Non-goals.** Joins, concurrency, query optimization, network protocol, production readiness.

---

## 2. Mapping to the course syllabus

| Syllabus module | Concept | Where it appears in MiniDB |
|---|---|---|
| Module 2 (SQL) | DDL, DML, SELECT with conditions | `sql/` (mini SQL subset) |
| Module 4 (Database Design) | Keys, schemas | `catalog.py`, primary key requirement |
| Module 5 (Transactions) | Atomicity, durability, recovery | `wal.py`, `txn.py`, crash test |
| Module 6 (Query Processing) | Index vs full scan, query plans | `executor.py`, `EXPLAIN`, benchmarks |
| **Beyond the syllabus** | Page layout, B+ Tree implementation, write-ahead logging, fsync semantics, crash injection | `pager.py`, `btree.py`, `wal.py`, `failpoints.py` |

TODO: add one or two sentences on how each beyond-syllabus topic extends something taught in class.

---

## 3. Architecture

```
SQL text
   |  tokenizer -> parser -> AST
   v
executor        chooses index lookup / range scan / full scan
   |
catalog + txn   schemas, root page ids, begin/commit/rollback
   |
btree           ordered index over page ids
   |
wal + pager     durability + 4KB page I/O
   |
 .db file  +  .wal file
```

TODO: describe in your own words what each layer is responsible for and what it must *not* know about.

---

## 4. Storage layer (pager)

### 4.1 File layout

- The database file is an array of fixed-size **4096-byte pages**. Page `n` lives at byte offset `n * 4096`.
- Page 0 is the **header page**. All other pages are B+ Tree nodes or free pages.

### 4.2 Header page (page 0), proposed

| Field | Type | Size | Meaning |
|---|---|---|---|
| magic | bytes | 8 | `MINIDB01`, identifies the file format |
| page_size | u32 | 4 | 4096 |
| num_pages | u32 | 4 | total pages in file |
| catalog_root | u32 | 4 | root page id of the catalog B+ Tree |
| free_list_head | u32 | 4 | first free page id (0 = none) |
| reserved | | rest | zero-filled |

### 4.3 B+ Tree node page, proposed

| Field | Type | Size | Meaning |
|---|---|---|---|
| node_type | u8 | 1 | 0 = leaf, 1 = internal |
| num_keys | u16 | 2 | number of keys in this node |
| next_leaf | u32 | 4 | next leaf page id (leaf only, 0 = none) |
| cells | | rest | keys and values (leaf) or keys and child page ids (internal) |

- Keys are `i64`. Leaf values are serialized rows, at most `MAX_ROW_BYTES` each. TODO: choose the number and justify it.
- TODO: draw one leaf page and one internal page as byte diagrams with a small worked example.

### 4.4 Page cache and dirty set

- The pager keeps a dict `page_id -> bytearray` of loaded pages and a set of dirty page ids.
- **No-steal policy:** dirty pages are never written to the database file before commit.

TODO: explain in your own words what "no-steal" means and why it makes rollback trivial.

---

## 5. B+ Tree

- **Order / capacity:** TODO (max keys per node, derived from page size and key/row size).
- **Search:** descend from the root choosing the child by key comparison; at the leaf, binary search.
- **Insert:** insert into the leaf; if it overflows, split and push the middle key up. Splits can cascade to the root, which creates a new root.
- **Range scan:** find the starting leaf, then follow `next_leaf` pointers.
- **Delete:** TODO. State whether you implemented borrow/merge or lazy delete (no rebalancing). If lazy, say what that does to space usage.

TODO: include a worked example of a leaf split with order 4, as before/after ASCII diagrams.

**Why a B+ Tree and not a binary tree or hash index?** TODO (disk pages, fan-out, tree height, range queries).

**Invariants checked by `check_invariants()`:** keys sorted within nodes; separator keys correct; all leaves at the same depth; leaf chain in sorted order; node occupancy within bounds.

---

## 6. Write-Ahead Log and recovery

### 6.1 Principle

> A change must be on durable storage in the log **before** it is applied to the database file.

TODO: explain in your own words why this ordering matters.

### 6.2 Log record format, proposed

| Field | Type | Meaning |
|---|---|---|
| lsn | u64 | log sequence number, increasing |
| txn_id | u32 | transaction this record belongs to |
| type | u8 | `PAGE_IMAGE`, `COMMIT` |
| payload_len | u32 | length of payload |
| payload | bytes | for `PAGE_IMAGE`: page id (u32) + 4096-byte after-image |
| crc32 | u32 | checksum over all preceding fields of the record |

The CRC lets recovery detect a **torn** (partially written) record at the end of the log and ignore it.

### 6.3 Commit protocol

1. Append a `PAGE_IMAGE` record for every dirty page.
2. Append a `COMMIT` record.
3. `fsync` the WAL. **The transaction is now durable.**
4. Write the dirty pages to the database file.
5. `fsync` the database file.
6. Truncate the WAL.

### 6.4 Recovery algorithm (runs on every open)

1. Read the WAL from the start, validating each record's CRC; stop at the first invalid or incomplete record.
2. Collect the set of transactions that have a `COMMIT` record.
3. For each committed transaction, in LSN order, write its page images into the database file.
4. `fsync` the database file, then truncate the WAL.

Recovery is **idempotent**: running it twice gives the same result, so a crash during recovery is safe.

### 6.5 Crash scenarios

| # | Crash point | Failpoint name | State on disk | Result after recovery |
|---|---|---|---|---|
| 1 | Before anything is logged | `before_wal_write` | WAL empty, db unchanged | Transaction lost (never committed) |
| 2 | In the middle of writing log records | `mid_wal_write` | Partial WAL, no valid COMMIT | Incomplete records ignored, transaction lost |
| 3 | After WAL fsync, before db write | `after_wal_fsync` | Complete WAL, db unchanged | Redo applies the transaction |
| 4 | In the middle of writing db pages | `mid_db_write` | Some db pages new, some old (torn) | Redo overwrites all pages, consistent |
| 5 | After db fsync, before WAL truncate | `after_db_fsync` | db up to date, WAL still present | Redo is repeated harmlessly |

TODO: for each scenario, explain in a sentence *why* the outcome is correct.

### 6.6 Why `fsync`?

TODO: what does the OS do with a `write()` call, what is the page cache, and what can be lost on power failure without `fsync`? Mention the cost, which you will measure in the benchmarks.

---

## 7. Transactions

- `BEGIN` starts a transaction; `COMMIT` runs the protocol in 6.3; `ROLLBACK` discards the dirty pages.
- Statements outside an explicit transaction run in **auto-commit** mode (one statement = one transaction).
- Single writer: no locking is needed.

| ACID property | How MiniDB provides it |
|---|---|
| Atomicity | TODO |
| Consistency | TODO (primary key uniqueness; what is *not* enforced) |
| Isolation | TODO (trivially provided by the single writer; say so honestly) |
| Durability | TODO |

**Limitations.** A transaction must fit in memory (no-steal). No concurrency. TODO: add more as you discover them.

---

## 8. SQL layer

### 8.1 Supported grammar, proposed

```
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
```

Exactly one column per table must be `INT PRIMARY KEY`.

### 8.2 Execution strategy

| WHERE clause | Plan |
|---|---|
| none | full scan (walk leaf chain) |
| `pk = value` | index point lookup |
| `pk <, <=, >, >= value` | index range scan |
| anything else (non-key column, `!=`) | full scan with filter |

TODO: explain in your own words how this is a (very small) version of query optimization.

---

## 9. Benchmarks

### 9.1 Methodology

TODO: machine, Python version, row counts, number of repetitions, how timing was done, cache warm or cold.

### 9.2 Experiments

| # | Experiment | What it shows |
|---|---|---|
| 1 | Point lookup by PK vs by non-key column (full scan), N = 1k, 10k, 100k | Value of the index |
| 2 | Range scan of a fixed number of rows at different N | Leaf chain efficiency |
| 3 | Insert throughput with commit per row vs batched commit | Cost of durability |
| 4 | Commit with `fsync` vs without | What fsync costs |
| 5 | Same workloads on SQLite (baseline) | Where a real engine is, and why |

### 9.3 Results

TODO: insert charts from `benchmarks/out/` and write 2 to 3 sentences of interpretation per chart.

---

## 10. Comparison with a real DBMS

| Feature | MiniDB | SQLite / PostgreSQL |
|---|---|---|
| Recovery model | no-steal, redo-only, page-image WAL | TODO |
| Concurrency | single writer | TODO |
| Row storage | fixed max row size | TODO |
| Index types | B+ Tree on primary key only | TODO |
| Query planning | index or scan | TODO |

---

## 11. Limitations and future work

TODO: be specific and honest. Examples to consider: memory-bound transactions, no overflow pages, no secondary indexes, no concurrency, lazy delete (if applicable), Python performance.

**Future work.** TODO: what would you add next and why (MVCC, steal/undo logging, checkpoints, secondary indexes)?

---

## 12. What I learned

TODO: the most important section. Suggested prompts:
- The three bugs that taught me the most (link to `bug_log.md`).
- One design decision I changed my mind about (link to `decisions.md`).
- What surprised me about how real databases work.
- How this changed how I think about the SQL I write.

---

## Appendix A: Glossary

TODO: page, fan-out, leaf split, WAL, LSN, fsync, torn write, idempotent, no-steal, redo, checkpoint.

## Appendix B: References

- Course textbook chapters on indexing, transactions and recovery (Korth et al., Database System Concepts)
- SQLite file format and WAL documentation
- TODO: anything else you actually read
