"""Benchmarks: ``python benchmarks/run.py``.

Measures indexed lookup vs full scan, range scans, and commit cost with and
without fsync, with SQLite as a baseline. Writes CSV and PNG files to
benchmarks/out/. matplotlib and sqlite3 are allowed here only.
"""
