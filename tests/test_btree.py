"""Tests for minidb.btree (insert, search, range scan, delete, invariants).

Most tests use a tiny order (3 or 4) so that a few dozen keys already force
many leaf splits, internal splits, merges and root changes. With the default
order a 4 KB page holds so many keys that small tests would never leave the
root leaf, and the interesting code paths would go untested.

Terminology used in these tests (the implementation must match it):
- ``order`` is the maximum number of children of an internal node, so every
  node holds at most ``order - 1`` keys.
- An internal node with keys ``k0 < k1 < ...`` and children ``c0, c1, ...``
  satisfies: every key in ``c0`` is ``< k0``, every key in ``ci`` is
  ``>= k(i-1)`` and ``< ki``, and every key in the last child is ``>=`` the
  last separator.
- Page id 0 is the header page, so ``next_leaf == 0`` means "no next leaf".
"""

from __future__ import annotations

import random
import struct
from pathlib import Path
from typing import Callable

import pytest

from minidb.btree import (
    DEFAULT_ORDER,
    MAX_ROW_BYTES,
    BTree,
    BTreeInvariantError,
    DuplicateKeyError,
    KeyNotFoundError,
    RowTooLargeError,
)
from minidb.pager import PAGE_SIZE, Pager

I64_MIN = -(2**63)
I64_MAX = 2**63 - 1


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def pager(tmp_path: Path):
    """A fresh pager over an empty database file, closed after the test."""
    p = Pager(tmp_path / "btree_test.db")
    yield p
    p.close()


@pytest.fixture
def make_tree(pager: Pager) -> Callable[..., BTree]:
    """Factory so each test picks its own order. Default 4 forces frequent splits."""

    def _make(order: int = 4) -> BTree:
        return BTree.create(pager, order=order)

    return _make


def value_for(key: int) -> bytes:
    """Deterministic value per key so tests can check the right value came back."""
    return f"row-{key}".encode()


def insert_all(tree: BTree, keys: list[int]) -> None:
    for key in keys:
        tree.insert(key, value_for(key))


def scanned_keys(tree: BTree, **bounds) -> list[int]:
    return [key for key, _ in tree.range_scan(**bounds)]


def leftmost_leaf_id(tree: BTree) -> int:
    """Walk down the first child pointers to reach the first leaf."""
    node = tree.read_node(tree.root_page_id)
    while not node.is_leaf:
        node = tree.read_node(node.children[0])
    return node.page_id


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_order", [-1, 0, 1, 2])
def test_order_below_three_is_rejected(pager: Pager, bad_order: int) -> None:
    # With order 2 a node holds 1 key, so a split cannot produce two valid halves.
    with pytest.raises(ValueError):
        BTree.create(pager, order=bad_order)


# ---------------------------------------------------------------------------
# Empty tree and single key
# ---------------------------------------------------------------------------


def test_empty_tree(make_tree) -> None:
    tree = make_tree()
    assert tree.search(42) is None
    assert list(tree.range_scan()) == []
    assert list(tree.range_scan(low=0, high=100)) == []
    assert tree.height() == 1  # just a root leaf
    tree.check_invariants()


def test_single_key(make_tree) -> None:
    tree = make_tree()
    tree.insert(7, b"seven")
    assert tree.search(7) == b"seven"
    assert tree.search(6) is None
    assert tree.search(8) is None
    assert list(tree.range_scan()) == [(7, b"seven")]
    assert tree.height() == 1
    tree.check_invariants()


def test_delete_only_key_leaves_empty_tree(make_tree) -> None:
    tree = make_tree()
    tree.insert(7, b"seven")
    tree.delete(7)
    assert tree.search(7) is None
    assert list(tree.range_scan()) == []
    assert tree.height() == 1
    tree.check_invariants()


def test_empty_value_is_allowed(make_tree) -> None:
    tree = make_tree()
    tree.insert(1, b"")
    assert tree.search(1) == b""


# ---------------------------------------------------------------------------
# Key boundaries
# ---------------------------------------------------------------------------


def test_extreme_i64_keys(make_tree) -> None:
    tree = make_tree()
    insert_all(tree, [I64_MAX, 0, I64_MIN, -1, 1])
    assert scanned_keys(tree) == [I64_MIN, -1, 0, 1, I64_MAX]
    assert tree.search(I64_MIN) == value_for(I64_MIN)
    assert tree.search(I64_MAX) == value_for(I64_MAX)
    tree.check_invariants()


@pytest.mark.parametrize("bad_key", [I64_MAX + 1, I64_MIN - 1])
def test_key_outside_i64_is_rejected(make_tree, bad_key: int) -> None:
    tree = make_tree()
    with pytest.raises(ValueError):
        tree.insert(bad_key, b"x")
    assert list(tree.range_scan()) == []


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------


def test_duplicate_key_rejected_in_root_leaf(make_tree) -> None:
    tree = make_tree()
    tree.insert(42, b"original")
    with pytest.raises(DuplicateKeyError, match="42"):
        tree.insert(42, b"replacement")
    assert tree.search(42) == b"original"  # old value untouched
    assert scanned_keys(tree) == [42]
    tree.check_invariants()


def test_duplicate_key_rejected_after_splits(make_tree) -> None:
    """The duplicate check must work deep in the tree, not just in a root leaf."""
    tree = make_tree(order=3)
    insert_all(tree, list(range(100)))
    assert tree.height() >= 3
    for key in (0, 50, 99):
        with pytest.raises(DuplicateKeyError, match=str(key)):
            tree.insert(key, b"dup")
        assert tree.search(key) == value_for(key)
    assert scanned_keys(tree) == list(range(100))
    tree.check_invariants()


def test_reinsert_after_delete_is_allowed(make_tree) -> None:
    tree = make_tree()
    insert_all(tree, list(range(20)))
    tree.delete(10)
    tree.insert(10, b"new")
    assert tree.search(10) == b"new"
    tree.check_invariants()


# ---------------------------------------------------------------------------
# Insert orders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", [3, 4])
def test_insert_ascending(make_tree, order: int) -> None:
    # Ascending inserts always split the rightmost leaf, a classic edge case.
    tree = make_tree(order)
    keys = list(range(200))
    for key in keys:
        tree.insert(key, value_for(key))
        tree.check_invariants()
    assert scanned_keys(tree) == keys
    assert tree.height() > 2


@pytest.mark.parametrize("order", [3, 4])
def test_insert_descending(make_tree, order: int) -> None:
    # Descending inserts always split the leftmost leaf.
    tree = make_tree(order)
    keys = list(range(199, -1, -1))
    for key in keys:
        tree.insert(key, value_for(key))
        tree.check_invariants()
    assert scanned_keys(tree) == sorted(keys)
    assert tree.height() > 2


@pytest.mark.parametrize("order", [3, 4, 5])
def test_insert_random_order(make_tree, order: int) -> None:
    tree = make_tree(order)
    keys = list(range(-300, 300))
    random.Random(order).shuffle(keys)
    for key in keys:
        tree.insert(key, value_for(key))
        tree.check_invariants()
    assert scanned_keys(tree) == sorted(keys)
    for key in keys:
        assert tree.search(key) == value_for(key)


def test_height_grows_logarithmically(make_tree) -> None:
    """Sanity check that splits push keys up rather than making a long chain."""
    tree = make_tree(order=4)
    insert_all(tree, list(range(1000)))
    # Every non-root node has at least 2 children, so height <= log2(1000) + 1.
    assert 3 <= tree.height() <= 11


# ---------------------------------------------------------------------------
# Point search
# ---------------------------------------------------------------------------


def test_search_hit_and_miss(make_tree) -> None:
    tree = make_tree()
    evens = list(range(0, 100, 2))
    insert_all(tree, evens)
    for key in evens:
        assert tree.search(key) == value_for(key)
    for key in range(1, 100, 2):
        assert tree.search(key) is None
    # Misses outside the stored range on both sides.
    assert tree.search(-1) is None
    assert tree.search(100) is None
    assert tree.search(I64_MIN) is None
    assert tree.search(I64_MAX) is None


# ---------------------------------------------------------------------------
# Range scan
# ---------------------------------------------------------------------------


@pytest.fixture
def even_tree(make_tree) -> BTree:
    """Keys 0, 2, ..., 98 with order 4: many leaves, so ranges cross leaf boundaries."""
    tree = make_tree(order=4)
    insert_all(tree, list(range(0, 100, 2)))
    return tree


def evens_between(lo: int, hi: int) -> list[int]:
    """Even numbers in the closed interval [lo, hi]."""
    return [k for k in range(0, 100, 2) if lo <= k <= hi]


def test_range_scan_full(even_tree: BTree) -> None:
    assert list(even_tree.range_scan()) == [(k, value_for(k)) for k in range(0, 100, 2)]


@pytest.mark.parametrize(
    ("low_inclusive", "high_inclusive", "expected"),
    [
        (True, True, evens_between(10, 30)),
        (False, False, evens_between(12, 28)),
        (True, False, evens_between(10, 28)),
        (False, True, evens_between(12, 30)),
    ],
)
def test_range_scan_bound_inclusivity(
    even_tree: BTree, low_inclusive: bool, high_inclusive: bool, expected: list[int]
) -> None:
    got = scanned_keys(
        even_tree,
        low=10,
        high=30,
        low_inclusive=low_inclusive,
        high_inclusive=high_inclusive,
    )
    assert got == expected


@pytest.mark.parametrize("low_inclusive", [True, False])
@pytest.mark.parametrize("high_inclusive", [True, False])
def test_range_scan_bounds_not_in_tree(
    even_tree: BTree, low_inclusive: bool, high_inclusive: bool
) -> None:
    # 11 and 29 are absent, so inclusivity must not change the result.
    got = scanned_keys(
        even_tree,
        low=11,
        high=29,
        low_inclusive=low_inclusive,
        high_inclusive=high_inclusive,
    )
    assert got == evens_between(12, 28)


def test_range_scan_open_ended(even_tree: BTree) -> None:
    assert scanned_keys(even_tree, low=90) == [90, 92, 94, 96, 98]
    assert scanned_keys(even_tree, low=90, low_inclusive=False) == [92, 94, 96, 98]
    assert scanned_keys(even_tree, high=6) == [0, 2, 4, 6]
    assert scanned_keys(even_tree, high=6, high_inclusive=False) == [0, 2, 4]


def test_range_scan_single_point(even_tree: BTree) -> None:
    assert scanned_keys(even_tree, low=40, high=40) == [40]
    assert scanned_keys(even_tree, low=40, high=40, low_inclusive=False) == []
    assert scanned_keys(even_tree, low=40, high=40, high_inclusive=False) == []
    assert scanned_keys(even_tree, low=41, high=41) == []


def test_range_scan_empty_results(even_tree: BTree) -> None:
    assert scanned_keys(even_tree, low=30, high=10) == []  # low > high
    assert scanned_keys(even_tree, low=200, high=300) == []  # entirely above
    assert scanned_keys(even_tree, low=-50, high=-1) == []  # entirely below
    assert scanned_keys(even_tree, low=98, low_inclusive=False) == []
    assert scanned_keys(even_tree, high=0, high_inclusive=False) == []


def test_range_scan_extreme_bounds(even_tree: BTree) -> None:
    assert scanned_keys(even_tree, low=I64_MIN, high=I64_MAX) == list(range(0, 100, 2))


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_delete_existing_keys(make_tree) -> None:
    tree = make_tree()
    insert_all(tree, list(range(50)))
    for key in (0, 25, 49):  # first, middle, last
        tree.delete(key)
        assert tree.search(key) is None
        tree.check_invariants()
    assert scanned_keys(tree) == [k for k in range(50) if k not in (0, 25, 49)]


def test_delete_missing_key_on_empty_tree(make_tree) -> None:
    tree = make_tree()
    with pytest.raises(KeyNotFoundError, match="5"):
        tree.delete(5)
    tree.check_invariants()


def test_delete_missing_key_leaves_tree_unchanged(make_tree) -> None:
    tree = make_tree()
    insert_all(tree, list(range(0, 60, 2)))
    before = list(tree.range_scan())
    for missing in (-1, 1, 31, 59, 1000):
        with pytest.raises(KeyNotFoundError, match=str(missing)):
            tree.delete(missing)
    assert list(tree.range_scan()) == before
    tree.check_invariants()


def test_delete_same_key_twice(make_tree) -> None:
    tree = make_tree()
    insert_all(tree, list(range(10)))
    tree.delete(4)
    with pytest.raises(KeyNotFoundError):
        tree.delete(4)


@pytest.mark.parametrize("order", [3, 4, 5])
@pytest.mark.parametrize("pattern", ["ascending", "descending", "random"])
def test_delete_everything_shrinks_tree(make_tree, order: int, pattern: str) -> None:
    """Deleting every key forces borrows, merges and root collapses at all levels."""
    tree = make_tree(order)
    keys = list(range(150))
    insert_all(tree, keys)
    assert tree.height() > 2

    if pattern == "descending":
        keys.reverse()
    elif pattern == "random":
        random.Random(order).shuffle(keys)

    remaining = set(keys)
    for key in keys:
        tree.delete(key)
        remaining.remove(key)
        tree.check_invariants()
        assert tree.search(key) is None
    assert remaining == set()
    assert list(tree.range_scan()) == []
    assert tree.height() == 1

    # The emptied tree must still be fully usable.
    insert_all(tree, [3, 1, 2])
    assert scanned_keys(tree) == [1, 2, 3]
    tree.check_invariants()


# ---------------------------------------------------------------------------
# check_invariants() must actually catch broken trees
# ---------------------------------------------------------------------------
#
# Without these, a check_invariants() that does nothing would pass every other
# test. Each test corrupts exactly one property through the low level node API
# (read_node / write_node) and expects the check to notice.


@pytest.fixture
def deep_tree(make_tree) -> BTree:
    tree = make_tree(order=4)
    insert_all(tree, list(range(40)))
    assert tree.height() >= 3
    tree.check_invariants()
    return tree


def test_invariants_detect_unsorted_leaf(deep_tree: BTree) -> None:
    leaf = deep_tree.read_node(leftmost_leaf_id(deep_tree))
    assert len(leaf.keys) >= 2
    leaf.keys[0], leaf.keys[1] = leaf.keys[1], leaf.keys[0]
    deep_tree.write_node(leaf)
    with pytest.raises(BTreeInvariantError):
        deep_tree.check_invariants()


def test_invariants_detect_wrong_separator(deep_tree: BTree) -> None:
    root = deep_tree.read_node(deep_tree.root_page_id)
    # Lowering the first separator to the smallest key keeps root keys sorted,
    # but key 0 now sits in the left subtree although it is not < separator.
    root.keys[0] = 0
    deep_tree.write_node(root)
    with pytest.raises(BTreeInvariantError):
        deep_tree.check_invariants()


def test_invariants_detect_broken_leaf_chain(deep_tree: BTree) -> None:
    leaf = deep_tree.read_node(leftmost_leaf_id(deep_tree))
    leaf.next_leaf = 0  # cut the chain after the first leaf
    deep_tree.write_node(leaf)
    with pytest.raises(BTreeInvariantError):
        deep_tree.check_invariants()


def test_invariants_detect_underfull_node(deep_tree: BTree) -> None:
    leaf = deep_tree.read_node(leftmost_leaf_id(deep_tree))
    # Removing keys from a leaf keeps it sorted and inside its separator range,
    # so the only thing broken is minimum occupancy.
    leaf.keys = []
    leaf.values = []
    deep_tree.write_node(leaf)
    with pytest.raises(BTreeInvariantError):
        deep_tree.check_invariants()


def test_invariants_detect_overfull_node(deep_tree: BTree) -> None:
    leaf = deep_tree.read_node(leftmost_leaf_id(deep_tree))
    # Pad the leaf beyond order - 1 keys with values smaller than its first key,
    # staying within the left subtree's range so only occupancy is broken.
    first = leaf.keys[0]
    extra = list(range(first - 10, first))
    leaf.keys = extra + leaf.keys
    leaf.values = [value_for(k) for k in extra] + leaf.values
    deep_tree.write_node(leaf)
    with pytest.raises(BTreeInvariantError):
        deep_tree.check_invariants()


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_reopen_after_close(tmp_path: Path) -> None:
    """A tree written to disk and reopened from its root page id is identical.

    The B+ Tree stores nothing outside its pages, so the root page id (which
    the catalog will persist) and the order are all that is needed to reopen it.
    """
    path = tmp_path / "reopen.db"
    pager = Pager(path)
    tree = BTree.create(pager, order=4)
    keys = list(range(100))
    random.Random(7).shuffle(keys)
    insert_all(tree, keys)
    for key in range(0, 100, 3):
        tree.delete(key)
    expected = list(tree.range_scan())
    root = tree.root_page_id
    pager.flush()
    pager.close()

    reopened_pager = Pager(path)
    try:
        reopened = BTree(reopened_pager, root_page_id=root, order=4)
        assert list(reopened.range_scan()) == expected
        reopened.check_invariants()
        assert reopened.search(1) == value_for(1)
        assert reopened.search(3) is None
    finally:
        reopened_pager.close()


@pytest.mark.parametrize("order", [4, DEFAULT_ORDER])
def test_10000_keys_survive_flush_close_reopen(tmp_path: Path, order: int) -> None:
    """Build a large tree, flush, close, reopen with a fresh pager, check every key.

    The reopened tree shares no Python objects with the original: everything
    it knows comes from the page bytes on disk and the root page id.
    """
    path = tmp_path / "big.db"
    keys = list(range(10_000))
    random.Random(42).shuffle(keys)

    pager = Pager(path)
    tree = BTree.create(pager, order=order)
    insert_all(tree, keys)
    tree.check_invariants()
    root, height = tree.root_page_id, tree.height()
    pager.flush()
    pager.close()

    reopened_pager = Pager(path)
    try:
        reopened = BTree(reopened_pager, root_page_id=root, order=order)
        reopened.check_invariants()
        assert reopened.height() == height
        for key in range(10_000):
            assert reopened.search(key) == value_for(key), key
        assert reopened.search(10_000) is None
        assert scanned_keys(reopened) == list(range(10_000))
    finally:
        reopened_pager.close()


# ---------------------------------------------------------------------------
# Row size limit
# ---------------------------------------------------------------------------


def test_row_of_exactly_max_bytes_is_accepted(make_tree) -> None:
    tree = make_tree()
    row = b"x" * MAX_ROW_BYTES
    tree.insert(1, row)
    assert tree.search(1) == row


@pytest.mark.parametrize("size", [MAX_ROW_BYTES + 1, PAGE_SIZE, 10 * PAGE_SIZE])
def test_row_over_max_bytes_is_rejected_clearly(make_tree, size: int) -> None:
    tree = make_tree()
    with pytest.raises(RowTooLargeError, match=f"{size} bytes.*{MAX_ROW_BYTES}"):
        tree.insert(1, b"x" * size)
    assert tree.search(1) is None
    tree.check_invariants()


def test_row_too_large_is_a_value_error(make_tree) -> None:
    # Callers that only care about "bad input" can catch ValueError.
    with pytest.raises(ValueError):
        make_tree().insert(1, b"x" * (MAX_ROW_BYTES + 1))


def test_default_order_holds_max_size_rows_on_disk(tmp_path: Path) -> None:
    """Worst case for page space: every row is MAX_ROW_BYTES at the default order.

    Every leaf is at most full, so if any full leaf did not fit in 4096
    bytes write_node would raise. Then check the rows survive a reopen.
    """
    path = tmp_path / "wide.db"
    pager = Pager(path)
    tree = BTree.create(pager)
    rows = {k: bytes([k % 256]) * MAX_ROW_BYTES for k in range(500)}
    for key, row in rows.items():
        tree.insert(key, row)
    root = tree.root_page_id
    pager.flush()
    pager.close()

    reopened_pager = Pager(path)
    try:
        reopened = BTree(reopened_pager, root_page_id=root)
        reopened.check_invariants()
        assert list(reopened.range_scan()) == sorted(rows.items())
    finally:
        reopened_pager.close()


# ---------------------------------------------------------------------------
# On-page layout (docs/design.md 4.3), checked from raw page bytes
# ---------------------------------------------------------------------------
#
# These decode pages with struct directly instead of using read_node(), so
# they pin the documented byte layout, not just "encode and decode agree".


def test_leaf_page_layout(make_tree, pager: Pager) -> None:
    tree = make_tree(order=4)
    tree.insert(5, b"ab")
    tree.insert(-1, b"")
    raw = pager.read_page(tree.root_page_id)

    node_type, num_keys, next_leaf = struct.unpack_from("<BHI", raw, 0)
    assert (node_type, num_keys, next_leaf) == (0, 2, 0)
    # Cells: key i64 | value_len u16 | value bytes, in key order.
    assert struct.unpack_from("<qH", raw, 7) == (-1, 0)
    assert struct.unpack_from("<qH", raw, 17) == (5, 2)
    assert raw[27:29] == b"ab"
    assert raw[29:] == bytes(PAGE_SIZE - 29)  # rest zero-filled


def test_internal_page_layout(make_tree, pager: Pager) -> None:
    tree = make_tree(order=4)
    insert_all(tree, [10, 20, 30, 40])  # 4 keys > 3: one leaf split
    raw = pager.read_page(tree.root_page_id)

    node_type, num_keys, next_leaf = struct.unpack_from("<BHI", raw, 0)
    assert (node_type, num_keys, next_leaf) == (1, 1, 0)
    (separator,) = struct.unpack_from("<q", raw, 7)
    left_id, right_id = struct.unpack_from("<2I", raw, 15)
    assert separator == 30  # first key of the right leaf, copied up
    assert raw[23:] == bytes(PAGE_SIZE - 23)

    left = pager.read_page(left_id)
    right = pager.read_page(right_id)
    # Left leaf: keys 10, 20 and next_leaf points at the right leaf.
    assert struct.unpack_from("<BHI", left, 0) == (0, 2, right_id)
    assert struct.unpack_from("<BHI", right, 0) == (0, 2, 0)
    assert struct.unpack_from("<q", right, 7) == (30,)


# ---------------------------------------------------------------------------
# Randomized differential test against a dict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", [3, 4])
def test_randomized_against_dict(make_tree, order: int) -> None:
    """10,000 seeded random operations, cross-checked against a plain dict.

    Keys come from a small range (-500..499) so duplicates, misses and
    deletes of absent keys happen constantly. With 50% inserts and 30%
    deletes the tree settles around ~600 keys, deep enough at order 3/4 to
    exercise splits and merges at every level. The seed makes any failure
    reproducible: rerun and it fails at the same step.
    """
    rng = random.Random(20261013 + order)
    tree = make_tree(order)
    model: dict[int, bytes] = {}

    for step in range(10_000):
        key = rng.randrange(-500, 500)
        roll = rng.random()

        if roll < 0.5:
            value = f"{key}@{step}".encode()
            if key in model:
                with pytest.raises(DuplicateKeyError):
                    tree.insert(key, value)
            else:
                tree.insert(key, value)
                model[key] = value
        elif roll < 0.8:
            if key in model:
                tree.delete(key)
                del model[key]
            else:
                with pytest.raises(KeyNotFoundError):
                    tree.delete(key)
        else:
            assert tree.search(key) == model.get(key), f"step {step}, key {key}"

        if step % 100 == 0:
            tree.check_invariants()
            assert list(tree.range_scan()) == sorted(model.items()), f"step {step}"
            lo, hi = sorted((rng.randrange(-520, 520), rng.randrange(-520, 520)))
            expected = [(k, v) for k, v in sorted(model.items()) if lo <= k <= hi]
            assert list(tree.range_scan(low=lo, high=hi)) == expected, f"step {step}"

    tree.check_invariants()
    assert list(tree.range_scan()) == sorted(model.items())
    assert len(model) > 100  # the test really built a non-trivial tree
