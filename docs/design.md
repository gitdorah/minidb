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

Code: `minidb/pager.py`. Tests: `tests/test_pager.py`.

- The database file is an array of fixed-size **4096-byte pages**. Page `n` lives at byte offset `n * 4096`.
- Page 0 is the **header page**. All other pages are B+ Tree nodes or free pages.
- Page id 0 doubles as "no page" (`NO_PAGE`) in every pointer field, since no data page can have id 0.
- A missing or zero-length file is a new database. Creating it writes nothing; the header is built in memory
  and reaches the file at the first `flush()`.

### 4.2 Header page (page 0), as built

| Offset | Field | Type | Size | Meaning |
|---|---|---|---|---|
| 0 | magic | bytes | 8 | `MINIDB01`, identifies the file format |
| 8 | page_size | u32 | 4 | 4096 |
| 12 | num_pages | u32 | 4 | total pages, including page 0 |
| 16 | catalog_root | u32 | 4 | root page id of the catalog B+ Tree (0 = not set) |
| 20 | free_list_head | u32 | 4 | first free page id (0 = none) |
| 24 | reserved | | rest | zero-filled |

**Validation on open** (raises `PagerError`, never modifies the file): file shorter than one page, wrong magic
(both reported as "not a MiniDB database"), page size other than 4096, `num_pages < 1`. The file size is *not*
checked against `num_pages`; a page that is missing or cut short on disk raises `PagerError` ("truncated") when
it is read.

**Free list.** A freed page stores the next free page id in its first 4 bytes; `free_list_head` points to the
most recently freed page. `allocate_page()` pops from this list first (LIFO) and only grows the file when it is
empty. Reused pages are zero-filled.

### 4.3 B+ Tree node page (as built)

| Field | Type | Size | Meaning |
|---|---|---|---|
| node_type | u8 | 1 | 0 = leaf, 1 = internal |
| num_keys | u16 | 2 | number of keys in this node |
| next_leaf | u32 | 4 | next leaf page id (leaf only, 0 = none) |
| cells | | rest | see below; unused space is zero-filled |

- **Leaf cells:** `num_keys` x (`key i64` | `value_len u16` | `value bytes`), packed back to back.
- **Internal cells:** `num_keys` x `key i64`, then `num_keys + 1` x `child page id u32`.
- Keys are `i64`. Leaf values are serialized rows, at most `MAX_ROW_BYTES = 256` each (see `decisions.md`).
  Larger rows raise `RowTooLargeError` (a `ValueError`). TODO: justify the number in your own words.
- TODO: draw one leaf page and one internal page as byte diagrams with a small worked example.

### 4.4 Page cache and dirty set

- The pager keeps a dict `page_id -> bytes` of every page loaded or written (`_cache`) and a set of page ids
  changed since the last flush (`_dirty`, exposed sorted as `dirty_page_ids`).
- **No-steal policy:** `write_page`, `allocate_page`, `free_page` and setting `catalog_root` only change the
  cache and the dirty set. **`flush()` is the only method that changes the file**: it writes dirty pages in
  page-id order, calls `fsync`, and clears the dirty set.
- **`close()` does not flush.** Closing without `flush()` discards every change since the last flush. Page 0 is
  owned by the pager: `write_page(0, ...)` raises, and header fields change only through `allocate_page`,
  `free_page` and `catalog_root`.
- `read_page` returns immutable `bytes` and `write_page` copies its input, so a page can only change through
  `write_page`, the one place that marks it dirty.
- The cache is unbounded: nothing is ever evicted.

- `discard_changes()` drops every dirty page from the cache and restores the header fields to their values at
  the last flush (or to a brand-new database if the file was never written). No file I/O: this is ROLLBACK
  (see 7.2). `write_count` counts page changes (never reset); comparing two readings tells whether anything
  changed in between.

TODO: explain in your own words what "no-steal" means and why it makes rollback trivial.

**Limitations (as built).**
- `flush()` is not atomic. A crash part-way leaves some pages new and some old; the WAL is what will make
  that recoverable. Until the WAL exists nothing protects against this.
- Freeing a page twice, or freeing a page still in use, is not detected and corrupts the free list.
- The cache is unbounded, so the whole working set (not just the dirty pages) stays in memory.
- The file size is not compared with `num_pages` on open.

---

## 5. B+ Tree

Code: `minidb/btree.py`. Tests: `tests/test_btree.py`.

### 5.1 Interface

| Call | Behaviour |
|---|---|
| `BTree.create(pager, order=16)` | allocates one empty leaf page as the root |
| `BTree(pager, root_page_id, order=16)` | reopens an existing tree; nothing is read until first use |
| `insert(key, value)` | `DuplicateKeyError` if the key exists; `ValueError` if the key is outside i64; `RowTooLargeError` (a `ValueError`) if the row is over `MAX_ROW_BYTES` = 256 bytes |
| `search(key)` | value bytes, or `None` |
| `delete(key)` | `KeyNotFoundError` if the key is absent |
| `range_scan(low, high, low_inclusive, high_inclusive)` | generator of `(key, value)` in key order; `None` = unbounded; defaults are inclusive |
| `height()` | number of levels; 1 = the root is a leaf |
| `check_invariants()` | raises `BTreeInvariantError` on the first broken rule |
| `read_node(page_id)` / `write_node(node)` | low-level node access, used by tests and the invariant checker |

The tree's only state is `root_page_id` and `order`. **`root_page_id` changes** when the root splits or collapses,
so whoever owns the tree (the catalog) must read it after each change and persist it. The order is not stored on
disk; the caller must pass the same order when reopening.

### 5.2 Order and capacity

- `order` = maximum number of children of a node, so every node holds at most `order - 1` keys.
  The same order applies to leaves and internal nodes.
- Minimum keys for a **non-root** node: leaf `ceil((order-1)/2)`, internal `ceil(order/2) - 1`.
  These are chosen so a split always gives two legal halves and a merge of an underfull node with a
  minimal sibling always fits in one node.
- Root: a root leaf may have 0 keys (empty tree); a root internal node has at least 1 key.
- `order < 3` or `order > DEFAULT_ORDER` raises `ValueError`.

| order | max keys | min keys (leaf) | min keys (internal) |
|---|---|---|---|
| 3 | 2 | 1 | 1 |
| 4 | 3 | 2 | 1 |
| 5 | 4 | 2 | 2 |
| 16 (default) | 15 | 8 | 7 |

**How `DEFAULT_ORDER = 16` is derived.** `MAX_ROW_BYTES = 256`. A leaf with `n` keys needs
`7 + n * (8 + 2 + value_len)` bytes (header + key + length prefix + value). With 15 maximum-size values that is
3997 bytes, which fits in 4096; 16 values would need 4263. An internal node with `n` keys needs
`7 + 8n + 4(n+1)` bytes, which allows up to 340 keys, so the leaf limit decides the order. A node that briefly
holds `order` keys just before splitting exists only in memory and is never written.

### 5.3 Separator rule

With separators `k0 < k1 < ...` and children `c0, c1, ...`: keys in `c0` are `< k0`, keys in `ci` are
`>= k(i-1)` and `< ki`, and keys in the last child are `>=` the last separator. A key equal to a separator
therefore lives in the right child, and the descent picks child `bisect_right(keys, key)`.

### 5.4 Operations

- **Search:** descend from the root using `bisect_right` in each internal node; in the leaf, `bisect_left` to
  find the key.
- **Insert:** descend to the leaf, recording the path of (parent, child index) (nodes have no parent pointers).
  The duplicate check happens before anything is modified. Insert the key in sorted position. If the leaf now has
  `order` keys:
  - `split_leaf`: the left half keeps `len // 2` keys, the rest move to a newly allocated leaf, which is linked
    in after the old one (`next_leaf`). The right leaf's first key is **copied** up as the separator.
  - The parent gets the separator at `keys[child_index]` and the new page at `children[child_index + 1]`.
    If the parent overflows, `split_internal`: the middle key is **moved** up (neither half keeps it).
  - If the root splits, `_grow_root` allocates a new root with one key and two children. This is the only way
    the tree gets taller.
- **Range scan:** descend once to the leaf for `low` (or the leftmost leaf if `low` is `None`), start at
  `bisect_left` (inclusive) or `bisect_right` (exclusive), then follow `next_leaf` until a key passes `high`
  or the chain ends. Never climbs back up the tree.
- **Delete:** full rebalancing, not lazy delete. Remove the key from its leaf. Then, walking up the recorded
  path while the current node is below its minimum:
  1. **Borrow from the left sibling** if it has more than the minimum, else
  2. **borrow from the right sibling** if it has more than the minimum, else
  3. **merge with the left sibling** if there is one, else
  4. **merge with the right sibling**.

  Only siblings under the same parent are considered.
  - Leaf borrow: one key/value moves across; the separator between the two leaves is set to the right leaf's
    new first key.
  - Internal borrow is a rotation: the separator comes down into the underfull node together with the
    sibling's nearest child, and the sibling's nearest key goes up as the new separator.
  - Merge always folds the right node into the left one. Leaves: entries are concatenated and the left leaf
    takes the right leaf's `next_leaf`. Internal: the separator is pulled down between the two key lists.
    The separator and the right child pointer are removed from the parent, and the right page is returned to
    the pager's free list. The parent may now be underfull, so the walk continues upward.
  - Finally, if the root is an internal node with no keys, its only child becomes the root and the old root
    page is freed. This is the only way the tree gets shorter.

  A separator equal to a deleted key is **not** updated; the separator rule still holds because removing keys
  never pushes a key outside its bounds.

  TODO: explain in your own words why borrow is tried before merge.

TODO: include a worked example of a leaf split with order 4, as before/after ASCII diagrams.

**Why a B+ Tree and not a binary tree or hash index?** TODO (disk pages, fan-out, tree height, range queries).

### 5.5 Invariants checked by `check_invariants()`

Walks every page from the root and raises `BTreeInvariantError` (not `assert`, so it still runs under
`python -O`) if any of these fail:
- keys strictly increasing within each node;
- every key within the bounds given by its ancestors' separators (separator correctness);
- node occupancy between the minimum (non-root) and `order - 1`; internal root has at least 1 key;
- internal nodes have exactly `len(keys) + 1` children; leaves have one value per key;
- no page is reachable twice;
- all leaves at the same depth;
- following `next_leaf` from the first leaf visits exactly the leaves in tree order and ends at 0,
  and the keys along the chain are strictly increasing.

Tests corrupt a node on purpose (unsorted leaf, wrong separator, broken chain, underfull, overfull) to show
that the checker detects each case.

### 5.6 Limitations (as built)

- The order is not stored on disk; reopening with a different order is not detected.
- One order for leaves and internal nodes: internal nodes could hold 340 keys but are capped at 15, so the tree
  is taller than necessary.
- Rows above `MAX_ROW_BYTES` (256) are rejected; there are no overflow pages.
- Only `insert` checks that the key fits in i64. `search` and `delete` with an out-of-range key simply do not
  find it.
- Modifying the tree while a `range_scan` generator is open is undefined.
- `check_invariants()` reads every page; it is a testing tool, not something to run per operation.

---

## 6. Write-Ahead Log and recovery

### 6.1 Principle

> A change must be on durable storage in the log **before** it is applied to the database file.

TODO: explain in your own words why this ordering matters.

### 6.2 Log record format (as built)

Code: `minidb/wal.py`, `minidb/failpoints.py`. Tests: `tests/test_wal.py`.

| Field | Type | Size | Meaning |
|---|---|---|---|
| lsn | u64 | 8 | log sequence number, starts at 1, +1 per record |
| txn_id | u32 | 4 | transaction this record belongs to |
| type | u8 | 1 | `PAGE_IMAGE` = 1, `COMMIT` = 2 (0 unused, so zero-filled space never parses) |
| payload_len | u32 | 4 | 4100 for `PAGE_IMAGE`, 0 for `COMMIT` |
| payload | bytes | | for `PAGE_IMAGE`: page id (u32) + 4096-byte after-image |
| crc32 | u32 | 4 | `zlib.crc32` over all preceding bytes of the record |

A `PAGE_IMAGE` record is 4121 bytes, a `COMMIT` record 21 bytes.

**Reading.** `WAL.records()` yields records from the start of the file and stops at the first record that is
incomplete, has an unknown type, has a payload length other than the one for its type, or fails its CRC.
Records after that point are ignored even if intact, because after a damaged record there is no reliable way to
know where the next one starts. Checking the length against the type *before* reading the payload means a
corrupt length can never make the reader allocate gigabytes.

**Opening.** `WAL(path)` scans the log and cuts the file back to the end of the last valid record. Without this,
records appended after a torn tail would sit behind garbage and never be read. LSNs continue after the last valid
record; a new process opening an empty log starts again at 1.

**Appending.** `append_page_image` / `append_commit` hand the bytes to the OS immediately (Python buffer flushed)
but do **not** fsync; `fsync()` is a separate call so a commit pays for one fsync, not one per page.
`committed_page_images(records)` returns the last committed image of each page; it is a function that only
reads records, used by tests and to explain redo.

### 6.3 Commit protocol (`wal.commit(pager, wal, txn_id)`)

1. Append a `PAGE_IMAGE` record for every dirty page (`pager.dirty_page_ids`, which includes page 0 when the
   header changed).
2. Append a `COMMIT` record.
3. `fsync` the WAL. **The transaction is now durable.**
4. Write the dirty pages to the database file (`pager.flush()`).
5. `fsync` the database file (also inside `pager.flush()`).
6. Truncate the WAL. The truncate is **not** fsynced: if a crash undoes it, recovery just redoes pages that are
   already in the database, which is harmless.

If there are no dirty pages, `commit()` does nothing at all (no records, no fsync). `pager.flush()` can still be
called directly, which bypasses the WAL; only `commit()` should call it.

### 6.4 Recovery algorithm (`wal.recover(db_path, wal_path)`, run by `open_with_recovery`)

1. Read the WAL from the start, validating each record's CRC; stop at the first invalid or incomplete record.
2. Collect the set of transactions that have a `COMMIT` record.
3. For each committed transaction, in LSN order, write its page images into the database file.
4. `fsync` the database file, then truncate the WAL.

Recovery writes the `.db` file directly, **not** through the Pager. After a crash in the middle of a database
write, page 0 may be stale, or the file may be shorter than the header says, and the Pager might reject or misread
it. Recovery creates the `.db` file if it does not exist (crash during the very first commit). With no WAL file,
or nothing committed, it writes nothing to the database. It returns the number of page images written.

`open_with_recovery(db_path)` is the safe way to open a database: it runs `recover()` and then opens the
`Pager` and the `WAL` (`minidb.db` → `minidb.wal`, via `wal_path_for`). Opening a `Pager` directly skips recovery.

Recovery is **idempotent**: running it twice gives the same result, so a crash during recovery is safe.
(Each image is a whole page, so writing it again changes nothing.)

### 6.5 Crash scenarios

| # | Crash point | Failpoint name | State on disk | Result after recovery |
|---|---|---|---|---|
| 1 | Before anything is logged | `before_wal_write` | WAL empty, db unchanged | Transaction lost (never committed) |
| 2 | In the middle of writing log records | `mid_wal_write` | Partial WAL, no valid COMMIT | Incomplete records ignored, transaction lost |
| 3 | After WAL fsync, before db write | `after_wal_fsync` | Complete WAL, db unchanged | Redo applies the transaction |
| 4 | In the middle of writing db pages | `mid_db_write` | Some db pages new, some old (torn) | Redo overwrites all pages, consistent |
| 5 | After db fsync, before WAL truncate | `after_db_fsync` | db up to date, WAL still present | Redo is repeated harmlessly |

**Where each failpoint sits in the code.** `failpoint(name)` calls `os._exit(1)` if `MINIDB_FAILPOINT == name`
(no `finally`, no buffer flushing, like `kill -9`). Unknown names raise `ValueError`, so a typo cannot create a
failpoint that silently never fires.
- `before_wal_write`: `commit()`, after the no-dirty-pages check, before the first append.
- `mid_wal_write`: inside every `WAL` append, between the first and second half of the record. The first
  append of a commit therefore dies with **half a record** in the file (a real torn record).
- `after_wal_fsync`: `commit()`, right after `wal.fsync()`.
- `mid_db_write`: inside `pager.flush()`, after the first dirty page (page id order, so usually page 0) has been
  handed to the OS.
- `after_db_fsync`: `commit()`, right after `pager.flush()`, before `wal.truncate()`.

`test_crash_at_each_failpoint_matches_crash_table` kills a real child process at each point and checks both the
"State on disk" and the "Result after recovery" columns.

TODO: for each scenario, explain in a sentence *why* the outcome is correct.

### 6.5.1 Crash test harness (`tests/crash/crash_test.py`)

The parent runs a child process (the same file with `--child`) that opens the database with recovery and commits
transactions of 10 rows sharing a batch id (keys `batch*10 .. batch*10+9`), printing and flushing `STARTED b`
before and `COMMITTED b` after each `commit()` returns. The child dies either at a failpoint (it removes
`MINIDB_FAILPOINT` from its environment at start and restores it after a random 0-4 commits, so the crash happens
mid-run) or from a SIGKILL after a random 0.05-0.6 s. `--runs N` is the total number of runs, split round-robin over
the five failpoints and SIGKILL. After every crash the parent reopens the database (recovery) and checks:
(1) recovery succeeds and `check_invariants()` passes; (2) every batch has 0 or 10 rows and each row's value matches
its key; (3) every batch ever reported COMMITTED, in any earlier run, is present; (4) for failpoint runs, the
in-flight batch is lost or present exactly as the table above says, and the child really died at the failpoint.
The same database carries over between runs. It stops at the first violating run, keeps the database, and exits 1.
Until the catalog exists the child stores the tree root in the header's `catalog_root` and uses the batch id as
the txn id. Tree order is 4, so every transaction splits nodes and dirties several pages.

Result of `--runs 200` (2026-10-13): 0 violations; 29,292 reported commits; 96 in-flight batches lost and 104
recovered, matching the table; 293,960 rows at the end.

**Checking the checker.** Two deliberately broken versions were run through the harness. "recover() does nothing"
was caught in run 3 (`after_wal_fsync`, check 4). "Recovery also redoes uncommitted transactions" was caught in
run 18, but only by a SIGKILL run (check 1 and 3), never by `mid_wal_write`.

**Harness limitations.**
- `mid_wal_write` always tears the *first* record of a commit, so the failpoint runs never produce "every page
  image complete, COMMIT torn". Only SIGKILL runs hit that state, and only by chance. (The unit test
  `test_truncated_at_every_byte_of_last_record` does cover it deterministically.)
- Like all process-kill tests it cannot detect a missing `fsync` (see 6.7).

### 6.6 Why `fsync`?

TODO: what does the OS do with a `write()` call, what is the page cache, and what can be lost on power failure without `fsync`? Mention the cost, which you will measure in the benchmarks.

### 6.7 Limitations (as built)

- **Process-kill crash tests cannot detect a missing `fsync`.** `os._exit` kills the process, but data already
  handed to the OS survives in its page cache. The tests check that the `fsync` calls happen in the right
  order (`test_commit_steps_happen_in_documented_order`), not that the data actually reached the disk. Only a
  real power cut (or a VM/filesystem that drops unsynced writes) would show that.
- `pager.flush()` is public and bypasses the WAL; nothing stops a caller from using it instead of `commit()`.
- Opening a `Pager` directly skips recovery; only `open_with_recovery` is safe.
- A corrupt record in the *middle* of the log (e.g. a disk error) makes recovery ignore every later
  transaction, including committed ones. A torn tail after a crash is the only damage the design expects.
- The whole transaction's page images are held in the WAL and in memory; there is no checkpointing.
- Recovery's own writes to the `.db` file are not protected against a disk that lies about `fsync`.

---

## 7. Transactions

Code: `minidb/catalog.py`, `minidb/txn.py`. Tests: `tests/test_catalog.py`, `tests/test_txn.py`.

- `BEGIN` starts a transaction; `COMMIT` runs the protocol in 6.3; `ROLLBACK` discards the dirty pages.
- Statements outside an explicit transaction run in **auto-commit** mode (one statement = one transaction).
- Single writer: no locking is needed.

### 7.1 Catalog (as built)

The catalog is its own B+ Tree in the database file; its root page id is the header's `catalog_root`.
Key = table id (1, 2, 3, ... assigned as max + 1), because tree keys are integers. Value = encoded schema:

```
name_len u8 | name utf-8 | root_page_id u32 | num_columns u8 |
num_columns x (name_len u8 | name utf-8 | type u8 (1=INT, 2=TEXT) | flags u8 (bit 0 = PRIMARY KEY))
```

An entry must fit `MAX_ROW_BYTES` (256), which limits how many columns a table can have and how long their
names can be. `Catalog` keeps a dict name -> schema built from the tree; `reload()` rebuilds it (needed after
ROLLBACK). The catalog tree is created by the first `create_table`, not when the database is opened, so opening
writes nothing.

**Schema rules** (`InvalidSchemaError`, a `ValueError`): non-empty table and column names of at most 255 bytes,
at least one column, unique column names, types `INT` or `TEXT` only, exactly one `PRIMARY KEY` column and it must
be `INT`. A taken name raises `TableExistsError`. All checks, including the size of the stored entry, run before
the first page write.

**Row format** (value in each table's tree, key = primary key): columns in declaration order, `INT` as i64,
`TEXT` as u16 byte length + UTF-8. The primary key is stored in the row too. No NULLs. A wrong number of values
or a wrong type raises `InvalidRowError` (bool is rejected for INT); a row over 256 bytes raises
`RowTooLargeError`. Names are case-sensitive.

**Root changes.** After every insert or delete, `Database` compares the tree's root with the catalog entry. If
the root split or collapsed, `Catalog.set_root` rewrites the entry (B+ Tree delete + insert). If that makes the
catalog tree's own root move, the header's `catalog_root` is updated. All of these are dirty pages of the same
transaction, so the table tree, its catalog entry and the header commit or roll back together.

### 7.2 Database and transactions (as built)

`Database(path)` runs recovery (`open_with_recovery`), loads the catalog, and offers `begin`, `commit`,
`rollback`, `in_transaction`, `create_table`, `insert`, `delete` (returns whether a row was removed), `get`,
`scan` (returns a list), `table_names`, `check_invariants`, `close` and use as a context manager. Every table
operation builds a fresh `BTree` from the catalog entry, so no object can keep a stale root after a rollback.

- **COMMIT** = `wal.commit(pager, wal, txn_id)`. Txn ids come from a per-process counter starting at 1; that is
  enough because the WAL is empty after recovery.
- **ROLLBACK** = `pager.discard_changes()` (drop dirty pages, restore the header fields from the last flush; no
  file I/O) + `catalog.reload()`.
- **Auto-commit:** a statement with no open transaction commits on success; on any error its changes are
  discarded and the original error is raised.
- **Errors inside an explicit transaction:** the pager counts page writes (`write_count`). If a statement fails
  and the count did not change, nothing happened: the error is raised and the transaction continues. This covers
  all validation errors (duplicate key, bad row, unknown table, existing table), because they are all checked
  before the first write. If the count changed, only part of the statement happened and it cannot be undone on
  its own, so the whole transaction is rolled back and `TransactionAbortedError` is raised (original error as
  `__cause__`).
- **Misuse:** `BEGIN` inside a transaction (no nesting), or `COMMIT`/`ROLLBACK` without one, raises
  `TransactionError` and changes nothing.
- **Reads** (`get`, `scan`) need no transaction and see the open transaction's own uncommitted writes.
- **`close()`** with an open transaction discards it.

| ACID property | How MiniDB provides it |
|---|---|
| Atomicity | TODO |
| Consistency | TODO (primary key uniqueness; what is *not* enforced) |
| Isolation | TODO (trivially provided by the single writer; say so honestly) |
| Durability | TODO |

**Limitations.** A transaction must fit in memory (no-steal). No concurrency. TODO: add more as you discover them.
- (as built) No statement-level rollback: a statement that fails after changing pages aborts the whole
  transaction.
- (as built) If `commit()` itself raises (e.g. an I/O error), the in-memory state is discarded; whatever reached
  the WAL is recovered on the next open. The `Database` object should be closed and reopened.
- (as built) No NULLs, no `UPDATE` yet (delete + insert), names are case-sensitive, schemas are limited by the
  256-byte catalog entry.
- (as built) The crash harness (6.5.1) still stores its own tree root in `catalog_root` directly instead of
  using `Database`; it should be moved onto `Database` so it also covers the catalog.

---

## 8. SQL layer

### 8.1 Supported grammar (as built)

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

Exactly one column per table must be `INT PRIMARY KEY`. (Checked by the catalog, not the parser: the parser
checks syntax only.)

Code: `minidb/sql/tokenizer.py`, `minidb/sql/parser.py`. Tests: `tests/test_sql.py`.

**Lexical rules** (where the grammar is silent):
- Keywords (`BEGIN COMMIT CREATE DELETE FROM INSERT INT INTO KEY PRIMARY ROLLBACK SELECT TABLE TEXT VALUES WHERE`)
  are case-insensitive and reserved: they cannot be used as table or column names. Identifiers
  (`[A-Za-z_][A-Za-z0-9_]*`) keep their case.
- An integer is digits with an optional `-` directly in front (`-5`; `- 5` is an error). The grammar has no
  subtraction, so the tokenizer can read the sign as part of the number. It must fit in i64.
- Strings use single quotes; `''` inside a string is one quote (`'it''s'`). Strings may contain newlines.
  Double quotes are an error with a hint.
- `;` is not part of the grammar and is rejected; the REPL will use it to end a statement and strip it.
- Anything after a complete statement is an error ("unexpected identifier 'AND' after the end of the
  statement"), so unsupported syntax is never silently ignored.

**AST** (frozen dataclasses in `parser.py`): `CreateTable(table, columns: tuple[ColumnDef])`,
`ColumnDef(name, type, primary_key)`, `Insert(table, values)`, `Select(table, columns | None for *, where)`,
`Delete(table, where)`, `Condition(column, op, value)`, `Begin()`, `Commit()`, `Rollback()`. `ColumnDef` is
separate from the catalog's `Column` so the parser does not depend on the storage layers.

**Errors.** `SQLSyntaxError` (subclass of Python's `SyntaxError`) with the message "expected X, found Y at
position N", followed by the line and a caret. N is a 1-based character position; for multi-line input it
reports "line L, column C". The standard `SyntaxError` fields (`msg`, `lineno`, `offset`, `end_offset`, `text`)
are set so that an uncaught error also prints with a correct single caret.

```
expected FROM, found identifier 'FORM' at position 10
  SELECT * FORM t
           ^
```

TODO: explain in your own words how recursive descent maps grammar rules to functions, and why one token of
lookahead is enough for this grammar.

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
