"""Catalog: table schemas and the root page id of each table's B+ Tree.

Responsible for creating tables, validating schemas (INT and TEXT columns,
exactly one INT PRIMARY KEY), and persisting schema metadata so it survives
reopening the database.
"""
