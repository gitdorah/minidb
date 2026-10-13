"""Transactions: BEGIN / COMMIT / ROLLBACK and auto-commit (single writer).

Responsible for running the commit protocol (log dirty pages, fsync WAL, write
pages to the database file, fsync it, truncate WAL) and for rollback, which
simply discards dirty pages from the pager cache.
"""
