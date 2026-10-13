"""Failpoints: crash injection hooks for the crash test harness.

``failpoint("name")`` terminates the process immediately with ``os._exit(1)``
when the environment variable MINIDB_FAILPOINT equals ``name``. This lets the
crash test die at exact points in the commit protocol (before_wal_write,
mid_wal_write, after_wal_fsync, mid_db_write, after_db_fsync).
"""
