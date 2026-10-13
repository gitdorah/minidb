"""Failpoints: crash injection hooks for the crash test harness.

``failpoint("name")`` terminates the process immediately with ``os._exit(1)``
when the environment variable MINIDB_FAILPOINT equals ``name``. This lets the
crash test die at exact points in the commit protocol (before_wal_write,
mid_wal_write, after_wal_fsync, mid_db_write, after_db_fsync).

Why ``os._exit`` and not ``sys.exit`` or an exception: ``os._exit`` ends the
process on the spot, with no ``finally`` blocks, no ``atexit`` handlers and no
flushing of Python's file buffers. That is as close as a test can get to a
power cut or ``kill -9``. Consequence for callers: bytes still sitting in a
Python buffer are lost, so code that wants a crash to leave data in the file
must ``flush()`` it to the OS before calling ``failpoint``.
"""

from __future__ import annotations

import os

FAILPOINT_ENV_VAR = "MINIDB_FAILPOINT"

# One entry per row of the crash table in docs/design.md 6.5.
KNOWN_FAILPOINTS = frozenset(
    {
        "before_wal_write",
        "mid_wal_write",
        "after_wal_fsync",
        "mid_db_write",
        "after_db_fsync",
    }
)


def failpoint(name: str) -> None:
    """Exit the process immediately if MINIDB_FAILPOINT equals ``name``.

    The environment is read on every call (not cached at import) so tests can
    change it at run time. An unknown name raises ValueError: a misspelled
    failpoint would otherwise never fire, and a crash test using it would
    pass without testing anything.
    """
    if name not in KNOWN_FAILPOINTS:
        raise ValueError(f"unknown failpoint {name!r}; known: {sorted(KNOWN_FAILPOINTS)}")
    if os.environ.get(FAILPOINT_ENV_VAR) == name:
        os._exit(1)
