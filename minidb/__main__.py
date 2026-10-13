"""REPL entry point: ``python -m minidb mydb.db``.

Reads SQL statements from the user, hands them to the SQL executor, and prints
results. Owns only user interaction; it contains no storage or query logic.
"""
