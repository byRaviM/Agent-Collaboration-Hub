# Integration notes and source register

[Start here](../README.md) · [Compatibility register](compatibility.md)

These notes summarize the earlier research as of 14 December 2026. Recheck installed versions, terms, documentation and model identifiers before relying on them. Links to moving branches are references, not pinned dependencies.

## Tool independence

An MCP host can ask the hub to perform work. A separate adapter launches or communicates with an agent. Supporting one direction does not automatically support the reverse. Validate both directions. Keep tool formats and provider-specific errors inside adapters. The hub owns portable state, project permissions, scheduling and leadership.

| Integration | Proposed route | Watch for |
|---|---|---|
| Codex | External MCP tools as client. Use codex exec with JSON events and explicit resume as worker | Existing sessions can inherit workspace permissions. Verify before resuming. Old codex mcp-server examples are obsolete |
| Antigravity | External MCP tools as client. Use the official agy CLI with structured output and explicit conversation IDs as worker | Windows output capture, permission behaviour, account selection and exact Neon label |
| Claude Code | Future programmatic adapter after terms and authentication review | Do not assume third-party automation is covered by a consumer plan |
| DeepSeek | Future text-review adapter through a supported API | Separate billing and context management. Tool calls require a controlled executor |

## Official documentation

- [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/) and [MCP server removal](https://learn.chatgpt.com/docs/mcp-server). Prefer the supported CLI path for the first pilot.
- [Codex plan usage](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan). Plan inclusion does not imply unlimited usage.
- [Antigravity CLI headless mode](https://antigravity.google/docs/cli/headless/) and [MCP configuration](https://antigravity.google/docs/cli/mcp/). Evaluate streaming only if explicit session resume is insufficient.
- [Antigravity installation and sign-in](https://antigravity.google/docs/install/?tab=cli), [models](https://antigravity.google/docs/models/) and [plans](https://antigravity.google/docs/plans/). Verify paid Google AI Pro access and overage settings locally.
- [Google FAQ](https://antigravity.google/docs/faq/) and [terms](https://antigravity.google/terms/). Prior review found support for delegating genuine agent tasks to the unmodified official CLI. Do not extract tokens, share entitlements or turn the runtime into a raw model proxy.
- [Claude Code automation](https://code.claude.com/docs/en/headless), [Claude MCP](https://code.claude.com/docs/en/mcp), [DeepSeek tool calls](https://api-docs.deepseek.com/guides/tool_calls/) and [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/).

## Alternatives considered

- [Codex–Antigravity Bridge](https://github.com/Common-ka/codex-antigravity-bridge) supports asynchronous delegation and a Windows ConPTY workaround. The reviewed [MCP server](https://github.com/Common-ka/codex-antigravity-bridge/blob/main/mcp_server.py) and [execution adapter](https://github.com/Common-ka/codex-antigravity-bridge/blob/main/agy_adapter.py) did not pass a conversation ID to subsequent runs. Its advisory prompt alone is insufficient to guarantee read-only behaviour. Inspect the [Windows approach](https://github.com/Common-ka/codex-antigravity-bridge/blob/main/agy_pty.py) if needed.
- [Multiagents](https://github.com/zetbrush/multiagents) is useful for comparing orchestration workflows. The version reviewed described unattended approval behaviour incompatible with the proposed defaults.
- [Open Agent Bridge](https://github.com/kevinArgueta96/open-agent-bridge) is relevant to peer messaging. Avoid relying on undocumented session injection mechanisms.

None was installed, live-tested or security-audited. Check licensing and version changes before adopting any third-party code.

## Open decisions after the pilot

- Which desktop interfaces can reliably relay lead actions and display waiting questions?
- Is explicit resume fast enough, or is a live process worth its added lifecycle complexity?
- Can the local environment enforce the promised file and tool permissions? Disable unverified modes.
- What retention period, provider sharing rules and budget limits does Ravi want for real projects?
- Which review modes demonstrably improve outcomes? Is a dashboard still worth building?

