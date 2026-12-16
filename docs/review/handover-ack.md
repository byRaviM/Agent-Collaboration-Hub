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

## What to verify

[Handover tests](../../tests/test_handover.py) cover an active worker, pending
and completed retries, the competing-key cancellation sequence, invalid replies,
a delayed success, a saturated scheduler and a provider that suppresses
cancellation. Check the ledger, assignment pause, generation and decision count,
not just the response. [Restart recovery](../../tests/test_recovery.py) still
marks abandoned proposals interrupted and retains the original lead.

Run in a fresh Windows worktree with CPython 3.13 and cached locked dependencies.
No live providers are required.

```powershell
uv sync --offline --frozen
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_handover.py tests/test_recovery.py
```

All 17 focused tests passed after the fix. The four new handover tests failed on
`b004f98`. Additional offline probes exercised two named-pipe clients (including
blocked delegation and a delayed event loop) and 20 pairs of independent SQLite
writers racing to propose a handover. Each pair admitted exactly one proposal.
