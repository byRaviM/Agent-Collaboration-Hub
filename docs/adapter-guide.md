# Adding an Adapter

[Start here](../README.md) · [Operations guide](operations.md) · [Compatibility register](compatibility.md)

Agent Collaboration Hub keeps orchestration, storage, policy, and MCP schemas provider-agnostic. Adding a new agent backend requires implementing `AgentAdapter` without modifying `HubScheduler`, `HubStore`, or `mcp_server.py`.

## 1. Verify authentication, terms, and billing route

Before writing code:
- Choose an official, provider-supported CLI or API interface. Never extract desktop credentials, copy auth stores, or fall back silently to paid APIs.
- Declare exact `supported_auth` values (`BillingMode.SUBSCRIPTION` or `BillingMode.API`) in `AdapterCapabilities`.
- Strip unrelated API keys from subprocess environments using `build_restricted_env()` in `src/hub/adapters/process.py`.

## 2. Implement `AgentAdapter`

Create `src/hub/adapters/<provider>.py` subclassing `AgentAdapter` (`src/hub/adapters/base.py`):

| Method / property | Responsibility |
|---|---|
| `adapter_id` | Stable lowercase slug (e.g., `codex`, `antigravity`, `claude-code`, `deepseek`). |
| `capabilities` | Truthful frozen `AdapterCapabilities` (`native_resume`, `multi_turn_streaming`, `structured_output`, `enforced_read_only`, `workspace_editing`, `cancellation`, `model_selection`, `supported_auth`). |
| `probe()` | Check binary/endpoint availability, version, and local model list (`ProbeResult`). |
| `validate_profile(profile)` | Reject unsupported `billing_mode`, unresolved `model`, or unsupported `reasoning_effort` with `ConfigError`. |
| `start_turn(request, on_event)` | Call `require_capabilities(...)` fail-closed, run turn via `run_managed_process(...)` (with Windows Job Objects), emit `NormalizedEvent`s, return `TurnResult`. |
| `resume_session(request, on_event)` | Call `require_capabilities(..., resuming=True)`, verify `session_ref` matches `(adapter_id, project_id, profile_id, workspace_root, permission_scope)`, and resume by explicit native ID. Never resume "the latest" session. |
| `cancel(attempt_id)` | Signal `cancel_event` so `ProcessTreeJob` terminates only the owned child process tree. |
| `close()` | Cancel active handles and clean up ephemeral temp files. |

### Stateless & text-only adapters

- Set `native_resume=False` if the backend has no native session store. `DiscussionEngine` automatically passes an explicit `[Reconstructed summary from prior rounds]` prompt instead of calling `resume_session`.
- Set `workspace_editing=False` and `enforced_read_only=False` for raw text APIs (such as a future DeepSeek review adapter). `HubScheduler.run_parallel_edits` fails closed with `CapabilityError` while `PermissionScope.TEXT_ONLY` excerpt reviews continue to work.

## 3. Error translation rules

Never treat exit code `0` with empty output or a missing completion event as `TurnOutcomeStatus.COMPLETED`. Map distinct failure classes to `ErrorCategory`:
- `AUTH`: missing/expired login or invalid credentials
- `QUOTA`: rate limit or quota window exhaustion (simulate in offline fixtures; never exhaust a live account to test)
- `INVALID_MODEL`: unrecognized or disallowed model ID
- `SESSION_EXPIRED`: missing or expired native session ID (`TurnOutcomeStatus.SESSION_EXPIRED`)
- `PERMISSION_DENIED`: blocked tool/write or capability violation
- `TIMEOUT`: CLI or Job timeout
- `CANCELLED`: explicit cancellation (`TurnOutcomeStatus.CANCELLED`)
- `TRANSPORT`: unexpected exit, truncated stream, or empty output

## 4. Test and roll out safely

1. Add sanitized fixtures under `tests/fixtures/<provider>/` (mark any simulated error explicitly with `"simulated": true`; strip usernames, tokens, emails, UUIDs, and raw quota balances).
2. Add an offline test suite under `tests/test_<provider>.py` exercising `probe`, `validate_profile`, `start_turn`, `resume_session`, scope-mismatch rejection, error translation, and sibling-safe cancellation.
3. Add an opt-in live test marked `@pytest.mark.live` under `tests/live/` using disposable temp repositories and pre/post-flight spending checks.
4. Enable the new adapter for one disposable project in `TEXT_ONLY` or `READ_ONLY` mode before granting `WORKSPACE_WRITE`.
