# RFC 0026 A5: conformance re-audit

**Verdict: fail**

Audited commit: `dc50fdfa7b9393b1c5de092b130509a905ed76b2` (2026-12-25), cw version 1.136.0. Baseline: the S4 audit at `7f4f780bd9d2f1e2781b5f7964502caf1a9f6de4`, cw version 1.132.1.

Two conditions of the verdict rule are met:

- **Shown to violate.** The milestone's own work took `src/cw/cli/maintenance.py` from 746 to 1018 lines while it mixes unrelated command groups (§8.6, #4459).
- **Not shown.** 10 of the 20 clauses in D-1 to D-5 lack the live evidence they need: 7 are partly shown and 3 are not shown at all. Nothing in this audit says that they fail.

The other conditions are not met. No S4 row regressed. The gap that blocked 2.0 at S4 (#4230, git under `sessions_lock` at stage advance) is fixed, and no `blocks-2.0` gap is open. Each new ADR has a test that fails when its rule is broken. No gap has been accepted by the operator, and this report accepts none.

To reach a pass, split or shrink `src/cw/cli/maintenance.py`, and record the live runs that #4421, #4422 and #4426 still owe, plus the OpenCode checks that S1 left untested.

This report describes one commit. The PR that adds it changes no production code. The machine-readable twin is `docs/rfc-0026-a5-conformance-audit-2026-12.json`; `tests/test_rfc_0026_release_audit_docs.py` checks the twin, this report and the verdict against each other.

## Privacy

The report holds repo-relative paths, public issue numbers, versions and reproducible commands. It has no transcripts, tokens, client names or home-directory paths.

## Method

The verdict words, evidence kinds and gap classes are those of the [S4 audit](rfc-0026-s4-conformance-audit-2026-12.md#method). Each row also says how it moved. The order is `conforms`, then `untested`, then `gap`:

- **unchanged**: the same verdict as S4.
- **fixed**: a better verdict than S4.
- **regressed**: a worse verdict than S4.
- **new**: S4 had no such row.
- **dropped**: S4 gave a verdict and the row no longer applies. There are none.

The report verdict is `fail` if any of these is true: a row regressed, a `blocks-2.0` gap is open and not accepted, a clause of D-1 to D-5 is not proven, an ADR from S3 has no failing test, or the milestone introduced a §8 anti-pattern. A follow-up gap does not block.

How it was checked:

- All 128 distinct tests cited in the twin were run at the audited commit's source and passed. So was the whole `TestOneReleaseOneStop` class, which the twin cites for the condition on B2.
- 38 deliberate violations behind the S4 rows were applied one at a time. Each made the cited tests fail and was then reverted. ADR-0014.1 had none at S4 and has one now. The new ADRs have 12 more, listed under [ADR tests](#adr-tests).
- Three more violations did not fail the test aimed at them, because another guard covers the same case. They are recorded as `attempted` and support no verdict.
- The `sessions_lock` rows were probed again, including through `cw spawn complete`, with the real exception list.
- Every enforcement line was found again in the current file. Six lines had moved since S4. The S4 citation check, run on this tree with `at_audited_commit=False`, prints an empty list. Applicability was worked out again over the longer module lists below.

## Scope

The nine path areas are those of S4. Modules added by the milestone are marked with a plus sign.

- `claim_screening`: `src/cw/dispatch/claim/screening.py`, + `src/cw/dispatch/claim/stage_stop.py`, + `src/cw/dispatch/claim/worktree_setup.py`. Rows: ADR-0000, ADR-0001.2, ADR-0002, ADR-0006, ADR-0009, ADR-0011, ADR-0013, ADR-0018, ADR-0019.1, ADR-0022, ADR-0024, ADR-0027, S7.1, S7.4, S7.9, S7.10, S7.14.1, S7.17, S7.19, S8.1, S8.4, S8.9, S8.10, S8.14.1, S8.17, S8.19.
- `dispatch_loop_lock_shutdown`: `src/cw/dispatch/loop.py`, `src/cw/dispatch_serve.py`, `src/cw/dispatch_supervisor.py`. Rows: ADR-0000, ADR-0001.1, ADR-0004, ADR-0005, ADR-0006, ADR-0011, ADR-0014.1, ADR-0014.3, ADR-0015, ADR-0018, ADR-0019.1, ADR-0020.5, ADR-0021, ADR-0023, ADR-0025, ADR-0028.1, ADR-0028.3, S7.1, S7.3, S7.4, S7.5, S7.6, S7.8, S7.10, S7.13, S7.14.1, S7.17, S7.21, S8.1, S8.3, S8.4, S8.5, S8.6, S8.8, S8.10, S8.13, S8.14.1, S8.17, S8.21.1, S8.21.2.
- `finalize_helper_auto_merge`: `.claude/scripts/prep_pr_finalize.py`, `src/cw/stage_verification/finalize_arm.py`, + `.claude/scripts/utils/merge_policy.py`, + `src/cw/stage_verification/finalize_gates.py`, + `src/cw/stage_verification/finalize_ci_evidence.py`. Rows: ADR-0012, ADR-0020.5, ADR-0024, ADR-0026.1, ADR-0026.2, S7.7, S7.18.1, S7.18.2, S8.7, S8.18.1, S8.18.2.
- `gate_recipes`: `src/cw/reconcile/gate_recipes.py`. Rows: ADR-0005, ADR-0009, ADR-0011, ADR-0012, ADR-0013, ADR-0019.1, ADR-0027, S7.7, S7.8, S7.9, S7.10, S7.14.1, S7.15, S7.16, S7.19, S8.7, S8.8, S8.9, S8.10, S8.14.1, S8.15, S8.16, S8.19.
- `onboarding_setup_writes`: `src/cw/cli/maintenance.py`, `src/cw/cli/skills.py`, + `src/cw/onboarding.py`, + `src/cw/setup_record.py`, + `src/cw/guided_automation.py`, + `src/cw/cli/guided.py`, + `src/cw/cli/guided_offer.py`, + `src/cw/cli/config_stops.py`, + `src/cw/cli/lane_set.py`. Rows: ADR-0005, ADR-0011, ADR-0013, ADR-0019.1, ADR-0019.3, ADR-0020.4, ADR-0020.5, ADR-0024, ADR-0026.1, ADR-0026.4, ADR-0027, S7.6, S7.8, S7.10, S7.14.1, S7.14.2, S7.18.1, S7.20, S8.6, S8.8, S8.10, S8.14.1, S8.14.2, S8.18.1, S8.20.
- `operator_channel_delivery`: `src/cw/cw_operator_events_channel.py`, `src/cw/_events_channel_base.py`. Rows: S7.12.
- `reconcile_reap`: `src/cw/reconcile/core.py`. Rows: ADR-0000, ADR-0001.1, ADR-0001.2, ADR-0005, ADR-0006, ADR-0009, ADR-0011, ADR-0013, ADR-0014.1, ADR-0014.3, ADR-0018, ADR-0019.1, ADR-0019.3, ADR-0020.5, S7.1, S7.2, S7.5, S7.8, S7.9, S7.10, S7.13, S7.14.1, S7.14.2, S7.15, S7.16, S8.1, S8.2, S8.5, S8.8, S8.9, S8.10, S8.13, S8.14.1, S8.14.2, S8.15, S8.16.
- `signoff_finalize_gate`: `src/cw/models/orchestrator_config/lane.py`, `src/cw/dispatch/review_gates.py`, `src/cw/cli/dev_queue/approve.py`, + `src/cw/dev_queue/approval.py`, + `src/cw/dev_queue/direct_entry.py`. Rows: ADR-0003, ADR-0005, ADR-0011, ADR-0012, ADR-0013, ADR-0015, ADR-0016, ADR-0019.1, ADR-0019.3, ADR-0020.4, ADR-0022, ADR-0024, ADR-0026.2, ADR-0027, S7.6, S7.7, S7.8, S7.10, S7.14.1, S7.14.2, S7.18.2, S7.19, S7.20, S8.6, S8.7, S8.8, S8.10, S8.14.1, S8.14.2, S8.18.2, S8.19, S8.20.
- `stage_walk_advance`: `src/cw/dispatch/routing/stage_walk.py`, `src/cw/dispatch/routing/__init__.py`, + `src/cw/stage_stops.py`, + `src/cw/dispatch/stage_stop_gate.py`. Rows: ADR-0002, ADR-0003, ADR-0004, ADR-0005, ADR-0011, ADR-0016, ADR-0019.1, ADR-0019.3, ADR-0022, ADR-0024, ADR-0027, S7.2, S7.5, S7.8, S7.10, S7.14.1, S7.14.2, S7.19, S8.2, S8.5, S8.8, S8.10, S8.14.1, S8.14.2, S8.19.

## Summary counts

79 rows cover 26 accepted ADRs, 21 principles and 20 anti-patterns.

| verdict | S4 | now |
|---|---|---|
| conforms | 36 | 54 |
| gap | 12 | 12 |
| untested | 11 | 10 |
| not applicable | 3 | 3 |

By change: 56 unchanged, 6 fixed, 0 regressed, 17 new, 0 dropped.

An ADR and the §7 and §8 items drawn from it share evidence, so the row counts overstate the number of separate findings. The 12 gaps come from six tickets, all follow-ups. The untested rows come from four.

## Verdict table

The enforcement column shows the first enforcement point. The test column shows the first test file and the number of tests cited.

| id | item | applies | enforcement | test | baseline | verdict | change |
|---|---|---|---|---|---|---|---|
| ADR-0000 | Session lifecycle runs on `claude --bg` and its supervisor | yes | `src/cw/native_daemon.py:471` | `tests/test_native_daemon.py` (2) | conforms | conforms | unchanged |
| ADR-0001.1 | Parked tasks pin their Session: the session and worktree survive | yes | `src/cw/session_retention.py:176` | `tests/test_session_retention.py` (2) | conforms | conforms | unchanged |
| ADR-0001.2 | Parked tasks pin their Session: invariants 2 and 4 on retired statuses | yes | `src/cw/models/enums/queue_status.py:9` | - | gap | gap | unchanged |
| ADR-0002 | Blocker carries an explicit retry policy | yes | `src/cw/auto_dev_result/schema/_models.py:384` | `tests/test_auto_dev_result.py` (3) | conforms | conforms | unchanged |
| ADR-0003 | Stop hook is the canonical worker-completion signal | yes | `src/cw/cli/stop_hook/command.py:65` | `tests/test_cli_stop_hook.py` (4) | conforms | conforms | unchanged |
| ADR-0004 | Stage-transition events on the orchestrator bus | yes | `src/cw/events_stage.py:25` | `tests/test_events.py` (2) | conforms | conforms | unchanged |
| ADR-0005 | All sessions.json mutations go through a single state lock | yes | `src/cw/config.py:433` | - | untested | untested | unchanged |
| ADR-0006 | Reaping is gated by an authority | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | conforms | unchanged |
| ADR-0009 | Branch-absence is a diagnostic signal, never completion | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | untested | unchanged |
| ADR-0011 | TicketTask status transitions go through a single seam | yes | `src/cw/dev_queue/lifecycle.py:150` | `tests/test_architecture_conformance_pins.py` (1) | untested | conforms | fixed |
| ADR-0012 | cw never grants a GitHub review approval | yes | `src/cw/reconcile/gate_recipes.py:680` | `tests/test_review_approval_guard.py` (3) | conforms | conforms | unchanged |
| ADR-0013 | Ticket work is agent work; one GitHub-only programmatic client | yes | `src/cw/gh/__init__.py:1` | `tests/test_ticket_boundary_guard.py` (3) | conforms | conforms | unchanged |
| ADR-0014.1 | Timers never destroy work: no elapsed-time disposition | yes | `src/cw/reconcile/stalled/_detect.py:116` | `tests/test_reconcile_stalled.py` (3) | conforms | conforms | unchanged |
| ADR-0014.3 | Timers never destroy work: completing a session after its result was routed | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | gap | unchanged |
| ADR-0015 | Voided-finding suppression is content-anchored | yes | `src/cw/review_adjudication/_voided.py:78` | `tests/test_review_adjudication.py` (2) | conforms | conforms | unchanged |
| ADR-0016 | Ledger claim matching ships gated and measured | yes | `src/cw/review_finding_dispositions/suppress.py:124` | `tests/test_review_finding_dispositions_suppress.py` (3) | conforms | conforms | unchanged |
| ADR-0017 | A session's inbound channel is a durable mailbox plus a paused-only resume trigger | no | - | - | - | n/a | unchanged |
| ADR-0018 | Codex runs as a detached, local-liveness-tracked job | yes | `src/cw/executor_launch.py:19` | `tests/test_codex_runner.py` (4) | conforms | conforms | unchanged |
| ADR-0019.1 | Locks form a ranked hierarchy and re-entry is an error | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | conforms | unchanged |
| ADR-0019.3 | Nothing runs a subprocess under sessions_lock | yes | `src/cw/git_head.py:56` | `tests/test_stage_gate_lock_discipline.py` (2) | gap | conforms | fixed |
| ADR-0020.4 | Self-adjudication is refused only at the worker boundary | yes | `src/cw/cli/_worker_guard.py:29` | `tests/test_cli_dev_queue_approve_worker_guard.py` (2) | conforms | conforms | unchanged |
| ADR-0020.5 | Recovery text names a command for the operating session | yes | `src/cw/dispatch_supervisor.py:112` | - | gap | gap | unchanged |
| ADR-0021 | The Claude confirm round's spend is uncapped by decision | yes | `src/cw/claude_review/_runner.py:53` | `tests/test_confirm_spend_decision_docs.py` (1) | conforms | conforms | unchanged |
| ADR-0022 | A clean default-branch merge never causes a review | yes | `src/cw/merge_probe.py:201` | `tests/test_dispatch_review_gates.py` (4) | conforms | conforms | unchanged |
| ADR-0023 | The outbox drain posts MCP tracker writes through courier turns | yes | `src/cw/dispatch/outbox_drain.py:136` | `tests/test_tracker_io_courier.py` (4) | conforms | conforms | unchanged |
| ADR-0024 | The merge target is not the trust root | yes | `src/cw/models/branch.py:55` | `tests/test_default_branch_seam_guard.py` (3) | conforms | conforms | unchanged |
| ADR-0025 | A supervised dispatch loop re-execs at an idle point on SIGHUP | yes | `src/cw/dispatch_reexec.py:37` | `tests/test_dispatch_loop_reexec.py` (4) | conforms | conforms | unchanged |
| ADR-0026.1 | New PR workflows leave auto-merge off unless the owner opts in | yes | `.claude/scripts/prep_pr_finalize.py:671` | `tests/test_prep_pr_finalize_merge_sources.py` (6) | - | conforms | new |
| ADR-0026.2 | A PR left open is merged only by a human | yes | `.claude/scripts/prep_pr_finalize.py:1644` | - | - | gap | new |
| ADR-0026.4 | Relaxing a stage stop never changes a merge setting | yes | `src/cw/guided_automation.py:545` | `tests/test_guided_automation.py` (1) | - | conforms | new |
| ADR-0027 | Training approvals apply once and the dispatcher enforces stops | yes | `src/cw/stage_stops.py:114` | `tests/test_dispatch_stage_stops.py` (10) | - | conforms | new |
| ADR-0028.1 | At most one dispatch loop holds a state directory | yes | `src/cw/config.py:530` | `tests/test_dispatch_loop_lock.py` (2) | - | conforms | new |
| ADR-0028.3 | --force is an explicit bypass for the operating session | yes | `src/cw/dispatch/loop.py:396` | - | - | untested | new |
| S7.1 | Reap-policy authority | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | conforms | unchanged |
| S7.2 | One-door result publishing | yes | `src/cw/result.py:318` | `tests/test_result_door_guard.py` (2) | conforms | conforms | unchanged |
| S7.3 | Dispatch admission: host budget | yes | `src/cw/dispatch/host_capacity.py:49` | `tests/test_dispatch_host_capacity.py` (1) | conforms | conforms | unchanged |
| S7.4 | Dispatch admission: lane occupancy | yes | `src/cw/models/tasks/store.py:58` | `tests/test_dispatch_lane_slot_release.py` (4) | conforms | conforms | unchanged |
| S7.5 | Stop hook is the sole completion-event source | yes | `src/cw/cli/stop_hook/command.py:65` | - | gap | gap | unchanged |
| S7.6 | Module size and package split | yes | `src/cw/config.py:1` | - | gap | gap | unchanged |
| S7.7 | cw never grants a GitHub review approval | yes | `src/cw/reconcile/gate_recipes.py:680` | `tests/test_review_approval_guard.py` (3) | conforms | conforms | unchanged |
| S7.8 | Single state lock | yes | `src/cw/config.py:433` | - | untested | untested | unchanged |
| S7.9 | Branch-absence is diagnostic, not completion | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | untested | unchanged |
| S7.10 | Ticket status transitions through one seam | yes | `src/cw/dev_queue/lifecycle.py:150` | `tests/test_architecture_conformance_pins.py` (1) | untested | conforms | fixed |
| S7.11 | Complete call-site enumeration | no | - | - | - | n/a | unchanged |
| S7.12 | Cross-tenant isolation filters fail closed | yes | `src/cw/_events_channel_base.py:266` | `tests/test_cw_pr_events_channel.py` (1) | conforms | conforms | unchanged |
| S7.13 | Timers never destroy work | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | gap | unchanged |
| S7.14.1 | Lock discipline: rank and re-entry | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | conforms | unchanged |
| S7.14.2 | Lock discipline: no subprocess under sessions_lock | yes | `src/cw/git_head.py:56` | `tests/test_stage_gate_lock_discipline.py` (2) | gap | conforms | fixed |
| S7.15 | No unbounded serial external-call drain on the tick path | yes | `src/cw/reconcile/deferred.py:254` | `tests/test_reconcile_deferred.py` (2) | conforms | conforms | unchanged |
| S7.16 | A lockless prefetch mirrors its predicate and is bounded | yes | `src/cw/reconcile/gate_plan_probes.py:104` | `tests/test_reconcile_gate_plan_probes.py` (4) | conforms | conforms | unchanged |
| S7.17 | Trust the harness | yes | `src/cw/spawn_hooks.py:171` | - | untested | untested | unchanged |
| S7.18.1 | A new PR workflow leaves its PR open with auto-merge off | yes | `.claude/scripts/prep_pr_finalize.py:671` | `tests/test_prep_pr_finalize_merge_sources.py` (7) | - | conforms | new |
| S7.18.2 | A PR left open is merged by a human | yes | `.claude/scripts/prep_pr_finalize.py:1644` | - | - | gap | new |
| S7.19 | A queue stage stop is enforced by the dispatcher | yes | `src/cw/stage_stops.py:114` | `tests/test_dispatch_stage_stops.py` (4) | - | conforms | new |
| S7.20 | A training approval applies once and changes no setting | yes | `src/cw/cli/guided_offer.py:81` | `tests/test_dispatch_stage_stops.py` (6) | - | conforms | new |
| S7.21 | One dispatch loop serves a state directory | yes | `src/cw/config.py:530` | `tests/test_dispatch_loop_lock.py` (2) | - | conforms | new |
| S8.1 | Destructive reap with no authority sign-off | yes | `src/cw/reconcile/_shared/_reap.py:39` | `tests/test_config.py` (5) | conforms | conforms | unchanged |
| S8.2 | A second last_result write path outside the door | yes | `src/cw/result.py:318` | `tests/test_result_door_guard.py` (2) | conforms | conforms | unchanged |
| S8.3 | An admission check that ignores the host-wide ceiling | yes | `src/cw/dispatch/host_capacity.py:49` | `tests/test_dispatch_host_capacity.py` (1) | conforms | conforms | unchanged |
| S8.4 | An admission check that frees a parked row's slot by another rule | yes | `src/cw/models/tasks/store.py:58` | `tests/test_dispatch_lane_slot_release.py` (4) | conforms | conforms | unchanged |
| S8.5 | A completion-event source competing with the Stop hook | yes | `src/cw/cli/stop_hook/command.py:65` | - | gap | gap | unchanged |
| S8.6 | A module growing past the ceiling while mixing concerns | yes | `src/cw/config.py:1` | - | gap | gap | unchanged |
| S8.7 | An approval-granting call anywhere in src | yes | `src/cw/reconcile/gate_recipes.py:680` | `tests/test_review_approval_guard.py` (3) | conforms | conforms | unchanged |
| S8.8 | Bare load, mutate, save outside the lock | yes | `src/cw/config.py:433` | - | untested | untested | unchanged |
| S8.9 | Routing a task to COMPLETED on branch absence | yes | `src/cw/reconcile/tasks/merged_completion.py:218` | - | untested | untested | unchanged |
| S8.10 | Direct task.status assignment outside the seam | yes | `src/cw/dev_queue/lifecycle.py:150` | `tests/test_architecture_conformance_pins.py` (1) | untested | conforms | fixed |
| S8.11 | A touch-point list enumerated by reading | no | - | - | - | n/a | unchanged |
| S8.13 | A quiet-for-N-minutes disposition | yes | `src/cw/reconcile/routed_result_sessions.py:613` | - | gap | gap | unchanged |
| S8.14.1 | Acquiring a lock against the hierarchy or re-entering it | yes | `src/cw/_lock_guard.py:54` | `tests/test_lock_guard.py` (5) | conforms | conforms | unchanged |
| S8.14.2 | A subprocess added under sessions_lock | yes | `src/cw/git_head.py:56` | `tests/test_stage_gate_lock_discipline.py` (2) | gap | conforms | fixed |
| S8.15 | An unbounded serial external-call drain on the tick path | yes | `src/cw/reconcile/deferred.py:254` | `tests/test_reconcile_deferred.py` (2) | conforms | conforms | unchanged |
| S8.16 | A lockless prefetch that drifts from its in-lock step | yes | `src/cw/reconcile/gate_plan_probes.py:104` | `tests/test_reconcile_gate_plan_probes.py` (4) | conforms | conforms | unchanged |
| S8.17 | Restricting the harness from inside cw | yes | `src/cw/spawn_hooks.py:171` | - | untested | untested | unchanged |
| S8.18.1 | Silently enabling auto-merge, or making it a default | yes | `.claude/scripts/prep_pr_finalize.py:671` | `tests/test_prep_pr_finalize_merge_sources.py` (7) | - | conforms | new |
| S8.18.2 | The orchestrator or pipeline merging a PR left for a human | yes | `.claude/scripts/prep_pr_finalize.py:1644` | - | - | gap | new |
| S8.19 | Enforcing a dispatcher stop only in a skill | yes | `src/cw/stage_stops.py:114` | `tests/test_dispatch_stage_stops.py` (4) | - | conforms | new |
| S8.20 | Persisting an approval, or offering automation after a partial run | yes | `src/cw/cli/guided_offer.py:81` | `tests/test_dispatch_stage_stops.py` (6) | - | conforms | new |
| S8.21.1 | A dispatcher per client | yes | `src/cw/config.py:530` | `tests/test_dispatch_loop_lock.py` (2) | - | conforms | new |
| S8.21.2 | --force as a routine way to run a second loop | yes | `src/cw/dispatch/loop.py:396` | - | - | untested | new |

## Gaps

### Blocks 2.0

None is open.

### Fixed since S4

- **#4230: git under `sessions_lock` at stage advance** (ADR-0019 invariant 3, §7.14, §8.14). PR #4494 made the gates read HEAD from files. Making `read_head_sha` run git again fails both gate tests.
- **One seam for ticket status** (ADR-0011, §7.10, §8.10). S4 found the code correct but unpinned, and added the pin. The pin is now in the tree and fails on both deliberate violations.

### Tracked exceptions

ADR-0019 allows a subprocess under `sessions_lock` where an open ticket and an exception entry cover it. Three entries remain, so these rows conform, but the work is not finished:

- #4491: the tolerated-merge check at REVIEW, and the fallback for a repository in the reftable format.
- #4492: the empty-diff check for a row with a recorded worktree.

Neither ticket is in milestone 31.

### Follow-up

- **#2525: completing a session whose result was already routed** (ADR-0014 invariant 3, §7.13, §8.13). Still an open decision. S4 made it a follow-up on the condition that B2's restart and recovery test does not depend on it. B2 is merged and the condition holds.
- **#4457: who may emit a completion event** (§7.5, §8.5). The set of emitters is the same as in S4.
- **#4458: recovery text addressed to a person** (ADR-0020 invariant 5). Every S4 site is still there and the milestone added seven more strings in five modules.
- **#4459: modules that mix unrelated concerns** (§7.6, §8.6). Now three modules: `src/cw/cli/maintenance.py` joins `src/cw/config.py` and `src/cw/orchestrate.py`. Growing it is the violation in the verdict.
- **#4460: ADR text that no longer matches the code** (ADR-0001 invariants 2 and 4). The gap is unchanged. Two further corrections were added to the ticket, for ADR-0027 and for the ticket's own sentence about the ADR-0019 exception list.
- **#4505: text that directs a merge** (ADR-0026 invariant 2, §7.18, §8.18). Five texts in three files can still send a session to merge a PR that a new setup left for a human. The commands that merge do check the setting. All five texts are older than the milestone. ADR-0026 names four of them; the fifth is `src/cw/dev_queue/park_guidance.py:134`.

### Untested

- **ADR-0005, §7.8, §8.8** (single state lock): #4454. The probe was repeated over the unit suite and again found no command, hook or `reconcile()` entry point that saved without the lock.
- **ADR-0009, §7.9, §8.9** (a missing branch never completes a task): #4455. `branch_exists_on_origin` now has a production caller (#4442). It completes nothing.
- **§7.17, §8.17** (trust the harness): #4456.
- **ADR-0028 invariant 3, §8.21** (who may pass `--force`): #4577, filed by this audit. No misuse was found.

## ADR tests

For each ADR that S3 added, a test that fails when the rule is broken:

| ADR | invariant | test | violation | before | with it |
|---|---|---|---|---|---|
| ADR-0026 | 1 | `tests/test_cli.py::TestInitSetup::test_init_no_onboarding_writes_default_and_no_global_grant` | In src/cw/onboarding.py made merge_default_bytes write true | 1 passed | 1 failed |
| ADR-0026 | 1 | `tests/test_prep_pr_finalize_merge_sources.py::test_new_setup_first_pr_is_left_unarmed` | In .claude/scripts/prep_pr_finalize.py made _gate_from_pr_block allow arming for an explicit false | 1 passed | 1 failed |
| ADR-0026 | 1 | `tests/test_prep_pr_finalize_merge_sources.py::test_branch_cannot_loosen_base_ref_false` | In .claude/scripts/prep_pr_finalize.py made _gate_from_pr_block allow arming for an explicit false | 3 passed | 3 failed |
| ADR-0026 | 2 | - | No test. See row ADR-0026.2 | - | - |
| ADR-0026 | 4 | `tests/test_guided_automation.py::test_automate_never_touches_merge_settings` | In src/cw/guided_automation.py made apply also write pr.auto_merge: true to the project config | 6 passed | 6 failed |
| ADR-0026 | 5 | `tests/test_cli.py::TestInitSetup::test_init_auto_merge_unverified_keeps_false_and_exits_nonzero` | In src/cw/setup_record.py wrote true without a verified merge handoff | 9 passed | 9 failed |
| ADR-0027 | 1 | `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_training_waits_at_each_stop_while_mature_runs_through` | In src/cw/stage_stops.py made require_stage_entry return at once | 1 passed | 1 failed |
| ADR-0027 | 1 | `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_a_restart_neither_forgets_nor_repeats_a_release` | In src/cw/stage_stops.py made require_stage_entry return at once | 1 passed | 1 failed |
| ADR-0027 | 1 | `tests/test_stage_stops.py::TestSeam::test_pointer_refuses_without_mutating` | In src/cw/stage_stops.py made require_stage_entry return at once | 1 passed | 1 failed |
| ADR-0027 | 2 | `tests/test_cli_guided_offer.py::TestOfferEligibility::test_offer_refused_for_partial_run` | In src/cw/cli/guided_offer.py disabled the refusal of an incomplete run | 6 passed | 6 failed |
| ADR-0027 | 2 | `tests/test_cli_guided_offer.py::TestOneOffer::test_offer_claimed_once` | In src/cw/cli/guided_offer.py stopped _claim from saving the claim | 1 passed | 1 failed |
| ADR-0027 | 3 | `tests/test_cli_guided_offer.py::TestApply::test_apply_requires_previewed_digest` | In src/cw/guided_automation.py disabled the digest comparison in apply | 1 passed | 1 failed |
| ADR-0027 | 3 | `tests/test_cli_guided_offer.py::TestPreview::test_dismissal_leaves_clients_yaml_bytes` | In src/cw/cli/guided_offer.py made the keep choice write clients.yaml | 1 passed | 1 failed |
| ADR-0027 | 4 | `tests/test_dev_queue_direct_entry.py::TestRequeue::test_an_operator_cannot_jump_an_earlier_stop` | In src/cw/dev_queue/direct_entry.py made unreleased_stop return None at once | 1 passed | 1 failed |
| ADR-0027 | 5 | `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_the_gate_recipes_release_no_stop` | In src/cw/dev_queue/approval.py made next_stage_stopped return False at once | 2 passed | 1 failed, 1 passed |
| ADR-0028 | 1 | `tests/test_dispatch_loop_lock.py::test_second_acquisition_raises_when_held` | In src/cw/config.py made dispatch_loop_lock take no flock | 1 passed | 1 failed |
| ADR-0028 | 1 | `tests/test_dispatch.py::TestRunDispatchLoopSingletonLock::test_run_dispatch_loop_once_raises_when_lock_already_held` | In src/cw/config.py made dispatch_loop_lock take no flock | 1 passed | 1 failed |
| ADR-0028 | 3 | - | No test. See row ADR-0028.3 | - | - |

ADR-0026 invariants 3 and 6 share row ADR-0026.1 and its tests. Writing over an existing setup failed `test_init_existing_config_is_reported_and_kept` and `test_init_auto_merge_leaves_existing_value`: 5 passed before, 5 failed with it. ADR-0028 invariant 2 has no test of its own: the lock takes no client, so the invariant 1 tests cover it.

## Anti-pattern checks

Each §8 item was searched for in the lines added by `cff72ebe078c5d59f86a65ec1a9087aeccb65827..dc50fdfa7b9393b1c5de092b130509a905ed76b2`, from the commit that filed RFC 0026 to the audited one. The range has 43 commits and includes a few that are not in the milestone. The twin has the exact command for each item and says what every hit was.

| §8 | hits | result | what they were |
|---|---|---|---|
| 1 | 8 | clear | Skill and reference text, a refusal list and constant comments. No act that stops, reverts or removes. |
| 2 | 0 | clear | No hit. |
| 3 | 1 | clear | Reference text for the lanes setting. |
| 4 | 1 | clear | Reference text for the lanes setting. |
| 5 | 0 | clear | No hit. |
| 6 | 8 | violation | Crossed the ceiling inside the range while mixing concerns: the violation. On #4459. Already over the ceiling and mixing concerns at S4 (#4459). Cohesive; see the module assessments. |
| 7 | 3 | clear | Event names for a cw queue row that a recipe declines to approve. Not a GitHub review. |
| 8 | 3 | clear | The guided run's own state file in the worktree, written under its own lock. Not sessions.json. |
| 9 | 8 | clear | Whether a branch or a pushed tip exists, to choose a switch or check a push. No completion. Moved code: an operator signoff completes a row at its last stage. Decides whether a scope-drift approval may bind to a never-pushed local head (#4442). No completion. |
| 10 | 0 | clear | No hit. tests/test_architecture_conformance_pins.py passed as well. |
| 11 | - | not applicable | Governs how plans and tickets list call sites, not code in a diff. |
| 13 | 3 | clear | Logs how long a setup command took. No deadline and no disposition. The CI-evidence wait that #4539 added is a document rule the pattern does not match. It was read: ADR-0014 sanctions it by name, and expiry ends only the wait. |
| 14 | 47 | clear | Scripts outside the cw process. They hold no cw lock. The reftable fallback, an allowlisted ADR-0019 exception (#4491). Setup and settings writers. They take the guarded locks in rank order and run no subprocess inside. Re-reads the claim under the dev-queue lock after the setup commands ended. The guided run's own file lock, and git launched outside it. Comments that say no subprocess runs, and an exception handler. tests/test_lock_invariants.py passed as well. |
| 15 | 39 | clear | A version probe run by cw doctor, once. A throwaway row used to resolve settings. No external call. The merge-handoff reads made by `cw init`. Not on the tick path. A manual audit script. Document text. Read as well: the opt-in worktree_setup commands (#4445) run on the dispatch loop with no time limit, once per worktree, when a row is claimed. That is not a drain over a collection in reconcile(), but a slow setup command stops the loop while it runs, as docs/dispatch-runbook.md says. |
| 16 | 39 | clear | A version probe run by cw doctor, once. A throwaway row used to resolve settings. No external call. The merge-handoff reads made by `cw init`. Not on the tick path. A manual audit script. Document text. |
| 17 | 45 | clear | Reads the viewer's repository permission to report who can merge. The optional allow-list grant that the owner makes, and how to undo it. Nothing is denied. #4444 removed permission defaults, so the harness's own policy applies. An explicit mode is passed on only when set. A manual audit script. Document and message text. |
| 18 | 111 | clear | The gate itself: it refuses to arm or merge on an explicit false, read from the base branch and the main checkout. Setup writes false first, and true only for an explicit opt-in with a verified handoff. The guided run leaves its PR unarmed and reports the merge policy. Arming goes through the arm-automerge gate. #4539 arms only on green evidence bound to the head. Merge rules added to skills, reference text and an inventory script. The same pattern over docs gave 69 added lines, all descriptions of these rules. The merge-directing texts behind ADR-0026.2 predate the range and are recorded on that row (#4505). |
| 19 | 12 | clear | Every stage advance goes through _advance_task_pointer or require_stage_entry. A throwaway row used to resolve settings. It advances nothing. |
| 20 | 141 | clear | The offer is claimed once per run, needs every phase recorded, and apply needs the previewed digest and is refused in a dispatch worker. Describes the offer. A person runs apply. Setup and settings commands an operator runs, and the settings they read. Other uses of the words. |
| 21 | 9 | clear | --force of `cw skills install`. git add --force in a fixture repository. --force of `cw orchestrate watch`, a reader. |

## Decision trace

Each decision in RFC 0026 is split into its clauses. A clause that only a live run can show stays `unproven` while its cell is untested.

### D-1

- **Start with one issue and no dispatch tick: partial.** #4422, comment of 2026-12-25: one live run on v1.135.0 went from intake to an open PR (#4558) in one session; docs/rfc-0026-a4-release-rehearsal-2026-12.md: one-issue-commands worked; docs/rfc-0026-a4-release-rehearsal-2026-12.md: one-issue-live untested.
- **Allow gh and harness workers: unproven.** docs/rfc-0026-a4-release-rehearsal-2026-12.md: queue-live-tick untested, and queue-commands started no worker.
- **Intermediate operators own ticks or a session loop: partial.** docs/rfc-0026-a4-release-rehearsal-2026-12.md: queue-commands worked; `tests/test_operator_exit.py::test_result_survives_operator_exit_and_routes_without_new_work`; docs/rfc-0026-a4-release-rehearsal-2026-12.md: queue-live-tick untested.
- **Advanced operators run services: unproven.** docs/rfc-0026-a4-release-rehearsal-2026-12.md: connected-config worked at command level only; connected-live-delivery untested.
- **Keep the existing singleton lock: proven.** `tests/test_dispatch_loop_lock.py::test_second_acquisition_raises_when_held`; `tests/test_dispatch.py::TestRunDispatchLoopSingletonLock::test_run_dispatch_loop_once_raises_when_lock_already_held`.

### D-2

- **New PR workflows leave an open PR with auto-merge off: proven.** `tests/test_prep_pr_finalize_merge_sources.py::test_new_setup_first_pr_is_left_unarmed`; `tests/test_prep_pr_finalize_merge_sources.py::test_branch_cannot_loosen_base_ref_false`; `tests/test_cli.py::TestInitSetup::test_init_no_onboarding_writes_default_and_no_global_grant`; #4422, comment of 2026-12-25: one live run on v1.135.0 went from intake to an open PR (#4558) in one session, left unarmed.
- **Verify repository permissions separately: partial.** `tests/test_cli.py::TestInitSetup::test_init_auto_merge_unverified_keeps_false_and_exits_nonzero`; docs/rfc-0026-a4-release-rehearsal-2026-12.md: one-issue-live untested, and its branch-protection check was not run.
- **Preserve existing explicit choices on upgrade: proven.** `tests/test_cli.py::TestInitSetup::test_init_existing_config_is_reported_and_kept`; `tests/test_cli.py::TestInitSetup::test_init_auto_merge_leaves_existing_value`; docs/rfc-0026-a4-release-rehearsal-2026-12.md: upgrade-1.132.1 worked (E15, E16).
- **Never silently enable auto-merge when relaxing stage approvals: proven.** `tests/test_guided_automation.py::test_automate_never_touches_merge_settings`.

### D-3

- **Each approval applies once: proven.** `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_a_restart_neither_forgets_nor_repeats_a_release`; `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_a_sibling_and_the_settings_are_untouched`.
- **Offer to change future settings only after a complete guided run: proven.** `tests/test_cli_guided_offer.py::TestOfferEligibility::test_offer_refused_for_partial_run`; `tests/test_cli_guided_offer.py::TestOneOffer::test_offer_claimed_once`.
- **Preview the diff and preserve settings on dismissal: proven.** `tests/test_cli_guided_offer.py::TestApply::test_apply_requires_previewed_digest`; `tests/test_cli_guided_offer.py::TestPreview::test_dismissal_leaves_clients_yaml_bytes`.
- **The dispatcher enforces queue boundaries: proven.** `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_training_waits_at_each_stop_while_mature_runs_through`; `tests/test_stage_stops.py::TestSeam::test_pointer_refuses_without_mutating`; `tests/test_dev_queue_direct_entry.py::TestRequeue::test_an_operator_cannot_jump_an_earlier_stop`; `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop::test_the_gate_recipes_release_no_stop`.
- **Skills guide choices within a phase: partial.** #4422, comment of 2026-12-25: one live run on v1.135.0 went from intake to an open PR (#4558) in one session; it names the stops that fired; docs/rfc-0026-a2-guided-rehearsal-2026-12.md: every numbered step is still not run.
- **Relax and hold stops in a live queue: unproven.** docs/rfc-0026-a4-release-rehearsal-2026-12.md: mixed-live-dispatch untested, and offer, preview, apply and undo were not rehearsed.

### D-4

- **Test Claude Code, Codex and OpenCode individually: partial.** docs/rfc-0026-s1-harness-audit-2026-12.md: Claude Code and Codex were probed; every OpenCode row is untested; docs/rfc-0026-b4-operator-delivery-2026-12.md: every live cell is untested for all three.
- **Isolate demonstrated limitations by capability, including OpenCode notification gaps: partial.** docs/rfc-0026-s1-harness-audit-2026-12.md: the capability matrix records one missing capability per row; docs/rfc-0026-s1-harness-audit-2026-12.md: the notification rows are untested for all three, so no OpenCode gap has been demonstrated.
- **Carry forward tested native mechanisms and avoid a new policy service: partial.** antipattern check §8.17: clear, no new policy layer in the range; docs/rfc-0026-b4-operator-delivery-2026-12.md: no delivery mechanism has been tested live (#4031).

### D-5

- **Distinguish attempted calls, working paths and undocumented dependencies: proven.** docs/rfc-0026-s1-harness-audit-2026-12.md: outcome and dependency columns; docs/rfc-0026-s2-command-inventory-2026-12.md: outcome per command; docs/rfc-0026-a4-release-rehearsal-2026-12.md: worked, attempted_failed and untested; docs/rfc-0026-s4-conformance-audit-2026-12.json: evidence kinds and undocumented_dependencies.
- **Record versions and reproducible steps without private transcripts, tokens or client details: proven.** docs/rfc-0026-s1-harness-audit-2026-12.md, docs/rfc-0026-s2-command-inventory-2026-12.md and docs/rfc-0026-a4-release-rehearsal-2026-12.md each record versions and the steps to repeat; `tests/test_rfc_0026_conformance_audit_docs.py::TestPrivacy::test_twin`.

## Milestone defects re-checked

A4 found five defects. All five fixes held: with the fix undone, the tests its PR added fail.

| issue | PR | undone | tests that failed |
|---|---|---|---|
| #4563 | #4570 | Reverse-applied the source hunks in src/cw/changelog_sync.py. 62 passed before, 7 failed, 55 passed with it. | 4 |
| #4564 | #4572 | Equivalent mutation, not the full hunk: made _release_remedy in src/cw/doctor/skills_drift.py return the plain remedy at once. 137 passed before, 10 failed, 127 passed with it. | 10 |
| #4565 | #4573 | Reverse-applied the docs/INSTALL.md hunks. 22 passed before, 5 failed, 17 passed with it. | 5 |
| #4566 | #4574 | Equivalent mutation, not the full hunk: replaced `if not routes:` with `if False:` in src/cw/doctor/codex_capability.py. 30 passed before, 13 failed, 17 passed with it. | 9 |
| #4567 | #4576 | Reverse-applied the source hunks in src/cw/cli/guided.py. 273 passed before, 4 failed, 269 passed with it. | 4 |

The last column counts distinct tests, not parameters. The A4 rehearsal itself was not run again, so its matrix stands as written, with its four `attempted_failed` paths.

## Live evidence not run

No live cell was run or filled in by this audit. Newest results on the tickets: #4422 (2026-12-25) records one live run that ended in an open PR; #4421 has none.

- [A2](rfc-0026-a2-guided-rehearsal-2026-12.md), #4422: all 14 numbered steps. One whole run is partly recorded. Merge and resume are not shown.
- [A4](rfc-0026-a4-release-rehearsal-2026-12.md), #4426: `one-issue-live`, `queue-live-tick`, `connected-live-delivery`, `mixed-live-dispatch`, `return-to-guided-live`, `shipped-pr-freeze-repair`.
- [B4](rfc-0026-b4-operator-delivery-2026-12.md), #4421: all 18 operator-exit cells and all 35 delivery cells, on all three harnesses. See also #4031.
- [S1](rfc-0026-s1-harness-audit-2026-12.md): 9 capability rows, OpenCode: Skill discovery, OpenCode: Stage invocation, OpenCode: Permissions, OpenCode: Model settings, Codex: Workspace isolation, OpenCode: Workspace isolation, Claude Code: Notifications, Codex: Notifications, OpenCode: Notifications.

## Module cohesion assessments

Eight `src` modules are over 1000 lines. The count only chose what to read.

- `src/cw/reconcile/codex_boot.py` (1089 lines): cohesive. One concern: deciding what happens to codex sessions orphaned by a restart. The clean-tree and live-writer probes other codex code imports are the evidence that decision needs.
- `src/cw/codex_legacy_recovery.py` (1076 lines): cohesive. One command's recovery flow. Marker persistence and report formatting serve only that command.
- `src/cw/exceptions.py` (1067 lines): cohesive. Exempt as cohesive by design: the package's exception hierarchy. It also holds lock-name constants and the usage-limit reset parser, both used by exceptions defined there.
- `src/cw/orchestrate.py` (1046 lines): mixes unrelated concerns. Mixes a mutating pass (merged-PR retirement, which runs review_monitor.py and writes session state) with a read-only status snapshot and with worker and parent lookups. The three share no state and have different callers.
- `src/cw/config.py` (1032 lines): mixes unrelated concerns. Mixes path accessors, clients.yaml loading, orchestrator configuration, session-state persistence, lock context managers and client initialisation. #1987 already describes this.
- `src/cw/cli/maintenance.py` (1018 lines): mixes unrelated concerns. Mixes unrelated command groups: doctor and reap helpers, upgrade-workers, client setup with onboarding and the merge default, the schema group, and board. The setup helpers added by the milestone account for most of its growth.
- `src/cw/reconcile/fix_dispatch.py` (1006 lines): cohesive. One concern: the asynchronous handoff that launches and settles a fix worker.
- `src/cw/events.py` (1001 lines): cohesive. Exempt: CLAUDE.md names it as the example of a cohesive single-concern module.

## Not counted as law

- ADR-0007 (status line `Deferred`): Deferred. The index in docs/adr/README.md still says Proposed.
- ADR-0008 (status line `Proposed`): Proposed, never accepted.
- ADR-0010 (status line `Accepted`): The status line says Accepted, but the ARCHITECTURE.md reference table marks it superseded by `cw board`.

## Undocumented dependencies

Things the audit had to rely on that no document states, or that documents state wrongly:

- ADR-0019 ("What this means for callers") and the mutate_state docstring allow save_state under a held sessions_lock. ADR-0005 and §7.8 name only mutate_state, so those texts have drifted apart.
- ADR-0019's exceptions table lists #2545, #2557 and #2563 to #2566. All six are closed and none is in SUBPROCESS_UNDER_SESSIONS_ALLOWLIST. The table's last three rows match the allowlist.
- ADR-0001's invariants name two retired statuses. No document says which of them apply to BLOCKED_ON_USER.
- The set of sites allowed to emit session.completed besides the Stop hook is not written down in one place.
- ADR-0012's title covers all of cw, but its invariants cover src only. .claude/scripts/post_review.py accepts an APPROVE event for interactive use.
- docs/adr/README.md lists ADR-0007 as Proposed; the ADR itself says Deferred.
- ADR-0023 still says cw enables a plugin app with `apps.<id>.default_tools_enabled=true` (#4460).
- ADR-0027 still says the stage-advance gates run git under #4230, which is closed (#4460).
- ADR-0026 names three merge-directing texts that lack check-merge-allowed. src/cw/dev_queue/park_guidance.py:134 directs a merge too and is not named (#4505).

## Reproduce

At the audited commit plus this PR's files, check the citations. It must print an empty list:

```bash
uv run python -c "import json, pathlib, tests.test_rfc_0026_conformance_audit_docs as m; t = json.loads(pathlib.Path('docs/rfc-0026-a5-conformance-audit-2026-12.json').read_text()); print(m.live_problems(t, pathlib.Path('.')))"
```

Run the cited tests. The command takes every test node named anywhere in the twin:

```bash
uv run pytest $(python3 -c "import re; s = open('docs/rfc-0026-a5-conformance-audit-2026-12.json').read(); print(*sorted(set(re.findall(r'tests/[\w/.-]+::[\w:]+', s))))") -n logical -q
```

Before merge, confirm that nothing cited has moved on main. The second command must print nothing. It covers every file tracked at the audited commit that is named anywhere in the twin, by its full path or by the end of it, so a file main has since deleted or renamed is still checked. It also covers `docs/adr` and `ARCHITECTURE.md`. It leaves out the three files this PR adds. If it names a file, check everything in the twin that cites that file, whether a row, its evidence, an anti-pattern disposition, a decision clause, a defect or any other entry:

```bash
git fetch origin main
git diff --name-only dc50fdfa7b9393b1c5de092b130509a905ed76b2..origin/main -- $(python3 -c "import re, subprocess; s = open('docs/rfc-0026-a5-conformance-audit-2026-12.json').read(); names = set(re.findall(r'[\w./-]+\.(?:py|md|json|yaml|yml|toml|sh)', s)); tracked = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', 'dc50fdfa7b9393b1c5de092b130509a905ed76b2'], text=True).splitlines(); added = {'docs/rfc-0026-a5-conformance-audit-2026-12.json', 'docs/rfc-0026-a5-conformance-audit-2026-12.md', 'tests/test_rfc_0026_release_audit_docs.py'}; print(*sorted({p for p in tracked for n in names if p == n or (n not in tracked and p.endswith('/' + n))} - added))") docs/adr ARCHITECTURE.md
```

On a later tree, pass `at_audited_commit=False` to `live_problems`. The `method` list in the twin has the full set of commands.
