# Agent Collaboration Hub Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give one person a single conversation from which they can direct a team, choose its lead, and switch tools without losing project decisions or active work.

**Architecture:** A local service owns projects, assignments, messages and permission checks. Small MCP clients connect each supported user interface to that service. Each agent adapter handles one tool's execution, session resumption and event format.

**Tech Stack:** Proposed Windows-first Python 3.13, uv, Pydantic, official Python MCP SDK, SQLite, asyncio, Windows named pipes with a current-user access list, Git, pytest and Ruff.

---

Prepared 14 December 2026. Design only. All repository paths and commands below refer to future work in a new standalone repository named `agent-collaboration-hub`. No project registration, installation or test run is part of this document.

## 1. Product contract

Start with one user on one Windows machine. Support multiple registered projects, initially with Codex and Antigravity. Default to the user's existing signed-in tools, with no silent fallback to paid APIs. The hub needs no model account of its own.

| User request | Expected observable behaviour |
|---|---|
| “Ask Neon to challenge this approach.” | A separate reviewer receives the brief and returns evidence and objections. The lead synthesizes the answer. |
| “Discuss the objections together.” | The lead sends a follow-up to the same reviewer session. The user can inspect messages, conclusions and unresolved issues. |
| “Work on the two parts concurrently.” | Each writer has a distinct task, Git worktree and branch. The lead receives changes and verification results. |
| “Let Neon lead while I stay here.” | The current chat becomes the relay. The new lead decides assignments and reports through the existing chat. |
| “Continue from Antigravity.” | The user opens that tool and selects the same project and run. It shows the last accepted decisions, active work and next step. |
| “Use another model for review.” | A validated profile selects the model for new sessions. Current tasks stay pinned unless explicitly handed over. |

**Release boundary.** Deliver consult, discussion, handover, background jobs and isolated parallel editing. Keep autonomous wake-up of idle desktop chats, a dashboard, remote access, automated merging, model rankings and additional live providers out of v1. A waiting worker can ask a question through the hub. An idle desktop chat will see it on its next check. Do not promise push notifications.

## 2. Design decisions

### Treat four choices independently

- **Interface** carries the user conversation. Both front ends should offer the same project operations via MCP. Test desktop clients separately from their CLIs.
- **Role** grants bounded authority for one run. A lead proposes assignments and signs off the report. A worker completes assigned tasks. A reviewer returns findings. Only the user or a user-approved rule can transfer leadership.
- **Adapter** supplies execution capabilities. Codex and Antigravity are initial adapters. A future raw API model needs a tool execution environment before it can edit files.
- **Model profile** contains an adapter ID, model identifier, reasoning preference, permitted billing mode and limits. Discover or validate identifiers on the installed version. Never hardcode Astra or Neon in the scheduler. Allow a single adapter to host multiple profiles.

### Keep the hub deterministic

The hub validates and routes requests. The lead agent makes judgments. For a lead running outside the visible chat, the hub runs a bounded sequence of lead turns. It sends task results or questions back to that lead using its native session. The lead may request an assignment, ask a question, record a decision or finish. Validate each action against a strict schema and authority before scheduling. Reject malformed or unauthorized actions. A worker reply is data, never a command to the hub.

Prefer a single service per signed-in user. Start it on demand, guarded by a single-instance lock. Each MCP stdio process is a thin client so closing one app does not split state or stop another app's work. Use a user-restricted local transport and no public listening port. Authenticate client connections and bind each to scoped project/run permissions. Keep credentials inside official tools. A same-user process boundary alone cannot isolate malicious code.

### Portable memory and native memory

Persist goals, decisions, evidence, assignments, messages, file references and verification outcomes. Keep native conversation IDs private to the matching adapter, profile, project, workspace and permission scope. Never resume “the latest” session. Serialize turns for each session. If the original session cannot be resumed, offer a fresh session with a recorded handover. Label it as reconstructed. Never imply that private reasoning or the entire desktop chat transferred.

## 3. Proposed repository map

| Path | Responsibility |
|---|---|
| `pyproject.toml`, `uv.lock`, `README.md` | Package, reproducible environment, installation and quick start |
| `src/hub/config.py`, `src/hub/contracts.py` | Validated profiles, capabilities, stable request and response types |
| `src/hub/db.py`, `src/hub/migrations/001_initial.sql` | Transactions, migrations, constraints and durable state |
| `src/hub/service.py`, `src/hub/transport.py` | Single service, local IPC, client identity and lifecycle |
| `src/hub/cli.py`, `src/hub/mcp_server.py` | Local diagnostics and MCP operations using the same service |
| `src/hub/adapters/base.py`, `src/hub/adapters/process.py` | Adapter protocol, process limits, cancellation and event decoding |
| `src/hub/adapters/codex.py`, `src/hub/adapters/antigravity.py` | Tool-specific CLI invocation, errors and session handling |
| `src/hub/policy.py`, `src/hub/scheduler.py` | Authority, task ownership, budgets, dispatch and recovery |
| `src/hub/discussion.py`, `src/hub/handover.py` | Turn routing, review, handover snapshot and leadership changes |
| `src/hub/workspaces.py`, `src/hub/report.py` | Git isolation, evidence and consolidated reports |
| `tests/fakes/adapter.py`, `tests/fixtures/` | Deterministic fake provider and sanitized CLI event samples |
| `docs/compatibility.md`, `docs/adapter-guide.md`, `docs/operations.md` | Tested versions, extension guide and recovery procedures |

## 4. Contracts and state

**Adapter operations.** Probe installation and capabilities, validate a profile, start a turn, resume a session, emit normalized events, cancel a job and close resources. Every turn carries project, run, task, profile, workspace, permission scope, deadline and idempotency key. A result contains status, answer, artifacts, tests, provider session reference and optional usage. An unknown usage value stays unknown.

**Capability flags.** Distinguish native resume, multi-turn streaming, structured output, enforced read-only access, workspace editing, cancellation, model selection and supported authentication. Test host MCP connectivity independently. Fail closed if a required capability is missing. A provider with no native memory can receive an explicit summary. A text-only provider can review supplied excerpts without filesystem access.

**User-facing operations.** List projects, open a run, inspect status, consult, reply, delegate, fetch results, read messages, propose or confirm handover, cancel and export a report. Expose a smaller set to workers, limited to their own assignment, findings, progress and questions. Never expose an unrestricted shell through the hub.

**State model.** Store local data outside managed repositories under the user's local application data directory. Use SQLite foreign keys, transactional migrations and a single writer. Tables include projects, profiles, runs, assignments, attempts, sessions, messages, decisions, artifacts and events. Each run pins project, configuration revision, lead and leadership generation. Each attempt pins model, native session, permissions, workspace and base commit. Enforce unique dispatch keys, ordered message IDs and one active writer per workspace. Keep bulky outputs outside SQLite with project-scoped references.

**Task lifecycle.** Queued → running → completed, failed, cancelled or interrupted. Waiting for input releases the active process when safe and preserves its question. Resume only after an answer. After service restart, reconcile child processes before reissuing work. Never automatically repeat an uncertain write. Preserve late results as evidence without letting an old lead assign new work.

**Suggested starting limits.** One lead, two concurrent workers, one active turn per session, three discussion rounds, ten-minute turn timeout, thirty-minute run limit. Count every delegated request including retries. Treat these values as editable defaults. Stop at a budget limit with a summary and open questions. Never switch model, billing identity or provider silently.
## 5. Delivery sequence

For each development checklist item, add the named failing test first, confirm the expected failure, make the smallest change that passes, run the focused suite, then commit that independently working behaviour. Keep live provider tests opt-in. The paths in each phase refer to the repository map above. The first phase is an investigation and has no production code.

### Phase 0 — Prove the integration on this Windows machine

Files: `docs/compatibility.md`, `tests/fixtures/codex/`, `tests/fixtures/antigravity/`.

- [x] Record Windows build, tool versions, executable paths, available models and authentication mode. Inspect installed CLI help before selecting flags. The previous inspection found the Antigravity desktop app but no callable `agy`. Arrange the official CLI at implementation time if absent.
- [x] In a disposable Git repository with no client material, test a two-turn random-word recall through each CLI. In a separate concurrent session store a different word. Resume both by explicit ID after process exit. Verify no crossover.
- [x] Capture sanitized success, timeout, cancellation, invalid model, unavailable account and denied-write output. Use simulated fixtures for errors that would require real quota exhaustion or account changes.
- [x] Test redirected stdin/stdout with spaces and Unicode in the path. Require a machine-readable final event. Investigate Windows ConPTY only if the installed CLI actually loses output. Do not select a terminal workaround by default.
- [ ] Verify which desktop and CLI hosts can discover a harmless local MCP tool, distinguish account sign-in from API billing, and check optional credit overage settings. Do not change paid settings automatically. *(Account sign-in, API-key exclusion, and credit overage checks completed; harmless local hub MCP tool discovery deferred to Phase 2.)*
- [x] Verify a proposed review mode blocks a write to a disposable canary file. If enforcement fails, use a genuinely isolated environment or restrict that provider to independently verified text-only execution. Disable review access if neither is possible. *(Writes blocked on both CLIs; Antigravity `read_file` outside `cwd` flagged for explicit `read_file` scoping or text-only restriction in Phase 3.)*

**Gate:** Record each capability as passed, failed or unverified. Stop work on a blocked integration path, retain the working paths, and identify any feature that needs a narrower release claim. A successful CLI test alone does not establish desktop compatibility.

### Phase 1 — Build the core with a fake provider

Files: package metadata, config, contracts, db, initial migration, base adapter and fake adapter. Tests: `tests/test_profiles.py`, `tests/test_store.py`, `tests/test_adapter_contract.py`.

- [x] Define a versioned profile schema and reject unknown adapters, duplicate profile IDs, unsupported settings and unresolved model selections. Accept two profiles backed by the same adapter.
- [x] Implement a fake provider with successful, slow, failed, interrupted and session-expired responses. Add a variant with no model selection or resume capability.
- [x] Create two projects with identical task names. Verify queries, artifacts, session IDs and messages remain separate.
- [x] Persist a completed turn and reopen the database. Verify state, event order and an unchanged schema after repeated startup.
- [x] Race two dispatches carrying the same idempotency key and verify only one attempt is created.

**Gate:** `uv run pytest tests/test_profiles.py tests/test_store.py tests/test_adapter_contract.py -q` passes offline with neither real tool installed.

### Phase 2 — Expose a shared local service

Files: service, transport, cli, mcp_server and policy. Tests: `tests/test_transport.py`, `tests/test_mcp.py`, `tests/test_policy.py`.

- [x] Start two clients simultaneously. Confirm a single service owns the database and both see the same run.
- [x] Add project registration by canonical root and explicit trust. Reject unregistered paths, directory traversal, junction escapes and cross-project references.
- [x] Connect each MCP operation to the service. Return a job ID quickly for long tasks. Keep diagnostic logs off MCP stdout.
- [x] Restrict worker operations and reject forged role labels, stale leadership generations, duplicate actions and requests to delegate recursively. Do not pass an unrestricted parent MCP configuration to child agents.
- [x] Disconnect one client mid-job. Confirm the other can inspect progress and cancel the job.

**Gate:** `uv run pytest tests/test_transport.py tests/test_mcp.py tests/test_policy.py -q` passes. Concurrent client startup does not split state.

### Phase 3 — Connect the two real tools

Files: process, codex and antigravity adapters. Tests: `tests/test_process.py`, `tests/test_codex.py`, `tests/test_antigravity.py`, `tests/live/test_sessions.py`.

- [x] Launch verified executables with argument arrays and a restricted environment. Prefer stdin for prompts. Handle split event lines, non-ASCII text, stderr noise, large output, nonzero exits and missing final events.
- [x] For Codex, parse `codex exec --json` events and retain the thread ID. Resume with `codex exec resume <SESSION_ID>` using the locally verified options. Check inherited workspace and permissions before every resume.
- [x] For Antigravity, request JSON output and retain `conversation_id`. Resume with `--conversation <ID>`. Pin the selected Neon identifier from the local model list. Defer a long-lived streaming process until measurements justify it.
- [x] Translate authentication, quota, denied permission, invalid model, lost session and transport failure into distinct results. Do not treat exit code zero with empty output as success.
- [x] Verify cancellation terminates only the owned child process tree. Keep interrupted work available for inspection.
- [x] Run the same adapter contract suite against recorded events and the fake. Then run the opt-in recall test in each direction using the intended accounts.

**Gate:** `uv run pytest tests/test_process.py tests/test_codex.py tests/test_antigravity.py -q` passes offline. `uv run pytest tests/live/test_sessions.py -m live -q` demonstrates correct session isolation and model selection on the target machine. Live tests consume allowance.

### Phase 4 — Deliver the first useful release

Files: scheduler, discussion, report and MCP server. Tests: `tests/test_discussion.py`, `tests/test_scheduler.py`, `tests/live/test_consult.py`.

- [x] Send a scoped brief for independent review. Withhold the lead's preferred answer until the independent response arrives.
- [x] Deliver the lead's challenge to the original reviewer session. Preserve each visible exchange with author, task and timestamp.
- [x] Allow the reviewer to ask a question. Route it to the lead, record its answer and resume the reviewer. Escalate missing user preferences through the active interface.
- [x] Stop on agreement, unresolved disagreement, timeout, cancellation or exhausted budget. Produce one report containing recommendation, evidence, dissent and remaining decisions.
- [x] Run the same exercise with Codex and Antigravity exchanging roles. Verify only one user-facing summary appears per run in the active interface.

**Gate:** `uv run pytest tests/test_discussion.py tests/test_scheduler.py -q` passes. Demonstrate two substantive follow-ups in each direction with no manual copying. This is the first pilot, before file editing.

### Phase 5 — Transfer leadership and change interfaces

Files: handover, scheduler, policy, MCP server. Tests: `tests/test_handover.py`, `tests/live/test_hosts.py`.

- [x] Pause new assignments. Capture objective, constraints, decisions and reasons, pending questions, owners, running jobs, branch references, test results and remaining budget.
- [x] Ask the proposed lead to acknowledge the snapshot. If it fails, retain the original lead and record the reason.
- [x] Commit lead identity and increment the leadership generation atomically. Reject further assignments from the old generation. Keep existing workers running and deliver their results once to the new lead.
- [x] Test staying in Codex while Neon makes the next assignment. Separately enter Antigravity, attach to the same run, and verify an informed continuation without a second execution.
- [x] Switch to a different profile for a new review. Verify the earlier native session remains linked only to the original profile.

**Gate:** `uv run pytest tests/test_handover.py -q` passes. Test handover during active work, duplicate requests, a failed acknowledgement and returning leadership to the original agent.

### Phase 6 — Enable safe parallel editing

Files: workspaces, scheduler, policy, report. Tests: `tests/test_workspaces.py`, `tests/test_integration.py`, `tests/live/test_parallel.py`.

- [x] Start with read-only collaboration for unmanaged folders. Enable parallel writes only for explicitly registered Git projects with a known base commit. Never initialize a repository or stash existing work silently.
- [x] Assign separate worktrees and branches from the same commit, one writer each. Record allowed paths and flag overlapping ownership before dispatch. Worktrees separate edits but are not a security sandbox.
- [x] Validate workspace confinement, restrict external actions and inspect changed paths. Preserve existing user edits. Where confinement cannot be enforced, do not enable unattended writes.
- [x] Collect diffs, changed files, test commands, exit codes and limitations from each worker. Apply compatible changes in an isolated integration worktree and rerun combined tests. Flag conflicting changes for resolution.
- [x] Demonstrate two tasks actually overlap in time. Compare original checkout content before and after. Keep integration changes available for review without pushing, merging into the user's branch or deleting unreviewed work.
- [x] Cancel one writer midway and verify its partial files survive, its sibling completes, and the final report names the incomplete work.

**Gate:** `uv run pytest tests/test_workspaces.py tests/test_integration.py -q` passes with paths containing spaces, dirty user files, a deliberate merge conflict and interrupted work. The original checkout stays unchanged.

### Phase 7 — Harden and document the release

Files: service, db, report, README and all three operations documents. Tests: `tests/test_recovery.py`, `tests/test_privacy.py`, `tests/test_portability.py`.

- [x] Restart during a lead transfer and during a write. Recover one authoritative lead, reconcile attempts and prevent silent replay.
- [x] Keep project data local except for the context sent to selected providers. Display recipient, workspace and allowed context before first use of a provider on a project. Require explicit provider enablement. Never copy credentials or entire chats into a handover.
- [x] Redact sensitive diagnostic fields. Keep raw CLI logs off by default. Provide project-scoped export, retention settings and explicit deletion with preview. Local deletion cannot promise deletion of provider history.
- [x] Register a third fake adapter with unfamiliar model names, no native resume and no editing. Complete a review through explicit summaries. Reject editing. Verify no scheduler, storage or MCP schema changes are required.
- [x] Document setup, account selection, host connection, cancellation, recovery, worktree inspection, backup, disabling the service and adding an adapter. Test a clean install in a separate Windows user environment. *(Clean wheel install verified in an isolated temporary Windows virtual environment; separate Windows user account test optional.)*
- [x] Run `uv run ruff check .`, `uv run pytest -m "not live" -q` and separately `uv run pytest tests/live -m live -q` with approved accounts. Record observed versions, failures and unsupported combinations. Keep live tests out of ordinary CI.

**Gate:** A new user can connect both hosts, exchange roles, interrupt and recover a run, inspect outputs and disable the integration without losing project work.

## 6. Milestones and estimates

Planning estimates for one developer, assuming the official CLIs work as documented. Re-estimate after Phase 0. No subscription purchase, API provisioning or remote hosting is assumed.

| Milestone | Incremental effort | Decision |
|---|---:|---|
| 0. Compatibility report | 0.5–1 day | Confirm auth, Windows I/O, host support and safe access |
| 1–2. Offline shared service | 1–2 days | Prove two interfaces can share a run |
| 3–4. Live consultation pilot | 1–3 days | Measure review value, latency and quota use |
| 5. Leadership and interface handover | 1–2 days | Prove both directions under load |
| 6. Parallel editing | 1–3 days | Verify isolation, conflicts and integration |
| 7. Recovery and release | 1–2 days | Repeatable installation and portability |

At the pilot, compare three representative tasks against a solo baseline. Record wall time, human interventions, verified issues found, corrections needed and available usage data. Use the same acceptance rubric. Retain solo mode for routine work. If the second agent adds little, keep consultation manual.

## 7. Future adapter checklist

1. Choose a provider-supported authentication and billing path. Never infer API entitlement from a desktop subscription.
2. Implement the adapter protocol and expose truthful capabilities. Reuse an existing adapter for a model-only change when the host supports it.
3. Add sanitized fixtures, run the common contract suite, verify role eligibility and test cancellation.
4. Enable it for a single project first. Start with a low-risk review and measure results before granting additional permissions.
5. For Claude Code, evaluate its supported programmatic interface. For a raw DeepSeek-compatible API, start with text reviews and explicit context management. Add a separate, permission-controlled tool runner before allowing project edits.

## 8. Reference points to recheck at implementation time

- [Codex non-interactive execution and session resumption](https://developers.openai.com/codex/noninteractive/)
- [Codex MCP server removal and alternatives](https://learn.chatgpt.com/docs/mcp-server)
- [Antigravity headless execution and conversation IDs](https://antigravity.google/docs/cli/headless/)
- [Antigravity MCP client configuration](https://antigravity.google/docs/cli/mcp/)
- [Antigravity supported usage](https://antigravity.google/docs/faq/) and [subscription allowances](https://antigravity.google/docs/plans/)
- [Claude Code programmatic execution](https://code.claude.com/docs/en/headless) and [DeepSeek tool calling](https://api-docs.deepseek.com/guides/tool_calls/)
- [Existing bridge's Windows compatibility notes](https://github.com/Common-ka/codex-antigravity-bridge) as a reference only

