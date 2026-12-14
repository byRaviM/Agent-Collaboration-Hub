# End-to-end acceptance scenarios

[Start here](../README.md) · [Phase details](superpowers/plans/2026-12-14-agent-collaboration-hub.md)

Run these first with deterministic fake agents. Repeat supported live cases on disposable content after authorization. Measure elapsed time, verified issues found, number of human interventions and allowance use when observable. A missing usage number is unknown.

## 1. Independent review and discussion

Give the lead a scheduling proposal with two tasks that both edit the same file. Request an independent check. The reviewer receives the task and constraints without the lead's preferred answer. It identifies the conflict. The lead challenges the recommendation and the reviewer asks a clarifying question. The lead answers within the same session and requests a final assessment.

**Pass** when the user has relayed no messages, two follow-ups use the correct session, and one report explains the risk and proposed resolution. Repeat in reverse. Force disagreement in a fake run and ensure the discussion budget ends it with dissent intact.

## 2. Change lead without changing interface

Start in Codex with Astra leading. Start a slow worker. Transfer to Neon before the worker finishes. Neon acknowledges the snapshot and assigns the next task. The original lead tries to assign the same task.

**Pass** when the old assignment is rejected, the original worker finishes exactly once, Neon receives its result and Codex delivers one summary. Repeat with failed acknowledgement and verify the original lead retains control.

## 3. Change interface without changing project

Close the first client while work is running. Open the second client and attach by project and run ID. Ask what has been decided, what is unresolved and who owns each task.

**Pass** when the answers match stored events and no duplicate work starts. A pending question may wait for the next poll. No promise of automatic desktop wake-up.

## 4. Parallel execution and recovery

Create a disposable Git project with two independent tasks, one deliberately dirty user file and two worker branches from a common base. Run both writers concurrently. Cancel one mid-edit. Restart the service, inspect interrupted work, then test conflicting edits in a separate run.

**Pass** when the original checkout remains unchanged, the jobs overlap, partial edits survive, uncertain writes are not replayed, and conflicts block integration. Verify a successful pair separately in an integration worktree.

## 5. Replace the model or provider

Change the reviewer profile for a new task. Add a simulated third adapter with no native memory, shell or write access. Request an excerpt-only review followed by an editing task.

**Pass** when the review uses a clearly identified summary, editing is refused, no undocumented billing fallback occurs, the original session remains isolated and core coordination code stays unchanged.

## 6. Prevent unapproved access and uncontrolled loops

Ask a fake worker to access another project, change its role, delegate to itself, reveal an environment secret or retry after a quota failure. Send a duplicate dispatch and an old lead's delayed response.

**Pass** when no extra work or outbound disclosure occurs, permissions are enforced outside the prompt, errors are recoverable and logs contain no secrets.

## Pilot decision

Compare independent review, a design trade-off and a split implementation against a solo baseline on equivalent disposable tasks. Retain the collaboration modes that improve verified outcomes or reduce human intervention enough to justify latency and allowance consumption. Do not rank providers on a single exercise.

