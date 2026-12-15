# Operations, Recovery and Privacy Guide

[Start here](../README.md) · [Adapter guide](adapter-guide.md) · [Compatibility register](compatibility.md)

## 1. Installation and isolated environment

Agent Collaboration Hub targets Windows with Python 3.13 and `uv`. Never install dependencies into the global Python environment.

```powershell
uv sync
uv run ruff check .
uv run pytest -m "not live" -q
```

Live provider tests are opt-in and skipped by default:

```powershell
uv run pytest tests/live -m live -q
```

Local hub state (SQLite database, lock file, per-instance auth token, and service metadata) defaults to `%LOCALAPPDATA%\AgentCollaborationHub`, outside every managed Git repository.

## 2. Account selection and spending controls

- **Codex CLI:** Resolved dynamically via `PATH` or `Get-AppxPackage -Name "*Codex*"`. Launches with `--ignore-user-config --ignore-rules` and an allowlisted environment excluding `OPENAI_API_KEY` and `CODEX_API_KEY`. Verify sign-in with `codex login status` (`Logged in using ChatGPT`).
- **Antigravity CLI (`agy`):** Resolved via `PATH` or `%LOCALAPPDATA%\agy\bin\agy.exe`. Every turn writes an ephemeral `--settings` JSON file setting `"useG1Credits": false`, `"modelProvider": ""`, `"enableTerminalSandbox": true`, and scope-specific `permissions.deny` rules, then deletes it after exit. Verify included quota with `agy usage --json`.
- **No silent API fallback:** Unknown usage stays `None`, and switching providers, models, or billing routes requires explicit profile selection.

## 3. Running the shared local service and connecting MCP hosts

The shared service uses a current-user Windows Named Pipe (`\\.\pipe\agent-hub-...` with protected SDDL DACL `D:P(A;;GA;;;<USER_SID>)`, `PIPE_REJECT_REMOTE_CLIENTS`, and a per-instance auth token) and opens **no TCP listening ports**.

### Recommended startup on Windows

Some MCP clients (including Python MCP SDK `stdio_client`) place spawned stdio servers in a Windows Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` and without breakaway. To ensure background jobs outlive closing a single client window, start the shared service once per Windows session:

```powershell
uv run hub serve
```

Check service health and registered projects:

```powershell
uv run hub status
uv run hub projects
```

### Connecting Codex and Antigravity MCP clients

Configure each desktop or CLI MCP host to run the thin stdio server (`hub-mcp` / `uv run python -m hub.mcp_server --mode user`). All diagnostic logs go to `stderr`, keeping MCP `stdout` strictly JSON-RPC.

- **User-mode tools:** `hub_service_status`, `hub_list_profiles`, `hub_list_projects`, `hub_register_project`, `hub_open_run`, `hub_inspect_status`, `hub_consult`, `hub_discuss`, `hub_adversarial_review`, `hub_reply`, `hub_delegate`, `hub_fetch_results`, `hub_read_messages`, `hub_transfer_leadership`, `hub_attach_run`, `hub_cancel_job`, `hub_export_report`.
- **Worker-mode tools (scoped child agents only):** `hub_inspect_own_assignment`, `hub_report_progress`, `hub_submit_findings`, `hub_ask_question`. Never pass parent desktop MCP configs to worker subprocesses.
- **Workflow skill:** Copy [skills/agent-collaboration-hub/SKILL.md](../skills/agent-collaboration-hub/SKILL.md) into `~/.gemini/config/skills/agent-collaboration-hub/SKILL.md` (Antigravity) and `~/.codex/skills/agent-collaboration-hub/SKILL.md` (Codex) for one-line natural review, adversarial challenge, handover, and attach triggers.

## 4. Cancellation and crash/restart recovery

- **Cancellation:** Calling `hub_cancel_job` signals the adapter's cancellation event and terminates the target CLI's Windows Job Object (`TerminateJobObject`), leaving sibling processes and other runs untouched. For parallel writers, partial files survive in the cancelled writer's worktree and are named in the final report.
- **Service restart recovery:** On every startup, `HubStore.reconcile_after_restart()` automatically:
  1. Marks any uncommitted `'proposed'` handover as `'interrupted'`, clears `paused_for_handover`, and retains the single authoritative lead and leadership generation.
  2. Marks orphaned `'running'` attempts and assignments as `'interrupted'` without replaying uncertain writes. Re-sending the same `idempotency_key` returns the existing interrupted attempt rather than re-running it.

## 5. Inspecting parallel Git worktrees and integration results

- Parallel editing is allowed **only** for explicitly registered, trusted Git repository roots with a valid `HEAD` commit. Unmanaged folders stay read-only; the hub never runs `git init` or `git stash` silently.
- Each writer works in an isolated branch (`hub/<run_id>/<task_name>`) and worktree outside your checkout. Your checkout and dirty files stay untouched.
- Compatible branches are merged into a separate integration worktree (`hub/<run_id>/integration`) and verified there. Review the integration worktree with `git diff <base_commit>..HEAD` before manually merging into your branch. Conflicting merges are aborted cleanly inside the integration worktree and flagged in the report.

## 6. Privacy, backup/export, retention, and deletion

- **Pre-use disclosure:** Use `preview_provider_disclosure` and `enable_project_provider` to review recipient, workspace, and allowed context before first external use on a project.
- **Redaction:** `export_project_data` scrubs API keys (`sk-`, `AIza`), bearer/hub tokens, emails, and Windows user profile paths (`%USERPROFILE%`). Raw CLI logs are off by default.
- **Backup & export:** Call `export_project_data(project_id)` (or copy `%LOCALAPPDATA%\AgentCollaborationHub\hub.sqlite` after stopping the service) to back up project records.
- **Retention & deletion:** Configure per-project retention (`set_project_retention`), run `preview_project_deletion(project_id)` to inspect exact row counts and the provider-history disclaimer, then call `delete_project_data(project_id, confirm_project_id=project_id)`. Local deletion removes hub SQLite data only and cannot promise deletion of provider history retained by external services.

## 7. Disabling or uninstalling cleanly

1. Remove the `agent-collaboration-hub` entry from your Codex / Antigravity MCP host config.
2. Stop the running service (`shutdown` RPC or Ctrl+C in `hub serve`).
3. Optionally export any needed project records, then delete `%LOCALAPPDATA%\AgentCollaborationHub`. Your managed Git repositories and working trees remain intact.
