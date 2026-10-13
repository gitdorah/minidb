"""Pager: fixed-size 4096-byte page I/O for the single database file.

Responsible for reading and writing pages by page id, the in-memory page cache,
the dirty-page set, page allocation, and the header page (page 0). Follows a
no-steal policy: dirty pages are never written to the database file before
commit. Knows nothing about B+ Trees, rows, or SQL.
"""
