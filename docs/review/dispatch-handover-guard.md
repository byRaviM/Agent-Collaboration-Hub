# Admit a consult or delegation under the authorized lead

## Why this matters

The service checked leadership and the handover pause before resolving the
workspace. Another client could complete a transfer between that check and
assignment creation. The old lead could then start new work that the incoming
lead had not seen in the handover. Separate writes for actions, assignments
and attempts could also leave a queued assignment without a matching job.

## What changed

[HubService](../../src/hub/service.py) carries the run it authorized into
[HubStore.dispatch_attempt](../../src/hub/db.py). For a consult or delegation,
a single SQLite write transaction checks the project and run, lead profile,
generation and pause before admitting work. A handover that wins that race
causes the request to fail with `policy_denied`. The rejected request leaves
no action, assignment or attempt and does not start the adapter.

The service validates the adapter's actual turn request before doing any
job writes. A rejected request (for example, an empty, null or missing prompt) can be
corrected and retried with the same identifiers.

An admitted job reserves its optional action ID, assignment and attempt in
the same transaction. A failed insert rolls all three back. A retry of an
existing idempotency key in the same run returns the original job **and**
assignment rather than creating a second assignment. Explicit duplicate
action IDs are still rejected, and an attempt key from another run is not
a valid replay. Scheduling happens only for a newly committed job, after
releasing the database lock.

## Review and limits

- Admission, not the instant an adapter begins execution, is the ordering
  point. Already admitted jobs may run across a handover and report back
  to the active lead. See the [handover notes](handover-ack.md).
- Callers may omit the generation for compatibility. Such a request binds to
  the generation seen at authorization. To detect a stale request sent
  **after** a transfer, the client must supply the generation it observed.
- This change is scoped to the lead's consult and delegate RPCs. Existing
  lower-level attempts on scheduler or discussion assignments keep their
  original interface. It does not add provider calls or a schema migration.

[Offline regressions](../../tests/test_dispatch_handover_guard.py) exercise
two Windows named-pipe clients with a fake adapter. Barriers force a transfer
to win either before or during acknowledgement and exercise concurrent
same-key requests. Check for zero orphan assignments, a reusable action after
failure, and exactly one attempt and adapter start for a successful replay.

```powershell
uv sync --offline --frozen
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_dispatch_handover_guard.py tests/test_handover.py tests/test_transport.py tests/test_store.py
```
