# Require explicit acceptance before transferring leadership

A reply such as "I need more context" could transfer control because any
nonempty completed answer not starting with `REJECT:` was treated as acceptance.
An invalid acknowledgement request or cancellation could also leave a run paused.

## What changes

[HandoverManager.transfer_leadership](../../src/hub/handover.py) now checks the
completed result for an exact, case-sensitive `ACK:` prefix and nonblank text
after the colon, after trimming outer whitespace. For example, `ACK: Ready`
qualifies; `ack: Ready`, `ACK:` and `Not yet. ACK: later` do not. This checks
the reply format, not the meaning of the confirmation.

The acknowledgement request is constructed inside the error handler's scope.
Failure records a reason, preserves the lead and generation, and releases the
pause. Cancellation aborts the proposal and propagates to the caller.

## What to verify

[Handover tests](../../tests/test_handover.py) exercise acceptance during active
work, rejection, malformed replies, timeout, invalid deadline and cancellation.
Check both the returned state and persisted proposal: failure must not create a
transfer decision. Additional synthetic replays confirmed that the same key
does not dispatch another acknowledgement.

**Separate concurrency issue:** two proposals with different keys can overlap
and one can clear the shared pause while the other is still pending. This
pre-existing behavior is outside the single-proposal fix. Review it separately
before relying on concurrent transfers for one run.

## Reproduce the focused check

13 tests passed on `d2d2fa2` (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.
The standalone branch needs the cache parent before pytest starts.

```powershell
uv sync --frozen --offline
New-Item -ItemType Directory -Force .pytest_cache | Out-Null
uv run --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_handover.py tests/test_recovery.py
```
