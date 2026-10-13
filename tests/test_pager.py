"""Tests for minidb.pager (page I/O, cache, dirty set, header page).

The most important property tested here is **no-steal**: the database file is
only ever changed by flush(). Writes, allocations and header changes live in
memory until then, and close() without flush() throws them away. That is what
will later make ROLLBACK trivial and lets the WAL decide when pages may reach
the file.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from minidb.pager import MAGIC, NO_PAGE, PAGE_SIZE, Pager, PagerError

# Header layout from docs/design.md 4.2:
# magic 8s | page_size u32 | num_pages u32 | catalog_root u32 | free_list_head u32
HEADER_FORMAT = "<8sIIII"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


def page_of(byte: int) -> bytes:
    """A page filled with one byte value, easy to recognise after reopen."""
    return bytes([byte]) * PAGE_SIZE


def read_raw_header(path: Path) -> tuple:
    with open(path, "rb") as f:
        return struct.unpack_from(HEADER_FORMAT, f.read(PAGE_SIZE))


def create_db_with_pages(path: Path, count: int) -> None:
    """Create and flush a database with ``count`` data pages, page i filled with byte i."""
    pager = Pager(path)
    for _ in range(count):
        page_id = pager.allocate_page()
        pager.write_page(page_id, page_of(page_id))
    pager.flush()
    pager.close()


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def test_create_new_database(db_path: Path) -> None:
    pager = Pager(db_path)
    assert db_path.exists()
    assert pager.num_pages == 1  # just the header page
    assert pager.catalog_root == NO_PAGE
    assert pager.read_page(0)[:8] == MAGIC
    pager.close()


def test_new_database_file_stays_empty_until_flush(db_path: Path) -> None:
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    pager.write_page(page_id, page_of(7))
    assert db_path.stat().st_size == 0  # no-steal: nothing written yet
    pager.flush()
    assert db_path.stat().st_size == 2 * PAGE_SIZE
    pager.close()


def test_flushed_header_matches_documented_layout(db_path: Path) -> None:
    pager = Pager(db_path)
    pager.allocate_page()
    pager.allocate_page()
    pager.catalog_root = 2
    pager.flush()
    pager.close()

    magic, page_size, num_pages, catalog_root, free_head = read_raw_header(db_path)
    assert magic == b"MINIDB01"
    assert page_size == 4096
    assert num_pages == 3
    assert catalog_root == 2
    assert free_head == NO_PAGE
    # The rest of the header page is zero-filled (reserved).
    with open(db_path, "rb") as f:
        assert f.read(PAGE_SIZE)[struct.calcsize(HEADER_FORMAT):] == bytes(
            PAGE_SIZE - struct.calcsize(HEADER_FORMAT)
        )


def test_empty_existing_file_is_treated_as_new_database(db_path: Path) -> None:
    # This is what a database that was never flushed looks like on disk.
    db_path.touch()
    pager = Pager(db_path)
    assert pager.num_pages == 1
    pager.close()


# ---------------------------------------------------------------------------
# Reopen
# ---------------------------------------------------------------------------


def test_flush_then_reopen_preserves_everything(db_path: Path) -> None:
    pager = Pager(db_path)
    ids = [pager.allocate_page() for _ in range(5)]
    for page_id in ids:
        pager.write_page(page_id, page_of(page_id * 10))
    pager.catalog_root = ids[0]
    pager.flush()
    pager.close()

    reopened = Pager(db_path)
    assert reopened.num_pages == 6
    assert reopened.catalog_root == ids[0]
    for page_id in ids:
        assert reopened.read_page(page_id) == page_of(page_id * 10)
    reopened.close()


def test_reopen_twice_is_stable(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)
    for _ in range(2):
        pager = Pager(db_path)
        assert pager.num_pages == 4
        assert pager.read_page(3) == page_of(3)
        pager.close()


# ---------------------------------------------------------------------------
# No-steal: unflushed changes are lost
# ---------------------------------------------------------------------------


def test_unflushed_new_database_is_lost(db_path: Path) -> None:
    pager = Pager(db_path)
    pager.allocate_page()
    pager.close()  # no flush

    reopened = Pager(db_path)
    assert reopened.num_pages == 1
    reopened.close()


def test_unflushed_writes_to_existing_pages_are_lost(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)

    pager = Pager(db_path)
    pager.write_page(2, page_of(0xEE))
    assert pager.read_page(2) == page_of(0xEE)  # visible in memory
    pager.close()  # no flush

    reopened = Pager(db_path)
    assert reopened.read_page(2) == page_of(2)  # old content survives
    reopened.close()


def test_unflushed_allocations_and_header_changes_are_lost(db_path: Path) -> None:
    create_db_with_pages(db_path, 2)

    pager = Pager(db_path)
    pager.allocate_page()
    pager.allocate_page()
    pager.free_page(1)
    pager.catalog_root = 2
    pager.close()  # no flush

    reopened = Pager(db_path)
    assert reopened.num_pages == 3
    assert reopened.catalog_root == NO_PAGE
    assert reopened.read_page(1) == page_of(1)  # the free never happened
    reopened.close()


def test_file_bytes_unchanged_until_flush(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)
    before = db_path.read_bytes()

    pager = Pager(db_path)
    pager.write_page(1, page_of(0xAA))
    new_id = pager.allocate_page()
    pager.write_page(new_id, page_of(0xBB))
    pager.free_page(2)
    pager.catalog_root = 1
    assert db_path.read_bytes() == before

    pager.flush()
    assert db_path.read_bytes() != before
    pager.close()


def test_only_flushed_changes_survive(db_path: Path) -> None:
    """Changes before the last flush survive; changes after it do not."""
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    pager.write_page(page_id, page_of(1))
    pager.flush()
    pager.write_page(page_id, page_of(2))
    pager.close()

    reopened = Pager(db_path)
    assert reopened.read_page(page_id) == page_of(1)
    reopened.close()


# ---------------------------------------------------------------------------
# Dirty set
# ---------------------------------------------------------------------------


def test_dirty_set_tracks_writes_and_is_cleared_by_flush(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)
    pager = Pager(db_path)
    assert pager.dirty_page_ids == []

    pager.read_page(1)
    assert pager.dirty_page_ids == []  # reading does not dirty a page

    pager.write_page(3, page_of(9))
    pager.write_page(1, page_of(9))
    assert pager.dirty_page_ids == [1, 3]

    pager.flush()
    assert pager.dirty_page_ids == []
    pager.close()


def test_allocate_dirties_new_page_and_header(db_path: Path) -> None:
    create_db_with_pages(db_path, 1)
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    assert pager.dirty_page_ids == [0, page_id]
    pager.close()


# ---------------------------------------------------------------------------
# Header validation
# ---------------------------------------------------------------------------


def test_rejects_file_with_wrong_magic(db_path: Path) -> None:
    db_path.write_bytes(b"NOTADB!!" + bytes(PAGE_SIZE - 8))
    with pytest.raises(PagerError, match="not a MiniDB"):
        Pager(db_path)


def test_rejects_random_text_file(db_path: Path) -> None:
    db_path.write_text("hello, I am a text file\n" * 500)
    with pytest.raises(PagerError, match="not a MiniDB"):
        Pager(db_path)


def test_rejects_file_shorter_than_one_page(db_path: Path) -> None:
    db_path.write_bytes(b"MINIDB01")
    with pytest.raises(PagerError, match="not a MiniDB"):
        Pager(db_path)


def test_rejects_wrong_page_size(db_path: Path) -> None:
    db_path.write_bytes(struct.pack(HEADER_FORMAT, MAGIC, 8192, 1, 0, 0).ljust(PAGE_SIZE, b"\0"))
    with pytest.raises(PagerError, match="page size"):
        Pager(db_path)


def test_rejects_header_with_zero_pages(db_path: Path) -> None:
    # num_pages counts the header page itself, so it can never be 0.
    db_path.write_bytes(struct.pack(HEADER_FORMAT, MAGIC, PAGE_SIZE, 0, 0, 0).ljust(PAGE_SIZE, b"\0"))
    with pytest.raises(PagerError, match="num_pages"):
        Pager(db_path)


def test_failed_open_does_not_modify_the_file(db_path: Path) -> None:
    original = b"some other program's data".ljust(PAGE_SIZE, b"x")
    db_path.write_bytes(original)
    with pytest.raises(PagerError):
        Pager(db_path)
    assert db_path.read_bytes() == original


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------


def test_allocate_many_pages(db_path: Path) -> None:
    pager = Pager(db_path)
    ids = [pager.allocate_page() for _ in range(1000)]
    assert ids == list(range(1, 1001))  # sequential, never 0 (the header)
    assert pager.num_pages == 1001
    for page_id in ids:
        assert pager.read_page(page_id) == bytes(PAGE_SIZE)  # zero-filled
        pager.write_page(page_id, page_id.to_bytes(4, "little").ljust(PAGE_SIZE, b"\0"))
    pager.flush()
    pager.close()

    assert db_path.stat().st_size == 1001 * PAGE_SIZE
    reopened = Pager(db_path)
    assert reopened.num_pages == 1001
    for page_id in ids:
        assert reopened.read_page(page_id)[:4] == page_id.to_bytes(4, "little")
    assert reopened.allocate_page() == 1001  # continues after reopen
    reopened.close()


# ---------------------------------------------------------------------------
# Free list
# ---------------------------------------------------------------------------


def test_freed_page_is_reused_and_zeroed(db_path: Path) -> None:
    pager = Pager(db_path)
    a, b, c = (pager.allocate_page() for _ in range(3))
    pager.write_page(b, page_of(0x55))
    pager.free_page(b)
    reused = pager.allocate_page()
    assert reused == b
    assert pager.read_page(reused) == bytes(PAGE_SIZE)
    assert pager.num_pages == 4  # file did not grow
    pager.close()


def test_free_list_is_last_in_first_out(db_path: Path) -> None:
    pager = Pager(db_path)
    ids = [pager.allocate_page() for _ in range(4)]
    pager.free_page(ids[0])
    pager.free_page(ids[2])
    assert pager.allocate_page() == ids[2]
    assert pager.allocate_page() == ids[0]
    assert pager.allocate_page() == 5  # free list empty again, so grow
    pager.close()


def test_free_list_survives_reopen(db_path: Path) -> None:
    create_db_with_pages(db_path, 4)
    pager = Pager(db_path)
    pager.free_page(2)
    pager.free_page(4)
    pager.flush()
    pager.close()

    reopened = Pager(db_path)
    assert reopened.allocate_page() == 4
    assert reopened.allocate_page() == 2
    assert reopened.allocate_page() == 5
    reopened.close()


def test_cannot_free_header_or_out_of_range_page(db_path: Path) -> None:
    pager = Pager(db_path)
    with pytest.raises(PagerError):
        pager.free_page(0)
    with pytest.raises(PagerError):
        pager.free_page(5)
    pager.close()


# ---------------------------------------------------------------------------
# read_page / write_page contracts
# ---------------------------------------------------------------------------


def test_write_then_read_returns_same_bytes(db_path: Path) -> None:
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    data = bytes(range(256)) * (PAGE_SIZE // 256)
    pager.write_page(page_id, data)
    assert pager.read_page(page_id) == data
    pager.close()


def test_cache_is_isolated_from_caller_buffers(db_path: Path) -> None:
    """The pager copies on write and returns immutable bytes on read.

    Otherwise a caller could change a cached page without write_page(), and
    that change would never be marked dirty or reach the WAL.
    """
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    buffer = bytearray(page_of(1))
    pager.write_page(page_id, buffer)
    buffer[0] = 99
    assert pager.read_page(page_id) == page_of(1)
    assert isinstance(pager.read_page(page_id), bytes)
    pager.close()


@pytest.mark.parametrize("size", [0, PAGE_SIZE - 1, PAGE_SIZE + 1])
def test_write_rejects_wrong_size(db_path: Path, size: int) -> None:
    pager = Pager(db_path)
    page_id = pager.allocate_page()
    with pytest.raises(PagerError, match="4096"):
        pager.write_page(page_id, bytes(size))
    pager.close()


def test_out_of_range_page_ids_are_rejected(db_path: Path) -> None:
    pager = Pager(db_path)
    pager.allocate_page()  # pages 0 and 1 exist
    for bad in (-1, 2, 1000):
        with pytest.raises(PagerError, match="out of range"):
            pager.read_page(bad)
        with pytest.raises(PagerError, match="out of range"):
            pager.write_page(bad, bytes(PAGE_SIZE))
    pager.close()


def test_header_page_cannot_be_overwritten(db_path: Path) -> None:
    # The pager owns page 0; a raw write would desync it from the header fields.
    pager = Pager(db_path)
    with pytest.raises(PagerError, match="header"):
        pager.write_page(0, bytes(PAGE_SIZE))
    pager.close()


def test_truncated_page_on_disk_gives_clear_error(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)
    with open(db_path, "r+b") as f:
        f.truncate(2 * PAGE_SIZE + 100)  # page 2 is cut short, page 3 is gone
    pager = Pager(db_path)
    assert pager.read_page(1) == page_of(1)
    with pytest.raises(PagerError, match="truncated"):
        pager.read_page(2)
    with pytest.raises(PagerError, match="truncated"):
        pager.read_page(3)
    pager.close()


# ---------------------------------------------------------------------------
# close()
# ---------------------------------------------------------------------------


def test_close_is_idempotent(db_path: Path) -> None:
    pager = Pager(db_path)
    pager.close()
    pager.close()


def test_use_after_close_raises(db_path: Path) -> None:
    pager = Pager(db_path)
    pager.close()
    with pytest.raises(PagerError, match="closed"):
        pager.read_page(0)
    with pytest.raises(PagerError, match="closed"):
        pager.allocate_page()
    with pytest.raises(PagerError, match="closed"):
        pager.flush()


# ---------------------------------------------------------------------------
# discard_changes() (rollback support) and write_count
# ---------------------------------------------------------------------------


def test_discard_changes_restores_last_flushed_state(db_path: Path) -> None:
    create_db_with_pages(db_path, 3)
    pager = Pager(db_path)
    pager.write_page(1, page_of(0xEE))
    new_id = pager.allocate_page()
    pager.free_page(2)
    pager.catalog_root = 3

    pager.discard_changes()
    assert pager.dirty_page_ids == []
    assert pager.read_page(1) == page_of(1)
    assert pager.read_page(2) == page_of(2)
    assert pager.num_pages == 4
    assert pager.catalog_root == NO_PAGE
    with pytest.raises(PagerError, match="out of range"):
        pager.read_page(new_id)
    assert pager.allocate_page() == 4  # allocation continues from the flushed state
    pager.close()


def test_discard_changes_keeps_earlier_flushes(db_path: Path) -> None:
    pager = Pager(db_path)
    first = pager.allocate_page()
    pager.write_page(first, page_of(1))
    pager.flush()
    pager.write_page(first, page_of(2))
    pager.allocate_page()
    pager.discard_changes()
    assert pager.read_page(first) == page_of(1)
    assert pager.num_pages == 2
    pager.close()


def test_discard_changes_on_never_flushed_database(db_path: Path) -> None:
    # The header itself has never reached the file, so it must stay dirty:
    # the first flush still has to write it.
    pager = Pager(db_path)
    pager.write_page(pager.allocate_page(), page_of(1))
    pager.discard_changes()
    assert pager.num_pages == 1
    assert pager.dirty_page_ids == [0]
    pager.flush()
    pager.close()
    assert read_raw_header(db_path)[2] == 1  # num_pages


def test_write_count_counts_every_page_change(db_path: Path) -> None:
    pager = Pager(db_path)
    start = pager.write_count
    pager.read_page(0)
    assert pager.write_count == start  # reads do not count
    page_id = pager.allocate_page()  # new page + header
    after_alloc = pager.write_count
    assert after_alloc > start
    pager.write_page(page_id, page_of(1))
    assert pager.write_count == after_alloc + 1
    pager.catalog_root = page_id
    assert pager.write_count == after_alloc + 2
    pager.close()
