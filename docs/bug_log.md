# Bug Log

Format: `## <short title>` then **Symptom:** ... **Root cause:** ... **Fix:** ... **Caught by test:** ...

## Test helper shadowed `wal.commit`
**Symptom:** 10 new tests failed with `TypeError: commit() got multiple values for argument 'txn_id'`.
**Root cause:** `tests/test_wal.py` defined a helper `commit(lsn, txn_id)` (builds an expected COMMIT `LogRecord`) after importing `commit` from `minidb.wal`; the later definition silently replaced the import.
**Fix:** renamed the helper to `commit_record`.
**Caught by test:** the commit and crash tests themselves now call the real `wal.commit`; any future shadowing fails them the same way.

## Crash harness crashed instead of reporting an unreadable database
**Symptom:** with a deliberately broken recovery (redo of uncommitted transactions), the harness died with a `PagerError` traceback and printed no summary.
**Root cause:** `scan_batches` only caught `BTreeError`; reading a page past the end of the recovered file raises `PagerError`.
**Fix:** any exception during recovery, reopen, the invariant check or the scan is now reported as a violation of check (1), and the harness exits 1 with its summary.
**Caught by test:** re-running the same broken version now prints `VIOLATION ... (1) database unreadable after recovery` and exits 1 (verified by hand; the deliberately broken versions are not part of the suite).

## Uncaught `SQLSyntaxError` printed "<no detail available>" with a misplaced caret
**Symptom:** an uncaught error from `tokenize("SELECT # FROM t")` printed the traceback line `SQLSyntaxError: <no detail available>`, a caret one character left of the `#`, and later a run of carets to the end of the line.
**Root cause:** Python formats `SyntaxError` tracebacks from `msg`, `text`, `offset` (1-based column) and `end_offset`, not from `str()`. The first version stored a 0-based `offset` and never set `msg`/`end_offset`.
**Fix:** `SQLSyntaxError` calls `SyntaxError.__init__(msg, (None, line, column, line_text, line, column + 1))` and exposes the 1-based character position as `position`.
**Caught by test:** `test_uncaught_error_prints_like_a_python_syntax_error` formats the exception with `traceback.format_exception_only` and checks the message and a single caret under the error.

## Ctrl-C in the middle of a statement let the next commit make it durable
**Symptom:** found while designing the REPL's Ctrl-C handling, then reproduced by a test: an auto-commit `INSERT` of row 1 interrupted by `KeyboardInterrupt` after its B+ Tree insert, followed by an `INSERT` of row 2. After reopening, *both* rows were in the database, although the first statement had failed.
**Root cause:** `Database._run` cleaned up with `except Exception`, but `KeyboardInterrupt` derives from `BaseException`, not `Exception`. The interrupted statement's dirty pages stayed in the pager cache, and the next statement's `wal.commit()` logged and wrote every dirty page, including them. Inside `BEGIN`, the transaction stayed open with a half-done statement in it.
**Fix:** `_run` catches `BaseException`. In auto-commit mode the statement's pages are discarded and the interrupt is re-raised. Inside a transaction a statement that had changed pages rolls the transaction back as before, but a non-`Exception` (Ctrl-C) is re-raised as itself instead of being turned into `TransactionAbortedError`, so it still means "interrupted". The REPL catches it and says whether the statement or the whole transaction was lost.
**Caught by test:** `test_interrupted_auto_commit_statement_is_not_committed_by_the_next_one` and `test_interrupted_statement_in_transaction_rolls_it_back` (`tests/test_txn.py`) fail on the old code; `test_ctrl_c_during_a_statement_interrupts_only_that_statement` (`tests/test_repl.py`) checks the same thing through the REPL.
