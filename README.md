# Agent Collaboration Hub

**15 December 2026 · Phase 0 in progress**

Agent Collaboration Hub aims to let one person direct several agents from one conversation. A local service will own project state, permissions and assignments. Thin MCP clients will connect each interface, and adapters will handle provider-specific sessions. The working name is provisional.

## Start here

1. Read [Product brief and decisions](docs/01-product-brief.md) for what Ravi wants and why.
2. Read [Implementation plan](docs/superpowers/plans/2026-12-14-agent-collaboration-hub.md) for the architecture, proposed files, 45 checklist items and release tests.
3. Use [Compatibility investigation](docs/compatibility.md) as the first working record. It separates observations from untested assumptions.
4. Consult [Collaboration scenarios](docs/02-scenarios.md) for end-to-end acceptance tests and [Integration notes](docs/03-integrations.md) for official sources and alternatives.

## Current status

| Item | Status |
|---|---|
| Product and engineering plan | Ready for review |
| Git repository | Handoff and Phase 0 investigation only. No package environment or production code |
| Windows launch | 8/8 live CLI turns passed, including concurrent sessions and explicit resume after exit |
| Account access | Signed-in CLI runs succeeded with API credentials excluded and paid credit use guarded |
| Previous bridge | Public source reviewed only. No dependency or installation |
| Next decision | Verify denied writes, cancellation and failure handling before enabling unattended work |

See the [Phase 0 evidence and test conditions](docs/compatibility.md) before installing tools, changing settings, sending prompts or beginning the build. Keep live tests opt-in and use disposable data only.

## Milestones

- **v0.1** — Validate the machine, build an offline core and connect both real tools.
- **v0.2** — Demonstrate useful two-way consultation with no manual message copying.
- **v0.3** — Transfer leadership, switch interfaces and isolate simultaneous writers.
- **v1.0** — Verify recovery, privacy, portability and a third simulated adapter.

The original planning estimate was 6.5–14 developer days for one developer. Re-estimate after Phase 0. No deadline or cost commitment was made.

