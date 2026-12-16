# Serialize leadership changes and require a timely, explicit acknowledgement

Previously an ambiguous reply could transfer leadership, cancelling a second
proposal could clear the first proposal's pause, and a delayed success could
change the lead after the acknowledgement deadline. During such a pause gap
the service could assign work under the wrong generation.

## How the fix works

- [HubStore.create_handover_proposal](../../src/hub/db.py) first returns any
  existing record for the same project, run and idempotency key, even if that
  proposal is still pending. A new key is rejected with `handover already
  pending` while another proposal is outstanding. The check, pause and insert
  use one SQLite `BEGIN IMMEDIATE` transaction. A rejected request never owns
  the pause, creates a proposal or starts a provider. Retry it after the
  outstanding handover resolves. Other runs remain independent.
- [HandoverManager.transfer_leadership](../../src/hub/handover.py) requires
  a completed result with an exact, case-sensitive `ACK:` and nonblank text
  after the colon, trimming outer whitespace. `ACK: Ready` qualifies;
  `ack: Ready`, `ACK:` and `Not yet. ACK: later` do not. This checks format,
  not the meaning of the reply.
- One monotonic acknowledgement deadline covers scheduler queueing and
  execution. The manager cancels an unfinished turn without waiting for the
  provider to cooperate. Only the waiting manager can commit. A late success
  is discarded, including when the event loop resumes after the deadline.
  This is not a guarantee that a noncooperative provider will stop immediately.
- Failure or invalid input records a reason and releases the pause without
  changing the lead or generation. Caller cancellation aborts the proposal
  and propagates. A failed key replays its failure; use a fresh key to retry.

## Fence admission against the authorized leadership

A transfer could be authorized at generation 1, wait while a different client
committed generation 2, and then create an unintended third generation. The
service now passes the same run record it authorized into the manager, even
when the caller omitted the generation. The proposal transaction checks the
observed leader and generation before a new key can pause the run or dispatch
an ACK. A currently authorized replay of an existing key still returns its
ledger entry; no new ACK is started. If a new key is rejected for stale
leadership, reattach and explicitly retry using the current generation.

## Recovery after a failed final write

A SQLite writer lock could outlast the busy timeout just as an ACK or rejection
was being saved. With no ACK task left to finish, the one-pending guard used
to block further transfers indefinitely. The old lead remains authoritative
until the handover, generation, pause release **and decision** commit together.
A snapshot is now collected under the proposal's writer lock, so work that
won the admission race cannot be absent from the ACK prompt.

If finalization returns a storage error, **retry the same idempotency key once
storage is writable**. Releasing the database lock alone does not clear a
pause. The service remembers the failed proposal ID and generation, not the
ACK. On the next valid transfer request for that run it reconciles the
interrupted proposal and handles replay or admission in one transaction:

- Same key: returns `interrupted` without redispatching the ACK. A fresh key
  can request another transfer, or can be used directly if a new ACK is wanted.
- Another retry while SQLite is still unavailable: the marker is retained;
  the pause remains in place. A cancelled caller still receives cancellation.
- Only a sole proposed owner matching project, run, ID, lead and generation can
  release the pause. A delayed cleanup cannot release a newer owner's pause.
- On process loss the ordinary restart reconciliation handles the durable
  pending row. No clock-based expiry, blind replay or background retry loop.

## What to verify

[Handover tests](../../tests/test_handover.py) cover an active worker, pending
and completed retries, the competing-key cancellation sequence, invalid replies,
a delayed success, a saturated scheduler and a provider that suppresses
cancellation. Check the ledger, assignment pause, generation and decision count,
not just the response. [Restart recovery](../../tests/test_recovery.py) still
marks abandoned proposals interrupted and retains the original lead.
[Finalization tests](../../tests/test_handover_finalization.py) use a real
second writer, ACK and rejection paths, cancelled finalization, concurrent
retries, suppressed or failed decision writes, stale completion and assignment
admission before the pause. A two-client Windows named-pipe test independently
delays a request between authorization and admission, testing explicit and
omitted generation with new and replayed keys.

Run in a fresh Windows worktree with CPython 3.13 and cached locked dependencies.
No live providers are required.

```powershell
uv sync --offline --frozen
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_handover.py tests/test_recovery.py tests/test_handover_finalization.py
```

The 27 focused tests passed on the recovery branch. A separate four-client
fake-service check with the default SQLite busy timeout confirmed interruption,
same-key replay, competing-key refusal and exactly one fresh decision.

In the earlier ACK/deadline fix, the four new handover tests failed on
`b004f98`. Additional offline probes exercised two named-pipe clients (including
blocked delegation and a delayed event loop) and 20 pairs of independent SQLite
writers racing to propose a handover. Each pair admitted exactly one proposal.
