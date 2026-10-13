"""Pager: fixed-size 4096-byte page I/O for the single database file.

Responsible for reading and writing pages by page id, the in-memory page cache,
the dirty-page set, page allocation, and the header page (page 0). Follows a
no-steal policy: dirty pages are never written to the database file before
commit. Knows nothing about B+ Trees, rows, or SQL.

File layout: page n lives at byte offset n * PAGE_SIZE. Page 0 is the header:

    offset  size  field
    0       8     magic           b"MINIDB01"
    8       4     page_size       u32, always 4096
    12      4     num_pages       u32, total pages including page 0
    16      4     catalog_root    u32, root page of the catalog (0 = none yet)
    20      4     free_list_head  u32, first free page (0 = none)
    24      ...   reserved, zero

No-steal in practice: write_page(), allocate_page(), free_page() and setting
catalog_root only change the in-memory cache and add page ids to the dirty
set. The file is changed by flush() and nothing else. close() without flush()
therefore discards every change since the last flush, which is what will make
ROLLBACK trivial: forget the dirty pages.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

from minidb.failpoints import failpoint

PAGE_SIZE = 4096
MAGIC = b"MINIDB01"

HEADER = struct.Struct("<8sIIII")  # magic, page_size, num_pages, catalog_root, free_list_head

# A free page stores the id of the next free page in its first 4 bytes, so the
# free list costs no extra space: it is threaded through the free pages.
FREE_NEXT = struct.Struct("<I")

# Page 0 is always the header, so 0 can never be a data page and is safe to
# use as "no page" in every pointer (free list, catalog root, next_leaf, ...).
NO_PAGE = 0
HEADER_PAGE_ID = 0


class PagerError(Exception):
    """Invalid page id or size, a corrupt or foreign file, or use after close."""


class Pager:
    """Page cache over one database file.

    ``_cache`` maps page id -> page bytes for every page loaded or written.
    ``_dirty`` holds the ids of pages changed since the last flush(). The
    cache is unbounded: under no-steal a dirty page cannot be evicted anyway,
    and clean-page eviction is not needed at this project's data sizes.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """Open an existing database file, or create a new one.

        A missing or zero-length file is a new database. Creating it writes
        nothing: the header page is built in memory and marked dirty, so it
        reaches the file at the first flush() like any other change.
        """
        self.path = Path(path)
        self._cache: dict[int, bytes] = {}
        self._dirty: set[int] = set()
        self._write_count = 0
        # Header fields as of the last flush (or as loaded from the file);
        # None while the header has never been written. discard_changes()
        # restores them.
        self._flushed_header: tuple[int, int, int] | None = None

        is_new = not self.path.exists() or self.path.stat().st_size == 0
        self._file = open(self.path, "r+b" if self.path.exists() else "w+b")

        if is_new:
            self._num_pages = 1
            self._catalog_root = NO_PAGE
            self._free_list_head = NO_PAGE
            self._store_header()
            return

        try:
            self._load_header()
        except PagerError:
            # Do not leak the file handle when the file is rejected.
            self._file.close()
            raise

    # -- header ------------------------------------------------------------

    @property
    def num_pages(self) -> int:
        """Total pages in the database, including the header page."""
        return self._num_pages

    @property
    def catalog_root(self) -> int:
        """Root page id of the catalog's B+ Tree (NO_PAGE until the catalog sets it)."""
        return self._catalog_root

    @catalog_root.setter
    def catalog_root(self, page_id: int) -> None:
        if page_id != NO_PAGE:
            self._check_data_page_id(page_id)
        self._catalog_root = page_id
        self._store_header()

    def _load_header(self) -> None:
        """Read page 0 and check that this really is a MiniDB file.

        The checks run before anything else so that a foreign file is
        rejected with a clear message instead of being misread as pages.
        Opening never writes, so a rejected file is left untouched.
        """
        self._file.seek(0)
        raw = self._file.read(PAGE_SIZE)
        if len(raw) < PAGE_SIZE:
            raise PagerError(
                f"{self.path} is not a MiniDB database: it is {len(raw)} bytes, "
                f"shorter than one {PAGE_SIZE}-byte header page"
            )
        magic, page_size, num_pages, catalog_root, free_head = HEADER.unpack_from(raw)
        if magic != MAGIC:
            raise PagerError(
                f"{self.path} is not a MiniDB database: expected magic {MAGIC!r}, found {magic!r}"
            )
        if page_size != PAGE_SIZE:
            raise PagerError(f"{self.path}: page size is {page_size}, this build uses {PAGE_SIZE}")
        if num_pages < 1:
            raise PagerError(f"{self.path}: header says num_pages={num_pages}, must be at least 1")

        self._num_pages = num_pages
        self._catalog_root = catalog_root
        self._free_list_head = free_head
        self._flushed_header = (num_pages, catalog_root, free_head)
        self._cache[HEADER_PAGE_ID] = raw

    def _store_header(self) -> None:
        """Re-encode the header fields into page 0 in the cache and mark it dirty.

        Called whenever a header field changes, so page 0 is flushed together
        with the pages whose allocation or freeing changed it.
        """
        self._cache[HEADER_PAGE_ID] = self._encode_header()
        self._dirty.add(HEADER_PAGE_ID)
        self._write_count += 1

    def _encode_header(self) -> bytes:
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
        return bytes(page)

    # -- checks ------------------------------------------------------------

    def _check_open(self) -> None:
        if self._file.closed:
            raise PagerError(f"pager for {self.path} is closed")

    def _check_page_id(self, page_id: int) -> None:
        self._check_open()
        if not 0 <= page_id < self._num_pages:
            raise PagerError(f"page id {page_id} out of range (0..{self._num_pages - 1})")

    def _check_data_page_id(self, page_id: int) -> None:
        """Like _check_page_id, but page 0 is not allowed.

        The header page is owned by the pager: writing it directly would make
        the bytes disagree with num_pages / catalog_root / free_list_head.
        """
        self._check_page_id(page_id)
        if page_id == HEADER_PAGE_ID:
            raise PagerError("page 0 is the header page and is managed by the pager")

    # -- page access -------------------------------------------------------

    def read_page(self, page_id: int) -> bytes:
        """Return the page's bytes, from the cache if present, else from the file.

        Returns immutable ``bytes``, so a caller cannot change a cached page
        without going through write_page(), the only place that marks a page
        dirty. Page 0 may be read (it is just the header).
        """
        self._check_page_id(page_id)
        if page_id not in self._cache:
            self._cache[page_id] = self._read_from_file(page_id)
        return self._cache[page_id]

    def _read_from_file(self, page_id: int) -> bytes:
        self._file.seek(page_id * PAGE_SIZE)
        raw = self._file.read(PAGE_SIZE)
        if len(raw) != PAGE_SIZE:
            raise PagerError(
                f"page {page_id} is missing or truncated in {self.path} "
                f"(read {len(raw)} of {PAGE_SIZE} bytes)"
            )
        return raw

    def write_page(self, page_id: int, data: bytes | bytearray) -> None:
        """Replace a page in the cache and mark it dirty. Does no file I/O.

        The data is copied, so later changes to the caller's buffer do not
        leak into the cache unnoticed.
        """
        self._check_data_page_id(page_id)
        if len(data) != PAGE_SIZE:
            raise PagerError(f"page data must be exactly {PAGE_SIZE} bytes, got {len(data)}")
        self._cache[page_id] = bytes(data)
        self._dirty.add(page_id)
        self._write_count += 1

    @property
    def dirty_page_ids(self) -> list[int]:
        """Sorted ids of pages changed since the last flush.

        The commit path will use this to know which page images to log in
        the WAL before flushing.
        """
        return sorted(self._dirty)

    @property
    def write_count(self) -> int:
        """Number of page changes made through this pager so far (never reset).

        Lets a caller ask "did anything change since I last looked?" by
        comparing two readings. The transaction layer uses it to tell a
        statement that failed before touching any page from one that failed
        half-way through.
        """
        return self._write_count

    def discard_changes(self) -> None:
        """Forget every change since the last flush: this is ROLLBACK.

        Because of no-steal, unflushed changes exist only in the cache, so
        undoing them is just dropping the dirty pages (the next read loads
        the old version from the file) and restoring the header fields.
        No file I/O happens.
        """
        self._check_open()
        for page_id in self._dirty:
            del self._cache[page_id]
        self._dirty.clear()

        if self._flushed_header is None:
            # The file has never been written: back to a brand-new database,
            # whose header is still waiting for its first flush.
            self._num_pages, self._catalog_root, self._free_list_head = 1, NO_PAGE, NO_PAGE
            self._cache[HEADER_PAGE_ID] = self._encode_header()
            self._dirty.add(HEADER_PAGE_ID)
        else:
            self._num_pages, self._catalog_root, self._free_list_head = self._flushed_header
            self._cache[HEADER_PAGE_ID] = self._encode_header()

    # -- allocation --------------------------------------------------------

    def allocate_page(self) -> int:
        """Return the id of a new zero-filled page.

        A freed page is reused first (LIFO), so the file only grows when the
        free list is empty. Either way the change is only in memory until flush().
        """
        self._check_open()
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

        Limitation: freeing a page twice, or freeing a page that is still in
        use, is not detected and would corrupt the database.
        """
        self._check_data_page_id(page_id)
        page = bytearray(PAGE_SIZE)
        FREE_NEXT.pack_into(page, 0, self._free_list_head)
        self.write_page(page_id, page)
        self._free_list_head = page_id
        self._store_header()

    # -- persistence -------------------------------------------------------

    def flush(self) -> None:
        """Write every dirty page to the file, fsync it, and clear the dirty set.

        This is the only method that changes the database file. fsync makes
        the OS push its own buffers to the disk, so flushed data survives a
        power cut, not just a process crash.

        Not atomic: a crash part-way leaves some pages new and some old. That
        is safe only when the pages were logged to the WAL and fsynced first,
        which is what wal.commit() does before calling this; recovery then
        rewrites them. Calling flush() directly bypasses that protection.

        The ``mid_db_write`` failpoint fires after the first page is handed to
        the OS, so a crash there leaves exactly that state: one page new, the
        rest old.
        """
        self._check_open()
        for i, page_id in enumerate(sorted(self._dirty)):
            self._file.seek(page_id * PAGE_SIZE)
            self._file.write(self._cache[page_id])
            if i == 0:
                self._file.flush()  # push to the OS so the crash keeps it
                failpoint("mid_db_write")
        self._file.flush()
        os.fsync(self._file.fileno())
        self._dirty.clear()
        self._flushed_header = (self._num_pages, self._catalog_root, self._free_list_head)

    def close(self) -> None:
        """Close the file, discarding unflushed changes. Safe to call twice.

        close() deliberately does not flush: under no-steal, only a commit may
        put pages in the file, so closing without committing must behave like
        a rollback.
        """
        if not self._file.closed:
            self._file.close()
        self._cache.clear()
        self._dirty.clear()
