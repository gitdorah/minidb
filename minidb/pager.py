"""Pager: fixed-size 4096-byte page I/O for the single database file.

Responsible for reading and writing pages by page id, the in-memory page cache,
the dirty-page set, page allocation, and the header page (page 0). Follows a
no-steal policy: dirty pages are never written to the database file before
commit. Knows nothing about B+ Trees, rows, or SQL.

Status: MINIMAL VERSION. Written only so the B+ Tree could be built and tested.
It has not had its own test-first pass yet (tests/test_pager.py is still
empty), and it does not talk to the WAL. Treat it as provisional.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

PAGE_SIZE = 4096
MAGIC = b"MINIDB01"

# Page 0 layout: magic, page_size, num_pages, catalog_root, free_list_head.
HEADER = struct.Struct("<8sIIII")

# A free page stores the id of the next free page in its first 4 bytes,
# so the free list costs no extra space: it lives inside the free pages.
FREE_NEXT = struct.Struct("<I")

# Page 0 is always the header, so 0 can never be a real data page and is
# safe to use as "no page" in pointers (free list, next_leaf, ...).
NO_PAGE = 0


class PagerError(Exception):
    """Raised for invalid page ids, bad page sizes, or a corrupt file header."""


class Pager:
    """Page cache over one database file.

    Pages are loaded lazily into ``_cache``. Every modified page is recorded in
    ``_dirty`` and stays only in memory until ``flush()``. ``close()`` without
    ``flush()`` discards those changes, which is exactly what ROLLBACK needs.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._cache: dict[int, bytearray] = {}
        self._dirty: set[int] = set()

        is_new = not self.path.exists() or self.path.stat().st_size == 0
        self._file = open(self.path, "r+b" if self.path.exists() else "w+b")

        if is_new:
            self._num_pages = 1
            self._catalog_root = NO_PAGE
            self._free_list_head = NO_PAGE
            self._store_header()
        else:
            self._load_header()

    # -- header ------------------------------------------------------------

    @property
    def num_pages(self) -> int:
        return self._num_pages

    def _load_header(self) -> None:
        """Read page 0 from disk and check this really is a MiniDB file."""
        self._file.seek(0)
        raw = self._file.read(PAGE_SIZE)
        if len(raw) != PAGE_SIZE:
            raise PagerError("database file is shorter than one page")
        magic, page_size, num_pages, catalog_root, free_head = HEADER.unpack_from(raw)
        if magic != MAGIC:
            raise PagerError(f"not a MiniDB file (magic {magic!r})")
        if page_size != PAGE_SIZE:
            raise PagerError(f"page size {page_size} != {PAGE_SIZE}")
        self._num_pages = num_pages
        self._catalog_root = catalog_root
        self._free_list_head = free_head
        self._cache[0] = bytearray(raw)

    def _store_header(self) -> None:
        """Re-encode the header fields into page 0 and mark it dirty.

        Called whenever a header field changes, so page 0 is written in the
        same flush as the pages whose allocation changed it.
        """
        page = bytearray(PAGE_SIZE)
        HEADER.pack_into(
            page,
            0,
            MAGIC,
            PAGE_SIZE,
            self._num_pages,
            self._catalog_root,
            self._free_list_head,
        )
        self._cache[0] = page
        self._dirty.add(0)

    # -- page access -------------------------------------------------------

    def _check_page_id(self, page_id: int) -> None:
        if not 0 <= page_id < self._num_pages:
            raise PagerError(f"page id {page_id} out of range (0..{self._num_pages - 1})")

    def read_page(self, page_id: int) -> bytes:
        """Return a copy of the page, from cache if loaded, else from disk.

        A copy is returned so callers cannot change a cached page without
        going through write_page(), which is what marks it dirty.
        """
        self._check_page_id(page_id)
        if page_id not in self._cache:
            self._file.seek(page_id * PAGE_SIZE)
            raw = self._file.read(PAGE_SIZE)
            if len(raw) != PAGE_SIZE:
                raise PagerError(f"page {page_id} is missing or truncated on disk")
            self._cache[page_id] = bytearray(raw)
        return bytes(self._cache[page_id])

    def write_page(self, page_id: int, data: bytes) -> None:
        """Replace a page in the cache and mark it dirty (no disk I/O yet)."""
        self._check_page_id(page_id)
        if len(data) != PAGE_SIZE:
            raise PagerError(f"page data must be {PAGE_SIZE} bytes, got {len(data)}")
        self._cache[page_id] = bytearray(data)
        self._dirty.add(page_id)

    def allocate_page(self) -> int:
        """Return the id of a zero-filled page, reusing a freed page if possible."""
        if self._free_list_head != NO_PAGE:
            page_id = self._free_list_head
            (self._free_list_head,) = FREE_NEXT.unpack_from(self.read_page(page_id))
        else:
            page_id = self._num_pages
            self._num_pages += 1
        self.write_page(page_id, bytes(PAGE_SIZE))
        self._store_header()
        return page_id

    def free_page(self, page_id: int) -> None:
        """Push a page onto the free list so allocate_page() can reuse it.

        Limitation: freeing the same page twice is not detected and would
        corrupt the free list.
        """
        if page_id == NO_PAGE:
            raise PagerError("cannot free the header page")
        page = bytearray(PAGE_SIZE)
        FREE_NEXT.pack_into(page, 0, self._free_list_head)
        self.write_page(page_id, bytes(page))
        self._free_list_head = page_id
        self._store_header()

    # -- persistence -------------------------------------------------------

    def flush(self) -> None:
        """Write every dirty page to the database file and fsync it.

        In the full design the transaction layer calls this only after the
        WAL has been fsynced. For now nothing enforces that ordering.
        """
        for page_id in sorted(self._dirty):
            self._file.seek(page_id * PAGE_SIZE)
            self._file.write(self._cache[page_id])
        self._file.flush()
        os.fsync(self._file.fileno())
        self._dirty.clear()

    def close(self) -> None:
        """Close the file. Unflushed dirty pages are discarded (no-steal)."""
        if not self._file.closed:
            self._file.close()
        self._cache.clear()
        self._dirty.clear()
