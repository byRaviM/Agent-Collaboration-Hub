# Check every eligible worker before the first merge

A successful combined check could hide a worker's failed test. Merging a branch
name also allowed commits added after evidence collection to enter the result.
A reviewer needs to know which checks ran and which revisions were merged.

## What changes

[WorkspaceManager](../../src/hub/workspaces.py) validates recorded commit IDs
and checks the entire submitted batch before merging any of it. A nonzero
exit, timeout or failed launch blocks all merges and skips combined verification.
Timeouts and launch failures have no invented exit code. A worker with no check
configured remains eligible. Merges use the recorded SHA, not the moving branch.

[The scheduler](../../src/hub/scheduler.py) reports the actual failure stage.
A failing combined check leaves the merged worktree for inspection but reports
`tests_failed`. Without a combined command the status is `merged`, not `verified`.

## What to verify

[Workspace tests](../../tests/test_workspaces.py) put the failed worker second:
the integration checkout should remain at the base, even with a combined check
that would pass. Advance a worker branch after collecting evidence and confirm
the merged file still has the recorded version. Additional fake-adapter checks
covered combined failures, missing checks and excluded out-of-scope work.

The scheduler submits completed, in-scope workers only. A verified integration
is not proof that every assigned task succeeded. Inspect incomplete tasks and
out-of-scope edits separately; the original checkout is not the integration tree.

## Reproduce the focused check

13 tests passed on `66bc5f3` (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.
The standalone branch needs the cache parent before pytest starts.

```powershell
uv sync --frozen --offline
New-Item -ItemType Directory -Force .pytest_cache | Out-Null
uv run --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_workspaces.py tests/test_scheduler.py
```
