# Review the Agent Collaboration Hub fixes

Compare against `15a7ce9` for the latest repairs only, `b004f98` for both
follow-ups, or `35c1b12` for the entire change set. The combined branch
already includes the fixes below; do not merge the worker branches again.

## Merge-readiness repairs

| Review area | The failure to rule out | What to check |
| --- | --- | --- |
| [Handover recovery](handover-ack.md) | A failed final SQLite write could leave the run paused after the lock cleared. | Retry a transfer once storage recovers. The interrupted key must not trigger a second ACK request. A fresh key can start a new transfer. A competing request authorized under the previous lead must not commit. |
| [Dispatch admission](dispatch-handover-guard.md) | A request from the outgoing lead could pass an early check and create work after leadership changed. | Race a transfer with both consult and delegate. Reject stale work and invalid requests without leaving an assignment, attempt or consumed action ID. |
| [Worker change scope](integration-gate.md) | A rename could hide the removal of a file outside the worker's allowed paths. | Check both paths for staged and committed renames. The scheduler must only integrate in-scope changes. |

A second SQLite writer held a lock through both acceptance and rejection in
separate runs with two Windows clients. Clearing the lock alone does not lift
the pause. We tested both retry orders: the original key first, then a fresh
one, and the reverse. Each led to just one committed decision. Delayed consult
and delegate calls failed after transfer; the new lead could reuse the same
action ID. Corrected requests also worked after submitting an empty, missing or
null prompt. When two clients raced to transfer, only the first admitted
handover committed, even when the other request omitted its generation.
Jobs admitted before the pause may continue across it.

In a disposable Git repository, one worker committed a rename while a sibling
changed another file. The scheduler integrated only the sibling's change when
the first worker lacked permission to remove the source. With both paths
allowed, both edits were integrated. A verified result refers to the eligible
changes, not all assigned tasks.

## Follow-up after the first review

| Review area | What to verify |
| --- | --- |
| [Leadership](handover-ack.md) | A competing transfer cannot release the pending transfer's pause. A late acknowledgement cannot change the lead. |
| [Report privacy](report-privacy.md) | Long generated text no longer causes repeated email scans; both report formats stay masked. |
| [Integration](integration-gate.md) | Every recorded worker commit is checked before any merge. Reports show each completed worker's check result. |
| [SQLite](atomic-migrations.md) | A failed commit leaves the connection reusable. First opens retry transient WAL locks for up to five seconds. A missing migration marker prevents commit. |

## Original patches

These historical IDs identify the original standalone and combined patches,
not the follow-ups above. They differ because the fixes were cherry-picked.

| Review note | Standalone branch | Fix commit | Combined commit |
| --- | --- | --- | --- |
| [Offline test isolation](offline-tests.md) | `dot/fix-offline-tests-20261216` | `a920afe` | `4c7abb0` |
| [Atomic SQLite upgrades](atomic-migrations.md) | `dot/fix-atomic-migrations-20261216` | `dcd519a` | `d521625` |
| [Report privacy](report-privacy.md) | `dot/fix-report-privacy-20261216` | `d46e5d6` | `ac2c24d` |
| [Leadership acknowledgement](handover-ack.md) | `dot/fix-handover-ack-20261216` | `d2d2fa2` | `be27e22` |
| [Integration gate](integration-gate.md) | `dot/fix-integration-gate-20261216` | `66bc5f3` | `4868620` |

## Combined verification

In an isolated Windows worktree on Python 3.13, the original `b004f98` baseline
passed 103 offline tests. The first follow-up at `15a7ce9` passed 117.
The current candidate passed **143 offline tests** and Ruff. The commands below
assume the locked dependencies are cached:

```powershell
git diff --stat 15a7ce9..HEAD
git diff --check 35c1b12..HEAD
uv sync --offline --frozen
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q
uv run --offline --no-sync ruff check .
```

The first follow-up also tested two Windows clients on one run. The second
transfer was refused without lifting the first pause, a late acknowledgement
failed, and replay after service restart did not add another decision.
Both report formats showed an exit-7 check and a check that could not start,
without copying command output. An ordinary write after a deferred constraint
failure succeeded on the same connection and survived restart.

Another check opened ten fresh databases from four threads each. All 40
opens succeeded with matching schemas and migration records. This is a
contention check, not a guarantee against persistent locks.

The checks used fake adapters, disposable databases and local Git fixtures,
not live providers, production data or unpublished checkout changes. The
[offline test policy](offline-tests.md) is unchanged. Each topic note
describes its narrower tests and limits.
