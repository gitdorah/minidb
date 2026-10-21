"""MiniDB: a small, educational, disk-based database engine in pure Python.

Layers, bottom to top: pager (4 KB pages), WAL (logging and recovery),
B+ Tree, catalog, transactions (``txn.Database``), SQL (tokenizer, parser,
executor), and the REPL (``python -m minidb mydb.db``). docs/design.md
explains each one.
"""
