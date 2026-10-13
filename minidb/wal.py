"""Write-Ahead Log: page-image log records, fsync, and crash recovery.

Responsible for appending PAGE_IMAGE and COMMIT records (with CRC32) to the
.wal file, forcing them to disk, and on open redoing only committed
transactions into the database file before truncating the log.
Recovery model: no-steal, redo-only, page-image WAL.

Record layout (docs/design.md 6.2), little-endian:

    lsn u64 | txn_id u32 | type u8 | payload_len u32 | payload | crc32 u32

    PAGE_IMAGE payload: page_id u32 + the full 4096-byte page after the change
    COMMIT payload:     empty

The CRC covers every byte of the record before it. A record is accepted only
if it is complete, has a known type, the exact payload length for that type,
and a matching CRC. Reading stops at the first record that fails any check:
after a damaged record we cannot know where the next one would start.

This module holds both halves of the protocol:
- commit(): log dirty pages, fsync the log, then write the database (6.3).
- recover(): redo committed transactions from the log into the database (6.4).
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Iterable, Iterator

from minidb.failpoints import failpoint
from minidb.pager import PAGE_SIZE, Pager

RECORD_HEADER = struct.Struct("<QIBI")  # lsn, txn_id, type, payload_len
CRC = struct.Struct("<I")
PAGE_ID = struct.Struct("<I")
U32_MAX = 2**32 - 1


class RecordType(IntEnum):
    # 0 is deliberately unused: a region of the file that was never written
    # reads as zeros, and must not parse as a valid record type.
    PAGE_IMAGE = 1
    COMMIT = 2


# Each type has exactly one legal payload length. Checking it before reading
# the payload means a corrupt length can never make us read gigabytes.
PAYLOAD_LEN = {
    RecordType.PAGE_IMAGE: PAGE_ID.size + PAGE_SIZE,
    RecordType.COMMIT: 0,
}


@dataclass(frozen=True)
class LogRecord:
    """One decoded log record. page_id and page_data are None for COMMIT."""

    lsn: int
    txn_id: int
    type: RecordType
    page_id: int | None
    page_data: bytes | None


class WALError(Exception):
    """Raised when the log is used after close()."""


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _read_valid_records(path: Path) -> Iterator[tuple[LogRecord, int]]:
    """Yield (record, byte offset where it ends) for the valid prefix of the log.

    Uses its own read handle so reading never moves the append position.
    """
    with open(path, "rb") as f:
        end = 0
        while True:
            header = f.read(RECORD_HEADER.size)
            if len(header) < RECORD_HEADER.size:
                return  # clean end of log, or a torn header
            lsn, txn_id, raw_type, payload_len = RECORD_HEADER.unpack(header)
            if raw_type not in PAYLOAD_LEN.keys() or payload_len != PAYLOAD_LEN[RecordType(raw_type)]:
                return  # garbage: unknown type or impossible length
            payload = f.read(payload_len)
            crc_bytes = f.read(CRC.size)
            if len(payload) < payload_len or len(crc_bytes) < CRC.size:
                return  # torn: the record was cut off
            if CRC.unpack(crc_bytes)[0] != zlib.crc32(header + payload):
                return  # damaged: some byte changed after it was written

            record_type = RecordType(raw_type)
            if record_type == RecordType.PAGE_IMAGE:
                (page_id,) = PAGE_ID.unpack_from(payload)
                record = LogRecord(lsn, txn_id, record_type, page_id, payload[PAGE_ID.size :])
            else:
                record = LogRecord(lsn, txn_id, record_type, None, None)
            end += RECORD_HEADER.size + payload_len + CRC.size
            yield record, end


def committed_page_records(records: Iterable[LogRecord]) -> list[LogRecord]:
    """PAGE_IMAGE records of committed transactions, in LSN order.

    A transaction counts as committed only if its COMMIT record is in the
    valid prefix of the log. Images of any other transaction are skipped:
    with no-steal they never reached the database, so there is nothing to undo.
    """
    records = list(records)
    committed = {r.txn_id for r in records if r.type == RecordType.COMMIT}
    return [r for r in records if r.type == RecordType.PAGE_IMAGE and r.txn_id in committed]


def committed_page_images(records: Iterable[LogRecord]) -> dict[int, bytes]:
    """Final committed image of each page: what the database must contain after redo.

    Same result as replaying committed_page_records() in LSN order, because
    each image is a full page and the later one simply overwrites the earlier.
    """
    return {r.page_id: r.page_data for r in committed_page_records(records)}  # type: ignore[misc]


# ---------------------------------------------------------------------------
# The log file
# ---------------------------------------------------------------------------


class WAL:
    """Append-only log file of PAGE_IMAGE and COMMIT records."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """Open or create the log, and cut off any torn tail.

        The tail must go before anything is appended: otherwise new records
        would sit behind garbage that the reader stops at, and even fsynced
        COMMITs written later would be invisible to recovery. The cut is not
        fsynced; if it is lost in a crash, the next open simply cuts again.
        """
        self.path = Path(path)
        self._file = open(self.path, "r+b" if self.path.exists() else "w+b")

        valid_end, last_lsn = 0, 0
        for record, end in _read_valid_records(self.path):
            valid_end, last_lsn = end, record.lsn
        if self.path.stat().st_size > valid_end:
            self._file.truncate(valid_end)
        self._next_lsn = last_lsn + 1

    def records(self) -> Iterator[LogRecord]:
        """Iterate over the valid records from the start of the log."""
        self._check_open()
        for record, _ in _read_valid_records(self.path):
            yield record

    # -- appending ---------------------------------------------------------

    def append_page_image(self, txn_id: int, page_id: int, data: bytes) -> int:
        """Log the full after-image of one page. Returns the record's LSN."""
        _check_u32("txn_id", txn_id)
        _check_u32("page_id", page_id)
        if len(data) != PAGE_SIZE:
            raise ValueError(f"page image must be exactly {PAGE_SIZE} bytes, got {len(data)}")
        return self._append(txn_id, RecordType.PAGE_IMAGE, PAGE_ID.pack(page_id) + bytes(data))

    def append_commit(self, txn_id: int) -> int:
        """Log that ``txn_id`` committed. Returns the record's LSN."""
        _check_u32("txn_id", txn_id)
        return self._append(txn_id, RecordType.COMMIT, b"")

    def _append(self, txn_id: int, record_type: RecordType, payload: bytes) -> int:
        """Encode one record and hand it to the OS (no fsync).

        The record is written in two halves with the ``mid_wal_write``
        failpoint between them, so the crash test can produce a genuinely
        torn record. Each half is flushed from Python's buffer to the OS;
        otherwise a crash would lose it and the tear would never reach the file.
        """
        self._check_open()
        lsn = self._next_lsn
        body = RECORD_HEADER.pack(lsn, txn_id, record_type, len(payload)) + payload
        record = body + CRC.pack(zlib.crc32(body))

        half = len(record) // 2
        self._file.seek(0, os.SEEK_END)
        self._file.write(record[:half])
        self._file.flush()
        failpoint("mid_wal_write")
        self._file.write(record[half:])
        self._file.flush()

        self._next_lsn += 1
        return lsn

    # -- durability --------------------------------------------------------

    def fsync(self) -> None:
        """Force every appended record to stable storage.

        Until this returns, records are only in the OS cache and a power cut
        could lose them. After it returns, a COMMIT in the log is durable.
        """
        self._check_open()
        self._file.flush()
        os.fsync(self._file.fileno())

    def truncate(self) -> None:
        """Empty the log.

        Not fsynced: if a crash undoes the truncation, recovery redoes
        transactions that are already in the database, which is harmless
        because redo writes whole page images (idempotent).
        """
        self._check_open()
        self._file.truncate(0)
        self._file.seek(0)

    def close(self) -> None:
        """Close the file. Safe to call twice."""
        if not self._file.closed:
            self._file.close()

    def _check_open(self) -> None:
        if self._file.closed:
            raise WALError(f"WAL {self.path} is closed")


def _check_u32(name: str, value: int) -> None:
    if not 0 <= value <= U32_MAX:
        raise ValueError(f"{name} {value} does not fit in an unsigned 32-bit integer")


# ---------------------------------------------------------------------------
# Commit protocol (docs/design.md 6.3)
# ---------------------------------------------------------------------------


def commit(pager: Pager, wal: WAL, txn_id: int) -> None:
    """Make every dirty page in ``pager`` durable, write-ahead-log first.

    1. append a PAGE_IMAGE for every dirty page (page 0 included)
    2. append COMMIT
    3. fsync the WAL           <- from here on the transaction is durable
    4. write the pages to the database file
    5. fsync the database file (4 and 5 are pager.flush())
    6. truncate the WAL

    A crash anywhere before 3 completes loses the transaction (no COMMIT in
    the log); a crash anywhere after it is repaired by recover(). With no
    dirty pages there is nothing to make durable, so nothing is written.
    """
    dirty = pager.dirty_page_ids
    if not dirty:
        return

    failpoint("before_wal_write")
    for page_id in dirty:
        wal.append_page_image(txn_id, page_id, pager.read_page(page_id))
    wal.append_commit(txn_id)
    wal.fsync()
    failpoint("after_wal_fsync")

    pager.flush()  # contains the mid_db_write failpoint
    failpoint("after_db_fsync")

    wal.truncate()


# ---------------------------------------------------------------------------
# Recovery (docs/design.md 6.4)
# ---------------------------------------------------------------------------


def wal_path_for(db_path: str | os.PathLike[str]) -> Path:
    """The WAL lives next to the database: minidb.db -> minidb.wal."""
    return Path(db_path).with_suffix(".wal")


def recover(db_path: str | os.PathLike[str], wal_path: str | os.PathLike[str]) -> int:
    """Redo committed transactions from the WAL into the database file.

    1. read the valid prefix of the log (CRC-checked, stops at a torn tail)
    2. find the transactions that have a COMMIT record
    3. write their page images into the database file, in LSN order
    4. fsync the database file, then truncate the log

    Writes the file directly, not through a Pager: after a crash in the
    middle of a database write, page 0 itself may be stale or the file may be
    shorter than its header claims, and the Pager may refuse to open it.
    Every image is a full page, so running this twice gives the same result;
    a crash during recovery is repaired by the next recovery.

    Returns the number of page images written (0 if there was nothing to redo).
    """
    db_path, wal_path = Path(db_path), Path(wal_path)
    if not wal_path.exists():
        return 0

    log = WAL(wal_path)
    try:
        to_redo = committed_page_records(log.records())
        if to_redo:
            with open(db_path, "r+b" if db_path.exists() else "w+b") as db_file:
                for record in to_redo:
                    db_file.seek(record.page_id * PAGE_SIZE)  # type: ignore[operator]
                    db_file.write(record.page_data)  # type: ignore[arg-type]
                db_file.flush()
                os.fsync(db_file.fileno())
        log.truncate()
    finally:
        log.close()
    return len(to_redo)


def open_with_recovery(db_path: str | os.PathLike[str]) -> tuple[Pager, WAL]:
    """Open a database the safe way: recover first, then open pager and WAL.

    This is the entry point the rest of the engine should use. Opening a
    Pager directly skips recovery and may show a half-written database.
    """
    wal_path = wal_path_for(db_path)
    recover(db_path, wal_path)
    return Pager(db_path), WAL(wal_path)
