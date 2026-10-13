"""SQL executor: runs AST statements against the catalog, B+ Tree, and txn layer.

Responsible for choosing a plan (index point lookup, index range scan, or full
scan with filter) and for producing result rows. This is MiniDB's entire
"query optimizer": use the primary key index if the WHERE clause allows it,
otherwise scan.
"""
