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

## Renames and file ownership

A staged or committed rename previously surfaced only its destination. A worker
allowed to write the destination could therefore remove a file it did not own
and still appear eligible. Evidence now asks Git for both worktree status and
the net committed diff from the base with rename detection disabled. A move
counts as a deletion plus an addition. NUL-delimited records preserve spaces
and Unicode names; leading spaces in ownership rules are significant too.

The scheduler checks both paths. A worker that owns only the destination is
flagged for review and excluded, while a worker that owns both paths remains
eligible. This is an audit of the reported changes, not a filesystem sandbox or
a record of every temporary edit. The lower-level merge operation still expects
the caller to select eligible workers.

The focused suite exercises unstaged, staged and committed moves, including a
filename with a leading space. Scheduler tests use a real Git move in an
isolated worker: destination-only ownership skips integration, while ownership
of both names permits verification without changing the original checkout.

## Reproduce the focused check

24 focused tests passed on Windows with Python 3.13. Run from the repository
root in a fresh worktree with the locked dependencies cached:

```powershell
uv sync --frozen --offline
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_workspaces.py tests/test_scheduler.py tests/test_integration.py
```
