"""Tests for minidb.wal (record format, CRC, torn records, commit, recovery) and minidb.failpoints.

The central property: reading the log yields exactly the longest prefix of
records that were completely and correctly written, and nothing after the
first damaged byte. Recovery trusts only that prefix, so a crash in the
middle of an append (a "torn tail") can never make a half-written
transaction look committed.

Record layout (docs/design.md 6.2), little-endian:
    lsn u64 | txn_id u32 | type u8 | payload_len u32 | payload | crc32 u32
PAGE_IMAGE payload = page_id u32 + 4096-byte page. COMMIT payload is empty.
The CRC covers every byte of the record before it.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from minidb import wal as wal_module
from minidb.failpoints import FAILPOINT_ENV_VAR, KNOWN_FAILPOINTS, failpoint
from minidb.pager import PAGE_SIZE, Pager
from minidb.wal import (
    WAL,
    LogRecord,
    RecordType,
    commit,
    committed_page_images,
    open_with_recovery,
    recover,
    wal_path_for,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

RECORD_HEADER = "<QIBI"  # lsn, txn_id, type, payload_len
HEADER_SIZE = struct.calcsize(RECORD_HEADER)  # 17
CRC_SIZE = 4
PAGE_IMAGE_RECORD_SIZE = HEADER_SIZE + 4 + PAGE_SIZE + CRC_SIZE  # 4121
COMMIT_RECORD_SIZE = HEADER_SIZE + CRC_SIZE  # 21


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def wal_path(tmp_path: Path) -> Path:
    return tmp_path / "test.wal"


def page_of(byte: int) -> bytes:
    return bytes([byte]) * PAGE_SIZE


def image(lsn: int, txn_id: int, page_id: int, data: bytes) -> LogRecord:
    return LogRecord(lsn=lsn, txn_id=txn_id, type=RecordType.PAGE_IMAGE, page_id=page_id, page_data=data)


def commit_record(lsn: int, txn_id: int) -> LogRecord:
    return LogRecord(lsn=lsn, txn_id=txn_id, type=RecordType.COMMIT, page_id=None, page_data=None)


def read_all(path: Path) -> list[LogRecord]:
    """Open the log, read every valid record, close."""
    log = WAL(path)
    try:
        return list(log.records())
    finally:
        log.close()


def write_log(path: Path, steps: list[tuple]) -> list[int]:
    """Append records and fsync. Returns the byte offset where each record ends.

    ``steps`` items are ("image", txn_id, page_id, data) or ("commit", txn_id).
    """
    log = WAL(path)
    ends = []
    for step in steps:
        if step[0] == "image":
            _, txn_id, page_id, data = step
            log.append_page_image(txn_id, page_id, data)
        else:
            log.append_commit(step[1])
        ends.append(path.stat().st_size)
    log.fsync()
    log.close()
    return ends


TWO_TXNS = [
    ("image", 1, 1, page_of(0x11)),
    ("commit", 1),
    ("image", 2, 2, page_of(0x22)),
    ("commit", 2),
]
TWO_TXNS_RECORDS = [
    image(1, 1, 1, page_of(0x11)),
    commit_record(2, 1),
    image(3, 2, 2, page_of(0x22)),
    commit_record(4, 2),
]


# ---------------------------------------------------------------------------
# Empty WAL
# ---------------------------------------------------------------------------


def test_new_wal_is_empty(wal_path: Path) -> None:
    log = WAL(wal_path)
    assert wal_path.exists()
    assert wal_path.stat().st_size == 0
    assert list(log.records()) == []
    assert committed_page_images(log.records()) == {}
    log.close()


def test_existing_empty_file_is_empty_wal(wal_path: Path) -> None:
    wal_path.touch()
    assert read_all(wal_path) == []


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------


def test_round_trip_page_image_and_commit(wal_path: Path) -> None:
    data = bytes(range(256)) * (PAGE_SIZE // 256)
    log = WAL(wal_path)
    assert log.append_page_image(txn_id=7, page_id=3, data=data) == 1
    assert log.append_commit(txn_id=7) == 2
    assert list(log.records()) == [image(1, 7, 3, data), commit_record(2, 7)]
    log.close()


def test_round_trip_survives_reopen(wal_path: Path) -> None:
    write_log(wal_path, TWO_TXNS)
    assert read_all(wal_path) == TWO_TXNS_RECORDS


def test_header_page_and_extreme_ids_round_trip(wal_path: Path) -> None:
    # Page 0 (the database header) is a page like any other for the WAL:
    # allocate_page() dirties it, so commits must be able to log it.
    log = WAL(wal_path)
    log.append_page_image(txn_id=0, page_id=0, data=page_of(1))
    log.append_page_image(txn_id=2**32 - 1, page_id=2**32 - 1, data=page_of(2))
    log.append_commit(txn_id=2**32 - 1)
    assert list(log.records()) == [
        image(1, 0, 0, page_of(1)),
        image(2, 2**32 - 1, 2**32 - 1, page_of(2)),
        commit_record(3, 2**32 - 1),
    ]
    log.close()


def test_record_bytes_match_documented_layout(wal_path: Path) -> None:
    """Decode the file with struct directly, so the on-disk format is pinned."""
    write_log(wal_path, [("image", 5, 9, page_of(0xAB)), ("commit", 5)])
    raw = wal_path.read_bytes()
    assert len(raw) == PAGE_IMAGE_RECORD_SIZE + COMMIT_RECORD_SIZE

    lsn, txn_id, rtype, payload_len = struct.unpack_from(RECORD_HEADER, raw, 0)
    assert (lsn, txn_id, rtype, payload_len) == (1, 5, RecordType.PAGE_IMAGE, 4 + PAGE_SIZE)
    assert struct.unpack_from("<I", raw, HEADER_SIZE) == (9,)
    assert raw[HEADER_SIZE + 4 : HEADER_SIZE + 4 + PAGE_SIZE] == page_of(0xAB)
    crc_at = PAGE_IMAGE_RECORD_SIZE - CRC_SIZE
    assert struct.unpack_from("<I", raw, crc_at) == (zlib.crc32(raw[:crc_at]),)

    second = raw[PAGE_IMAGE_RECORD_SIZE:]
    assert struct.unpack_from(RECORD_HEADER, second, 0) == (2, 5, RecordType.COMMIT, 0)
    assert struct.unpack_from("<I", second, HEADER_SIZE) == (zlib.crc32(second[:HEADER_SIZE]),)


def test_record_type_codes() -> None:
    # 0 is deliberately unused, so an all-zero (never written) region of the
    # file can never parse as a valid record type.
    assert RecordType.PAGE_IMAGE == 1
    assert RecordType.COMMIT == 2


# ---------------------------------------------------------------------------
# LSNs
# ---------------------------------------------------------------------------


def test_lsns_increase_and_continue_after_reopen(wal_path: Path) -> None:
    write_log(wal_path, TWO_TXNS)
    log = WAL(wal_path)
    assert log.append_commit(txn_id=3) == 5
    lsns = [r.lsn for r in log.records()]
    assert lsns == [1, 2, 3, 4, 5]
    log.close()


# ---------------------------------------------------------------------------
# fsync and truncate
# ---------------------------------------------------------------------------


def test_append_reaches_the_os_but_does_not_fsync(wal_path: Path, monkeypatch) -> None:
    """append_* hands bytes to the OS immediately but never forces them to disk.

    Handing bytes to the OS (not keeping them in a Python buffer) means a
    process crash after an append leaves those bytes in the file, which is
    what the crash tests need to produce real torn tails. Not fsyncing per
    append is what lets a commit pay for one fsync instead of one per page.
    """
    calls: list[int] = []
    monkeypatch.setattr(wal_module.os, "fsync", lambda fd: calls.append(fd))

    log = WAL(wal_path)
    log.append_page_image(1, 1, page_of(1))
    assert wal_path.stat().st_size == PAGE_IMAGE_RECORD_SIZE
    log.append_commit(1)
    assert wal_path.stat().st_size == PAGE_IMAGE_RECORD_SIZE + COMMIT_RECORD_SIZE
    assert calls == []

    log.fsync()
    assert len(calls) == 1
    log.close()


def test_truncate_empties_the_log(wal_path: Path) -> None:
    write_log(wal_path, TWO_TXNS)
    log = WAL(wal_path)
    log.truncate()
    assert wal_path.stat().st_size == 0
    assert list(log.records()) == []
    log.close()
    assert read_all(wal_path) == []


def test_append_after_truncate(wal_path: Path) -> None:
    log = WAL(wal_path)
    log.append_page_image(1, 1, page_of(1))
    log.append_commit(1)
    log.truncate()
    log.append_page_image(2, 4, page_of(4))
    log.append_commit(2)
    records = list(log.records())
    assert [(r.txn_id, r.type, r.page_id) for r in records] == [
        (2, RecordType.PAGE_IMAGE, 4),
        (2, RecordType.COMMIT, None),
    ]
    assert records[0].lsn < records[1].lsn
    log.close()


# ---------------------------------------------------------------------------
# Multiple transactions and committed_page_images()
# ---------------------------------------------------------------------------


def test_multiple_transactions(wal_path: Path) -> None:
    steps = [
        ("image", 1, 1, page_of(0x11)),
        ("image", 1, 2, page_of(0x12)),
        ("commit", 1),
        ("image", 2, 1, page_of(0x21)),  # overwrites page 1 again
        ("image", 2, 3, page_of(0x23)),
        ("commit", 2),
        ("image", 3, 2, page_of(0x32)),  # txn 3 never commits
        ("image", 3, 4, page_of(0x34)),
    ]
    write_log(wal_path, steps)
    records = read_all(wal_path)
    assert [r.lsn for r in records] == list(range(1, 9))
    assert [r.txn_id for r in records] == [1, 1, 1, 2, 2, 2, 3, 3]

    # Redo applies committed txns in LSN order, so the last committed image of
    # each page wins; txn 3 contributes nothing.
    assert committed_page_images(records) == {
        1: page_of(0x21),
        2: page_of(0x12),
        3: page_of(0x23),
    }


def test_uncommitted_only_gives_nothing_to_redo(wal_path: Path) -> None:
    write_log(wal_path, [("image", 1, 1, page_of(1)), ("image", 1, 2, page_of(2))])
    assert len(read_all(wal_path)) == 2
    assert committed_page_images(read_all(wal_path)) == {}


def test_commit_with_no_pages(wal_path: Path) -> None:
    write_log(wal_path, [("commit", 1), ("image", 2, 5, page_of(5)), ("commit", 2)])
    assert committed_page_images(read_all(wal_path)) == {5: page_of(5)}


def test_committed_page_images_accepts_any_iterable() -> None:
    # Pure function of the records: no file needed, easy to reason about.
    records = iter([image(1, 1, 2, page_of(2)), commit_record(2, 1)])
    assert committed_page_images(records) == {2: page_of(2)}


# ---------------------------------------------------------------------------
# Torn tail: truncation at every byte offset of the last record
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "last_step",
    [("image", 2, 2, page_of(0x22)), ("commit", 2)],
    ids=["last-is-page-image", "last-is-commit"],
)
def test_truncated_at_every_byte_of_last_record(tmp_path: Path, last_step: tuple) -> None:
    """Simulate a crash after every possible number of bytes of the last append.

    For each cut the log must read back as exactly the earlier records, and
    a transaction whose COMMIT is cut off must never count as committed.
    """
    full_path = tmp_path / "full.wal"
    steps = [("image", 1, 1, page_of(0x11)), ("commit", 1), ("image", 2, 3, page_of(0x23)), last_step]
    ends = write_log(full_path, steps)
    full = full_path.read_bytes()
    intact = read_all(full_path)
    last_start, last_end = ends[-2], ends[-1]

    cut_path = tmp_path / "cut.wal"
    for cut in range(last_start, last_end):  # keep 0 .. len-1 bytes of the last record
        cut_path.write_bytes(full[:cut])
        log = WAL(cut_path)
        records = list(log.records())
        assert records == intact[:-1], f"cut at byte {cut}"
        assert committed_page_images(records) == {1: page_of(0x11)}, f"cut at byte {cut}"
        log.close()

    # Sanity check: with no cut, txn 2 is committed (only if its COMMIT is last).
    if last_step[0] == "commit":
        assert 3 in committed_page_images(intact)


def test_torn_tail_is_removed_on_open_so_new_appends_are_readable(wal_path: Path) -> None:
    """Appending after a torn tail must not leave garbage between old and new records.

    If the garbage stayed, the reader would stop at it and every record
    appended later, including COMMITs that were fsynced, would be lost.
    """
    ends = write_log(wal_path, TWO_TXNS)
    with open(wal_path, "r+b") as f:
        f.truncate(ends[-1] - 5)  # tear the last COMMIT

    log = WAL(wal_path)
    assert wal_path.stat().st_size == ends[-2]  # torn bytes dropped on open
    lsn = log.append_commit(txn_id=2)
    log.fsync()
    log.close()

    records = read_all(wal_path)
    assert records == TWO_TXNS_RECORDS[:3] + [commit_record(lsn, 2)]
    assert lsn == 4  # numbering continues after the last valid record


# ---------------------------------------------------------------------------
# Corruption in the middle of the log
# ---------------------------------------------------------------------------

# Byte offsets inside the 3rd record (a PAGE_IMAGE) of TWO_TXNS, one per field.
FIELD_OFFSETS = {
    "lsn": 0,
    "txn_id": 8,
    "type": 12,
    "payload_len": 13,
    "page_id": HEADER_SIZE,
    "page_data_middle": HEADER_SIZE + 4 + PAGE_SIZE // 2,
    "page_data_last": HEADER_SIZE + 4 + PAGE_SIZE - 1,
    "crc": PAGE_IMAGE_RECORD_SIZE - CRC_SIZE,
}


@pytest.mark.parametrize("field_name", list(FIELD_OFFSETS))
@pytest.mark.parametrize("bit", [0, 7])
def test_flipped_bit_stops_reading_at_damaged_record(wal_path: Path, field_name: str, bit: int) -> None:
    """A single flipped bit anywhere in a record invalidates it and everything after.

    Records after the damage are ignored even though they are intact: once
    one record is unreadable we cannot trust where the next one starts.
    """
    ends = write_log(wal_path, TWO_TXNS)
    third_start = ends[1]
    raw = bytearray(wal_path.read_bytes())
    raw[third_start + FIELD_OFFSETS[field_name]] ^= 1 << bit
    wal_path.write_bytes(bytes(raw))

    records = read_all(wal_path)
    assert records == TWO_TXNS_RECORDS[:2]
    assert committed_page_images(records) == {1: page_of(0x11)}  # txn 2 lost


def test_flipped_bit_in_first_record_gives_empty_log(wal_path: Path) -> None:
    write_log(wal_path, TWO_TXNS)
    raw = bytearray(wal_path.read_bytes())
    raw[100] ^= 0x10
    wal_path.write_bytes(bytes(raw))
    assert read_all(wal_path) == []


def test_zero_filled_tail_is_ignored(wal_path: Path) -> None:
    # After a crash some filesystems leave the file extended with zeros
    # where the data never arrived.
    write_log(wal_path, TWO_TXNS[:2])
    with open(wal_path, "ab") as f:
        f.write(bytes(PAGE_IMAGE_RECORD_SIZE))
    assert read_all(wal_path) == TWO_TXNS_RECORDS[:2]


def test_random_garbage_tail_is_ignored(wal_path: Path) -> None:
    write_log(wal_path, TWO_TXNS[:2])
    with open(wal_path, "ab") as f:
        f.write(os.urandom(5000))
    assert read_all(wal_path) == TWO_TXNS_RECORDS[:2]


def test_huge_payload_len_is_treated_as_torn(wal_path: Path) -> None:
    """A corrupt length must not make the reader try to read gigabytes."""
    write_log(wal_path, TWO_TXNS[:2])
    header = struct.pack(RECORD_HEADER, 3, 2, RecordType.PAGE_IMAGE, 2**32 - 1)
    with open(wal_path, "ab") as f:
        f.write(header)
    assert read_all(wal_path) == TWO_TXNS_RECORDS[:2]


# ---------------------------------------------------------------------------
# Argument validation and lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [0, PAGE_SIZE - 1, PAGE_SIZE + 1])
def test_page_image_must_be_one_page(wal_path: Path, size: int) -> None:
    log = WAL(wal_path)
    with pytest.raises(ValueError, match="4096"):
        log.append_page_image(1, 1, bytes(size))
    assert wal_path.stat().st_size == 0  # nothing written
    log.close()


@pytest.mark.parametrize(
    ("txn_id", "page_id"),
    [(-1, 1), (2**32, 1), (1, -1), (1, 2**32)],
)
def test_ids_must_fit_in_u32(wal_path: Path, txn_id: int, page_id: int) -> None:
    log = WAL(wal_path)
    with pytest.raises(ValueError):
        log.append_page_image(txn_id, page_id, page_of(0))
    assert wal_path.stat().st_size == 0
    log.close()


def test_close_is_idempotent(wal_path: Path) -> None:
    log = WAL(wal_path)
    log.close()
    log.close()


# ===========================================================================
# Commit protocol (docs/design.md 6.3)
# ===========================================================================


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


def test_wal_path_sits_next_to_db(tmp_path: Path) -> None:
    assert wal_path_for(tmp_path / "minidb.db") == tmp_path / "minidb.wal"


def test_commit_makes_changes_durable_and_empties_wal(db_path: Path) -> None:
    pager, log = open_with_recovery(db_path)
    page_id = pager.allocate_page()
    pager.write_page(page_id, page_of(0x42))
    commit(pager, log, txn_id=1)
    assert pager.dirty_page_ids == []
    assert wal_path_for(db_path).stat().st_size == 0
    log.close()
    pager.close()

    pager, log = open_with_recovery(db_path)
    assert pager.read_page(page_id) == page_of(0x42)
    log.close()
    pager.close()


def test_commit_steps_happen_in_documented_order(db_path: Path, monkeypatch) -> None:
    """Log every page, log COMMIT, fsync WAL, write+fsync db, truncate WAL. In that order.

    Also checks the write-ahead rule directly: at the moment the database
    file is written, the WAL already holds every dirty page and a COMMIT.
    """
    events: list[str] = []
    real_image, real_commit = WAL.append_page_image, WAL.append_commit
    real_fsync, real_truncate, real_flush = WAL.fsync, WAL.truncate, Pager.flush

    def spy_image(self, txn_id, page_id, data):
        events.append(f"log page {page_id}")
        return real_image(self, txn_id, page_id, data)

    def spy_commit(self, txn_id):
        events.append("log COMMIT")
        return real_commit(self, txn_id)

    def spy_fsync(self):
        events.append("fsync wal")
        return real_fsync(self)

    def spy_truncate(self):
        events.append("truncate wal")
        return real_truncate(self)

    def spy_flush(self):
        records = read_all(wal_path_for(db_path))
        assert committed_page_images(records).keys() == set(self.dirty_page_ids)
        events.append("write+fsync db")
        return real_flush(self)

    monkeypatch.setattr(WAL, "append_page_image", spy_image)
    monkeypatch.setattr(WAL, "append_commit", spy_commit)
    monkeypatch.setattr(WAL, "fsync", spy_fsync)
    monkeypatch.setattr(WAL, "truncate", spy_truncate)
    monkeypatch.setattr(Pager, "flush", spy_flush)

    pager, log = open_with_recovery(db_path)
    pager.write_page(pager.allocate_page(), page_of(7))
    commit(pager, log, txn_id=1)
    log.close()
    pager.close()

    assert events == [
        "log page 0",  # header changed because a page was allocated
        "log page 1",
        "log COMMIT",
        "fsync wal",
        "write+fsync db",
        "truncate wal",
    ]


def test_commit_with_nothing_dirty_does_nothing(db_path: Path, monkeypatch) -> None:
    pager, log = open_with_recovery(db_path)
    pager.write_page(pager.allocate_page(), page_of(1))
    commit(pager, log, txn_id=1)

    calls: list[int] = []
    monkeypatch.setattr(wal_module.os, "fsync", lambda fd: calls.append(fd))
    commit(pager, log, txn_id=2)  # read-only transaction
    assert calls == []
    assert wal_path_for(db_path).stat().st_size == 0
    log.close()
    pager.close()


def test_uncommitted_changes_are_lost_on_reopen(db_path: Path) -> None:
    pager, log = open_with_recovery(db_path)
    pager.write_page(pager.allocate_page(), page_of(1))
    commit(pager, log, txn_id=1)
    pager.write_page(1, page_of(2))  # never committed
    log.close()
    pager.close()

    pager, log = open_with_recovery(db_path)
    assert pager.read_page(1) == page_of(1)
    log.close()
    pager.close()


# ===========================================================================
# Recovery (docs/design.md 6.4) with hand-built WAL states
# ===========================================================================


def make_base_db(db_path: Path) -> bytes:
    """A database with pages 1 and 2 (page_of(1), page_of(2)), written without a WAL."""
    pager = Pager(db_path)
    for byte in (1, 2):
        pager.write_page(pager.allocate_page(), page_of(byte))
    pager.flush()
    pager.close()
    return db_path.read_bytes()


def hand_written_wal(db_path: Path, steps: list[tuple]) -> Path:
    path = wal_path_for(db_path)
    write_log(path, steps)
    return path


def read_db_pages(db_path: Path) -> tuple[int, dict[int, bytes]]:
    pager = Pager(db_path)
    try:
        return pager.num_pages, {pid: pager.read_page(pid) for pid in range(1, pager.num_pages)}
    finally:
        pager.close()


def test_recover_without_wal_file_is_a_no_op(db_path: Path) -> None:
    base = make_base_db(db_path)
    assert recover(db_path, wal_path_for(db_path)) == 0
    assert db_path.read_bytes() == base


def test_recover_empty_wal_is_a_no_op(db_path: Path) -> None:
    base = make_base_db(db_path)
    wal_path_for(db_path).touch()
    assert recover(db_path, wal_path_for(db_path)) == 0
    assert db_path.read_bytes() == base


def test_recover_redoes_committed_transaction(db_path: Path) -> None:
    make_base_db(db_path)
    wal_path = hand_written_wal(db_path, [("image", 1, 1, page_of(0xAA)), ("commit", 1)])

    assert recover(db_path, wal_path) == 1
    assert read_db_pages(db_path) == (3, {1: page_of(0xAA), 2: page_of(2)})
    assert wal_path.stat().st_size == 0  # truncated after redo


def test_recover_ignores_uncommitted_transaction(db_path: Path) -> None:
    base = make_base_db(db_path)
    wal_path = hand_written_wal(db_path, [("image", 1, 1, page_of(0xAA)), ("image", 1, 2, page_of(0xBB))])

    assert recover(db_path, wal_path) == 0
    assert db_path.read_bytes() == base
    assert wal_path.stat().st_size == 0


def test_recover_with_torn_commit_ignores_that_transaction(db_path: Path) -> None:
    make_base_db(db_path)
    wal_path = hand_written_wal(
        db_path,
        [("image", 1, 1, page_of(0xAA)), ("commit", 1), ("image", 2, 2, page_of(0xBB)), ("commit", 2)],
    )
    with open(wal_path, "r+b") as f:
        f.truncate(wal_path.stat().st_size - 3)  # tear txn 2's COMMIT

    assert recover(db_path, wal_path) == 1
    assert read_db_pages(db_path) == (3, {1: page_of(0xAA), 2: page_of(2)})


def test_recover_with_corrupt_middle_record_stops_there(db_path: Path) -> None:
    make_base_db(db_path)
    wal_path = hand_written_wal(
        db_path,
        [("image", 1, 1, page_of(0xAA)), ("commit", 1), ("image", 2, 2, page_of(0xBB)), ("commit", 2)],
    )
    raw = bytearray(wal_path.read_bytes())
    raw[PAGE_IMAGE_RECORD_SIZE + COMMIT_RECORD_SIZE + 500] ^= 0x01  # inside txn 2's page image
    wal_path.write_bytes(bytes(raw))

    recover(db_path, wal_path)
    assert read_db_pages(db_path) == (3, {1: page_of(0xAA), 2: page_of(2)})


def test_recover_applies_committed_transactions_in_lsn_order(db_path: Path) -> None:
    make_base_db(db_path)
    wal_path = hand_written_wal(
        db_path,
        [
            ("image", 1, 1, page_of(0x10)),
            ("commit", 1),
            ("image", 2, 1, page_of(0x20)),  # later txn overwrites page 1
            ("image", 2, 2, page_of(0x22)),
            ("commit", 2),
            ("image", 3, 1, page_of(0x30)),  # uncommitted: must not win
        ],
    )
    assert recover(db_path, wal_path) == 3  # images redone: 0x10, 0x20, 0x22
    assert read_db_pages(db_path) == (3, {1: page_of(0x20), 2: page_of(0x22)})


def test_recover_transaction_that_grew_the_database(db_path: Path) -> None:
    """The header page image in the WAL carries the new num_pages."""
    make_base_db(db_path)
    # Compute real page images with a pager, then discard its changes.
    pager = Pager(db_path)
    new_id = pager.allocate_page()
    pager.write_page(new_id, page_of(0x33))
    images = {pid: pager.read_page(pid) for pid in pager.dirty_page_ids}
    pager.close()
    assert set(images) == {0, 3}

    steps = [("image", 1, pid, data) for pid, data in images.items()] + [("commit", 1)]
    wal_path = hand_written_wal(db_path, steps)

    recover(db_path, wal_path)
    assert read_db_pages(db_path) == (4, {1: page_of(1), 2: page_of(2), 3: page_of(0x33)})


def test_recover_into_empty_db_file(db_path: Path) -> None:
    """Crash after the WAL fsync of the very first commit: the db file is still empty."""
    pager = Pager(db_path)
    pager.write_page(pager.allocate_page(), page_of(0x44))
    images = {pid: pager.read_page(pid) for pid in pager.dirty_page_ids}
    pager.close()
    assert db_path.stat().st_size == 0

    steps = [("image", 1, pid, data) for pid, data in images.items()] + [("commit", 1)]
    wal_path = hand_written_wal(db_path, steps)
    recover(db_path, wal_path)
    assert read_db_pages(db_path) == (2, {1: page_of(0x44)})


def test_recover_repairs_torn_database_pages(db_path: Path) -> None:
    """Crash in the middle of the db write: some pages new, one half-written."""
    make_base_db(db_path)
    wal_path = hand_written_wal(
        db_path, [("image", 1, 1, page_of(0xAA)), ("image", 1, 2, page_of(0xBB)), ("commit", 1)]
    )
    with open(db_path, "r+b") as f:
        f.seek(1 * PAGE_SIZE)
        f.write(page_of(0xAA))  # page 1 made it
        f.seek(2 * PAGE_SIZE)
        f.write(b"\xBB" * 100)  # page 2 torn after 100 bytes

    recover(db_path, wal_path)
    assert read_db_pages(db_path) == (3, {1: page_of(0xAA), 2: page_of(0xBB)})


def test_recover_is_idempotent(db_path: Path) -> None:
    """Crash during recovery (after redo, before truncate) and recover again: same result."""
    make_base_db(db_path)
    wal_path = hand_written_wal(
        db_path, [("image", 1, 1, page_of(0xAA)), ("commit", 1), ("image", 2, 2, page_of(0xBB)), ("commit", 2)]
    )
    wal_bytes = wal_path.read_bytes()

    recover(db_path, wal_path)
    after_first = db_path.read_bytes()
    wal_path.write_bytes(wal_bytes)  # as if the truncate never happened
    recover(db_path, wal_path)
    assert db_path.read_bytes() == after_first


def test_open_with_recovery_runs_recovery_first(db_path: Path) -> None:
    make_base_db(db_path)
    hand_written_wal(db_path, [("image", 1, 2, page_of(0xCC)), ("commit", 1)])
    pager, log = open_with_recovery(db_path)
    assert pager.read_page(2) == page_of(0xCC)
    assert list(log.records()) == []
    log.close()
    pager.close()


# ===========================================================================
# Failpoints
# ===========================================================================


def test_known_failpoints_match_crash_table() -> None:
    assert KNOWN_FAILPOINTS == {
        "before_wal_write",
        "mid_wal_write",
        "after_wal_fsync",
        "mid_db_write",
        "after_db_fsync",
    }


def test_unknown_failpoint_name_is_rejected() -> None:
    # A typo would otherwise be a failpoint that silently never fires.
    with pytest.raises(ValueError, match="after_wal_fsnyc"):
        failpoint("after_wal_fsnyc")


def test_failpoint_does_nothing_unless_selected(monkeypatch) -> None:
    monkeypatch.delenv(FAILPOINT_ENV_VAR, raising=False)
    failpoint("after_wal_fsync")
    monkeypatch.setenv(FAILPOINT_ENV_VAR, "mid_db_write")
    failpoint("after_wal_fsync")  # a different failpoint is selected


def run_child(code: str, *args: str, failpoint_name: str | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != FAILPOINT_ENV_VAR}
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    if failpoint_name is not None:
        env[FAILPOINT_ENV_VAR] = failpoint_name
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        env=env,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_selected_failpoint_kills_process_immediately() -> None:
    code = (
        "from minidb.failpoints import failpoint\n"
        "print('before', flush=True)\n"
        "failpoint('after_wal_fsync')\n"
        "print('after', flush=True)\n"
    )
    result = run_child(code, failpoint_name="after_wal_fsync")
    assert result.returncode == 1
    assert result.stdout == "before\n"


# Child process: one commit that updates page 1 and allocates page 2.
CHILD_COMMIT = """
import sys
from minidb.wal import commit, open_with_recovery
pager, log = open_with_recovery(sys.argv[1])
pager.write_page(1, bytes([0xBB]) * 4096)
pager.write_page(pager.allocate_page(), bytes([0xCC]) * 4096)
commit(pager, log, txn_id=2)
print("committed")
"""


@pytest.mark.parametrize(
    ("name", "survives"),
    [
        ("before_wal_write", False),
        ("mid_wal_write", False),
        ("after_wal_fsync", True),
        ("mid_db_write", True),
        ("after_db_fsync", True),
    ],
)
def test_crash_at_each_failpoint_matches_crash_table(db_path: Path, name: str, survives: bool) -> None:
    """Kill a real process at each failpoint and check docs/design.md 6.5, row by row.

    First the on-disk state right after the crash ("State on disk" column),
    then the state after recovery ("Result after recovery" column).
    """
    pager, log = open_with_recovery(db_path)
    pager.write_page(pager.allocate_page(), page_of(0xAA))
    commit(pager, log, txn_id=1)
    log.close()
    pager.close()
    base_db = db_path.read_bytes()
    wal_path = wal_path_for(db_path)

    result = run_child(CHILD_COMMIT, str(db_path), failpoint_name=name)
    assert result.returncode == 1, result.stderr
    assert "committed" not in result.stdout

    # --- state on disk at the moment of the crash ---
    wal_bytes = wal_path.read_bytes()
    db_bytes = db_path.read_bytes()
    if name == "before_wal_write":
        assert wal_bytes == b""
        assert db_bytes == base_db
    elif name == "mid_wal_write":
        assert 0 < len(wal_bytes) < PAGE_IMAGE_RECORD_SIZE  # half of the first record
        assert db_bytes == base_db
    else:
        committed = committed_page_images(read_all(wal_path))
        assert set(committed) == {0, 1, 2}  # full txn + COMMIT in the WAL
        if name == "after_wal_fsync":
            assert db_bytes == base_db
        elif name == "mid_db_write":
            assert db_bytes != base_db  # page 0 written ...
            assert db_bytes[PAGE_SIZE : 2 * PAGE_SIZE] == page_of(0xAA)  # ... page 1 not yet
        else:  # after_db_fsync
            assert db_bytes[PAGE_SIZE : 2 * PAGE_SIZE] == page_of(0xBB)

    # --- after recovery ---
    pager, log = open_with_recovery(db_path)
    try:
        if survives:
            assert pager.num_pages == 3
            assert pager.read_page(1) == page_of(0xBB)
            assert pager.read_page(2) == page_of(0xCC)
        else:
            assert pager.num_pages == 2
            assert pager.read_page(1) == page_of(0xAA)
        assert list(log.records()) == []
    finally:
        log.close()
        pager.close()
    assert wal_path.stat().st_size == 0


def test_child_without_failpoint_commits_normally(db_path: Path) -> None:
    pager, log = open_with_recovery(db_path)
    pager.write_page(pager.allocate_page(), page_of(0xAA))
    commit(pager, log, txn_id=1)
    log.close()
    pager.close()

    result = run_child(CHILD_COMMIT, str(db_path))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "committed"
