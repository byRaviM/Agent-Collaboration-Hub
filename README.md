# Agent Collaboration Hub

**Project handoff · 14 December 2026 · Planning complete, implementation not started**

Open this folder as its own Codex project. It can become the repository root. No previous chat or presentation project files are needed. The working name is provisional.

## Start here

1. Read [Product brief and decisions](docs/01-product-brief.md) for what Ravi wants and why.
2. Read [Implementation plan](docs/superpowers/plans/2026-12-14-agent-collaboration-hub.md) for the architecture, proposed files, 45 checklist items and release tests.
3. Use [Compatibility investigation](docs/compatibility.md) as the first working record. It separates observations from untested assumptions.
4. Consult [Collaboration scenarios](docs/02-scenarios.md) for end-to-end acceptance tests and [Integration notes](docs/03-integrations.md) for official sources and alternatives.

## Suggested first message for the new project

> Read README.md and all linked planning documents. We are starting the standalone Agent Collaboration Hub. Keep the core independent of any tool, model and project. Begin Phase 0 with read-only checks and record the results in docs/compatibility.md. Reconcile the current installed versions with official documentation. Identify the smallest live test that proves session continuity in both directions. Report blockers, expected subscription use and the next decision before installing anything, changing settings, sending live prompts or starting implementation.

## Current status

| Item | Status |
|---|---|
| Product and engineering plan | Ready for review |
| Source code, Git repository, package environment | None created in this handoff |
| Desktop and CLI compatibility | Preliminary inspection only |
| Live authentication, model access and quota use | Unverified |
| Previous bridge | Public source reviewed only. No dependency or installation |
| Next decision | Which capabilities can be verified safely on this machine? |

This is a documentation package. The future implementation commands in the plan are not setup steps for opening it. The original request authorized planning only. Follow Ravi's instructions in the new project for execution.

## Milestones

- **v0.1** — Validate the machine, build an offline core and connect both real tools.
- **v0.2** — Demonstrate useful two-way consultation with no manual message copying.
- **v0.3** — Transfer leadership, switch interfaces and isolate simultaneous writers.
- **v1.0** — Verify recovery, privacy, portability and a third simulated adapter.

The original planning estimate was 6.5–14 developer days for one developer. Re-estimate after Phase 0. No deadline or cost commitment was made.

