---
name: agent-collaboration-hub
description: Coordinate Codex (Astra) and Antigravity (Neon) through the local Agent Collaboration Hub MCP server. Use whenever the user asks to consult or get a second opinion from the other agent, run an adversarial review ("ask Neon to challenge this", "have Codex tear this apart"), debate an approach across multiple turns, hand over leadership ("let Neon lead"), or attach/continue an existing hub run from the other interface.
---

# Agent Collaboration Hub Workflow

Use the `agent-collaboration-hub` MCP tools to coordinate across Codex and Antigravity without manual copy-pasting.

## 1. Pick defaults automatically

1. Call `hub_service_status` and `hub_list_profiles` to confirm the shared local service is up and inspect available profile IDs.
2. Choose profiles automatically unless the user specified a profile:
   - **If you are Codex:** lead = `codex-astra-low` (or `codex-astra-medium`), reviewer = `agy-neon-low` (or `agy-neon-medium`).
   - **If you are Antigravity:** lead = `agy-neon-low` (or `agy-neon-medium`), reviewer = `codex-astra-low` (or `codex-astra-medium`).
3. Ensure the current project folder is registered (`hub_list_projects`, or `hub_register_project` with explicit `trusted=True` if the user wants to use this repo). Reuse an existing active `run_id` when continuing work, or call `hub_open_run` for a new run.

## 2. Core recipes

### A. Independent review or discussion ("ask Neon/Codex to review this")
- Call `hub_discuss` (`review_style="standard"`, `max_rounds=3`).
- Pass a clean `objective` and concrete `constraints`. Put your own preferred answer ONLY in `lead_preferred_answer` (never inside `objective` or `constraints`) so the hub withholds it until the reviewer responds independently.

### B. Adversarial review ("challenge this", "adversarial review", "find blind spots")
- Call `hub_adversarial_review` (`max_rounds=3`) — or `hub_discuss` with `review_style="adversarial"`.
- Frame `objective` around the concrete code, diff, or design decision to stress-test (race conditions, data loss, security/isolation bypasses, edge cases).

### C. Transfer leadership while staying here ("let Neon/Codex lead")
- Call `hub_transfer_leadership(project_id, run_id, to_profile_id=..., idempotency_key=..., constraints=[...])`.
- Only proceed under the new lead if `status == "committed"`. If acknowledgement fails, report the recorded `reason` and keep the original lead.

### D. Switch interface ("continue this run from Codex / Antigravity")
- Call `hub_attach_run(project_id, run_id)` to inspect the current lead, leadership generation, accepted decisions, owners, active jobs, pending questions, and next step without starting duplicate work.

### E. Inspect or cancel background work
- Use `hub_inspect_status`, `hub_fetch_results`, `hub_read_messages`, `hub_cancel_job`, and `hub_export_report`.

## 3. Reporting and safety rules

- Present **one** consolidated summary to the user naming: **lead**, **contributors**, **recommendation**, **verified evidence**, **unresolved dissent**, and **decisions needed from the user**.
- Never copy secrets, tokens, or unrelated repo contents into briefs.
- If the local service is unreachable after a reboot, ask the user to start it once via `uv run hub serve` (or start it if authorized).
