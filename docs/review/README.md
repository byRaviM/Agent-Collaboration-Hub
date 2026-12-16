# Review the Agent Collaboration Hub fixes

The follow-up integrates the fixes below on top of `b004f98`, the previously
reviewed five-patch build plus its original review notes. Compare against
`b004f98` for the new changes only, or against `35c1b12` for the entire review.
Do not merge the individual patch branches into the combined result again.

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
passed 103 offline tests. The integrated follow-up passed **117 offline tests**
and Ruff. These commands assume that the locked dependencies are cached:

```powershell
git diff --stat b004f98..HEAD
git diff --check 35c1b12..HEAD
uv sync --offline --frozen
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q
uv run --offline --no-sync ruff check .
```

A separate offline check used two Windows clients on one run. The second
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
