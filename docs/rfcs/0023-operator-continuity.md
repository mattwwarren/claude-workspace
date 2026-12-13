# RFC 0023 — Operator continuity and context reuse

## Summary

A developer sends a ticket link to a chat assistant. The active orchestrator session dispatches the ticket through cw and can go idle. When a decision is needed or a requested outcome is ready, cw pushes a compact interrupt through MCP to the session currently responsible for the work. The assistant can then handle an authorized retry or report the outcome in the originating thread. The project's existing workers implement and review the change. Adding a local coding backend, benchmarking models and setting a context-window target are outside this RFC.

A developer should be able to hand an active ticket from one operator to another and continue at the first unfinished action. A returning reviewer should see what changed, the findings still open and the evidence it can rely on. Neither should have to reconstruct the ticket from transcripts.

Review may remain the largest use of inference. Developers choose pace, models and review depth. Measure how much work cw repeats without gaining evidence. Keep required independent confirmation fresh. Handle the proposed change to ADR 0021 separately.

## Motivation

In the [first post-rollout sample](../review-spend-2026-12.md), nine of twelve repeat loop reads fell back to full. Eight had the reason `base_changed`. Of those, five had different recorded bases and three had no earlier recorded basis. These cases call for different fixes. None of the three full confirmations in that window followed a recorded delta on the same ticket, so the sample cannot establish the safety of narrower review.

Consider a six-role review where five results are usable and one is malformed. A new operator currently has to reconcile the queue, worktree, review workspace and ledger manually. The recovery test below asks whether a new operator can identify the one remaining job and safely request it.

The [stage document inventory](../stage-doc-rule-inventory-2026-12.md) found that just 1% of inventoried core text was in blocks fully enforced by code. Deleting every ticket reference would discard guidance. Start with one recurring action and measure everything the worker actually loads.

## Design

```mermaid
flowchart LR
    D[Developer] -->|Ticket| O[Active orchestrator session]
    O -->|Dispatch or decision| C[cw]
    C -->|Work| W[Workers]
    W -->|Results and evidence| C
    C -->|Relevant interrupt via MCP| O
    O -->|Question or outcome| D
```

### Epic I — Dispatch and resume a ticket from any operator

Expose a read-only ticket view and an action interface over existing queue operations. Render the same data through the CLI and ordinary MCP tools. Reuse the existing cw-operator event stream and attention filters. The current MCP proxy targets one harness. Each supported adapter must demonstrate that a notification reaches an idle session. Tool access alone does not establish this capability. Report unsupported delivery explicitly and keep manual inspection available. A fresh operator sees the objective, current revision, required evidence, completed work, outstanding choices and reasons. The runtime checks authority and freshness when acting.

### Epic II — Reuse valid work

Keep review results in the existing review workspace and convergence ledger. A valid result can survive the loss of a model session. A warm session is useful when the same reviewer continues the same job under unchanged authority. A cold restart or a different model can resume from durable evidence. Keep provider session handles private to their harness. Independent confirmation starts separately and reads the full required scope.

### Epic III — Send only the context the next action needs

Pilot the change on retrying a malformed reviewer response. Give the worker its role, relevant constraints, current diff reference, open findings, output schema and a way to retrieve supporting material. Resolve optional skills and exception instructions on demand. Preserve required repository instructions and expose any additional context a harness injects.

## Phasing

| Wave | Operator | Review | Context |
| --- | --- | --- | --- |
| 0 | O1 | R1 | C1 |
| 1 | O2 | R2 | C2 |
| 2 | H1 | | |

## Resolved decisions

- **D-O1 — One source of state.** Project existing queue, review and evidence records. Reuse current transition and admission rules. No second scheduler or parallel task store.
- **D-O2 — Actions are conditional.** Recheck actor permissions, ticket revision and evidence at execution. Deduplicate repeated submissions. A tool response conveys no extra authority.
- **D-O3 — Push relevant interrupts.** Route an interrupt to the active authorized session for its scope, even after handoff. Suppress routine progress and repeated alerts before waking the model. On attach or reconnect, reconcile outstanding decisions and requested outcomes once against durable state. No scheduled model status checks.
- **D-R1 — Account for repetition.** Report why each prior result was retained, invalidated or unavailable. Keep missing usage distinct from zero. No automatic quota allocation or target review percentage.
- **D-R2 — Preserve the review contract.** A failed role stays outstanding. Reuse only attributable results with matching inputs. Uncertain equivalence follows the existing full fallback. Keep the confirmation policy unchanged.
- **D-C1 — Load by action.** Count setup, tool listings, optional lookups and resumed history in comparisons. Harnesses can differ in which inputs they expose or control.
- **D-H1 — Prove a handoff.** Test warm continuation, cold restart and a different operator on the same fixtures. A model transcript is never required for recovery.

## Tickets

### O1 — Render an operator view from durable ticket state

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Extend the existing dev-queue show and next-action projection with just enough evidence to continue a parked ticket.
- **Scope:** D-O1, D-O2
- **Acceptance:**
  - A fresh process can identify the outstanding reviewer, completed roles, head, basis, blocker and permissible next actions on a synthetic six-role review fixture.
  - Missing or contradictory records produce an explicit uncertainty and no automatic advance.
  - The view omits credentials, raw transcripts and provider session handles.

### R1 — Explain every repeated review

- **Epic:** II
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** The current basis resolver combines missing historical evidence with actual base movement.
- **Scope:** D-R1, D-R2
- **Acceptance:**
  - History distinguishes absent prior basis, changed base, changed backend, initial read, reviewer protocol retry and independent confirmation without changing the stored legacy reason.
  - Fixtures reproduce the five changed and three missing cases and retain existing conservative decisions.
  - Reports separate observed usage from estimates and count repeated roles and full reads by cause.

### C1 — Baseline the complete cost of one reviewer retry

- **Epic:** III
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Measure the complete retry, including its parent and subagents, using existing usage reporting.
- **Scope:** D-C1, D-R1
- **Acceptance:**
  - A repeatable fixture records prompt bytes by source, available cache reads and writes, turns, role launches and output validity.
  - The report distinguishes unavailable measurements and avoids counting the same usage twice.

### O2 — Deliver MCP interrupts to the active orchestrator and expose ticket actions

- **Epic:** I
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** O1
- **Context:** The runtime already filters operator events. Connect those events to the current session and expose the same ticket actions through CLI and MCP.
- **Scope:** D-O1, D-O2, D-O3
- **Acceptance:**
  - Enqueuing an authorized ticket uses the existing project routing and admission checks. Replaying the same request returns the existing ticket handle without dispatching twice.
  - CLI and MCP return the same versioned ticket view and invoke the same action handler.
  - Duplicate requests after a lost response cannot launch a second worker. Stale or unauthorized requests return a reason and no mutation.
  - An idle interval and routine worker progress produce zero model turns and zero scheduled status queries by the orchestrator. A qualifying blocker wakes the active session once with the ticket handle, revision and reason. Fetch supporting evidence on demand.
  - After handoff, only the new authorized session receives subsequent interrupts. An action from the former session cannot advance the ticket.
  - If no session is attached, retain outstanding work. Reconnect delivers unresolved interrupts once, suppresses duplicates and skips blockers already resolved.

### R2 — Recover one failed role without replaying successful peers

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** O1, R1
- **Context:** Reconcile persisted results before dispatch. Handle a previously failed role explicitly even if no pending role remains.
- **Scope:** D-R1, D-R2, D-O2
- **Acceptance:**
  - On unchanged inputs, five valid results and one malformed response cause exactly one retry. No clean verdict is possible before that role succeeds.
  - Changing head, base, role instructions, review policy or permissions triggers explicit revalidation or refusal. Cross-client evidence is never reused.
  - Reuse an eligible same-role session where supported. Expired sessions resume from a compact evidence summary. The independent confirmer never inherits that conversation.

### C2 — Replace the full retry instructions with an action-specific brief

- **Epic:** III
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** C1, O1
- **Context:** Review the inventory with the operator before editing stage guidance. Pilot one path while retaining the existing fallback.
- **Scope:** D-C1, D-R2
- **Acceptance:**
  - Show which instructions moved into code, stayed mandatory or became available on demand. Exercise the exception paths.
  - The normal retry loads fewer instruction bytes including follow-up fetches, and does not reload the full catalog on each turn.
  - Compare warm and cold runs including history and cache costs. Preserve mandatory gates, seeded blocker detection and valid output.

### H1 — Demonstrate dispatch and recovery through a chat assistant

- **Epic:** I
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** O2, R2, C2
- **Context:** Use a simulated chat thread and an isolated queue with synthetic ticket data. Exercise the existing worker routing without external publication.
- **Scope:** D-H1, D-O2, D-O3, D-R2, D-C1
- **Acceptance:**
  - The assistant receives a ticket link, enqueues it once despite duplicate delivery and goes idle.
  - Hand off after five usable reviewer returns. When the sixth role fails, cw pushes an MCP interrupt to the replacement session. It requests recovery once without polling. Record model wakeups and status calls alongside the retry count.
  - The assistant reports the verified result or asks for a decision when an action exceeds its authority.
  - Compare against a fresh-process control and a changed-head case. Require one retry on the unchanged case and no stale authorization on the changed case.
  - Use only synthetic identifiers and aggregate measurements in public examples. Exclude raw messages, private paths and deployment details.
  - Publish measured results for each harness, including unsupported capabilities, repeated input, fresh findings and any missed seeded blockers. Separate real harness runs from simulations.

## References

- [RFC 0022](0022-worker-context-cost.md)
- [Operator event filtering](../../src/cw/cw_operator_events.py)
- [Existing MCP channel proxy](../../src/cw/cw_operator_events_channel.py)
- [Review basis](../../src/cw/review_convergence/_basis.py)
- [Operator authority](../adr/0020-the-operator-is-the-orchestrator-session.md)

## Issues

| Wave | Tickets |
| --- | --- |
| 0 | O1 #4220, R1 #4221, C1 #4222 |
| 1 | O2 #4223, R2 #4224, C2 #4225 |
| 2 | H1 #4226 |

## Pilot boundary

Use the [operator tools and handoff measurements](../operator-continuity-mcp.md),
[native recovery procedure](../operator-review-recovery.md) and
[context comparison](../review-retry-pilot.md). The pilot is opt-in. A
protocol receiver demonstrates transport only. Live harness verification
remains open. Reuse is limited to validated evidence and the coordinator's
existing context. An independent confirmer always starts separately.
