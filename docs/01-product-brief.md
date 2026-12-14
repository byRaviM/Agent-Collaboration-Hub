# Product brief and decisions

[Start here](../README.md) · [Full plan](superpowers/plans/2026-12-14-agent-collaboration-hub.md)

## Why Ravi wants this

Ravi uses Codex with Astra 6.3 and Antigravity with Gemini 4 Neon. He wants to give one instruction, have agents know what each other is doing, let them question and improve each other's work, and receive a consolidated answer. He wants simultaneous work on the same project without maintaining two parallel conversations himself. Today he can choose either interface manually. The hub should make switching tools or replacing a model routine.

The presentation skill was the setting for the initial discussion. This product is a separate, reusable project. A presentation task may be a future pilot only if explicitly selected. Use disposable fixtures for development and never assume access to another project's content.

## Requested outcomes

- One user-facing conversation at a time, with an inspectable record of the agent exchanges and important disagreements.
- Persistent, scoped discussions. Either agent can raise a question during work. The lead resolves ordinary issues and brings user decisions back to Ravi.
- Codex and Antigravity first. Each must be eligible to lead or collaborate where verified. Support staying in one interface while the other agent leads.
- Swap models, change provider, or add additional agents without rewriting the coordination logic. Claude and DeepSeek are examples for future compatibility.
- Allow simultaneous work with explicit ownership, status and integration checks.

## Proposed decisions and rationale

| Decision | Why | Revisit when |
|---|---|---|
| Build a small independent hub using official interfaces | The reviewed bridge handles delegation but lacks explicit conversation resumption and shared leadership | Another maintained tool passes the same tests with less maintenance |
| One active lead per run | Prevents competing assignments and gives the user one accountable answer | Real workflows demonstrate a need for multiple leads |
| Keep interface, role, adapter and model profile separate | Changing one should not force the others to change | A provider restricts one combination, in which case gate that combination |
| Deterministic local service with thin MCP clients | Both applications see the same work and no third model is required | Idle delivery or remote access becomes essential |
| Resume by explicit session ID initially | Survives process exits and avoids accidentally resuming another conversation | Measured latency or streaming requirements justify persistent processes |
| Save portable project state separately | Agent replacement depends on a good handover | Retention and privacy requirements are clarified |
| Start with a fake adapter and disposable workspaces | Exercise failure cases without wasting quota or risking real files | Live compatibility testing is explicitly in scope |
| Prefer signed-in official tools | Existing subscriptions are the preferred route | A future provider requires separately approved API billing |

These engineering choices are recommendations. Python, SQLite, the working name, default limits, timeline and release labels remain open to revision. The user has not requested a hosted service, automatic spending, a graphical dashboard or an always-on autonomous team.

## How collaboration should feel

| Mode | Behaviour |
|---|---|
| Solo | Keep small tasks with the active agent |
| Consult | Request an independent second opinion |
| Review | Examine completed work and verify specific claims |
| Discuss | Continue the same exchange until resolved or bounded |
| Parallel | Assign separable work and integrate results |
| Compete | Develop alternatives independently against common criteria |
| Auto | Choose a mode according to value, risk and allowance |

Start with manual consultation. Add automatic selection after observing whether collaboration improves results. Keep this policy portable across clients. A future Codex skill may teach the workflow but must not be required for Antigravity to lead.

## What must remain visible

The final response should identify the lead, contributors, recommendation, verified results, outstanding disagreement, changed artifacts and any decision Ravi must make. Expose concise messages and evidence on request. Do not rely on or collect hidden reasoning. Do not claim a provider's private conversation was migrated.

