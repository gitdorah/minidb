"""B+ Tree index over pager page ids.

Responsible for ordered storage of (64-bit signed integer key -> row bytes):
insert, point search, range scan via the leaf chain, and delete. Reads and
writes nodes only through the pager. Knows nothing about SQL or table schemas.

Shape of the tree (order m = maximum number of children of a node):

- Every node is one page and holds at most m - 1 keys.
- Leaves hold (key, value) pairs and are linked left to right by ``next_leaf``
  so a range scan never has to climb back up the tree.
- Internal nodes hold separator keys k0 < k1 < ... and child page ids
  c0, c1, ... with this rule: keys in c0 are < k0, keys in ci are
  >= k(i-1) and < ki, keys in the last child are >= the last separator.
  So a search for key k follows child ``bisect_right(keys, k)``.
- Every leaf is at the same depth. Non-root nodes are kept at least about
  half full; delete restores this by borrowing from or merging with a sibling.

The tree remembers only its root page id. The order is not stored on disk, so
whoever reopens a tree must pass the same order it was created with.
"""

from __future__ import annotations

import struct
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Iterator

from minidb.pager import NO_PAGE, PAGE_SIZE, Pager

I64_MIN = -(2**63)
I64_MAX = 2**63 - 1

# Largest serialized row a leaf may store. There are no overflow pages, so a
# full leaf of maximum-size rows must fit in one page; this limit therefore
# decides DEFAULT_ORDER. 256 bytes leaves room for an INT key plus a few short
# TEXT columns while keeping 15 rows per leaf. See docs/decisions.md.
MAX_ROW_BYTES = 256

LEAF = 0
INTERNAL = 1

# Node page layout. Everything is little-endian.
#   header:   node_type u8 | num_keys u16 | next_leaf u32
#   leaf:     num_keys x (key i64 | value_len u16 | value bytes)
#   internal: num_keys x key i64, then (num_keys + 1) x child page id u32
NODE_HEADER = struct.Struct("<BHI")
LEAF_CELL_HEADER = struct.Struct("<qH")
KEY_SIZE = 8
CHILD_SIZE = 4


class BTreeError(Exception):
    """Base class for B+ Tree errors."""


class DuplicateKeyError(BTreeError):
    """Raised when inserting a key that is already in the tree."""


class KeyNotFoundError(BTreeError):
    """Raised when deleting a key that is not in the tree."""


class RowTooLargeError(BTreeError, ValueError):
    """Raised when a row is larger than MAX_ROW_BYTES.

    Also a ValueError, since it is bad input rather than a broken tree.
    """


class BTreeInvariantError(BTreeError):
    """Raised by check_invariants() when the tree structure is broken.

    A dedicated exception (rather than ``assert``) so the checks still run
    under ``python -O``, which strips assert statements.
    """


@dataclass
class Node:
    """In-memory form of one node page.

    Leaves use ``keys``, ``values`` and ``next_leaf``. Internal nodes use
    ``keys`` and ``children`` (always one more child than keys).
    """

    page_id: int
    is_leaf: bool
    keys: list[int] = field(default_factory=list)
    values: list[bytes] = field(default_factory=list)
    children: list[int] = field(default_factory=list)
    next_leaf: int = NO_PAGE


def leaf_bytes_needed(num_keys: int, value_bytes: int) -> int:
    """Size of a leaf page holding ``num_keys`` values of ``value_bytes`` each."""
    return NODE_HEADER.size + num_keys * (LEAF_CELL_HEADER.size + value_bytes)


def internal_bytes_needed(num_keys: int) -> int:
    """Size of an internal page holding ``num_keys`` keys and one more child."""
    return NODE_HEADER.size + num_keys * KEY_SIZE + (num_keys + 1) * CHILD_SIZE


def largest_order_that_fits() -> int:
    """Largest order whose fullest leaf and internal node both fit in a page.

    Only full nodes (order - 1 keys) are ever written. The temporary
    order-key node that exists just before a split lives only in memory.
    """

    def fits(order: int) -> bool:
        max_keys = order - 1
        return (
            leaf_bytes_needed(max_keys, MAX_ROW_BYTES) <= PAGE_SIZE
            and internal_bytes_needed(max_keys) <= PAGE_SIZE
        )

    order = 3
    while fits(order + 1):
        order += 1
    return order


DEFAULT_ORDER = largest_order_that_fits()  # 16 with 4 KB pages and 256-byte rows


class BTree:
    """A B+ Tree whose nodes are pager pages."""

    # -- construction ------------------------------------------------------

    def __init__(self, pager: Pager, root_page_id: int, order: int = DEFAULT_ORDER) -> None:
        """Open an existing tree rooted at ``root_page_id``."""
        if order < 3:
            # With order 2 a node holds a single key, so an overflowing node
            # (2 keys) cannot be split into two halves that both have a key.
            raise ValueError(f"order must be at least 3, got {order}")
        if order > DEFAULT_ORDER:
            raise ValueError(
                f"order {order} is too large: a full node would not fit in a "
                f"{PAGE_SIZE}-byte page (max {DEFAULT_ORDER})"
            )
        self.pager = pager
        self.root_page_id = root_page_id
        self.order = order
        self.max_keys = order - 1
        # Minimums for non-root nodes. They are chosen so that a split of an
        # overflowing node gives two legal halves, and a merge of an underfull
        # node with a minimal sibling gives one legal node.
        self.min_leaf_keys = (order - 1 + 1) // 2  # ceil((order - 1) / 2)
        self.min_internal_keys = (order + 1) // 2 - 1  # ceil(order / 2) - 1

    @classmethod
    def create(cls, pager: Pager, order: int = DEFAULT_ORDER) -> BTree:
        """Create a new empty tree: a single empty leaf that is also the root."""
        # Build the object first so the order is validated before any page
        # is allocated.
        tree = cls(pager, root_page_id=NO_PAGE, order=order)
        root = Node(page_id=pager.allocate_page(), is_leaf=True)
        tree.write_node(root)
        tree.root_page_id = root.page_id
        return tree

    # -- node encoding -----------------------------------------------------

    def read_node(self, page_id: int) -> Node:
        """Load and decode one node page.

        Public so tests (and check_invariants) can inspect nodes directly.
        """
        data = self.pager.read_page(page_id)
        node_type, num_keys, next_leaf = NODE_HEADER.unpack_from(data, 0)
        offset = NODE_HEADER.size

        if node_type == LEAF:
            node = Node(page_id=page_id, is_leaf=True, next_leaf=next_leaf)
            for _ in range(num_keys):
                key, value_len = LEAF_CELL_HEADER.unpack_from(data, offset)
                offset += LEAF_CELL_HEADER.size
                node.keys.append(key)
                node.values.append(data[offset : offset + value_len])
                offset += value_len
            return node

        if node_type == INTERNAL:
            keys = struct.unpack_from(f"<{num_keys}q", data, offset)
            offset += num_keys * KEY_SIZE
            children = struct.unpack_from(f"<{num_keys + 1}I", data, offset)
            return Node(
                page_id=page_id,
                is_leaf=False,
                keys=list(keys),
                children=list(children),
            )

        raise BTreeInvariantError(f"page {page_id} has unknown node type {node_type}")

    def write_node(self, node: Node) -> None:
        """Encode a node into a page image and hand it to the pager.

        The pager only marks the page dirty; it reaches disk at commit.
        """
        parts = [NODE_HEADER.pack(LEAF if node.is_leaf else INTERNAL, len(node.keys), node.next_leaf)]
        if node.is_leaf:
            for key, value in zip(node.keys, node.values):
                parts.append(LEAF_CELL_HEADER.pack(key, len(value)))
                parts.append(value)
        else:
            parts.append(struct.pack(f"<{len(node.keys)}q", *node.keys))
            parts.append(struct.pack(f"<{len(node.children)}I", *node.children))

        data = b"".join(parts)
        if len(data) > PAGE_SIZE:
            raise ValueError(f"node {node.page_id} needs {len(data)} bytes, page is {PAGE_SIZE}")
        self.pager.write_page(node.page_id, data + bytes(PAGE_SIZE - len(data)))

    # -- navigation --------------------------------------------------------

    def _find_path(self, key: int) -> tuple[list[tuple[Node, int]], Node]:
        """Descend from the root to the leaf where ``key`` belongs.

        Returns the leaf plus the path of (internal node, child index taken).
        Insert and delete need this path because a split or merge in a child
        changes its parent, and the nodes store no parent pointers. (Parent
        pointers would have to be rewritten on every split, touching many
        extra pages.)
        """
        path: list[tuple[Node, int]] = []
        node = self.read_node(self.root_page_id)
        while not node.is_leaf:
            # bisect_right: a key equal to a separator belongs to the right child.
            child_index = bisect_right(node.keys, key)
            path.append((node, child_index))
            node = self.read_node(node.children[child_index])
        return path, node

    def find_leaf(self, key: int) -> Node:
        """Return the leaf that contains ``key`` if it is anywhere in the tree."""
        _, leaf = self._find_path(key)
        return leaf

    def _leftmost_leaf(self) -> Node:
        """Return the first leaf, where a scan with no lower bound starts."""
        node = self.read_node(self.root_page_id)
        while not node.is_leaf:
            node = self.read_node(node.children[0])
        return node

    def height(self) -> int:
        """Number of levels; 1 means the root is a leaf. All leaves share it."""
        levels = 1
        node = self.read_node(self.root_page_id)
        while not node.is_leaf:
            node = self.read_node(node.children[0])
            levels += 1
        return levels

    # -- search ------------------------------------------------------------

    def search(self, key: int) -> bytes | None:
        """Return the value stored for ``key``, or None if it is absent."""
        leaf = self.find_leaf(key)
        i = bisect_left(leaf.keys, key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            return leaf.values[i]
        return None

    def range_scan(
        self,
        low: int | None = None,
        high: int | None = None,
        low_inclusive: bool = True,
        high_inclusive: bool = True,
    ) -> Iterator[tuple[int, bytes]]:
        """Yield (key, value) pairs in key order between the bounds.

        ``None`` means unbounded on that side. The tree is descended once to
        find the starting leaf; after that the scan only follows ``next_leaf``
        pointers, which is why B+ Trees keep all data in a linked leaf level.

        The tree must not be modified while the iterator is in use.
        """
        if low is None:
            leaf = self._leftmost_leaf()
            start = 0
        else:
            leaf = self.find_leaf(low)
            # bisect_left lands on low itself, bisect_right just past it.
            start = bisect_left(leaf.keys, low) if low_inclusive else bisect_right(leaf.keys, low)

        while True:
            for i in range(start, len(leaf.keys)):
                key = leaf.keys[i]
                if high is not None and (key > high or (key == high and not high_inclusive)):
                    return
                yield key, leaf.values[i]
            if leaf.next_leaf == NO_PAGE:
                return
            leaf = self.read_node(leaf.next_leaf)
            start = 0

    # -- insert ------------------------------------------------------------

    def insert(self, key: int, value: bytes) -> None:
        """Insert a new key. Raises DuplicateKeyError if it already exists.

        Steps: find the leaf, put the key in sorted position, and if the leaf
        is now over capacity split it. Each split hands one separator key to
        the parent, which may overflow and split in turn. If the root splits,
        a new root is created above it; this is the only way the tree gets
        taller, which is why all leaves always stay at the same depth.
        """
        self._validate_key(key)
        self._validate_value(value)

        path, leaf = self._find_path(key)
        i = bisect_left(leaf.keys, key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            # Checked before anything is modified, so a rejected insert
            # leaves the tree untouched.
            raise DuplicateKeyError(f"duplicate key {key}: it is already in the tree")

        leaf.keys.insert(i, key)
        leaf.values.insert(i, value)
        if len(leaf.keys) <= self.max_keys:
            self.write_node(leaf)
            return

        separator, right_id = self.split_leaf(leaf)
        self._insert_into_parents(path, separator, right_id)

    def _validate_key(self, key: int) -> None:
        if not I64_MIN <= key <= I64_MAX:
            raise ValueError(f"key {key} does not fit in a signed 64-bit integer")

    def _validate_value(self, value: bytes) -> None:
        if len(value) > MAX_ROW_BYTES:
            raise RowTooLargeError(
                f"row is {len(value)} bytes, the maximum is {MAX_ROW_BYTES} bytes "
                f"(rows must fit in a leaf page; there are no overflow pages)"
            )

    def split_leaf(self, leaf: Node) -> tuple[int, int]:
        """Split an overflowing leaf in two; return (separator, new right page id).

        The upper half moves to a new leaf that is linked in right after the
        old one, so the leaf chain stays in order. The separator is the first
        key of the new right leaf. It is *copied* up, not moved: in a B+ Tree
        every key must stay in a leaf, because leaves are where the values live.
        """
        mid = len(leaf.keys) // 2
        right = Node(
            page_id=self.pager.allocate_page(),
            is_leaf=True,
            keys=leaf.keys[mid:],
            values=leaf.values[mid:],
            next_leaf=leaf.next_leaf,
        )
        leaf.keys = leaf.keys[:mid]
        leaf.values = leaf.values[:mid]
        leaf.next_leaf = right.page_id
        self.write_node(leaf)
        self.write_node(right)
        return right.keys[0], right.page_id

    def split_internal(self, node: Node) -> tuple[int, int]:
        """Split an overflowing internal node; return (separator, new right page id).

        Unlike a leaf split, the middle key is *moved* up, not copied: internal
        keys are only signposts, and the middle key is exactly the boundary
        between the two halves, so neither half needs to keep it.
        """
        mid = len(node.keys) // 2
        separator = node.keys[mid]
        right = Node(
            page_id=self.pager.allocate_page(),
            is_leaf=False,
            keys=node.keys[mid + 1 :],
            children=node.children[mid + 1 :],
        )
        node.keys = node.keys[:mid]
        node.children = node.children[: mid + 1]
        self.write_node(node)
        self.write_node(right)
        return separator, right.page_id

    def _insert_into_parents(
        self, path: list[tuple[Node, int]], separator: int, right_id: int
    ) -> None:
        """Push a split result up the path, splitting parents as needed.

        The new right child sits immediately after the child we descended
        into, so the separator goes at keys[child_index] and the child at
        children[child_index + 1].
        """
        while path:
            parent, child_index = path.pop()
            parent.keys.insert(child_index, separator)
            parent.children.insert(child_index + 1, right_id)
            if len(parent.keys) <= self.max_keys:
                self.write_node(parent)
                return
            separator, right_id = self.split_internal(parent)

        # The root itself split: grow the tree by one level.
        self._grow_root(separator, right_id)

    def _grow_root(self, separator: int, right_id: int) -> None:
        """Make a new root whose two children are the old root and its new sibling."""
        new_root = Node(
            page_id=self.pager.allocate_page(),
            is_leaf=False,
            keys=[separator],
            children=[self.root_page_id, right_id],
        )
        self.write_node(new_root)
        self.root_page_id = new_root.page_id

    # -- delete ------------------------------------------------------------

    def delete(self, key: int) -> None:
        """Remove a key. Raises KeyNotFoundError if it is not in the tree.

        Steps: remove the key from its leaf. If the leaf is now below minimum
        occupancy, fix it with a sibling (borrow one entry, or merge). A merge
        removes one key from the parent, which may then be underfull itself,
        so the fix-up walks up the path. If the root ends up with no keys and
        a single child, that child becomes the root: the only way the tree
        gets shorter, again keeping all leaves at the same depth.

        Separator keys are not updated when the key they equal is deleted.
        That is still correct: the rule is only "left < separator <= right",
        and removing keys from a range never breaks a bound.
        """
        path, leaf = self._find_path(key)
        i = bisect_left(leaf.keys, key)
        if i == len(leaf.keys) or leaf.keys[i] != key:
            raise KeyNotFoundError(f"key {key} not found")

        del leaf.keys[i]
        del leaf.values[i]
        self.write_node(leaf)

        node = leaf
        while path and self._is_underfull(node):
            parent, child_index = path.pop()
            self._fix_underflow(parent, child_index, node)
            node = parent
        self._shrink_root_if_empty()

    def _is_underfull(self, node: Node) -> bool:
        minimum = self.min_leaf_keys if node.is_leaf else self.min_internal_keys
        return len(node.keys) < minimum

    def _can_lend(self, node: Node) -> bool:
        """A sibling can lend one entry only if it stays at or above minimum."""
        minimum = self.min_leaf_keys if node.is_leaf else self.min_internal_keys
        return len(node.keys) > minimum

    def _fix_underflow(self, parent: Node, child_index: int, child: Node) -> None:
        """Bring an underfull child back to minimum occupancy.

        Borrowing is tried first because it changes only three nodes and
        never shrinks the parent. Merging is the fallback when both siblings
        are at minimum; then a merge is guaranteed to fit in one node.
        Only siblings under the same parent are used, because their shared
        separator in the parent is what we have to update.
        """
        left = self.read_node(parent.children[child_index - 1]) if child_index > 0 else None
        has_right = child_index + 1 < len(parent.children)
        right = self.read_node(parent.children[child_index + 1]) if has_right else None

        if left is not None and self._can_lend(left):
            self.borrow_from_left(parent, child_index, left, child)
        elif right is not None and self._can_lend(right):
            self.borrow_from_right(parent, child_index, child, right)
        elif left is not None:
            self.merge(parent, child_index - 1, left, child)
        else:
            assert right is not None  # a non-root child always has a sibling
            self.merge(parent, child_index, child, right)

    def borrow_from_left(self, parent: Node, child_index: int, left: Node, child: Node) -> None:
        """Move one entry from the left sibling into ``child``.

        Leaf: the left sibling's last key moves over and becomes the new
        separator, since it is now the smallest key in ``child``.
        Internal: a rotation. The old separator comes down into ``child``,
        the left sibling's last child moves with it, and the left sibling's
        last key goes up to replace the separator.
        """
        sep_index = child_index - 1
        if child.is_leaf:
            child.keys.insert(0, left.keys.pop())
            child.values.insert(0, left.values.pop())
            parent.keys[sep_index] = child.keys[0]
        else:
            child.keys.insert(0, parent.keys[sep_index])
            child.children.insert(0, left.children.pop())
            parent.keys[sep_index] = left.keys.pop()
        self.write_node(left)
        self.write_node(child)
        self.write_node(parent)

    def borrow_from_right(self, parent: Node, child_index: int, child: Node, right: Node) -> None:
        """Move one entry from the right sibling into ``child`` (mirror of borrow_from_left).

        Leaf: the right sibling's first key moves over, and the separator
        becomes the right sibling's new first key.
        Internal: the separator comes down to the end of ``child`` together
        with the right sibling's first child, and the right sibling's first
        key goes up as the new separator.
        """
        sep_index = child_index
        if child.is_leaf:
            child.keys.append(right.keys.pop(0))
            child.values.append(right.values.pop(0))
            parent.keys[sep_index] = right.keys[0]
        else:
            child.keys.append(parent.keys[sep_index])
            child.children.append(right.children.pop(0))
            parent.keys[sep_index] = right.keys.pop(0)
        self.write_node(right)
        self.write_node(child)
        self.write_node(parent)

    def merge(self, parent: Node, sep_index: int, left: Node, right: Node) -> None:
        """Merge ``right`` into ``left`` and remove their separator from the parent.

        Leaf: entries are concatenated and ``left`` takes over ``right``'s
        next_leaf pointer, unlinking ``right`` from the chain.
        Internal: the separator is pulled down between the two key lists,
        because it is the boundary between left's last child and right's
        first child. (This is the reverse of split_internal moving it up.)
        The emptied right page goes back to the pager's free list.
        """
        if left.is_leaf:
            left.keys.extend(right.keys)
            left.values.extend(right.values)
            left.next_leaf = right.next_leaf
        else:
            left.keys.append(parent.keys[sep_index])
            left.keys.extend(right.keys)
            left.children.extend(right.children)

        del parent.keys[sep_index]
        del parent.children[sep_index + 1]
        self.write_node(left)
        self.write_node(parent)
        self.pager.free_page(right.page_id)

    def _shrink_root_if_empty(self) -> None:
        """If the root is an internal node with no keys, its only child becomes the root."""
        root = self.read_node(self.root_page_id)
        if not root.is_leaf and not root.keys:
            self.root_page_id = root.children[0]
            self.pager.free_page(root.page_id)

    # -- invariants --------------------------------------------------------

    def check_invariants(self) -> None:
        """Verify the whole tree; raise BTreeInvariantError on the first problem.

        Checks: keys strictly sorted in every node; every key inside the range
        its ancestors' separators allow; node occupancy within bounds; correct
        child count; all leaves at the same depth; no page reachable twice;
        and the leaf chain visits exactly the leaves, left to right, with
        keys in increasing order. This walks every page, so it is for tests,
        not for normal operation.
        """
        leaves: list[Node] = []  # collected in left-to-right order
        leaf_depths: set[int] = set()
        self._check_subtree(
            self.root_page_id,
            low=None,
            high=None,
            depth=1,
            is_root=True,
            seen=set(),
            leaves=leaves,
            leaf_depths=leaf_depths,
        )
        _require(len(leaf_depths) == 1, f"leaves at different depths: {sorted(leaf_depths)}")
        self._check_leaf_chain(leaves)

    def _check_subtree(
        self,
        page_id: int,
        low: int | None,
        high: int | None,
        depth: int,
        is_root: bool,
        seen: set[int],
        leaves: list[Node],
        leaf_depths: set[int],
    ) -> None:
        """Check one node and recurse; keys must satisfy low <= key < high."""
        _require(page_id not in seen, f"page {page_id} is reachable more than once")
        seen.add(page_id)
        node = self.read_node(page_id)
        where = f"node {page_id}"

        for a, b in zip(node.keys, node.keys[1:]):
            _require(a < b, f"{where}: keys not strictly sorted ({a} then {b})")
        for key in node.keys:
            _require(low is None or key >= low, f"{where}: key {key} is below its lower bound {low}")
            _require(high is None or key < high, f"{where}: key {key} is not below its upper bound {high}")
        self._check_occupancy(node, is_root)

        if node.is_leaf:
            _require(len(node.values) == len(node.keys), f"{where}: {len(node.keys)} keys but {len(node.values)} values")
            leaves.append(node)
            leaf_depths.add(depth)
            return

        _require(
            len(node.children) == len(node.keys) + 1,
            f"{where}: {len(node.keys)} keys but {len(node.children)} children",
        )
        for i, child_id in enumerate(node.children):
            child_low = node.keys[i - 1] if i > 0 else low
            child_high = node.keys[i] if i < len(node.keys) else high
            self._check_subtree(child_id, child_low, child_high, depth + 1, False, seen, leaves, leaf_depths)

    def _check_occupancy(self, node: Node, is_root: bool) -> None:
        where = f"node {node.page_id}"
        count = len(node.keys)
        _require(count <= self.max_keys, f"{where}: {count} keys exceeds maximum {self.max_keys}")
        if is_root:
            # A root leaf may be empty (empty tree); a root internal node
            # needs at least one key, otherwise it should have been collapsed.
            _require(node.is_leaf or count >= 1, f"{where}: internal root has no keys")
            return
        minimum = self.min_leaf_keys if node.is_leaf else self.min_internal_keys
        _require(count >= minimum, f"{where}: {count} keys is below minimum {minimum}")

    def _check_leaf_chain(self, leaves: list[Node]) -> None:
        """Following next_leaf from the first leaf must visit exactly ``leaves`` in order."""
        expected_ids = [leaf.page_id for leaf in leaves]
        chain_ids: list[int] = []
        page_id = expected_ids[0]
        # Bounded walk, so a cycle in the chain cannot loop forever.
        while page_id != NO_PAGE and len(chain_ids) <= len(expected_ids):
            chain_ids.append(page_id)
            page_id = self.read_node(page_id).next_leaf
        _require(chain_ids == expected_ids, f"leaf chain {chain_ids} != tree order {expected_ids}")

        all_keys = [key for leaf in leaves for key in leaf.keys]
        for a, b in zip(all_keys, all_keys[1:]):
            _require(a < b, f"leaf chain keys not increasing ({a} then {b})")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BTreeInvariantError(message)
