# MiniDB Design Document

> **Status.** This document describes MiniDB as built, as of 2026-10-21. Where the code differs from the
> original proposal, section 1.1 says how and why. Every MVP item is built; of the stretch goals, only `EXPLAIN`
> is.

- **Author:** Siddhesh K
- **Course:** CECS202 Database Management Systems (Fast Learner Assignment)
- **Date:** 14/10/26
- **Repo:** local git repository (no remote configured yet)

---

## 1. Overview and goals

**Problem statement.** Using a DBMS from the outside (writing SQL, declaring keys, wrapping work in transactions)
hides almost all of the interesting machinery: how rows end up on disk, how a lookup finds one row among a
million without reading them all, and why a committed transaction survives a crash that happens a millisecond
later. MiniDB is a small disk-based engine written from scratch in pure Python to answer one question
concretely: *what is the minimum machinery a database needs to store data in pages, find it through an index,
and keep committed data correct across crashes, and what does each piece cost?* Every component is small enough
to read in one sitting, is tested in isolation, and the crash guarantees are checked by actually killing the
process.

**Goals.**
1. Understand how a DBMS stores data on disk and finds it quickly (pages, B+ Trees).
2. Understand how a DBMS survives crashes (write-ahead logging, fsync, recovery).
3. Understand how transactions are given atomicity and durability.
4. Measure the effect of indexing and durability on performance.

**Non-goals.** Joins, concurrency, query optimization, network protocol, production readiness.

**Current state.** The MVP is complete and tested (592 tests): pager, B+ Tree, WAL with recovery, failpoints,
catalog, transactions (`Database`), SQL tokenizer, parser and executor, the REPL (`python -m minidb mydb.db`),
crash test harness and benchmarks. Stretch goal built: `EXPLAIN`. Not built: `UPDATE`, secondary indexes,
deferred checkpointing, MVCC (section 11).

### 1.1 Deviations from the original plan

The original plan is the "Must have" list and "Key design decisions" in the project plan, plus the *proposed* sections
of this document. Every difference, with the reason (details in `decisions.md`):

**Scope**

| # | Plan | As built | Why |
|---|---|---|---|
| 1 | MVP includes a SQL executor and an interactive REPL | Built as planned (8.2, 8.3); multi-row `DELETE` needed a new `Database.delete_many` so that it is one statement | Deleting row by row would make each row its own auto-commit transaction |
| 2 | Crash harness checks the consistency of the database after kills | The harness drives a bare B+ Tree whose root it keeps in the header's `catalog_root`; it does not go through `Database` or the catalog | The harness was written before the catalog existed; moving it onto `Database` is listed as future work |
| 3 | Stretch goals (`UPDATE`, `EXPLAIN`, secondary indexes, checkpointing, MVCC) | `EXPLAIN` built (for `SELECT` and `DELETE`); the others are not | `EXPLAIN` was the one the project plan says to do first, after the MVP; the rest are future work (section 11) |

**Structure and file layout**

| # | Plan | As built | Why |
|---|---|---|---|
| 4 | `txn.py` holds begin/commit/rollback | `txn.py` holds a `Database` class: the object that opens the files, owns the catalog and runs every statement in a transaction | The repo layout has no `database.py`, and the transaction rules are most of what `Database` does |
| 5 | Commit protocol and recovery in the transaction layer (an early proposal put recovery in `txn.py`) | `commit()` and `recover()` are functions in `wal.py`; `open_with_recovery()` is the only safe way to open a database | Recovery must write the `.db` file directly, because after a crash during a database write the header page may be stale and the Pager may refuse the file. Keeping both halves of the protocol together also avoids a pager <-> wal import cycle |
| 6 | Repo layout lists one test file per module, no `test_catalog.py` | `tests/test_catalog.py` added | The catalog needed its own tests; folding them into `test_txn.py` would have mixed two modules |
| 7 | `failpoints.failpoint(name)` exits when the env var matches | Same, plus: an unknown name raises `ValueError` | A misspelled failpoint would never fire and a crash test using it would pass while testing nothing |

**Storage and B+ Tree**

| # | Plan | As built | Why |
|---|---|---|---|
| 8 | Header page and node page layouts "proposed" | Implemented exactly as proposed (4.2, 4.3) | No change needed |
| 9 | `MAX_ROW_BYTES`: number to be chosen | 256 bytes; this fixes `DEFAULT_ORDER = 16` | A full leaf of maximum-size rows must fit in one page (no overflow pages); 256 keeps 15 rows per leaf (4.3) |
| 10 | Order / capacity unspecified | One `order` for leaves and internal nodes, meaning *max children*; at most `order - 1` keys | Simpler to explain; costs fan-out because internal nodes could hold 340 keys (5.2) |
| 11 | Delete: "borrow/merge or lazy delete" | Full rebalancing: borrow, then merge, root collapse | Keeps occupancy a checkable invariant and the height logarithmic after deletes |
| 12 | Separators | Not refreshed when the key they equal is deleted | Still correct under the separator rule; saves page writes |
| 13 | Pager `close()` unspecified | `close()` never flushes; unflushed changes are discarded | Under no-steal only a commit may put pages in the file; a flushing `close()` would bypass the WAL |
| 14 | Rollback "discards dirty pages" | Implemented as `Pager.discard_changes()`, which also restores the header fields (page count, catalog root, free list) from the last flush; `Pager.write_count` added | The header is cached in fields, so dropping dirty pages alone would leave the page count and free list wrong |
| 15 | No rule for writing page 0 | `write_page(0, ...)` raises; header fields change only through the pager | A raw write would desynchronize the cached header fields |
| 16 | — | A new database writes nothing until the first flush; a zero-length file is a new database | Keeps "only `flush()` writes the file" true without exception |

**WAL and recovery**

| # | Plan | As built | Why |
|---|---|---|---|
| 17 | Record format proposed | Implemented as proposed, plus: type codes `PAGE_IMAGE = 1`, `COMMIT = 2` (0 unused), and each type has exactly one legal `payload_len` | Zero-filled garbage can never parse; a corrupt length cannot trigger a huge read |
| 18 | Recovery stops at the first invalid record | Same, and opening a WAL also *cuts off* the torn tail | Otherwise records appended after the garbage would never be read |
| 19 | "Truncate the WAL" | Truncate is not fsynced | If the truncate is lost, recovery redoes pages that are already applied, which is harmless |
| 20 | Every commit runs the protocol | A commit with no dirty pages does nothing | A read-only transaction has nothing to make durable |
| 21 | Statement errors inside a transaction: unspecified | A statement that fails *before* writing any page leaves the transaction usable; one that fails *after* writing rolls the whole transaction back (`TransactionAbortedError`; a Ctrl-C is re-raised as `KeyboardInterrupt` after the same cleanup) | No per-statement undo log exists; `write_count` tells the two cases apart |
| 22 | Txn ids unspecified | Per-process counter from 1, not persisted | Ids only need to be unique within one WAL lifetime, and the WAL is empty after recovery |

**Catalog and SQL**

| # | Plan | As built | Why |
|---|---|---|---|
| 23 | Catalog "stores schemas and root page ids" | The catalog is a B+ Tree keyed by table id; an in-memory dict maps names to schemas | B+ Tree keys are integers; reusing the tree avoids a new page format |
| 24 | Row format: `struct` / length-prefixed text | INT = i64, TEXT = u16 length + UTF-8; the primary key is stored in the row as well as being the tree key; no NULLs | A row decodes on its own; costs 8 bytes of the 256 |
| 25 | Grammar exactly as in 8.1 | Implemented exactly; lexical rules added where the grammar is silent: keywords reserved and case-insensitive, identifiers case-sensitive, `-5` is one integer token, `''` escapes a quote, `;` rejected | Keeps the parser to one token of lookahead; `;` is a REPL concern |
| 26 | Syntax errors | `SQLSyntaxError`, a subclass of Python's `SyntaxError`, with position and caret | `except SyntaxError` works; Python's own traceback printing also shows a correct caret |

**Benchmarks**

| # | Plan | As built | Why |
|---|---|---|---|
| 27 | Benchmarks run SQL through the executor | Run through the `Database` Python API; the non-key lookup is `scan` + a Python filter, exactly what the executor's full-scan plan does | The benchmarks were written before the executor and measure the access paths themselves. SQL adds a constant of about 11 µs per statement (tokenize, parse, plan; measured at N = 10k), the same for every plan (9.3) |
| 28 | "Commit with fsync vs without" | MiniDB "without" patches `os.fsync` to a no-op inside the benchmark only | The engine should not have a switch that silently disables durability |

---

## 2. Mapping to the course syllabus

| Syllabus module | Concept | Where it appears in MiniDB |
|---|---|---|
| Module 2 (SQL) | DDL, DML, SELECT with conditions | `sql/tokenizer.py`, `sql/parser.py`, `sql/executor.py`, the REPL (mini SQL subset) |
| Module 4 (Database Design) | Keys, schemas | `catalog.py`, primary key requirement |
| Module 5 (Transactions) | Atomicity, durability, recovery | `wal.py`, `txn.py`, crash test |
| Module 6 (Query Processing) | Index vs full scan, query plans | `sql/executor.py` (plan choice), `EXPLAIN`, benchmarks (experiment 1) |
| **Beyond the syllabus** | Page layout, B+ Tree implementation, write-ahead logging, fsync semantics, crash injection | `pager.py`, `btree.py`, `wal.py`, `failpoints.py` |

How each beyond-syllabus topic extends the course material:
- **Page layout** turns "a table is stored in a file" into byte offsets: a fixed-size page, a header page, and
  struct-packed node layouts. It explains why the unit of I/O is a page, not a row.
- **B+ Tree implementation** goes from the lecture picture of an index to the split, borrow and merge cases a
  real tree must handle, and to checking its invariants mechanically.
- **Write-ahead logging** makes the textbook rule "log before data" concrete: the exact order of appends, fsyncs
  and page writes, and a recovery procedure that only trusts a CRC-valid prefix of the log.
- **fsync semantics** adds the OS layer the course treats as a given: `write()` only reaches the OS cache, and
  durability depends on forcing it out.
- **Crash injection** turns the recovery argument into an experiment: kill the process at each step of the
  commit protocol and check the outcome against the expected one.

---

## 3. Architecture

```
SQL text
   |  REPL (__main__.py): reads statements up to ';', prints results
   |  tokenizer -> parser -> AST
   v
executor        index lookup / range scan / full scan, EXPLAIN
   |
Database (txn.py)   begin / commit / rollback, auto-commit, statement rules
   |      \
catalog    \       schemas, table id -> root page id (a B+ Tree)
   |        \
btree       |      ordered (i64 key -> row bytes) over page ids
   |        |
pager      wal     4 KB page cache + dirty set  |  log records, commit(), recover()
   |        |
 .db file  .wal file
```

What each layer does, and what it must *not* know:
- **Tokenizer / parser** turn text into tokens and an AST, and report syntax errors with a position. They know the
  grammar and nothing else: not whether a table exists, not the storage format.
- **REPL** decides when a statement is complete and how results look. It knows no SQL beyond where a quoted
  string starts and ends.
- **Executor** turns an AST into calls on `Database`, choosing index lookup, range scan or full scan from the
  shape of the `WHERE` clause. It does not know about pages or the WAL.
- **Database (`txn.py`)** opens the files with recovery, owns the catalog, and wraps every statement in a
  transaction (explicit or auto-commit). It knows *when* to commit or discard, but not *how* pages are logged
  or laid out.
- **Catalog** validates schemas, encodes rows, and keeps each table's root page id in its own B+ Tree. It knows
  schemas and the row format, but not transactions: it just writes pages.
- **B+ Tree** stores ordered (64-bit key -> bytes) pairs in nodes that are pages. It knows node layout and the
  split/merge rules, but not what the bytes mean, not tables, not transactions.
- **Pager** maps page ids to 4096-byte pages: cache, dirty set, allocation, free list, header. It knows nothing
  about trees, rows or SQL, and only `flush()` touches the file.
- **WAL** appends CRC-protected page images and COMMIT records, runs the commit protocol, and redoes committed
  transactions on open. It treats pages as opaque 4096-byte blobs.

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
  Larger rows raise `RowTooLargeError` (a `ValueError`).

**Why 256 bytes.** There are no overflow pages, so the worst case (a leaf full of maximum-size rows) must fit in
one page, and with a single order for the whole tree, the maximum row size sets the fan-out of every node. A leaf
cell costs `8 + 2 + row` bytes, so 256-byte rows allow 15 cells (`7 + 15 x 266 = 3997` bytes). 512 bytes would
drop that to 7 per node and make the tree noticeably taller; 128 bytes would allow 29 but is tight for rows with a
couple of TEXT columns. A typical demo row (an INT id, a name, an email) is well under 100 bytes, so 256 leaves
room while keeping the fan-out reasonable.

**Worked example: a leaf page** with two rows, key -1 -> `b""` and key 5 -> `b"ab"` (this is
`test_leaf_page_layout`):

```
offset  bytes                         meaning
0       00                            node_type = leaf
1       02 00                         num_keys = 2
3       00 00 00 00                   next_leaf = 0 (none)
7       ff ff ff ff ff ff ff ff       key = -1   (i64, two's complement)
15      00 00                         value_len = 0
17      05 00 00 00 00 00 00 00       key = 5
25      02 00                         value_len = 2
27      61 62                         "ab"
29      00 ... 00                     zero-filled up to byte 4095
```

**Worked example: an internal page.** Insert keys 10, 20, 30, 40 into an empty order-4 tree. The root leaf
(page 1) overflows and splits: page 1 keeps [10, 20], the new leaf page 2 gets [30, 40], and a new root (page 3)
is created with separator 30 (this is `test_internal_page_layout`):

```
page 3 (root)
offset  bytes                         meaning
0       01                            node_type = internal
1       01 00                         num_keys = 1
3       00 00 00 00                   next_leaf (unused in internal nodes)
7       1e 00 00 00 00 00 00 00       key[0] = 30
15      01 00 00 00                   child[0] = page 1   (keys < 30)
19      02 00 00 00                   child[1] = page 2   (keys >= 30)
23      00 ... 00                     zero-filled

page 1 header: 00 | 02 00 | 02 00 00 00   -> leaf, 2 keys, next_leaf = page 2
page 2 header: 00 | 02 00 | 00 00 00 00   -> leaf, 2 keys, next_leaf = 0
```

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

**What no-steal means, and why it makes rollback trivial.** "Steal" is the buffer-manager policy of letting a
page modified by an *uncommitted* transaction be written to the database file (for example, to free memory).
MiniDB forbids it: a modified page stays in memory until its transaction commits. So at any moment the database
file contains only committed data, and an uncommitted transaction exists only as dirty pages in the cache. To
roll back, there is nothing to undo on disk: drop the dirty pages and the next read fetches the old version from
the file. That is why `discard_changes()` does no I/O, and why the WAL needs no undo records. The price is that
a transaction's dirty pages must fit in memory.

**Limitations (as built).**
- `flush()` itself is not atomic: a crash part-way leaves some pages new and some old. It is safe only because
  `wal.commit()` logs and fsyncs every page image first, so recovery can rewrite them (6.3, 6.4). A direct call
  to `flush()` bypasses that protection.
- Freeing a page twice, or freeing a page still in use, is not detected and corrupts the free list.
- The cache is unbounded, so the whole working set (not just the dirty pages) stays in memory. At 1M rows the
  benchmark process peaks at about 1 GB.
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

**Measured shape.** 100,000 keys inserted in random order at the default order give a tree of height 5 with
9,457 leaves holding 10.6 keys on average (10,384 pages in total). 1,000 keys give height 3.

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

  **Why borrow is tried before merge.** A borrow changes exactly three pages (the two siblings and the parent's
  separator) and leaves the parent with the same number of keys, so the repair stops there. A merge removes a
  key from the parent, which can make the parent underfull and cascade up to the root, and it frees a page.
  Merging a node whose sibling is comfortably full would also leave a nearly full node that the next few inserts
  split again. Borrowing first keeps the fix local and avoids that split/merge thrashing.

**Worked example: a leaf split with order 4** (at most 3 keys per node). Insert 10, 20, 30 into an empty tree,
then 25:

```
before inserting 25:              after inserting 25 (4 keys > 3, so split):

  root (leaf, page 1)                         root (internal, page 3)
  [10 | 20 | 30]                                    [ 25 ]
                                                   /      \
                                    page 1 (leaf)            page 2 (leaf)
                                    [10 | 20]  --next_leaf-->  [25 | 30]
```

The overflowing leaf `[10, 20, 25, 30]` is cut at `len // 2 = 2`. The right half moves to a new page, the left
leaf's `next_leaf` now points to it, and the right half's first key, 25, is *copied* into a new root: 25 stays in
the leaf because leaves hold the values. Search for 25: `bisect_right([25], 25) = 1`, so it goes to page 2.

**Why a B+ Tree and not a binary tree or hash index?** The unit of disk I/O is a 4 KB page, so the cost of a
lookup is the number of pages it reads. A binary search tree has fan-out 2: 100,000 keys need about 17 levels,
so about 17 page reads per lookup. A B+ Tree puts many keys in each page-sized node; even MiniDB's modest order
of 16 gives height 5 for 100,000 keys (measured), and real engines with fan-out in the hundreds reach millions
of rows in 3 or 4 levels. A hash index can find one key in about one page read, but it scatters keys, so it
cannot answer `WHERE id BETWEEN 100 AND 199` or return rows in order without reading everything. A B+ Tree keeps
all keys sorted and all rows in a linked leaf level, so a range scan is one descent plus a walk along the leaves
(experiment 2: a 100-row range scan costs the same at 1k and 100k rows).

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

**Why this ordering matters.** Writing several pages to the database file is not atomic: a crash can stop it
after any page, leaving a file that mixes old and new pages, which no code can repair on its own because the
information about what the other pages should contain is gone. If the complete set of new pages, plus a COMMIT
record, is already durable in the log before the first database write, then any crash during the database write
is recoverable: recovery rewrites every page from the log. If the crash happens before the log is durable, the
database file has not been touched yet (no-steal), so it still holds the last committed state. Reverse the order
and there is a window in which the database is half-updated and nothing anywhere describes how to finish it.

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
`Database(path)` always opens through `open_with_recovery`.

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

**Why each outcome is correct.**
1. **`before_wal_write`:** nothing was logged and, by no-steal, nothing was written to the database, so the file
   holds the previous committed state. `commit()` never returned, so nobody was told the transaction committed;
   losing it is the correct outcome.
2. **`mid_wal_write`:** the log ends in half a record. The reader stops at it, so this transaction has no COMMIT in
   the valid prefix and its records are ignored. The database file was never touched, so it is still the old,
   consistent state.
3. **`after_wal_fsync`:** every page image and the COMMIT are durable, which is the moment the transaction became
   committed. The database file is unchanged, and redo copies all the logged images into it, so the transaction
   is applied in full.
4. **`mid_db_write`:** the database file mixes new and old pages, and its header may disagree with its length. The
   log holds a complete, committed image of *every* page the transaction changed, and redo overwrites all of them
   with whole pages, so every half-applied page is replaced and the result is exactly the committed state.
5. **`after_db_fsync`:** the database already contains the transaction, but the log was not truncated. Redo writes
   page images identical to what is already there, which changes nothing (idempotent), and then truncates the log.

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
The harness does not use `Database` or the catalog: the child keeps a bare B+ Tree (order 4, so every transaction
splits nodes and dirties several pages), stores its root in the header's `catalog_root`, calls `wal.commit()`
directly, and uses the batch id as the txn id.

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
- It does not exercise the catalog or `Database`.

### 6.6 Why `fsync`?

A `write()` system call does not put data on the disk. It copies the bytes into the operating system's **page
cache** (kernel memory) and returns; the kernel writes dirty cache pages to the device later, typically within
seconds, in whatever order suits it. If the process crashes, nothing is lost: the data is in the kernel, which
keeps running. If the **machine** loses power, every write still sitting in the page cache is gone, and the ones
that did reach the disk may have arrived out of order, so "the log was written before the database" is no
longer true on the disk itself. `fsync(fd)` blocks until the kernel has sent that file's data (and metadata such
as its length) to the storage device, which is what makes "the WAL is durable" (step 3 of 6.3) a real statement.

On macOS, `os.fsync` hands the data to the drive but does not force the drive's own write cache to stable
media; that takes `fcntl(F_FULLFSYNC)`. MiniDB uses `os.fsync`, as does SQLite by default on macOS
(`PRAGMA fullfsync=OFF`), so MiniDB is durable against OS crashes and power loss only as far as the drive honours
the flush.

**Cost (experiment 4).** A single-row commit takes 0.087 ms with fsync and 0.039 ms with fsync replaced by a no-op,
so on this machine fsync is a little over half the cost of a commit. A MiniDB commit fsyncs twice (the WAL, then
the database file). On hardware where fsync waits for the media, each fsync typically takes milliseconds, and it
would dominate everything else.

### 6.7 Limitations (as built)

- **Process-kill crash tests cannot detect a missing `fsync`.** `os._exit` kills the process, but data already
  handed to the OS survives in its page cache. The tests check that the `fsync` calls happen in the right
  order (`test_commit_steps_happen_in_documented_order`), not that the data actually reached the disk. Only a
  real power cut (or a VM/filesystem that drops unsynced writes) would show that.
- `pager.flush()` is public and bypasses the WAL; nothing stops a caller from using it instead of `commit()`.
- Opening a `Pager` directly skips recovery; only `open_with_recovery` (and therefore `Database`) is safe.
- A corrupt record in the *middle* of the log (e.g. a disk error) makes recovery ignore every later
  transaction, including committed ones. A torn tail after a crash is the only damage the design expects.
- Every commit writes its pages to the database file and truncates the WAL, so the WAL never holds more than one
  transaction (plus possibly a torn tail). This is simple, but each commit pays two fsyncs and writes every
  changed page twice; there is no deferred checkpoint as in SQLite's WAL mode.
- Page images are whole 4 KB pages: changing one row logs 4121+ bytes per changed page.
- Recovery's own writes to the `.db` file are not protected against a disk that lies about `fsync`.

---

## 7. Transactions

Code: `minidb/catalog.py`, `minidb/txn.py`. Tests: `tests/test_catalog.py`, `tests/test_txn.py`.

- `begin()` starts a transaction; `commit()` runs the protocol in 6.3; `rollback()` discards the dirty pages.
  The SQL statements `BEGIN`, `COMMIT` and `ROLLBACK` call exactly these methods (8.2).
- Operations outside an explicit transaction run in **auto-commit** mode (one statement = one transaction).
- Single writer: no locking is needed, or done.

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
`rollback`, `in_transaction`, `create_table`, `insert`, `delete` (returns whether a row was removed),
`delete_many` (see below), `get`, `scan` (returns a list), `table_names`, `check_invariants`, `close` and use as a
context manager. Every statement builds a fresh `BTree` from the catalog entry, so no object can keep a stale root
after a rollback.

`delete_many(table, keys)` deletes many rows as **one statement** and returns how many existed. It exists for SQL
`DELETE ... WHERE`, which can match many rows: calling `delete()` once per key would make every row its own
auto-commit transaction, so a failure half-way would leave half the rows deleted, and every row would pay for a
commit. Under one statement the batch gets one commit in auto-commit mode and the usual all-or-nothing rules
below. One `BTree` object follows its own root through all the deletes, and the catalog is updated once at the
end if the root moved.

- **COMMIT** = `wal.commit(pager, wal, txn_id)`. Txn ids come from a per-process counter starting at 1; that is
  enough because the WAL is empty after recovery.
- **ROLLBACK** = `pager.discard_changes()` (drop dirty pages, restore the header fields from the last flush; no
  file I/O) + `catalog.reload()`.
- **Auto-commit:** a statement with no open transaction commits on success; on any error its changes are
  discarded and the original error is raised.
- **Interrupts:** statement cleanup catches `BaseException`, so a Ctrl-C (`KeyboardInterrupt`) in the middle of a
  statement is handled like any other failure, and is then re-raised as itself (bug log: an interrupted
  statement's pages used to be committed by the next statement).
- **Errors inside an explicit transaction:** the pager counts page writes (`write_count`). If a statement fails
  and the count did not change, nothing happened: the error is raised and the transaction continues. This covers
  all validation errors (duplicate key, bad row, unknown table, existing table), because they are all checked
  before the first write. If the count changed, only part of the statement happened and it cannot be undone on
  its own, so the whole transaction is rolled back and `TransactionAbortedError` is raised (original error as
  `__cause__`).
- **Misuse:** `begin()` inside a transaction (no nesting), or `commit()`/`rollback()` without one, raises
  `TransactionError` and changes nothing.
- **Reads** (`get`, `scan`) need no transaction and see the open transaction's own uncommitted writes.
- **`close()`** with an open transaction discards it.

| ACID property | How MiniDB provides it |
|---|---|
| Atomicity | All of a transaction's changes are dirty pages in memory until commit (no-steal). Rollback, a failed or interrupted auto-commit statement, or closing without committing drops them, with nothing to undo on disk. A crash before the COMMIT record is durable leaves the database untouched; a crash after it is finished by redo, which rewrites *every* page of the transaction. A table's root change, its catalog entry and the header are part of the same transaction. |
| Consistency | Enforced: primary key uniqueness (the B+ Tree rejects duplicate keys), exactly one `INT PRIMARY KEY` per table, column count and types of every row (INT/TEXT only, bool rejected, i64 range), the 256-byte row limit, and the B+ Tree's structural invariants (tested, not checked at runtime). **Not** enforced, because the features do not exist: `NOT NULL`/`NULL` (there are no NULLs), `UNIQUE` on non-key columns, foreign keys, `CHECK` constraints, triggers. |
| Isolation | Provided trivially, not by any mechanism: one `Database` object runs one transaction at a time in a single thread, so transactions are serial. There are no locks. Two `Database` objects (or two processes) opening the same file are **not** isolated or even safe: nothing prevents it, and they would overwrite each other's pages and WAL. |
| Durability | `commit()` returns only after the WAL (with every page image and the COMMIT record) has been fsynced, and then after the database file has been written and fsynced. On every open, recovery redoes any committed transaction found in the WAL. Checked by the crash tests (200-run harness, per-failpoint tests). Limited by what `os.fsync` guarantees (6.6). |

**Limitations.**
- A transaction must fit in memory (no-steal): every dirty page stays in the cache until commit.
- No concurrency, and no file locking: opening the same database twice at once can corrupt it.
- No statement-level rollback: a statement that fails after changing pages aborts the whole transaction.
- If `commit()` itself raises (e.g. an I/O error), the in-memory state is discarded; whatever reached the WAL is
  recovered on the next open. The `Database` object should be closed and reopened.
- No NULLs, no `UPDATE` (delete + insert), names are case-sensitive, schemas are limited by the 256-byte catalog
  entry.
- The crash harness (6.5.1) does not go through `Database`, so crash safety of the catalog and of root changes is
  tested by unit tests (`tests/test_txn.py`) but not by the kill-the-process harness.

---

## 8. SQL layer

### 8.1 Supported grammar (as built)

```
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
```

Exactly one column per table must be `INT PRIMARY KEY`. (Checked by the catalog, not the parser: the parser
checks syntax only.)

Code: `minidb/sql/tokenizer.py`, `minidb/sql/parser.py`. Tests: `tests/test_sql.py`.

**Lexical rules** (where the grammar is silent):
- Keywords (`BEGIN COMMIT CREATE DELETE EXPLAIN FROM INSERT INT INTO KEY PRIMARY ROLLBACK SELECT TABLE TEXT VALUES WHERE`)
  are case-insensitive and reserved: they cannot be used as table or column names. Identifiers
  (`[A-Za-z_][A-Za-z0-9_]*`) keep their case.
- An integer is digits with an optional `-` directly in front (`-5`; `- 5` is an error). The grammar has no
  subtraction, so the tokenizer can read the sign as part of the number. It must fit in i64.
- Strings use single quotes; `''` inside a string is one quote (`'it''s'`). Strings may contain newlines.
  Double quotes are an error with a hint.
- `;` is not part of the grammar and is rejected. The REPL (8.3) uses it to end a statement and strips it
  before parsing.
- Anything after a complete statement is an error ("unexpected identifier 'AND' after the end of the
  statement"), so unsupported syntax is never silently ignored.

**AST** (frozen dataclasses in `parser.py`): `CreateTable(table, columns: tuple[ColumnDef])`,
`ColumnDef(name, type, primary_key)`, `Insert(table, values)`, `Select(table, columns | None for *, where)`,
`Delete(table, where)`, `Condition(column, op, value)`, `Begin()`, `Commit()`, `Rollback()`,
`Explain(statement)` (a `Select` or `Delete`). `ColumnDef` is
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

**How recursive descent maps the grammar to code.** Each grammar rule is one method, and the method's body
follows the rule from left to right: a quoted terminal becomes `expect_keyword(...)` or `expect_symbol(...)`, a
non-terminal becomes a call to that rule's method, `[ ... ]` becomes an `if` on the next token, and `{ ... }`
becomes a `while` loop. For example `coldef := ident type [ "PRIMARY" "KEY" ]` is `parse_coldef`: read an
identifier, call `parse_type`, and if the next token is `PRIMARY`, consume it and expect `KEY`. Nesting of
rules becomes nesting of calls, so the Python call stack mirrors the parse tree, and every method returns the AST
node for its rule.

**Why one token of lookahead is enough.** Every decision the parser makes can be settled by looking only at the
next token: the first keyword picks the statement (`CREATE`, `INSERT`, `SELECT`, ...); `*` versus an identifier
picks the select list; an optional part starts with a token that cannot appear in its place otherwise
(`PRIMARY`, `WHERE`); and a list continues exactly when the next token is `,`. No rule has two alternatives that
begin with the same token, so the parser never needs to backtrack or peek further. Reserving keywords helps:
because `WHERE` can never be an identifier, `FROM t WHERE ...` cannot be ambiguous.

### 8.2 Execution strategy (as built)

Code: `minidb/sql/executor.py`. Tests: `tests/test_sql.py` (executor section).

`execute(db, sql)` parses one statement and runs it against a `Database`; it returns a `Result(status, columns,
rows, plan)`. `status` is a short tag in the style of PostgreSQL's: `CREATE TABLE`, `INSERT 1`, `SELECT 3`,
`DELETE 2`, `BEGIN`, `COMMIT`, `ROLLBACK`. The executor never touches pages or the WAL: every statement becomes
one `Database` call, so the transaction rules of 7.2 (auto-commit, abort on a half-done statement) apply to SQL
unchanged.

| Statement | Database call |
|---|---|
| `CREATE TABLE` | `create_table` (the catalog checks every schema rule) |
| `INSERT` | `insert` (`encode_row` checks the value count and types) |
| `SELECT` | choose a plan (table below), fetch full rows, then keep the requested columns |
| `DELETE` | same plan as `SELECT`, collect the matching primary keys, then `delete_many` (one statement) |
| `BEGIN` / `COMMIT` / `ROLLBACK` | `begin` / `commit` / `rollback` |

The plan, unchanged from the proposal:

| WHERE clause | Plan | Database call |
|---|---|---|
| none | `FULL SCAN` (walk the leaf chain) | `scan(table)` |
| `pk = v` | `INDEX LOOKUP` | `get(table, v)` |
| `pk < v`, `pk <= v` | `INDEX RANGE SCAN` | `scan(table, high=v, high_inclusive=<is it <=>)` |
| `pk > v`, `pk >= v` | `INDEX RANGE SCAN` | `scan(table, low=v, low_inclusive=<is it >=>)` |
| `pk != v`, or any non-key column | `FULL SCAN` with a filter | `scan(table)` + a Python comparison on each row |

**Checks before any I/O** (`ExecutionError`): every column named in the select list or the `WHERE` clause must
exist, and the literal in `WHERE` must have the column's type (`id = 'abc'` and `name = 5` are rejected).
Comparing an `INT` with a `TEXT` would otherwise raise a `TypeError` in the middle of a scan (for `<`, `>`) or
silently match nothing (for `=`). Every other error comes from the layer that owns the rule and keeps its own
type: `TableNotFoundError`, `TableExistsError`, `InvalidSchemaError`, `InvalidRowError`, `DuplicateKeyError`,
`RowTooLargeError`, `TransactionError`, `SQLSyntaxError`.

**Comparison semantics.** `INT` compares numerically. `TEXT` compares with Python's string ordering, which is by
Unicode code point (so `'Z' < 'a'`, and there is no collation or case folding). Results always come back in
primary-key order, because every plan reads leaves left to right.

**Why `DELETE` collects keys first.** Deleting while walking the leaf chain would change (merge, borrow) the very
leaves the walk is on. `Database.scan` already returns a list, so the executor reads all matching keys, then hands
them to `delete_many`.

**Worked example.** `users(id INT PRIMARY KEY, name TEXT, age INT)` with ids 1 to 40 inserted in order. At order 16
this is a two-level tree (printed from the real database):

```
                       root (page 4): [ 9 | 17 | 25 | 33 ]
            /            |            |             |            \
  leaf 1: 1..8   leaf 3: 9..16   leaf 5: 17..24   leaf 6: 25..32   leaf 7: 33..40
      ---->           ---->            ---->           ---->            (leaf chain)
```

| Statement | Plan chosen | Pages read | Result |
|---|---|---|---|
| `SELECT * FROM users WHERE id = 7` | `INDEX LOOKUP ... (id = 7)` | root, leaf 1 | `SELECT 1` |
| `SELECT name FROM users WHERE id > 37` | `INDEX RANGE SCAN ... (id > 37)` | root, leaf 7 (start after 37, run to the end) | `SELECT 3`: user38, user39, user40 |
| `SELECT id, name FROM users WHERE age = 3` | `FULL SCAN on users, filter (age = 3)` | root, then all 5 leaves | `SELECT 4`: ids 9, 19, 29, 39 |
| `DELETE FROM users WHERE id >= 38` | `INDEX RANGE SCAN ... (id >= 38)` | as for a range scan, then 3 deletes in one commit | `DELETE 3` |

**`EXPLAIN`** (stretch goal, built). `EXPLAIN SELECT ...` and `EXPLAIN DELETE ...` return the plan the statement
would use, as a one-column table named `QUERY PLAN` (the same shape as PostgreSQL's `EXPLAIN`), without reading
or deleting any row. The inner statement is checked exactly as if it ran (table, columns, literal types), so
`EXPLAIN` never describes a statement that would fail.

```
minidb> EXPLAIN SELECT * FROM users WHERE id = 42;
QUERY PLAN
-------------------------------------------------
INDEX LOOKUP on users using primary key (id = 42)
(1 row)
minidb> EXPLAIN SELECT * FROM users WHERE name = 'bob';
QUERY PLAN
-----------------------------------------
FULL SCAN on users, filter (name = 'bob')
(1 row)
```

The tests prove that the plan label is not just a label: a spy on `Database.get` and `Database.scan` checks that
`id = 5` makes exactly one `get(5)` call and that `id > 5` makes one `scan(low=5, low_inclusive=False)` call, never
a full scan. Every operator on every column type is checked against a brute-force filter in Python, at both ends
of the key range, below and above them, on an empty table and on a one-row table.

**Why this is a (very small) query optimizer.** A query optimizer chooses, for one query, which of several
equivalent ways of computing the answer is cheapest. Here every query has at most two candidate plans (use the
primary-key B+ Tree, or read the whole table and filter), and the choice is made by a single rule on the shape of
the `WHERE` clause instead of by estimating costs: if the condition constrains the primary key with `=`, `<`,
`<=`, `>` or `>=`, the index can find the matching rows directly, otherwise every row has to be checked. `!=` on
the primary key goes to the full scan because it matches almost every row, so the index saves nothing. A real
optimizer does the same thing at a much larger scale: it enumerates many plans (index choices, join orders, join
algorithms) and picks one using cost estimates built from statistics about the data. Experiment 1 shows what is
at stake even in this tiny version: at 100,000 rows the index plan is about 8,400 times faster.

### 8.3 REPL (as built)

Code: `minidb/__main__.py`. Tests: `tests/test_repl.py`. Run: `python -m minidb mydb.db`.

The REPL owns only user interaction; it calls `execute()` and prints the `Result`.

```
MiniDB on mydb.db. Type .help for help, .quit to leave.
minidb> CREATE TABLE users (id INT PRIMARY KEY, name TEXT);
CREATE TABLE
minidb> BEGIN;
BEGIN
minidb*> INSERT INTO users VALUES (1, 'alice');
INSERT 1
minidb*> SELECT *
   ...> FROM users;
id | name
---+------
 1 | alice
(1 row)
minidb*> SELECT * FORM users;
Error: expected FROM, found identifier 'FORM' at position 10
  SELECT * FORM users
           ^
minidb*> ^D
Open transaction rolled back (no COMMIT before exit).
```

- **Statement boundaries.** Input is collected until a `;` outside a quoted string; the `;` is stripped and the
  statement goes to the parser. A statement can span lines (the prompt becomes `...>`), and several statements
  can share a line. The splitter only tracks "inside a string or not": a doubled quote `''` flips that state twice,
  so it needs no special case.
- **Prompts.** `minidb>` normally, `minidb*>` inside `BEGIN ... COMMIT` (like psql's `*`), `...>` while a statement
  is unfinished.
- **Output.** `SELECT` prints an aligned table with numbers right-aligned and a row count; every other statement
  prints its status tag (`INSERT 1`, `DELETE 3`).
- **Errors** are printed as `Error: <message>` on standard error, and the loop goes on. Inside a transaction, the
  rules of 7.2 decide whether the transaction survives the error; the prompt shows which happened.
- **Ctrl-C** while typing drops the unfinished statement. During a statement it interrupts it: `Database` discards
  the statement's pages (and, inside `BEGIN`, the whole transaction if the statement had changed any), and the
  REPL says which of the two happened.
- **Ctrl-D / `.quit` / `.exit`** end the session. An open transaction is rolled back, with a message. An
  unfinished statement (no `;`) is reported, not run.
- **Dot commands** (only at the start of a statement): `.help`, `.tables`, `.schema [table]` (prints
  `CREATE TABLE` statements rebuilt from the catalog).
- **Scripts.** When standard input is not a terminal (`python -m minidb mydb.db < script.sql`) there is no
  banner and no prompt, and the exit status is 1 if any statement failed.
- **Opening** goes through `Database(path)`, so crash recovery runs before the first prompt.

---

## 9. Benchmarks

### 9.1 Methodology

Code: `benchmarks/run.py` (`python benchmarks/run.py`, ~15 s; `--include-1m` adds N = 1M, ~1 min and ~1 GB RAM).
Outputs: `benchmarks/out/results.csv` (one row per measurement: median, min, max, repeats, operations per repeat),
one PNG per experiment, and `benchmarks/out/environment.txt`. `benchmarks/out/` is in `.gitignore`; the charts
below are copies in `docs/img/` from the run of 2026-10-13.

- **Machine (run of 2026-10-13):** macOS 27.0.1 on Apple silicon (arm64), CPython 3.13.3, SQLite 3.49.1.
- **Data:** table `users(id INT PRIMARY KEY, name TEXT, age INT)`, rows `(k, "user%08d" % k, k*7 % 90)`, loaded in
  random key order. N = 1k, 10k, 100k. Fixed seed (`SEED = 20261013`) for row order, lookup keys and range starts.
- **Repetitions:** every measurement runs 5 times (`--repeats`); the **median** is reported, min and max are in
  the CSV. A measurement is a batch of operations (1000 PK lookups, 300 range scans, 5-100 full-scan lookups
  depending on N, or 2000 inserts); per-operation figures are batch time / batch size.
- **Timing:** `time.perf_counter` around the batch only; setup is excluded; the garbage collector is disabled
  during timed sections (as `timeit` does). Results are spot-checked for correctness before timing.
- **Cache: warm.** Reads run in the same process right after loading, so MiniDB's page cache (it never evicts)
  and SQLite's cache hold the data. This measures the CPU cost of each access path, not disk reads.
- **Inserts** go into a fresh, empty database file on every repeat.
- **fsync on macOS:** `os.fsync` does not force the drive's write cache (`F_FULLFSYNC` does). SQLite's default on
  macOS (`PRAGMA fullfsync=OFF`) behaves the same, so the comparison is fair, but all fsync costs here are lower
  bounds for true power-loss durability.

### 9.2 Experiments

| # | Experiment | What it shows |
|---|---|---|
| 1 | Point lookup by PK vs by non-key column (full scan), N = 1k, 10k, 100k | Value of the index |
| 2 | Range scan of a fixed number of rows at different N | Leaf chain efficiency |
| 3 | Insert throughput with commit per row vs batched commit | Cost of durability |
| 4 | Commit with `fsync` vs without | What fsync costs |
| 5 | Same workloads on SQLite (baseline) | Where a real engine is, and why |

**How each experiment is run (as built).**
- **1:** PK lookup = `Database.get` (one B+ Tree descent). Non-key lookup = `Database.scan` of the whole table +
  a Python filter on `name`, which is exactly what the executor's full-scan plan does for a non-key `WHERE`. SQLite:
  `WHERE id = ?` vs `WHERE name = ?` (no index on `name`).
- **2:** `scan(low, low + 99)`, which always returns 100 rows; SQLite `WHERE id BETWEEN ? AND ? ORDER BY id`.
- **3:** 2000 rows inserted with 1, 10, 100 or 1000 rows per commit. Batch size 1 is auto-commit.
- **4:** taken from experiment 3 at batch size 1: time per commit. "fsync off" for MiniDB replaces `os.fsync` with
  a no-op during the measurement (a benchmark-only patch; the engine has no switch); for SQLite it is
  `PRAGMA synchronous=OFF` (vs `FULL`).
- **5:** SQLite in WAL mode. `id INTEGER PRIMARY KEY` makes `id` the key of SQLite's table B-tree (the rowid), so the
  primary key is indexed the same way as in MiniDB. Inserts use one `execute()` per row, not `executemany()`, to
  match MiniDB's one call per row.
- **One structural difference to keep in mind:** a MiniDB commit fsyncs the WAL, writes and fsyncs the database
  file, and truncates the WAL every time. SQLite in WAL mode fsyncs only the WAL at commit and copies pages into
  the database file later, in a checkpoint.

### 9.3 Results

Medians from the default run (N = 100k for the read experiments):

| Measurement | MiniDB | SQLite | SQLite faster by |
|---|---|---|---|
| PK lookup | 6.79 µs | 1.73 µs | 3.9x |
| Non-key lookup (full scan) | 57.1 ms | 2.24 ms | 25.5x |
| 100-row range scan | 65.8 µs | 25.7 µs | 2.6x |
| Inserts, commit every row (fsync on) | 11.6k rows/s | 31.1k rows/s | 2.7x |
| Inserts, 1000 rows per commit (fsync on) | 107k rows/s | 1.4M rows/s | 13.1x |
| Commit latency (fsync on) | 0.087 ms | 0.032 ms | 2.7x |
| Commit latency (fsync off) | 0.039 ms | 0.0067 ms | 5.8x |

In MiniDB at N = 100k the index is about 8,400x faster than a full scan (about 74,000x at N = 1M in a separate
`--include-1m` run, 3 repeats). Batching 1000 rows per commit gives about 9x the insert throughput of committing
every row. Exact numbers vary by a few percent between runs.

**Cost of the SQL layer** (not in the charts). The benchmarks call `Database` directly. Running the same lookups
through `execute()` adds about 11 µs per statement for tokenizing, parsing and planning (N = 10k: PK lookup 5.4 µs
through the API, 16.7 µs through SQL; a full scan 5.7 ms either way). The overhead is the same for every plan, so
it triples the cost of a PK lookup but disappears inside a scan. Through SQL, the index-versus-scan gap at
N = 100k would be roughly 3,000x instead of 8,400x (an estimate from these two measurements, not a separate run).

**Experiment 1: point lookup.**

![Point lookup: index vs full scan](img/exp1_point_lookup.png)

The full-scan line rises by about 10x for every 10x more rows (MiniDB: 0.56 ms at 1k, 5.6 ms at 10k, 57 ms at
100k), which is what reading every row means. The primary-key line is almost flat (4.5 µs, 5.6 µs, 6.8 µs)
because a lookup reads one page per level and the tree only grows from 3 to 5 levels over that range, so the gap
between the two plans widens from about 120x to 8,400x. SQLite shows the same shape, only lower: its index
lookups are about 4x faster and its scans about 25x faster, which is the cost of running MiniDB's decoding in
Python instead of C.

**Experiment 2: range scan.**

![Range scan returning 100 rows](img/exp2_range_scan.png)

A 100-row range scan costs about 65 µs in MiniDB whether the table has 1,000 or 100,000 rows. The cost is one
descent plus reading the roughly 10 leaves that hold those 100 rows (leaves average about 10.6 keys), and
neither depends on the table size; this is exactly what linking the leaves buys. SQLite is about 2.5x faster,
the smallest gap of all the experiments, because most of the time is spent copying out rows, which both engines
must do.

**Experiment 3: insert throughput.**

![Insert throughput vs commit batch size](img/exp3_insert_throughput.png)

Committing every row is the slowest way to insert: MiniDB manages 11.6k rows/s at batch size 1 and 107k rows/s
at 1000 rows per commit, about 9x more, because the fixed cost of a commit (logging, two fsyncs, writing pages,
truncating the WAL) is paid once per batch instead of once per row. As the batch grows, the "fsync on" and
"fsync off" lines converge (107k vs 111k rows/s at batch 1000), showing that durability is a per-commit cost,
not a per-row cost. SQLite gains much more from batching (31k to 1.4M rows/s), because once commits are rare its
per-row work in C is far cheaper than MiniDB's per-row work in Python.

**Experiment 4: commit latency.**

![Cost of one commit, with and without fsync](img/exp4_commit_latency.png)

fsync makes a single-row MiniDB commit about 2.2x slower (0.087 ms vs 0.039 ms), and SQLite's about 4.8x
(0.032 ms vs 0.0067 ms). With fsync on, SQLite's commit is 2.7x cheaper than MiniDB's; the structural
difference above (one fsync per commit, and no immediate copy into the database file) is a large part of that.
Because macOS `os.fsync` does not flush the drive's own cache, all these fsync costs are lower bounds; on
hardware or settings that force data to stable media, fsync would cost milliseconds and dominate.

---

## 10. Comparison with a real DBMS

| Feature | MiniDB | SQLite | PostgreSQL |
|---|---|---|---|
| Recovery model | No-steal, redo-only WAL of full 4 KB page images; every commit also writes the pages to the database file and truncates the WAL | Two modes. Rollback journal: the *original* pages are copied to a journal before the database file is changed, and a crash is undone from the journal. WAL mode: changed pages are appended to the WAL, commit fsyncs the WAL, and pages are copied into the database later by a checkpoint | Steal/no-force buffer manager with a WAL of mostly physiological (per-tuple) records, plus a full-page image the first time a page is changed after each checkpoint (to repair torn pages). Recovery redoes from the last checkpoint; there is no undo pass because MVCC leaves old row versions in place |
| Concurrency | Single writer, single process, no locking | Many readers, one writer at a time (database-level write lock); in WAL mode readers and the writer do not block each other | Many concurrent readers and writers; MVCC snapshots, row-level locks, several isolation levels up to serializable |
| Row storage | One row per B+ Tree leaf cell, at most 256 bytes; larger rows are rejected | Variable-length records inside B-tree cells; large records spill into overflow pages | Variable-length tuples in heap pages (8 KB by default); large values are compressed and/or moved out of line (TOAST) |
| Index types | One B+ Tree per table, on the INT primary key only (the table is stored in it) | Table B-tree on the rowid (or `WITHOUT ROWID` tables), plus any number of secondary B-tree indexes, including partial and expression indexes; R-tree and full-text through extensions | B-tree (default), hash, GiST, SP-GiST, GIN and BRIN; secondary indexes over the heap, partial and expression indexes |
| Query planning | One rule: "use the primary-key index if the `WHERE` allows it, else scan" (8.2); `EXPLAIN` shows the choice | Cost-based planner that chooses indexes and join order, using statistics from `ANALYZE` when available; `EXPLAIN QUERY PLAN` | Cost-based optimizer using table statistics, choosing among scan types and join algorithms (nested loop, hash, merge); `EXPLAIN` / `EXPLAIN ANALYZE` |
| Page size | Fixed 4096 bytes | 4096 by default, configurable from 512 to 65536 | 8 KB by default (compile-time setting) |

---

## 11. Limitations and future work

**Limitations** (each is detailed in its section; listed here together):
- **A small SQL subset** (8.1): one condition per `WHERE` (no `AND`/`OR`), no `ORDER BY` (results are always in
  primary-key order), no `LIMIT`, no `UPDATE`, no expressions or functions, no comments in SQL text. `TEXT`
  compares by Unicode code point, with no collation.
- **Queries materialize their rows:** `Database.scan` returns a list, so a full scan holds the whole table's rows
  in memory before filtering, and a `DELETE` holds every matching key before deleting.
- **Transactions must fit in memory** (no-steal), and the page cache never evicts anything, so even read-only
  workloads keep every page they touched in memory (about 1 GB for a 1M-row table).
- **No concurrency and no file locking:** one `Database` object at a time per file; opening the same file twice
  can corrupt it.
- **Rows are limited to 256 bytes** and there are no overflow pages; schemas are limited by the same 256 bytes.
- **Only the primary key is indexed:** any `WHERE` on another column is a full scan; so is `pk != v`.
- **Data types:** `INT` and `TEXT` only, no NULLs, case-sensitive names, no `UPDATE` yet.
- **No statement-level rollback:** a statement that fails after changing pages aborts its whole transaction.
- **One order for every B+ Tree node:** internal nodes are capped at 15 keys although 340 would fit, so trees are
  taller than necessary (height 5 for 100,000 rows).
- **Expensive commits:** every commit fsyncs twice, writes each changed page twice (WAL and database), and logs
  whole 4 KB pages even for a one-row change.
- **Recovery trusts only a clean prefix of the WAL:** corruption in the middle of the log loses every later
  transaction, committed or not.
- **Durability is only as strong as `os.fsync`:** on macOS that does not flush the drive's cache.
- **Weak spots in testing:** process-kill tests cannot detect a missing fsync; the crash harness bypasses
  `Database`, the catalog and SQL; `mid_wal_write` never tears the COMMIT record itself.
- **SQL costs about 11 µs per statement** on top of the storage work (9.3), because every statement is
  tokenized, parsed and planned from scratch; there are no prepared statements.
- **Speed:** pure Python is 2.5x to 25x slower than SQLite on the same workloads (section 9.3).
- **Unchecked misuse:** a double free in the pager, reopening a tree with the wrong order, or calling
  `pager.flush()` directly are not detected.

**Future work**, in the order I would do it (the SQL executor, the REPL and `EXPLAIN`, which used to head this
list, are built):
1. **Move the crash harness onto `Database`** so the catalog and root changes are also tested by killing the
   process, and add a way to fire a failpoint on its nth hit, so `mid_wal_write` can tear the COMMIT record.
2. **`UPDATE`**, as a delete plus insert inside one statement.
3. **Separate fan-out for internal nodes** (or a byte-based fill rule), which would cut the tree height roughly in
   half for large tables.
4. **Deferred checkpointing**: keep committed pages in the WAL and copy them to the database file in the
   background or every N commits, so a commit pays one fsync instead of two, like SQLite's WAL mode.
5. **Secondary indexes**: a second B+ Tree mapping (column value, primary key) to nothing, kept up to date in the
   same transaction as the table.
6. **Steal with undo logging, and MVCC** last: the biggest changes, needed only for transactions larger than
   memory and for concurrent readers.

---

## 12. What I learned

**The three bugs that taught me the most** (all in `bug_log.md`):
1. **The crash harness crashed instead of reporting a failure.** To check that the harness could catch anything at
   all, I deliberately broke recovery so that it also replayed uncommitted transactions. The harness then died
   with a `PagerError` traceback instead of printing a violation, because it only caught B+ Tree errors. The
   lesson: a checker has to treat *any* error while reading the result as a failure, and the only way to know a
   test can fail is to make it fail on purpose. The same exercise showed that the `mid_wal_write` failpoint never
   tears the COMMIT record, a gap I would not have found by reading the code.
2. **Python prints `SyntaxError` differently from every other exception.** An uncaught `SQLSyntaxError` printed
   `<no detail available>` with the caret in the wrong place, because Python builds a syntax error's traceback from
   its `msg`, `text`, `offset` (1-based) and `end_offset` fields, not from its message. Subclassing a built-in
   exception means taking on its conventions too.
3. **A test helper silently replaced the function it was testing.** In `test_wal.py`, a helper named `commit` (to
   build an expected COMMIT record) was defined after `from minidb.wal import commit`, so ten tests called the
   helper instead of the real commit protocol. It was caught only because the tests failed with a confusing
   `TypeError`; with slightly different arguments they could have passed while testing nothing.

**A design decision I changed my mind about** (`decisions.md`). I first planned to put crash recovery in the
transaction layer, on top of the pager. While working through the crash table I realised that after a crash in
the middle of a database write, page 0 itself might be stale and the file could be shorter than its header says,
so the pager might refuse to open the very file that recovery has to repair. Recovery therefore moved into
`wal.py` and writes page images straight to the file before the pager is opened, and `open_with_recovery()`
became the only safe way in. The order in which components are opened turned out to be part of the recovery
design.

**What surprised me about how real databases work.**
- How much the no-steal decision simplifies: rollback is "forget the dirty pages", with no undo log at all, and
  the price is that a transaction must fit in memory.
- That logging *whole* page images makes recovery idempotent for free: writing the same 4 KB again changes
  nothing, so a crash during recovery is harmless.
- That `fsync` is a promise with fine print: on macOS, `os.fsync` does not even flush the drive's own cache, and
  SQLite's default makes the same trade.
- That a B+ Tree's root moves. Every split or collapse of the root changes the page id that the catalog has to
  remember, and that update must happen in the same transaction or the table is lost.
- That SQLite's WAL mode is cheaper per commit mainly because it *does less at commit time*: one fsync, and the
  copy into the database file is deferred to a checkpoint.

**How this changed how I think about the SQL I write.**
- A `WHERE` on a column without an index is not a slightly slower query: at 100,000 rows it was about 8,400 times
  slower than a primary-key lookup in my engine, and the gap grows with the table.
- Auto-commit has a price per statement. Inserting rows one statement at a time paid for a full commit (two
  fsyncs) per row; wrapping 1000 rows in one transaction was about 9x faster in MiniDB and about 45x faster in
  SQLite.
- Range queries on the primary key are cheap and do not depend on table size, which is a reason to choose the
  primary key with the most common range queries in mind.
- "COMMIT returned" is the exact moment of durability, and anything a client does before that point can be lost
  without breaking any promise.

---

## Appendix A: Glossary

- **Page:** the fixed-size unit (4096 bytes in MiniDB) in which the database file is read, written and cached.
  Page `n` is at byte `n * 4096`.
- **Fan-out:** the number of children of an internal B+ Tree node. Higher fan-out means a shorter tree and fewer
  page reads per lookup.
- **Leaf split:** what happens when an insert makes a leaf hold too many keys: half of its entries move to a new
  leaf, the two are linked, and the new leaf's first key is copied into the parent as a separator.
- **WAL (write-ahead log):** an append-only file where changes are recorded, and made durable, before they are
  applied to the database file.
- **LSN (log sequence number):** the increasing number of a log record; it orders records, so recovery can replay
  them in the order they were written.
- **fsync:** the system call that forces a file's data from the operating system's cache to the storage device.
  Until it returns, a power failure can lose the data.
- **Torn write:** a write that was only partly completed when a crash happened, leaving a record or page that is
  half new and half old (or half missing). MiniDB detects torn log records with a CRC.
- **Idempotent:** having the same effect whether done once or several times. Redoing full page images is
  idempotent, which is why a crash during recovery is safe.
- **No-steal:** the buffer policy that never writes a page changed by an uncommitted transaction to the database
  file. It makes rollback a matter of discarding dirty pages.
- **Redo:** re-applying the changes of committed transactions from the log during recovery. MiniDB's recovery is
  redo-only.
- **Checkpoint:** the point at which logged changes are copied into the database file so the log can be
  truncated. In MiniDB every commit is effectively a checkpoint; SQLite's WAL mode and PostgreSQL checkpoint less
  often, so a commit only has to make the log durable.

## Appendix B: References

- Course textbook chapters on indexing, transactions and recovery (Korth et al., Database System Concepts)
- SQLite file format and WAL documentation
- TODO (author): add anything else you actually read.
