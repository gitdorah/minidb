# Bug Log

Format: `## <short title>` then **Symptom:** ... **Root cause:** ... **Fix:** ... **Caught by test:** ...

## Test helper shadowed `wal.commit`
**Symptom:** 10 new tests failed with `TypeError: commit() got multiple values for argument 'txn_id'`.
**Root cause:** `tests/test_wal.py` defined a helper `commit(lsn, txn_id)` (builds an expected COMMIT `LogRecord`) after importing `commit` from `minidb.wal`; the later definition silently replaced the import.
**Fix:** renamed the helper to `commit_record`.
**Caught by test:** the commit and crash tests themselves now call the real `wal.commit`; any future shadowing fails them the same way.
