# Review the five fixes

Compare the combined branch `dot/agent-hub-priorities-20261216` with its base
`35c1b12`. It already contains all five fixes. Review this branch as a unit or
inspect each topic separately; do **not** apply the same patches twice.
The standalone and combined commit IDs differ because the fixes were cherry-picked.

| Review note | Standalone branch | Fix commit | Combined commit |
| --- | --- | --- | --- |
| [Offline test isolation](offline-tests.md) | `dot/fix-offline-tests-20261216` | `a920afe` | `4c7abb0` |
| [Atomic SQLite upgrades](atomic-migrations.md) | `dot/fix-atomic-migrations-20261216` | `dcd519a` | `d521625` |
| [Report privacy](report-privacy.md) | `dot/fix-report-privacy-20261216` | `d46e5d6` | `ac2c24d` |
| [Leadership acknowledgement](handover-ack.md) | `dot/fix-handover-ack-20261216` | `d2d2fa2` | `be27e22` |
| [Integration gate](integration-gate.md) | `dot/fix-integration-gate-20261216` | `66bc5f3` | `4868620` |

## Combined verification

In a fresh Windows worktree at `4868620`, Python 3.13 ran **103 offline tests**
successfully and Ruff passed. The commands below assume cached dependencies.
The individual notes give smaller reproductions and identify additional checks
that are not part of those focused commands.

```powershell
git diff --stat 35c1b12..HEAD
git diff --check 35c1b12..HEAD
uv sync --frozen --offline
uv run --no-sync pytest -m "not live" --ignore=tests/live -q
uv run --no-sync ruff check .
```

These checks use committed files only. They do not cover private working changes
or live provider behavior. For cross-cutting review, check that the handover and
report flows still agree on persisted state, that worker failures remain visible
in exported summaries, and that retries after database errors are safe.
The handover note identifies a separate risk with overlapping proposals;
the migration note distinguishes rollback from first-open lock contention.
