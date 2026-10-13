"""Write-Ahead Log: page-image log records, fsync, and crash recovery.

Responsible for appending PAGE_IMAGE and COMMIT records (with CRC32) to the
.wal file, forcing them to disk, and on open redoing only committed
transactions into the database file before truncating the log.
Recovery model: no-steal, redo-only, page-image WAL.
"""
