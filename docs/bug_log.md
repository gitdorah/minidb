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
