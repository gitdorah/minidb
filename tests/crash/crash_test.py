"""Crash consistency harness: ``python tests/crash/crash_test.py --runs 200``.

Runs workloads in a child process with MINIDB_FAILPOINT set so it dies at a
chosen point in the commit protocol, then reopens the database and checks that
every committed transaction is present and no uncommitted one is visible.
"""
