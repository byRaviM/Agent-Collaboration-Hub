# Check every eligible worker before the first merge

A successful combined check could hide a worker's failed test. Merging a branch
name also allowed commits added after evidence collection to enter the result.
The first fix still accepted any correctly formatted SHA. An unavailable
second SHA could leave the first change merged and be described as a conflict
with no conflicting files. It also reported only the first failed check, so
reviewers could miss the other workers needing attention.

## What changes

[WorkspaceManager](../../src/hub/workspaces.py) checks the format of each
recorded worker SHA, then requires Git to identify it as a commit in the target
repository (`git cat-file -t`). A missing object or a non-commit raises
`WorkspaceError` naming the worker before the integration worktree is created.
This is a preflight, not a guarantee against later Git errors or conflicts.

Once preflight succeeds, a nonzero exit, timeout or failed launch blocks every
merge and skips combined verification. The notes name all failed workers.
Timeouts and launch failures have no invented exit code. A worker with no check
configured remains eligible. Merges use the recorded SHA, not the moving branch.

[The scheduler](../../src/hub/scheduler.py) records each completed worker's
check in the JSON and Markdown evidence: passed, failed with an exit code,
timed out, could not start, or not configured. The summaries intentionally
exclude commands, launch error details and captured output. These remain
available in the individual worker evidence.
A failing combined check leaves the merged worktree for inspection but reports
`tests_failed`. Without a combined command the status is `merged`, not `verified`.

## What to verify

[Workspace tests](../../tests/test_workspaces.py) put the failed worker second:
the integration checkout should remain at the base, even with a combined check
that would pass. Advance a worker branch after collecting evidence and confirm
the merged file still has the recorded version. Replace a second SHA with a
missing ID or an existing tree object and verify no merge command is attempted.

[Integration tests](../../tests/test_integration.py) run a fake scheduler batch
with three failures, a pass and an unconfigured check. Confirm both report
formats show every outcome and neither includes private command details.

The scheduler submits completed, in-scope workers only. A verified integration
is not proof that every assigned task succeeded. Inspect incomplete tasks and
out-of-scope edits separately; the original checkout is not the integration tree.

## Reproduce the focused check

19 focused tests passed on Windows with Python 3.13. Run from the repository
root in a fresh worktree with the locked dependencies cached:

```powershell
uv sync --frozen --offline
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_workspaces.py tests/test_scheduler.py tests/test_integration.py
```
