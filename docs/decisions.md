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
