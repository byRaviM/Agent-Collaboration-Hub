# Keep offline test runs isolated

A clean Windows checkout could lack the parent of the fixed pytest base directory.
Two runs could also clear each other's temporary files. Separately, a substring
check treated expressions such as `not delivery` as consent to run provider tests.

## What changes

- [pytest configuration](../../pyproject.toml) no longer forces a shared base.
  [The test hooks](../../tests/conftest.py) create a private directory under
  `.pytest_cache` before pytest initializes `tmp_path`, then register cleanup.
- Only a trimmed marker expression equal to `live` opts in. A compound expression
  containing that word does not. The guard checks actual pytest markers.

## What to verify

[Policy tests](../../tests/test_test_policy.py) use disposable suites and a dummy
live test that only creates a file. Check that the first and second runs get
different bases, an explicit base is respected, and unrelated expressions never
create the dummy marker file. Additional offline checks covered overlapping
sessions, failure cleanup, and relative and absolute explicit paths.

Cleanup is best effort, not crash recovery. An explicit `--basetemp` follows
pytest's normal clearing behavior: only point it at a disposable directory.
The guard depends on provider tests carrying the live marker.

## Reproduce the focused check

5 tests passed on `a920afe` (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.

```powershell
uv sync --frozen --offline
uv run --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_test_policy.py
```
