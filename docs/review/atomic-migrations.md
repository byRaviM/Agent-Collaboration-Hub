# Commit each migration and its version together

An upgrade could add a column and change data, fail later in the script, and
leave the database altered without a corresponding version record. A retry
could then try to add the same column again. The old SQLite connection mode
allowed `executescript` to commit the pending transaction before running SQL.

## What changes

[HubStore](../../src/hub/db.py) uses native SQLite autocommit with explicit SQL
transaction control. After bootstrapping the migration ledger, it takes a
`BEGIN IMMEDIATE` write lock for **each file**, checks for the version under that
lock, runs the SQL, and confirms the version exists after insertion. A trigger
that silently skips the insert must roll back the file, too. A failed
initialization closes the connection. Earlier successful files stay applied.

Two failure paths also affect ordinary use:

- A deferred constraint can fail at commit, leaving the transaction open and
  blocking the next write. The store now rolls back on errors in the body
  **or at commit**, so a subsequent write can use the same connection.
- Simultaneous first opens can contend when switching to write-ahead logging
  (WAL), even with SQLite's busy handler. Only WAL setup retries transient
  SQLite busy/locked errors, for up to five seconds; other errors surface
  immediately. Normal operations retain SQLite's five-second busy timeout.
  The store never retries an entire transaction or migration script.

## What to verify

[Migration tests](../../tests/test_migrations.py) cover a late script error,
explicitly rejected and silently skipped version inserts, and a corrected retry.
Compare schema, data **and** ledger: the failed file must leave none of its
changes. Two concurrent reopens must not apply an upgrade twice. Four
synchronized first opens must observe the same bundled schema in WAL mode.
An exclusive lock tests retry and expiry without timing assumptions; a
read-only database must fail without retrying. A deferred foreign-key failure
at project registration must leave no project and allow a subsequent write
on the same store.

This is not a repair tool for databases already left partially migrated.
Bundled scripts must leave transaction control to the store. Review other
writers for reliance on implicit commits whenever changing connection mode.
A persistent lock can still prevent startup after the retry budget expires.

## Reproduce the focused check

Run from a fresh worktree with Python 3.13 and the locked dependencies cached.
These tests use disposable databases and no live providers.

```powershell
uv sync --frozen --offline
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_migrations.py tests/test_store.py
```
