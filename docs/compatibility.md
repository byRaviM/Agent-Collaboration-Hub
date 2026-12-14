# Phase 0 · Compatibility investigation

[Start here](../README.md) · [Integration references](03-integrations.md)

**Baseline from 14 December 2026.** Recheck before use. The original conversation contained a preliminary local inspection and source review. No live agent-to-agent calls or account entitlement checks were performed.

| Item | Earlier evidence | Outstanding question |
|---|---|---|
| Windows, PowerShell | Local desktop environment observed | Confirm shell, OS build and subprocess behaviour |
| Codex | Desktop installation, codex.exe and existing MCP configuration observed. Configured model gpt-6.3-astra | Which CLI version, actual selected model, auth method and resume options work? |
| Antigravity | App 2.40.1 and IDE 2.1.1 observed | Which host can discover our MCP tools and in which context? |
| Antigravity CLI | agy was not on PATH or found in checked installation locations | Is a supported CLI installed elsewhere or is installation needed? |
| Plans | Ravi reported ChatGPT Pro and paid Google AI Pro | Confirm signed-in identity, entitlement, quotas and overage settings without exposing account details |
| Python | Python 3.13.15 and uv detected. Default interpreter lacked mcp and winpty | Create an isolated project environment only once authorized. ConPTY may be unnecessary |
| Git | 2.47.0 detected | Verify worktrees and path handling in a disposable repository |
| New project | Documentation only | No dependency on Git status or configuration of any other project |

## Investigation order

1. **Offline inventory.** Check command discovery, relevant binary versions and built-in help. Read only the nonsecret settings needed. No credential exports or copying authentication stores. Record whether CLI paths differ between desktop and PowerShell.
2. **Verify supported usage.** Recheck official documentation and plan restrictions. Record whether either CLI would use an API key or overage credits. Pause billable fallback. If installation is needed, identify the official installer and exact proposed change first.
3. **Live recall test once authorized.** Use two clean provider sessions, A and B, per provider in a disposable folder. Give each a unique random word in the first turn. Exit and resume A then B by exact ID, requesting the word without repeating it. Expect four successful responses per provider across the two rounds. Capture only redacted metadata, observed model and whether recall matched. Never use the latest session implicitly.
4. **I/O and isolation.** Test redirected structured output, Unicode paths, timeouts, cancellation and a denied write to a harmless test file. Simulate credential or quota failures with sanitized fixtures. Never exhaust an account to prove handling.
5. **Host check.** Verify harmless MCP discovery from both intended desktop interfaces. If this requires a new tool, defer that test to Phase 2 and mark it pending. Distinguish the CLI, desktop app and IDE in results.
6. **Decision.** Separate validated features, unresolved risks, missing capabilities and any new permissions or costs required. Re-estimate before the build. Repeat the checks against the actual adapters in Phase 3.

## Evidence register

Use PASS, FAIL, BLOCKED or UNVERIFIED. For every update record date, host, version, minimal reproduction, expected and actual outcome, sanitized evidence and next action.

| Capability | Codex | Antigravity |
|---|---|---|
| Official CLI launches from subprocess | UNVERIFIED | UNVERIFIED |
| Correct model and signed-in subscription used | UNVERIFIED | UNVERIFIED |
| Structured final output on Windows | UNVERIFIED | UNVERIFIED |
| Explicit session resume after process exit | UNVERIFIED | UNVERIFIED |
| Two concurrent sessions stay separate | UNVERIFIED | UNVERIFIED |
| Review mode denies writes | UNVERIFIED | UNVERIFIED |
| Working directory and MCP permissions stay scoped | UNVERIFIED | UNVERIFIED |
| Cancellation stops only owned processes | UNVERIFIED | UNVERIFIED |
| Desktop MCP client can reach local service | UNVERIFIED | UNVERIFIED |
| Live lead and worker role reversal | UNVERIFIED | UNVERIFIED |

**Do not infer success from a model's self-report.** Verify effects from events, file comparisons, process state and provider settings. A blocked live capability does not prevent offline contract design.

