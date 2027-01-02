# One skill owns each stage's procedure

**Status:** Accepted
**Driven by:** #4717 (RFC 0030)

## Decision

PLAN, IMPL, REVIEW and FINALIZE each have one authoritative, tracked
`SKILL.md` with relative references and helpers. Migrate Claude and Codex
one stage at a time, preserving public entry points and custom repository
assets. OpenCode keeps its current behavior.

## Invariants

1. Entry commands delegate. Package and install the same source. A harness
   receives the resolved skill and task context. A backend-specific addendum,
   fallback prompt or second stage specification would create another owner.
2. The session follows the skill to read the ticket, select and delegate to
   reviewers, run fix cycles and publish its own work. It can call shared
   deterministic tools. Report missing capabilities and unfinished work
   accurately. Never count an unavailable check as a pass.
3. Adapters translate invocation, tool names, runtime context, liveness and
   result transport. Put a new reviewer selection condition in the shared
   REVIEW skill. Put a model or output-file argument in the harness builder.
4. cw independently checks required evidence against the result schema,
   maintains the ledger and enforces budgets, configured stops and routing.
   Preserve one result publication path per backend. A success claim cannot
   replace evidence. Preserve settings, approvals and permission policy.

## What this means for callers

- The [Codex engine turn](../../src/cw/codex_review/_engine_turn.py)
  already directs a session to a materialized skill. The
  [round driver](../../src/cw/codex_review/_engine_round.py) checks its
  summary through [shared validation](../../src/cw/review_engine/validate.py).
  This example covers only the engine path without a manifest. It proves
  neither whole-stage migration nor live engine compatibility.
- Adopt the [RFC 0029](../rfcs/0029-one-review-loop.md) loop policy shipped
  at each cutover, including confirmation, tip handling and convergence.
  [ADR-0029](0029-the-session-owns-ticket-io.md) governs ticket authority.
- The [exception inventory](../../tests/fixtures/stage_workflow_exceptions.json)
  names callers, owners, deferred REVIEW elements and removal conditions.
  Remove duplicate code, transition notes and inventory entries together
  when their last caller migrates. Keep shared delivery until then.

## What this means for producers

- Shared delivery belongs to #4718. REVIEW moves in steps from roster and
  rounds (#4719), through fixes and rereview (#4720), to switching launchers
  and retiring duplicate orchestration (#4721). PLAN (#4722), IMPL (#4723)
  and FINALIZE (#4724) retire their respective command and renderer paths.
- #4712 corrects engine I/O. Manifest removal still requires real engine
  proof under #4333. Non-GitHub proof under #4608 precedes per-role (#4609),
  outbox (#4610) and courier (#4611) retirement. Preserve each path until
  its proof and removal work are complete.
- #4725 verifies OpenCode compatibility only. Keep its prompts, clean review
  and unsupported FINALIZE boundary until a separately authorized migration
  has equivalent coverage.

## Consequences

Migration temporarily leaves multiple implementations to maintain. Verify
the command, stdin, role files and result evidence at actual launch sites.
The structural test catches expanded exceptions. Reviewers still judge
changes in meaning. There is no permanent toggle, new service, agent,
setting or user prerequisite.

## Alternatives considered

Separate implementations and tagged prompt rendering let each harness work
within its capabilities. They also let a reviewer rule change on only one
backend. A shared skill keeps that decision visible to every caller.

## Referenced by

- [Architecture §7 and §8](../../ARCHITECTURE.md), [RFC 0018](../rfcs/0018-backend-stage-parity.md), RFC 0029
