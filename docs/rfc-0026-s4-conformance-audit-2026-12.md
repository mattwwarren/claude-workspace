# RFC 0026 S4: conformance audit

Audited commit: `7f4f780bd9d2f1e2781b5f7964502caf1a9f6de4` (2026-12-21), cw version 1.132.1.

This report checks the code paths RFC 0026 touches against every accepted ADR and every principle and anti-pattern in `ARCHITECTURE.md` §7 and §8. It describes that one commit. The PR that adds it changes no production code.

The result: one violation has to be fixed before B1 and B2 build on these paths. The stage-advance gates run git while `sessions_lock` is held (#4230). The other gaps are follow-ups.

The machine-readable twin is `docs/rfc-0026-s4-conformance-audit-2026-12.json`. It holds the evidence, every enforcement point and every test. `tests/test_rfc_0026_conformance_audit_docs.py` checks the twin and this report against each other.

## Privacy

The report holds repo-relative paths, public issue numbers, versions and reproducible commands. It has no transcripts, tokens, client names or home-directory paths.

## Method

Every verdict describes the audited commit. Nothing this PR adds changes one.

- **conforms**: an enforcement point exists, and at least one test already in the tree fails if the rule is broken.
- **gap**: the code at the audited commit violates the invariant, or a documented decision is open. Every gap has a ticket. Text that no longer matches code which meets the rule's purpose is recorded in the row note and the drift ticket (#4460), and is not a gap.
- **untested**: the code conforms, but no test in the tree would fail on a violation. A row pinned by a test this PR adds is still untested at the audited commit.
- **n/a**: the rule does not reach the audited paths. The twin gives the reason.

A gap is `blocks-2.0` only when an acceptance line of an RFC 0026 A or B ticket relies on the broken rule. Otherwise it is a `follow-up`.

Evidence has four kinds:

- `test_run`: something was run and its result observed.
- `grep` and `read`: static evidence.
- `attempted`: a probe that did not settle the question. It never supports a verdict.

An ADR counts as law when its status line starts with `Accepted` and the `ARCHITECTURE.md` reference table does not mark it superseded. Item numbers come from the tree, not from a fixed list.

How the tests were checked:

- All 71 distinct tests cited in the twin were run and passed. What each one catches was checked by a deliberate violation or by reading its assertions.
- For most `conforms` rows, the rule was then broken on purpose in `src`, one change at a time, and the cited tests failed. Each change was reverted. The twin records each one.
- ADR-0014.1 has no such mutation. Its verdict rests on the passing tests and their assertions.
- The audited commit moved once, to take in #4444 and #4465. All cited tests were run again there, and the ADR-0000 and ADR-0023 mutations were repeated. Other mutations and the probes were not: neither change touched the source they exercise.

Applicability came from the shortest static import path between an audited module and the enforcing module. Where a process boundary hides the link, the twin says so.

## Scope

The nine path areas, their modules and the rows that apply to them:

- `onboarding_setup_writes`: `src/cw/cli/maintenance.py`, `src/cw/cli/skills.py`. Rows: ADR-0005, ADR-0019.1, S7.6, S7.8, S7.14.1, S8.6, S8.8, S8.14.1.
- `stage_walk_advance`: `src/cw/dispatch/routing/stage_walk.py`, `src/cw/dispatch/routing/__init__.py`. Rows: ADR-0002, ADR-0003, ADR-0004, ADR-0005, ADR-0011, ADR-0016, ADR-0019.1, ADR-0019.3, ADR-0022, ADR-0024, S7.2, S7.5, S7.8, S7.10, S7.14.1, S7.14.2, S8.2, S8.5, S8.8, S8.10, S8.14.1, S8.14.2.
- `gate_recipes`: `src/cw/reconcile/gate_recipes.py`. Rows: ADR-0005, ADR-0009, ADR-0011, ADR-0012, ADR-0013, ADR-0019.1, S7.7, S7.8, S7.9, S7.10, S7.14.1, S7.15, S7.16, S8.7, S8.8, S8.9, S8.10, S8.14.1, S8.15, S8.16.
- `signoff_finalize_gate`: `src/cw/models/orchestrator_config/lane.py`, `src/cw/dispatch/review_gates.py`, `src/cw/cli/dev_queue/approve.py`. Rows: ADR-0003, ADR-0005, ADR-0011, ADR-0012, ADR-0015, ADR-0016, ADR-0019.1, ADR-0019.3, ADR-0020.4, ADR-0022, ADR-0024, S7.7, S7.8, S7.10, S7.14.1, S7.14.2, S8.7, S8.8, S8.10, S8.14.1, S8.14.2.
- `claim_screening`: `src/cw/dispatch/claim/screening.py`. Rows: ADR-0000, ADR-0001.2, ADR-0002, ADR-0006, ADR-0009, ADR-0011, ADR-0013, ADR-0018, ADR-0019.1, ADR-0022, ADR-0024, S7.1, S7.4, S7.9, S7.10, S7.14.1, S7.17, S8.1, S8.4, S8.9, S8.10, S8.14.1, S8.17.
- `dispatch_loop_lock_shutdown`: `src/cw/dispatch/loop.py`, `src/cw/dispatch_serve.py`, `src/cw/dispatch_supervisor.py`. Rows: ADR-0000, ADR-0001.1, ADR-0004, ADR-0005, ADR-0006, ADR-0011, ADR-0014.1, ADR-0014.3, ADR-0015, ADR-0018, ADR-0019.1, ADR-0020.5, ADR-0021, ADR-0023, ADR-0025, S7.1, S7.3, S7.4, S7.5, S7.6, S7.8, S7.10, S7.13, S7.14.1, S7.17, S8.1, S8.3, S8.4, S8.5, S8.6, S8.8, S8.10, S8.13, S8.14.1, S8.17.
- `reconcile_reap`: `src/cw/reconcile/core.py`. Rows: ADR-0000, ADR-0001.1, ADR-0001.2, ADR-0005, ADR-0006, ADR-0009, ADR-0011, ADR-0013, ADR-0014.1, ADR-0014.3, ADR-0018, ADR-0019.1, ADR-0019.3, ADR-0020.5, S7.1, S7.2, S7.5, S7.8, S7.9, S7.10, S7.13, S7.14.1, S7.14.2, S7.15, S7.16, S8.1, S8.2, S8.5, S8.8, S8.9, S8.10, S8.13, S8.14.1, S8.14.2, S8.15, S8.16.
- `operator_channel_delivery`: `src/cw/cw_operator_events_channel.py`, `src/cw/_events_channel_base.py`. Rows: S7.12.
- `finalize_helper_auto_merge`: `.claude/scripts/prep_pr_finalize.py`, `src/cw/stage_verification/finalize_arm.py`. Rows: ADR-0012, ADR-0020.5, ADR-0024, S7.7, S8.7.

## Summary counts

62 rows cover 23 accepted ADRs, 17 principles and 16 anti-patterns. An ADR or item is split into two rows when its parts have different verdicts.

- conforms: 36
- gap: 12
- untested: 11
- not applicable: 3

An ADR and the §7 and §8 items drawn from it share evidence, so the row counts overstate the number of separate findings. The gaps come from six tickets: two existing and four new. Three more tickets and one new pinning test cover the untested rows.

## Verdict table

The enforcement column shows the first enforcement point. The test column shows the first test file and the number of tests cited.

| id | item | applies | enforcement | test | verdict | ticket | class |
|---|---|---|---|---|---|---|---|
| ADR-0000 | Session lifecycle runs on `claude --bg` and its supervisor | yes | `src/cw/native_daemon.py:471` | `tests/test_native_daemon.py` (2) | conforms | - | - |
| ADR-0001.1 | Parked tasks pin their Session: the session and worktree survive | yes | `src/cw/session_retention.py:176` | `tests/test_session_retention.py` (2) | conforms | - | - |
| ADR-0001.2 | Parked tasks pin their Session: invariants 2 and 4 on retired statuses | yes | `src/cw/models/enums/queue_status.py:9` | - | gap | #4460 | follow-up |
| ADR-0002 | Blocker carries an explicit retry policy | yes | `src/cw/auto_dev_result/schema/_models.py:384` | `tests/test_auto_dev_result.py` (3) | conforms | - | - |
| ADR-0003 | Stop hook is the canonical worker-completion signal | yes | `src/cw/cli/stop_hook/command.py:65` | `tests/test_cli_stop_hook.py` (4) | conforms | - | - |
| ADR-0004 | Stage-transition events on the orchestrator bus | yes | `src/cw/events_stage.py:25` | `tests/test_events.py` (2) | conforms | - | - |
| ADR-0005 | All sessions.json mutations go through a single state lock | yes | `src/cw/config.py:433` | - | untested | #4454 | - |
| ADR-0006 | Reaping is gated by an authority | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | - | - |
| ADR-0009 | Branch-absence is a diagnostic signal, never completion | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | #4455 | - |
| ADR-0011 | TicketTask status transitions go through a single seam | yes | `src/cw/dev_queue/lifecycle.py:152` | - | untested | pinned in this PR | - |
| ADR-0012 | cw never grants a GitHub review approval | yes | `src/cw/reconcile/gate_recipes.py:655` | `tests/test_review_approval_guard.py` (3) | conforms | - | - |
| ADR-0013 | Ticket work is agent work; one GitHub-only programmatic client | yes | `src/cw/gh/__init__.py:1` | `tests/test_ticket_boundary_guard.py` (3) | conforms | - | - |
| ADR-0014.1 | Timers never destroy work: no elapsed-time disposition | yes | `src/cw/reconcile/stalled/_detect.py:116` | `tests/test_reconcile_stalled.py` (2) | conforms | - | - |
| ADR-0014.3 | Timers never destroy work: completing a session after its result was routed | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | #2525 | follow-up |
| ADR-0015 | Voided-finding suppression is content-anchored | yes | `src/cw/review_adjudication/_voided.py:78` | `tests/test_review_adjudication.py` (2) | conforms | - | - |
| ADR-0016 | Ledger claim matching ships gated and measured | yes | `src/cw/review_finding_dispositions/suppress.py:124` | `tests/test_review_finding_dispositions_suppress.py` (3) | conforms | - | - |
| ADR-0017 | A session's inbound channel is a durable mailbox plus a paused-only resume trigger | no | - | - | n/a | - | - |
| ADR-0018 | Codex runs as a detached, local-liveness-tracked job | yes | `src/cw/executor_launch.py:19` | `tests/test_codex_runner.py` (4) | conforms | - | - |
| ADR-0019.1 | Locks form a ranked hierarchy and re-entry is an error | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | - | - |
| ADR-0019.3 | Nothing runs a subprocess under sessions_lock | yes | `src/cw/dispatch/impl_gates.py:76` | - | gap | #4230 | blocks-2.0 |
| ADR-0020.4 | Self-adjudication is refused only at the worker boundary | yes | `src/cw/cli/_worker_guard.py:29` | `tests/test_cli_dev_queue_approve_worker_guard.py` (2) | conforms | - | - |
| ADR-0020.5 | Recovery text names a command for the operating session | yes | `src/cw/dispatch_supervisor.py:112` | - | gap | #4458 | follow-up |
| ADR-0021 | The Claude confirm round's spend is uncapped by decision | yes | `src/cw/claude_review/_runner.py:53` | `tests/test_confirm_spend_decision_docs.py` (1) | conforms | - | - |
| ADR-0022 | A clean default-branch merge never causes a review | yes | `src/cw/merge_probe.py:201` | `tests/test_dispatch_review_gates.py` (4) | conforms | - | - |
| ADR-0023 | The outbox drain posts MCP tracker writes through courier turns | yes | `src/cw/dispatch/outbox_drain.py:136` | `tests/test_tracker_io_courier.py` (4) | conforms | - | - |
| ADR-0024 | The merge target is not the trust root | yes | `src/cw/models/branch.py:55` | `tests/test_default_branch_seam_guard.py` (3) | conforms | - | - |
| ADR-0025 | A supervised dispatch loop re-execs at an idle point on SIGHUP | yes | `src/cw/dispatch_reexec.py:37` | `tests/test_dispatch_loop_reexec.py` (4) | conforms | - | - |
| S7.1 | Reap-policy authority | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | - | - |
| S7.2 | One-door result publishing | yes | `src/cw/result.py:318` | `tests/test_result_door_guard.py` (2) | conforms | - | - |
| S7.3 | Dispatch admission: host budget | yes | `src/cw/dispatch/host_capacity.py:49` | `tests/test_dispatch_host_capacity.py` (1) | conforms | - | - |
| S7.4 | Dispatch admission: lane occupancy | yes | `src/cw/models/tasks/store.py:58` | `tests/test_dispatch_lane_slot_release.py` (4) | conforms | - | - |
| S7.5 | Stop hook is the sole completion-event source | yes | `src/cw/cli/stop_hook/command.py:65` | - | gap | #4457 | follow-up |
| S7.6 | Module size and package split | yes | `src/cw/config.py:1` | - | gap | #4459 | follow-up |
| S7.7 | cw never grants a GitHub review approval | yes | `src/cw/reconcile/gate_recipes.py:655` | `tests/test_review_approval_guard.py` (3) | conforms | - | - |
| S7.8 | Single state lock | yes | `src/cw/config.py:433` | - | untested | #4454 | - |
| S7.9 | Branch-absence is diagnostic, not completion | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | #4455 | - |
| S7.10 | Ticket status transitions through one seam | yes | `src/cw/dev_queue/lifecycle.py:152` | - | untested | pinned in this PR | - |
| S7.11 | Complete call-site enumeration | no | - | - | n/a | - | - |
| S7.12 | Cross-tenant isolation filters fail closed | yes | `src/cw/_events_channel_base.py:266` | `tests/test_cw_pr_events_channel.py` (1) | conforms | - | - |
| S7.13 | Timers never destroy work | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | #2525 | follow-up |
| S7.14.1 | Lock discipline: rank and re-entry | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | - | - |
| S7.14.2 | Lock discipline: no subprocess under sessions_lock | yes | `src/cw/dispatch/impl_gates.py:76` | - | gap | #4230 | blocks-2.0 |
| S7.15 | No unbounded serial external-call drain on the tick path | yes | `src/cw/reconcile/deferred.py:254` | `tests/test_reconcile_deferred.py` (2) | conforms | - | - |
| S7.16 | A lockless prefetch mirrors its predicate and is bounded | yes | `src/cw/reconcile/gate_plan_probes.py:104` | `tests/test_reconcile_gate_plan_probes.py` (4) | conforms | - | - |
| S7.17 | Trust the harness | yes | `src/cw/spawn_hooks.py:171` | - | untested | #4456 | - |
| S8.1 | Destructive reap with no authority sign-off | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | - | - |
| S8.2 | A second last_result write path outside the door | yes | `src/cw/result.py:318` | `tests/test_result_door_guard.py` (2) | conforms | - | - |
| S8.3 | An admission check that ignores the host-wide ceiling | yes | `src/cw/dispatch/host_capacity.py:49` | `tests/test_dispatch_host_capacity.py` (1) | conforms | - | - |
| S8.4 | An admission check that frees a parked row's slot by another rule | yes | `src/cw/models/tasks/store.py:58` | `tests/test_dispatch_lane_slot_release.py` (4) | conforms | - | - |
| S8.5 | A completion-event source competing with the Stop hook | yes | `src/cw/cli/stop_hook/command.py:65` | - | gap | #4457 | follow-up |
| S8.6 | A module growing past the ceiling while mixing concerns | yes | `src/cw/config.py:1` | - | gap | #4459 | follow-up |
| S8.7 | An approval-granting call anywhere in src | yes | `src/cw/reconcile/gate_recipes.py:655` | `tests/test_review_approval_guard.py` (3) | conforms | - | - |
| S8.8 | Bare load, mutate, save outside the lock | yes | `src/cw/config.py:433` | - | untested | #4454 | - |
| S8.9 | Routing a task to COMPLETED on branch absence | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | #4455 | - |
| S8.10 | Direct task.status assignment outside the seam | yes | `src/cw/dev_queue/lifecycle.py:152` | - | untested | pinned in this PR | - |
| S8.11 | A touch-point list enumerated by reading | no | - | - | n/a | - | - |
| S8.13 | A quiet-for-N-minutes disposition | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | #2525 | follow-up |
| S8.14.1 | Acquiring a lock against the hierarchy or re-entering it | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | - | - |
| S8.14.2 | A subprocess added under sessions_lock | yes | `src/cw/dispatch/impl_gates.py:76` | - | gap | #4230 | blocks-2.0 |
| S8.15 | An unbounded serial external-call drain on the tick path | yes | `src/cw/reconcile/deferred.py:254` | `tests/test_reconcile_deferred.py` (2) | conforms | - | - |
| S8.16 | A lockless prefetch that drifts from its in-lock step | yes | `src/cw/reconcile/gate_plan_probes.py:104` | `tests/test_reconcile_gate_plan_probes.py` (4) | conforms | - | - |
| S8.17 | Restricting the harness from inside cw | yes | `src/cw/spawn_hooks.py:171` | - | untested | #4456 | - |

## Gaps

### Blocks 2.0

**#4230: git runs under `sessions_lock` at stage advance** (ADR-0019 invariant 3, §7.14, §8.14).

A temporary probe drove the real routing code with the lock held and an empty exception list:

- An IMPL row with a recorded finalize-regress head launched git once.
- A REVIEW row with a recorded reviewed tip launched git twice.
- The counts were the same for a running row, for the rescue of a parked row, and through `cw spawn complete`.
- A plain IMPL row launched no git.

All three routes into `_route_staged_decision` were traced, including the direct call at `src/cw/reconcile/_shared/_routing.py:563`. Only the dispatch-loop consumer holds the dev-queue lock alone. B1 and B2 add stops at this point, so both depend on the fix.

### Follow-up

**#2525: completing a session whose result was already routed** (ADR-0014 invariant 3, §7.13, §8.13).

This is an open decision, not a shown violation. It stays a follow-up on one condition: B2's restart and automatic-recovery test must not depend on the open behavior. The B2 acceptance line checked:

> Reuse durable queue state. Test restart, repeated ticks, automatic recovery, direct stage entry, stale approval, concurrent release and a result spanning multiple stages.

The condition holds. Each of the seven scenarios asserts the outcome of a queue row or an approval. #2525 concerns only an ACTIVE session whose result was already routed and whose row is no longer RUNNING for it. No scenario names that state, and a Stop hook that fires normally completes the session under all three options in #2525. The shipped-row (#2715) and finished-fix-session (#4034) subsets are already decided. Limit: a B2 test must let its worker session complete normally, because claim screening defers a release onto a worktree that such a stranded session still occupies.

**#4457: who may emit a completion event** (§7.5, §8.5). The text names the Stop hook as the only source. The `cw spawn complete` CLI command, codex legacy recovery, codex drivers, the executor, the orchestrator and reconcile also emit `SESSION_COMPLETED`. ADR-0018 and ADR-0003 allow some of these, but §7 and §8 do not list them and no test pins the set.

**#4458: recovery text addressed to a person** (ADR-0020 invariant 5). At least nine modules still print "by hand" or "yourself" for a step an AI session can run.

**#4459: two modules mix unrelated concerns** (§7.6, §8.6). `src/cw/config.py` and `src/cw/orchestrate.py`. #1987 already covers `config.py`. The assessments follow.

**#4460: ADR text that no longer matches the code** (ADR-0001 invariants 2 and 4, plus eight smaller corrections elsewhere). ADR-0001 is keyed to two statuses that no longer exist, and today's parked status does not satisfy both invariants on every row. That item is a gap because which parks must carry a session and a result is still undecided. The other corrections are text drift and not gaps; their rows are ADR-0003, ADR-0005, ADR-0009, ADR-0012, ADR-0019 invariant 3, ADR-0023, §7.8, §7.9, §8.8 and §8.9. Two corrections have no row: the ADR-0007 line in the ADR index and the docstring in `src/cw/dispatch/review_gates.py`. The ADR-0023 correction was found after the ticket was filed and is recorded in a comment on it.

## Module cohesion assessments

Seven `src` modules are over 1000 lines. The count only chose what to read. The verdict came from whether each one serves a single concern.

- `src/cw/reconcile/codex_boot.py` (1089 lines): cohesive. One concern: deciding what happens to codex sessions orphaned by a restart. The clean-tree and live-writer probes other codex code imports are the evidence that decision needs.
- `src/cw/codex_legacy_recovery.py` (1076 lines): cohesive. One command's recovery flow. Marker persistence and report formatting serve only that command.
- `src/cw/exceptions.py` (1046 lines): cohesive. Exempt as cohesive by design: the package's exception hierarchy. It also holds lock-name constants and the usage-limit reset parser, both used by exceptions defined there.
- `src/cw/orchestrate.py` (1046 lines): mixes unrelated concerns. Mixes a mutating pass (merged-PR retirement, which runs review_monitor.py and writes session state) with a read-only status snapshot and with worker and parent lookups. The three share no state and have different callers.
- `src/cw/config.py` (1015 lines): mixes unrelated concerns. Mixes path accessors, clients.yaml loading, orchestrator configuration, session-state persistence, lock context managers and client initialisation. #1987 already describes this.
- `src/cw/reconcile/fix_dispatch.py` (1006 lines): cohesive. One concern: the asynchronous handoff that launches and settles a fix worker.
- `src/cw/events.py` (1001 lines): cohesive. Exempt: CLAUDE.md names it as the example of a cohesive single-concern module.

`.claude/scripts/prep_pr_finalize.py` and `.claude/scripts/prep_pr_state.py` are larger still, but `CLAUDE.md` says the ceiling targets `src` modules. This report proposes no line-count ratchet. One would need a recorded cohesion exemption list.

## Proposed dependency lines

- #4420 depends on #4230 (ADR-0019): the stops B1 adds are decided at stage advance, where the existing gates run git while sessions_lock is held.
  Acceptance line relied on: "Demonstrate that a worker cannot be assigned work beyond its next required stop. Refuse incompatible execution paths before launch and explain the limitation."
  Recorded as a comment on #4420.
- #4423 depends on #4230 (ADR-0019): B2's restart, recovery and multi-stage scenarios run the stage-advance gates that launch git while sessions_lock is held.
  Acceptance line relied on: "Reuse durable queue state. Test restart, repeated ticks, automatic recovery, direct stage entry, stale approval, concurrent release and a result spanning multiple stages."
  Recorded as a comment on #4423.

No other A or B acceptance line relies on a gap in this report. #4421 (B4) has no dependency.

## Untested and how each was handled

- **ADR-0011, §7.10, §8.10** (one seam for ticket status): pinned in this PR by `tests/test_architecture_conformance_pins.py`. The pin failed on both deliberate violations. It cannot see `setattr` or `model_copy(update=...)`.
- **ADR-0005, §7.8, §8.8** (single state lock): #4454. A runtime probe over 8494 unit tests found no command, hook or `reconcile()` entry point that saved without the lock. Six helpers that need the caller to hold it do not say so.
- **ADR-0009, §7.9, §8.9** (a missing branch never completes a task): #4455.
- **§7.17, §8.17** (trust the harness): #4456. A reviewer enforces this today. Some exact-list and argv tests catch some additions, but none tests the rule.

## Not counted as law

- ADR-0007 (status line `Deferred`): Deferred. The index in docs/adr/README.md still says Proposed.
- ADR-0008 (status line `Proposed`): Proposed, never accepted.
- ADR-0010 (status line `Accepted`): The status line says Accepted, but the ARCHITECTURE.md reference table marks it superseded by `cw board`.

## Undocumented dependencies

Things the audit had to rely on that no document states, or that documents state wrongly:

- The rule that a helper may call save_state when its caller holds sessions_lock is written only in the mutate_state docstring. ADR-0005 and §7.8 allow only mutate_state.
- ADR-0019's exceptions table lists #2545, #2557 and #2563 to #2566 as open. All six are closed and SUBPROCESS_UNDER_SESSIONS_ALLOWLIST is empty, while #4230 is a live violation the table does not list.
- ADR-0001's invariants name two retired statuses. No document says which of them apply to BLOCKED_ON_USER.
- The set of sites allowed to emit session.completed besides the Stop hook is not written down in one place.
- ADR-0012's title covers all of cw, but its invariants cover src only. .claude/scripts/post_review.py accepts an APPROVE event for interactive use.
- docs/adr/README.md lists ADR-0007 as Proposed; the ADR itself says Deferred.
- ADR-0023 still says cw enables a plugin app with `apps.<id>.default_tools_enabled=true` and that codex PLAN ignores project config layers. Neither holds after #4444.

## Reproduce

Check the citations from a checkout that holds this PR's files, against a separate tree of the audited commit. The audited tree holds neither the twin nor the validator module, so the command cannot run inside it. Extract the tree, then run the check. It must print an empty list:

```bash
git archive --prefix=.cw/tmp/rfc-0026-audited/ 7f4f780bd9d2f1e2781b5f7964502caf1a9f6de4 | tar -x
uv run python -c "import json, pathlib, tests.test_rfc_0026_conformance_audit_docs as m; t = json.loads(pathlib.Path('docs/rfc-0026-s4-conformance-audit-2026-12.json').read_text()); print(m.live_problems(t, pathlib.Path('.cw/tmp/rfc-0026-audited')))"
```

Delete `.cw/tmp/rfc-0026-audited` afterwards. The pinning-test nodes this PR adds do not exist in the audited tree, so this run does not resolve them.

At the release candidate, pass the release candidate tree and `at_audited_commit=False` to `live_problems`. ADRs and items added after this audit are then ignored, and every pinning test must exist. Row ids are stable, so A5 can report each row as unchanged, fixed or regressed.

Before merge, confirm that nothing cited has moved on main. Fetch first, every time:

```bash
git fetch origin main
git diff --name-only 7f4f780bd9d2f1e2781b5f7964502caf1a9f6de4..origin/main -- $(python3 -c "import json; t = json.load(open('docs/rfc-0026-s4-conformance-audit-2026-12.json')); print(*sorted({c['path'] for r in t['rows'] for c in r['enforcement']} | {n['node'].split('::')[0] for r in t['rows'] for n in r['tests']} | {m['path'] for r in t['rows'] for m in r.get('module_assessments', [])}))") docs/adr ARCHITECTURE.md
```

The second command must print nothing. If it names a file, re-verify the rows that cite it, advance the audited commit and run the citation check again.

The `method` list in the twin has the full set of commands.
