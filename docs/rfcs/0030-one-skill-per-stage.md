# RFC 0030 — One skill per stage

## Summary

A stage is a skill. A harness runs it. cw verifies the outcome. Changing harnesses must preserve the workflow.

Start with REVIEW on Claude and Codex, then move PLAN, IMPL and FINALIZE. Keep OpenCode working on its current path. Its migration follows separately.

## Motivation

In #4712 the same Codex lane changes who reads the ticket and posts the verdict when a repository supplies its own review skill. The engine is read-only. The **stage session** around it should still read and post. Fixing that one branch leaves the next workflow change to be implemented twice.

This split was deliberate. RFC 0018 D-2 put Codex REVIEW in Python. D-6 rendered subsets of the other stages and the renderer appends overrides. RFC 0029 D-17 explicitly left those implementations standing. At 6e29c7b9 the manifest marks 87 of 87 review elements implemented on Claude and 15 on Codex. Those are declarations, not a measurement of live behavior. Counting shared prompt fragments cannot establish that both sessions follow the same rules.

ADR-0023 already says it is superseded. A nearby caller can still look like the pattern to copy. Change the advice people and agents read when planning work, then exercise both launch paths in CI.

## Design

Use this review question for every proposed change. **If we switch the same task from Claude to Codex, which line changes the work the session must do?** If a launcher, prompt suffix or Python driver supplies that line, move it to the skill. A different argument for passing a file is transport. A different rule for choosing a reviewer is workflow. Rejecting evidence for the wrong commit is a shared cw check.

For example, a new requirement to review migrations belongs once in the REVIEW skill. Supply the same changed-file facts to both harnesses. If completion requires machine-checkable evidence, validate that evidence once in cw. Test the actual inputs after the last launcher transformation, since a common skill path followed by a conflicting suffix still produces two workflows.

Keep comments that explain live constraints. Replace advice to extend a legacy path with a pointer to the shared entry point and its removal ticket. When the path goes, delete the comment and any test whose sole purpose was to preserve that split. Keep the behavior test on the replacement.

### Epic I — Establish one source for each stage

Put the ownership rule in the architecture contract, with a counterexample and a working example. Deliver one versioned skill directory per stage through the existing launchers. For the same revision and inputs, both sessions receive the same instructions, references and task facts. A change to the workflow is a change in one place.

### Epic II — Run REVIEW as a skill

The session runs the built-in review or invokes the repository engine, handles findings, fixes and rereviews, and posts its own result. cw supplies deterministic operations that validate evidence, record the ledger and enforce routing. A selected review engine changes only how a round produces findings.

### Epic III — Move PLAN, IMPL and FINALIZE

Move one stage at a time onto the proven delivery path. Preserve the commands people already invoke, durable artifacts, gates, resume behavior and permissions. Remove each displaced implementation as its last consumer moves.

### Epic IV — Prove the old workflows are gone

Trace actual launch inputs and outcomes across the four stages, remove unused glue, and keep a regression test for independent workflow instructions. Leave the OpenCode path and unrelated contract checks intact.

## Phasing

- Sprint 1, waves 0–1. Record the decision, establish the baseline and prove portable skill delivery.
- Sprint 2, waves 2–4. Move review rounds, then fix cycles, then switch both launchers. Coordinate #4712 before engine cutover.
- Sprint 3, waves 5–7. Move PLAN, IMPL and FINALIZE in order.
- Sprint 4, wave 8. Verify deletion and publish the migration evidence.

## Resolved decisions

- **D-1 — One authoritative skill per stage.** Each of PLAN, IMPL, REVIEW and FINALIZE has one tracked SKILL.md with relative references and helpers. Existing entry commands delegate. Package and install from the same source. A harness receives the resolved skill and task context. No harness-specific workflow addendum, fallback prompt or second stage specification.
- **D-2 — The session owns procedure.** The skill directs reviewer selection, delegation, fix cycles, ticket reads and publication. It can call shared deterministic tools. The harness adapter may translate invocation, tool names, runtime context, liveness and result transport. It cannot select a different procedure. A missing capability is reported accurately and cannot silently count as completed work.
- **D-3 — cw independently checks evidence.** Preserve one result publication path per backend, the existing result schema, validation, ledger, budgets, dispatcher stops and routing. A claimed pass cannot substitute for required evidence. Preserve existing user settings, approvals and permission policy. No new agent, service, persistent setting or user prerequisite.
- **D-4 — Separate the stage from its engine.** Preserve the default-branch engine, read-only preamble, pinned head, coverage and summary validation. The surrounding session reads the ticket and posts its own validated verdict. Preserve ADR-0029 including nonbinding comment IDs, the hardening exception and nonblocking failed posts.
- **D-5 — Migrate by stage.** Claude and Codex first. Preserve OpenCode behavior. No permanent migration toggle. Preserve public entry points and custom repository assets. Retire duplicate code with its last caller. Do not delete a path owned by an outstanding proof ticket.
- **D-6 — Make the decision discoverable and testable.** Amend RFC 0018 D-2 and D-6 and the implementation exception in RFC 0029 D-17 for migrated stages. Preserve historical rationale. Mark remaining exceptions with owner, scope and removal condition. Review new behavior against the architecture rule and test actual launch paths.
- **D-7 — Coordinate existing work.** #4712 owns the immediate engine I/O defect. RFC 0025 #4333 owns manifest removal after real engine proof. RFC 0028 #4608 gates #4609, #4610 and #4611. RFC 0029 owns loop policy and its changes to confirmation, tip handling and convergence. Adopt the policy shipped at cutover and coordinate overlapping edits without creating parallel rules. Do not require these entire RFCs to finish before starting.

## Tickets

### S1 — Record stage ownership and mark superseded guidance

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** RFC 0018 D-2 and D-6 and RFC 0029 D-17 still direct readers toward separate implementations. Coordinate the next free principle number with #4643.
- **Scope:** D-1, D-2, D-3, D-5, D-6, D-7
- **Acceptance:**
  - Add an ADR, index link and matching ARCHITECTURE.md principle and anti-pattern. Show where a new reviewer rule belongs and where a transport change belongs. Verify plan and soundness review inputs see the rule.
  - Add scoped amendment links at the old decisions and relevant ADR passages. Preserve ADR-0029 and the already superseded ADR-0023. Distinguish live implementation from future direction in launcher comments and contributor guidance. Remove transition comments with their paths.
  - Inventory existing workflow overrides and deferred review elements with their migration ticket. Test that a new standalone backend workflow or expanded exception fails against the baseline while a launch argument change passes.

### S2 — Deliver the same skill to Claude and Codex

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** Three Codex stages use rendered fragments and overriding addenda. A skill must also work from installed cw in a different project without this checkout.
- **Scope:** D-1, D-2, D-3, D-5, D-6
- **Acceptance:**
  - Resolve one portable skill directory, stage inputs, references and existing result contract through both actual launch builders. Preserve repo and installed source precedence, version checks, interactive commands and existing runtime defaults.
  - Test isolated installs, paths containing spaces, missing assets and conflicting copies. Verify identical workflow content and task facts for identical inputs. Missing instructions cannot select an alternate workflow.
  - Exercise a negative test injecting a conflicting instruction after the shared skill. Assert it fails even when the skill path is correct. Keep existing launch and harvest tests.

### R1 — Run built-in and repository review rounds from one skill

- **Epic:** II
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** S2
- **Context:** Build on #4712 for engine I/O. Verify its fix before switching engines. A repository supplies a findings producer inside REVIEW, never a replacement stage.
- **Scope:** D-1, D-2, D-3, D-4, D-5, D-7
- **Acceptance:**
  - Use one REVIEW skill for roster selection, plan obligations, full and delta rounds and repository engine invocation. Preserve default-branch materialization, scratch cleanup and read-only checks. Account for each deferred review rule with a behavioral test or documented applicability.
  - Run the same non-GitHub cases on both harness paths. A failed read stops with a typed reason. A valid round posts once with the pinned commit and marker, records nonbinding IDs and reports a failed post without retrying review. No courier or outbox on migrated rounds.
  - Reject stale heads, incomplete coverage, invalid summaries and unauthorized worktree mutations before a passing verdict. Verify #4712 with both per-role values while supported.

### R2 — Move fix cycles and rereview into REVIEW

- **Epic:** II
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** R1
- **Context:** Codex currently drives fixes in Python. Keep deterministic ledger operations callable by the skill and coordinate RFC 0029 policy changes.
- **Scope:** D-2, D-3, D-4, D-7
- **Acceptance:**
  - Exercise a blocking finding, an authorized fix, rereview and clean exit through both launchers. Verify the same evidence reaches the ledger and the same configured stops, budgets, escalation and confirmation decisions apply.
  - Cover exhausted budgets, moved tips, resume after interruption, and a forged clean result with missing evidence. Preserve independent validation, settlement authority and existing confirm configuration. No nested duplicate fix loop.

### R3 — Switch both REVIEW launchers and retire duplicate procedures

- **Epic:** II
- **Wave:** 4
- **Sprint:** 2
- **Depends on:** R2
- **Context:** A successful skill invocation alone does not prove the old driver stopped making workflow decisions.
- **Scope:** D-1, D-2, D-3, D-4, D-5, D-6, D-7
- **Acceptance:**
  - Route both production entry points through the shared skill. Show equivalent decisions and artifacts for the same inputs including a real fix cycle. Verify exactly one result per stage and no duplicate posts on resume.
  - Remove displaced roster, prompt and loop logic with no callers. Retain shared checks. Isolate remaining proof-gated callers under #4333 and #4608–#4611 and verify they cannot become the default by accident.
  - Update the manifest from observed behavior, retire displaced tests only with replacement coverage and shrink the exception inventory. Verify OpenCode behavior is unchanged.

### M1 — Move PLAN to the shared skill

- **Epic:** III
- **Wave:** 5
- **Sprint:** 3
- **Depends on:** R3
- **Context:** The Codex PLAN prompt renders a subset and appends overrides. Use the REVIEW delivery mechanism and preserve existing stage boundaries.
- **Scope:** D-1, D-2, D-3, D-5, D-6, D-7
- **Acceptance:**
  - Exercise intake, hardening resolutions, ticket reads, plan artifact, required review stations, failed post and approval park. Only the authorized row command releases approval.
  - Test both production launchers and existing interactive entry points. Compare decisions and durable artifacts on success and failure. Remove displaced PLAN prompt overrides and render consumers, shrink exceptions and retain shared verification and OpenCode consumers.

### M2 — Move IMPL to the shared skill

- **Epic:** III
- **Wave:** 6
- **Sprint:** 3
- **Depends on:** M1
- **Context:** The Codex IMPL prompt renders a subset and appends overrides. Use the REVIEW delivery mechanism and preserve existing stage boundaries.
- **Scope:** D-1, D-2, D-3, D-5, D-6, D-7
- **Acceptance:**
  - Exercise scope, plan obligations, gates, commit and push evidence and interrupted resume. A claimed pass cannot bypass the configured quality gates or the dispatcher review stop.
  - Test both production launchers and existing interactive entry points. Compare decisions and durable artifacts on success and failure. Remove displaced IMPL prompt overrides and render consumers, shrink exceptions and retain shared verification and OpenCode consumers.

### M3 — Move FINALIZE to the shared skill

- **Epic:** III
- **Wave:** 7
- **Sprint:** 3
- **Depends on:** M2
- **Context:** The Codex FINALIZE prompt renders a subset and appends overrides. Use the REVIEW delivery mechanism and preserve existing stage boundaries.
- **Scope:** D-1, D-2, D-3, D-5, D-6, D-7
- **Acceptance:**
  - Exercise clean and moved tips, PR creation and reuse, failed ticket post, signoff, merge policy and resume without duplicate publication. Preserve human approval and existing defaults.
  - Test both production launchers and existing interactive entry points. Compare decisions and durable artifacts on success and failure. Remove displaced FINALIZE prompt overrides and render consumers, shrink exceptions and retain shared verification and OpenCode consumers.

### V1 — Verify all four stages and remove unused workflow code

- **Epic:** IV
- **Wave:** 8
- **Sprint:** 4
- **Depends on:** M3
- **Context:** A common entry point can conceal separate implementations. Audit launch inputs and outcomes after the last migration.
- **Scope:** D-1, D-2, D-3, D-4, D-5, D-6, D-7
- **Acceptance:**
  - Run the four-stage matrix on both launch paths with success, failure and resume evidence. Prove that a single rule change reaches both, a conflicting backend addendum fails CI and a transport-only change passes. Record live evidence separately from simulated runs.
  - Trace remaining callers before deleting unused renderers, overrides, golden files and obsolete comments. Preserve contract checks with live consumers. List remaining exceptions with owning tickets and verify all proof gates before claiming deletion.
  - Update operator and contributor docs, demonstrate installed skill resolution, verify OpenCode regression coverage and run all required repo gates with unchanged coverage floors.

## References

- `ARCHITECTURE.md:495` — trust the harness. Dispatcher stops remain independent at line 510.
- `docs/adr/0029-the-session-owns-ticket-io.md:9` — sessions own ticket work and cw owns gates.
- `docs/rfcs/0018-backend-stage-parity.md:64` — previous split between Python REVIEW and rendered stages.
- `docs/rfcs/0029-one-review-loop.md:158` — implementation exception this RFC revises.
- `.claude/commands/auto-dev-review.md:325` — inline engine boundary.
- `src/cw/codex_background_session.py:38` — engine selection bypasses the built-in session.
- `src/cw/codex_background.py:578` — session selection decides who posts.
- `src/cw/codex_review/_engine_round.py:704` — manifest and single-turn paths.
- `src/cw/review_engine/constants.py:35` — engine preamble prohibits posting.
- `src/cw/data/contract_manifest.yaml:856` — declared review coverage.
- `src/cw/contract_manifest/_render.py:469` — stage-specific addenda.
- `src/cw/codex_plan/_prompt.py:366` — PLAN render consumer.
- `src/cw/codex_impl/_prompt.py:224` — IMPL render consumer.
- `src/cw/codex_finalize/_prompt.py:158` — FINALIZE render consumer.
- `src/cw/opencode_runner.py:255` — existing OpenCode assumptions to preserve during this migration.
- `tests/test_codex_session_round_flow.py:615` — pins the current engine exception.
- `tests/test_architecture_conformance_pins.py:1` — precedent for architecture regression tests.

## Handoff Brief

**Authored:** 2027-01-01 at 6e29c7b9
**Exit:** 1 sprint block

### Decisions

D-1 through D-7 above bind the sprint. One source prevents competing instructions. Independent verification protects gates even when a session reports success incorrectly. Revisit transport details at S2 if installed runs contradict them. A change in ownership or rollout scope returns to the operator.

### Rejected approaches

- Translating the workflow into Python duplicates the decisions the skill already makes.
- Keeping REVIEW as a permanent special case leaves the largest divergence in place.
- Migrating every harness at once would change OpenCode before we have verified its capabilities.

### Evidence

References above identify the current callers. Refresh the base, ticket status and proof records at each cutover.

### Do not re-adjudicate

- **Cut from scope:** changing user permissions, confirmation policy, queue authority or tracker providers.
- **Deferred:** OpenCode migration follows the Claude and Codex rollout once local runtime capabilities have been verified separately.
- **Exit choice:** RFC sprint for traceable dependencies and fresh worker contexts.

### Orchestrator brief

- **Drives:** Use sprint-buildout, then dispatch approved tickets in dependency order in fresh sessions. Check external dependencies in D-7 separately. Start S1 independently of #4712. Keep the engine fix on its own ticket.
- **Gates:** Preserve configured human stops and real proof requirements. A test double cannot supply operator evidence. Check harness availability before live runs. Leave unavailable live proof outstanding.
- **Terminal state:** Four shared skills drive Claude and Codex. No backend chooses stage policy. All remaining transitional callers have explicit owners and removal conditions. OpenCode continues to work.

## Issues

Issues: [milestone 35](https://github.com/mattwwarren/claude-workspace/milestone/35), epics #4713 (I), #4714 (II), #4715 (III) and #4716 (IV).

- Sprint 1 — #4717 (S1), #4718 (S2)
- Sprint 2 — #4719 (R1), #4720 (R2), #4721 (R3)
- Sprint 3 — #4722 (M1), #4723 (M2), #4724 (M3)
- Sprint 4 — #4725 (V1)

Related issues in this milestone include #4697, #4363, #3912 and #3909. Track #4712 separately before the engine cutover.
