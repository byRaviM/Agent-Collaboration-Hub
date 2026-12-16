# Commit each migration and its version together

An upgrade could add a column and change data, fail later in the script, and
leave the database altered without a corresponding version record. A retry
could then try to add the same column again. The old SQLite connection mode
allowed `executescript` to commit the pending transaction before running SQL.

## What changes

[HubStore](../../src/hub/db.py) uses native SQLite autocommit with explicit SQL
transaction control. After bootstrapping the migration ledger, it takes a
`BEGIN IMMEDIATE` write lock for **each file**, checks for the version under that
lock, runs the SQL and records the version before committing. A failed
initialization closes the connection. Earlier successful files stay applied.

## What to verify

[Migration tests](../../tests/test_migrations.py) cover a late script error,
a rejected version insert, successful retry and two concurrent openers. Compare
schema, data **and** ledger: the failed file must leave none of its changes,
and a racing opener must not apply a successful upgrade twice. Additional
offline checks reproduced the original partial change and exercised a deferred
foreign-key failure at commit and normal store rollback.

This is not a repair tool for databases already left partially migrated.
Bundled scripts must leave transaction control to the store. Review other
writers for reliance on implicit commits whenever changing connection mode.
Concurrent first opens can still contend during the pre-existing WAL setup,
before migration starts. Atomic upgrades do not imply lock-free startup.

## Reproduce the focused check

6 tests passed on `dcd519a` (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.
The standalone branch needs the cache parent before pytest starts.

```powershell
uv sync --frozen --offline
New-Item -ItemType Directory -Force .pytest_cache | Out-Null
uv run --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_migrations.py tests/test_store.py
```
