"""B+ Tree index over pager page ids.

Responsible for ordered storage of (64-bit signed integer key -> row bytes):
insert, point search, range scan via the leaf chain, and delete. Reads and
writes nodes only through the pager. Knows nothing about SQL or table schemas.
"""
