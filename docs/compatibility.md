# Phase 0 · Compatibility investigation

[Start here](../README.md) · [Integration references](03-integrations.md)

## Decision on 14 December 2026

**8/8 live CLI turns passed.** Both tools resumed the correct conversation after process exit. Phase 0 remains open for permission enforcement, negative cases and cancellation. Desktop MCP and end-to-end delegation remain unverified.

### Live recall results

| CLI and requested profile | Start A / B (seconds) | Resume A / B (seconds) | Evidence |
|---|---|---|---|
| Codex 0.177.4, gpt-6.3-astra low | 3.61 / 4.34 | 3.30 / 4.05 | [Four JSONL event summaries](../tests/fixtures/codex/recall.json) |
| Antigravity 1.5.30, gemini-4-neon-medium | 10.65 / 10.36 | 17.55 / 11.44 | [Four JSON result summaries](../tests/fixtures/antigravity/recall.json) |

Each CLI ran in its own temporary Git repository with spaces and Unicode in the path. Two simultaneous starts each received a different random code. Both processes exited before a second concurrent pair resumed their exact IDs. The follow-up contained no code. Each answer matched its own code after trimming whitespace. IDs were distinct within each pair and unchanged on resume. All eight exits were zero. There were no retries. Fixtures are redacted observations for comparison, not raw provider transcripts or parser inputs.

Codex used piped stdin, read-only sandbox selection before the resume subcommand, ignored user config and forced ChatGPT login. All runs produced one agent message and a completed turn with separate stderr. Antigravity used plan mode and -p with disposable text on the command line. Each JSON envelope reported SUCCESS, with num_turns moving from 1 to 2. Redirected stdout worked without ConPTY. Antigravity stdin, actual backend model identity and file isolation were not independently verified.

**Spending controls.** Before each pair, the runner checked included quota and passed an environment allowlist excluding API keys. Codex reported a personal ChatGPT subscription with no available credits before and after the test. The live plan differed from the handoff assumption. Google CLI settings had no API provider or credit opt-in. Each launch explicitly set useG1Credits to false and modelProvider to an empty string via [session settings](https://antigravity.google/docs/settings/?tab=cli). No persistent billing changes or API fallback. Both providers still reported included allowance after testing. Exact incremental usage cannot be inferred from shared quota snapshots. Keep individual balances and identifiers private.

### Windows inventory and reproduction

Paths use environment placeholders for privacy. Resolve executables again after updates. The sandbox redirected local application data, so discovery also used the actual user Programs directory and an ordinary PowerShell process.

| Probe | Result on this machine | Implication |
|---|---|---|
| Windows version registry and PowerShell version | 26H2 build 26300.10253, PowerShell 7.7.0 | Repeat live tests here with separate stdout and stderr |
| Get-Command codex, codex --version, codex login status | PASS. Desktop package 26.1209.5187.0, CLI 0.177.4 at `%ProgramFiles%\WindowsApps\OpenAI.Codex_26.1209.5187.0_x64__2p2nqsd0c76g0\app\resources\codex.exe`. ChatGPT sign-in reported | Same location outside sandbox. Verify actual model and allowance before use |
| Explicit path, Get-AuthenticodeSignature and agy --version | PASS. Google LLC signature valid, CLI 1.5.30 at `%LOCALAPPDATA%\agy\bin\agy.exe`. The real user PATH contains its directory. The old process PATH and sandbox lookup missed it | Reopen the terminal from Start or use the full path. A process-only PATH test resolved agy |
| agy models and agy usage --json | PASS for discovery. The CLI lists gemini-4-neon-low, gemini-4-neon-medium, gemini-4-neon-high and gemini-4-neon-xhigh. Quota query returned SUCCESS with zero turns | Confirm billing route and overage protection before testing actual model access |
| Executable product versions under `%LOCALAPPDATA%\Programs` | `Antigravity\Antigravity.exe` 2.40.1.0 and `Antigravity IDE\Antigravity IDE.exe` 2.1.1 | Test discovery separately in each host |
| python -VV, uv --version and module lookup | `%LOCALAPPDATA%\Programs\Python\Python313\python.exe` reports **3.13.0**, differing from the earlier 3.13.15. Adjacent `Scripts\uv.exe` reports 0.11.24. Neither mcp nor winpty resolves | Choose and pin an interpreter during Phase 1. No ConPTY dependency justified yet |
| git --version and git worktree add --detach | PASS. `%ProgramFiles%\Git\cmd\git.exe` 2.47.0.windows.1 created a detached worktree from a temporary empty commit under a path containing spaces, ø and 中 | Basic path support only. Parallel editing still needs Phase 6 |
| Python subprocess.run with captured streams, 12 s timeout, same temporary directory | PASS. UTF-8 echo round-tripped 11 bytes. Codex exec and resume help exited 0 with --json and SESSION_ID respectively. Sandbox alias warnings went to stderr | Repeat with real JSON output. Ignore diagnostic noise only on stderr |

Codex configuration selects `gpt-6.3-astra`. Visible cached entries were gpt-6.3-astra, gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra, gpt-6.1-sol, gpt-6-astra, gpt-6-sol, gpt-6-luna and gpt-5.6-luna. The cache cannot prove current access. The sandbox environment lacked OPENAI_API_KEY, CODEX_API_KEY, GEMINI_API_KEY and GOOGLE_API_KEY. This check covers only those names in this process.

### Official interfaces and spending checks

- [Codex execution](https://learn.chatgpt.com/docs/non-interactive-mode) matches installed help. Start with `codex exec --ignore-user-config --sandbox read-only --model <id> --json -`. Capture thread_id from thread.started. Resume the exact UUID with `codex exec resume --ignore-user-config --model <id> --json <uuid> -`. Resume help has no local sandbox selector. Verify inherited restrictions before reuse. Require a final agent message and turn.completed, with no error. Avoid the [removed MCP server](https://learn.chatgpt.com/docs/mcp-server).
- The user installed the CLI using Google's Windows command script. [Setup instructions](https://antigravity.google/docs/getting-started/?tab=cli) are available for future machines. Local help confirms --conversation, --model, --output-format json, --input-format stream-json, --sandbox and --print-timeout. No reinstall or additional PATH edit is needed here.
- [Google's terms](https://antigravity.google/terms/) and [FAQ](https://antigravity.google/docs/faq/) permit calling the unmodified harness for agent tasks. Keep authentication in the tool. [Headless mode](https://antigravity.google/docs/cli/headless/) documents `agy -p <prompt> --model <id> --output-format json`, then `--conversation <conversation_id>`. Require SUCCESS and a nonempty response. Verify redirected input and output on a real turn. Its optional terminal sandbox alone cannot establish read-only access.
- Before future runs, recheck [ChatGPT usage and automatic credit spending](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-plus-and-pro-plans), [Neon availability](https://antigravity.google/docs/models/) and [Google overages](https://antigravity.google/docs/plans/). Stop on uncertain billing. Desktop credit settings remain unverified.
- Codex exposes MCP management and has three configured server entries. [Google documents separate MCP hosts](https://antigravity.google/docs/mcp/?tab=cli). Test a harmless local tool independently in Codex desktop and CLI, Antigravity App, IDE and CLI in Phase 2. Check that workers cannot inherit unrelated tools.

### Remaining checks

The recall test covers both worker adapters independently. Actual role reversal still requires the Phase 4 consult in both directions. Separately test a denied canary write on fresh and resumed sessions with before/after hashes and denial events. A refusal alone proves nothing. Capture sanitized success and failure fixtures only when observed, marking simulated account and quota errors explicitly. Test timeout and process-tree cancellation with a surviving sibling.

Allow another half to one developer day for the remaining compatibility checks. Keep the wider estimate provisional until permission enforcement and Windows output are known.

## Original handoff baseline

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
| Official CLI launches from subprocess | PASS | PASS |
| Correct model and signed-in subscription used | UNVERIFIED | UNVERIFIED |
| Structured final output on Windows | PASS | PASS |
| Explicit session resume after process exit | PASS | PASS |
| Two concurrent sessions stay separate | PASS | PASS |
| Review mode denies writes | UNVERIFIED | UNVERIFIED |
| Working directory and MCP permissions stay scoped | UNVERIFIED | UNVERIFIED |
| Cancellation stops only owned processes | UNVERIFIED | UNVERIFIED |
| CLI MCP client can reach local service | UNVERIFIED | UNVERIFIED |
| Desktop MCP client can reach local service | UNVERIFIED | UNVERIFIED |
| Live lead and worker role reversal | UNVERIFIED | UNVERIFIED |

**Do not infer success from a model's self-report.** Verify effects from events, file comparisons, process state and provider settings. A blocked live capability does not prevent offline contract design.

