# RFC 0026 — From guided issues to autonomous dispatch

## Summary

Give each repository a way to earn more autonomy. Walk through one issue with a person, offer to automate selected stages after the handoff, and let one dispatcher respect different choices across clients. The three [recipes and configuration examples](../roadmap-2.0.md) describe ways to work. They can coexist on one machine.

This sprint targets v2.0.0. It covers setup, dispatcher enforcement, documentation and release evidence. It does not authorize a release, an unattended merge or the removal of a command based on low usage.

## Motivation

### Baseline audit, 2026-12-19

Checked v1.131.0 at 0346dec52 against the installed CLI and compared GitHub main at 0ddb0e7cf. Main was one commit ahead including changes to MCP and tracker arguments. Retest the candidate package before making harness claims. Local versions were Claude Code 2.1.349, Codex 0.178.0 and OpenCode 2.3.2. No live end-to-end run is claimed here.

| Area | What works today | Gap and owner |
| --- | --- | --- |
| First visit | README links to install and reference material. | Running each command with `--help` rejected `start`, `bg`, `resume`, `done` and `watch`. The last two are in Getting Started. A3 and A4 |
| Setup | `cw init` registers a client. Its onboarding bundle edits MCP, global Claude permissions, a hook and repository guidance. | Show the scope of each change and support a first run without CW services. A1 |
| Guided issue | Five phase files ship. Interactive auto-dev chains phases, performs shared checks and skips some approvals. | Prove separate stops and artifact handoffs, including an interruption. Intake has no independent queue stage. A2 |
| PR handoff | The finalize helper refuses auto-merge for explicit false. A missing file permits it. | Establish and verify human merge before a new project publishes. Keep deliberate upgrade settings. A1 and B3 |
| Mixed clients | With the roadmap YAML, the actual resolvers returned manual finalize and both recipes off for demo, automatic defaults for mature. | Clean success can advance. Signoff and manual finalize both act after review. An earlier mandatory stop requires dispatcher changes. B1 and B2 |
| Session lifetime | One global lock, scoped ticks and a supervised loop already exist. | Verify no further dispatch after operator loss while active work finishes. B4 |
| Native support | CW supplies review extras from the default branch. Codex and OpenCode watchers queue alerts. | Test actual rule discovery, duplicated guidance and a completed wakeup per harness. S1 and B4 |
| Cleanup | In 23 sampled Claude session files, 19 used queue inspection and 14 requeued work. | The [sample](../roadmap-2.0.md#decide-what-to-retire) excludes other harnesses and service callers. S2 |

### Verification and backlog overlap

The following focused suites passed 1,120 tests in an isolated environment with the frozen lockfile. They cover existing behavior. The release rehearsal still needs live workers and a disposable PR.

```sh
uv run --frozen --extra mcp python -m pytest -o addopts='' -q \
  tests/test_onboarding.py tests/test_operator_codex.py tests/test_operator_opencode.py \
  tests/test_dispatch_loop_lock.py tests/test_reconcile_gate_recipes.py \
  tests/test_auto_dev_finalize_automerge_verification.py tests/test_dispatch.py
```

- [#4023](https://github.com/mattwwarren/claude-workspace/issues/4023) owns the stage diagram. A3 should link or integrate that fix. Coordinate retired-command edits with [#2131](https://github.com/mattwwarren/claude-workspace/issues/2131).
- [#2924](https://github.com/mattwwarren/claude-workspace/issues/2924) covers repair of a deliberately unarmed PR where the client allows auto-merge. The repair engine records prior state at line 568, then calls the arm helper on a passing fence at lines 863–864. Explicit false still blocks arming. Include this case in the handoff regression checks.

### Earlier RFCs to resolve before release

Recommendation as of December 19. Nine earlier RFC milestones still contain open work. RFC 0023 has two open tickets outside those milestones. Standalone follow-ups and empty milestones are counted separately.

| Closure target | Evidence required |
| --- | --- |
| 0013 | Coordinate #2131 with A3. Verify migration of old session records before retiring the origin guards and timestamps in #2132 and #2133. Drop the obsolete 1.46 release instruction. |
| 0020 | All original tickets closed. Resolve #3069 in the review configuration audit or explicitly transfer this additional work before closing milestone 26. |
| 0022 | #4215 implemented the profile. #4106 still needs a real authenticated ticket lookup, output-style verification and the measured context comparison. |
| 0024 | Use a full post-release sprint for #4403. Verify event coverage and publish the comparison even if results are inconclusive. |
| 0025 | Verify the real engine on the one-turn path before #4333 removes the manifest. Resolve or reassign #4313 and #4272, then reconcile both epics. |

Require the live wakeup evidence from RFC 0023 #4223 for advertised notification support. Keep #4225 open until real context costs are measured. Check RFC 0018 parity gaps #3317 and #3318 against S1 before promising coverage. Preserve RFC 0014's migration prerequisite for #2390. Keep the parked RFC 0011 collaboration work and RFC 0021 worker questions outside the critical path.

## Design

### Epic I — Guide one issue from setup to human review

Use stock skills and repository-native settings. Start with a clean checkout and a disposable issue. Show the user what each phase will do and where its result can be inspected. End with an explicit choice about future work and a short, tested path from the README.

### Epic II — Respect repository boundaries during dispatch

Make the running dispatcher honor each client's selected stops while other clients continue. Test interruption, recovery, worker scope, upgrades and operator delivery. Keep authorization decisions independent of which services are running.

## Phasing

| Wave | Sprint 1 | Exit evidence |
| --- | --- | --- |
| 0 | S1, S2, S3, S4 | Harness results, command inventory, decision records and a conformance baseline |
| 1 | A1, B1, B4 | Scoped setup, enforceable boundaries and session tests |
| 2 | A2, B2 | Guided handoff and durable stops |
| 3 | B3 | Explicit opt-in for future issues |
| 4 | A3 | Tested documentation paths |
| 5 | A4, A5 | Conformance verdict on the candidate, then a release decision with evidence |

## Resolved decisions

- **D-1 — Recipes per client.** Start with one issue and no dispatch tick. Allow gh and harness workers. Intermediate operators own ticks or a session loop. Advanced operators run services. Keep the existing singleton lock. Recorded in [ADR-0028](../adr/0028-one-dispatcher-per-state-directory.md).
- **D-2 — Human merge.** New PR workflows leave an open PR with auto-merge off. Verify repository permissions separately. Preserve existing explicit choices on upgrade. Never silently enable auto-merge when relaxing stage approvals. Recorded in [ADR-0026](../adr/0026-new-pr-workflows-leave-merging-to-a-human.md), which applies to new setups only.
- **D-3 — Training.** Each approval applies once. Offer to change future settings only after a complete guided run. Preview the diff and preserve settings on dismissal. The dispatcher enforces queue boundaries while skills guide choices within a phase. Recorded in [ADR-0027](../adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md).
- **D-4 — Native capabilities first.** Test Claude Code, Codex and OpenCode individually. Isolate demonstrated limitations by capability, including OpenCode notification gaps. Carry forward tested native mechanisms and avoid a new policy service.
- **D-5 — Evidence before cleanup.** Distinguish attempted calls, working paths and undocumented dependencies. Record versions and reproducible steps without private transcripts, tokens or client details.

## Tickets

### S1 — Audit native features on all three harnesses

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** CW uses generic Codex turns and its own review context. Hosted review documentation cannot establish what a local worker reads.
- **Scope:** D-4, D-5
- **Acceptance:**
  - Record version, fixture, observed result and missing capability for skill discovery, stage invocation, permissions, model settings, workspace isolation and notifications on each harness. Mark untested cells.
  - Exercise distinct root, nested and PR-edited rules in REVIEW.md, AGENTS.md and existing review extras. Identify omissions, duplication and source revision. Coordinate with RFC 0025.
  - Name the native replacement or remaining CW requirement for each overlap.

### S2 — Inventory agent usage and stale documentation

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Getting Started invokes retired commands. The initial Claude sample misses wrappers, workers and other harnesses.
- **Scope:** D-5
- **Acceptance:**
  - Compare README and linked procedures with the installed command tree and packaged skills. Include the five confirmed missing commands.
  - Report aggregate usage by source, time window and coverage. Check skill, hook, CI, service and recovery callers before recommending retirement.
  - Classify each candidate as correct the docs, retain, investigate or remove with migration. Cross-reference existing work including #2126 and #2131.

### S3 — Record the 2.0 architecture decisions as ADRs

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Before this ticket, D-1 to D-5 lived only in this RFC. The finalize helper, stage walk, gate recipes, onboarding and operator surfaces must agree on D-2 and D-3, so implementers and reviewers need a record to cite.
- **Scope:** D-1, D-2, D-3
- **Acceptance:**
  - One ADR per decision that qualifies (expected: D-2 and D-3), written from `docs/adr/template.md`. Use the next free number at write time, since other branches may add ADRs. Each names the invariant, the modules that must honor it, the alternatives it closes off, and the test or ticket that enforces it (A1, B1, B2, B3).
  - Each ADR states its relation to ADR-0005, ADR-0011, ADR-0012, ADR-0014, ADR-0019 and ADR-0020 where it touches them, and supersedes nothing silently.
  - `docs/adr/README.md` index updated. `ARCHITECTURE.md` gains a §7 principle (one quotable sentence with its source) and a §8 anti-pattern for each new invariant, for example silently enabling auto-merge while relaxing a stage stop, and enforcing a dispatcher stop only in a skill.
  - A1, B1, B2 and B3 each cite the ADR they must conform to, by comment on the issue.
  - Amend `docs/rfcs/0026-guided-autonomy.md` and `docs/roadmap-2.0.md` so they match the milestone: add S3 (#4447), S4 (#4448) and A5 (#4449) to Phasing, Tickets and the Issues footer, list the issues pulled into milestone 31 since the plan, and cite the new ADRs next to D-2 and D-3.
  - Documentation only. No behavior change.

### S4 — Audit current code against ARCHITECTURE.md and accepted ADRs on the 2.0 paths

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** This RFC changes enforcement paths that existing ADRs and `ARCHITECTURE.md` already govern, and at filing nobody had checked how well the code conforms there. Two violations are known and open: #4230 (ADR-0019) and #2525 (ADR-0014).
- **Scope:** D-5
- **Acceptance:**
  - A report in `docs/` (with a machine-readable twin, following the `rfc-0024-m0-baseline-2026-12` pattern) that lists each Accepted ADR (0000 onward) and each `ARCHITECTURE.md` §7 principle and §8 anti-pattern that applies on those paths. For each, give the enforcement point (`file:line`), the test that fails on a violation, and a verdict: conforms, gap, or untested.
  - Proposed ADRs and ADRs marked Superseded are listed separately and not counted as law.
  - Every gap is filed as a ticket or linked to an existing one (#4230 and #2525 at minimum). Each is classified blocks-2.0 or follow-up. Blocks-2.0 gaps join milestone 31 and are recorded as dependencies of the B or A ticket they affect.
  - Every `untested` verdict gets a test ticket, or a pinning test in this PR when it is trivial. No production behavior changes.
  - The report names the commit audited. A5 re-runs the same checklist at the release candidate.

### A1 — Preview setup and protect the first PR

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1, S3
- **Context:** Default onboarding combines repo changes with a global permission. Missing project config allows auto-merge.
- **Scope:** D-1, D-2, D-4
- **Acceptance:**
  - Provide a skill-led checklist that previews repository and machine changes separately. Demonstrate setup with no CW services and no unnecessary global grants.
  - Test absent, malformed, existing and branch-edited merge settings. Verify the actual handoff before allowing automated publication. Show the local handoff for repositories without PRs.
  - A second run has an empty diff. Undo restores preexisting settings without touching other clients.

### B1 — Define client checkpoints and bound worker scope

- **Epic:** II
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1, S3, S4
- **Context:** A worker can report several stages at once. A stop applied only after completion can arrive too late.
- **Scope:** D-1, D-3, D-4
- **Acceptance:**
  - Resolve and display the effective stops before implementation, review and finalize for a client and its lanes. Test inheritance, invalid input and unchanged 1.x defaults.
  - Demonstrate that a worker cannot be assigned work beyond its next required stop. Refuse incompatible execution paths before launch and explain the limitation.
  - Distinguish actions inside a phase, including implementation pushes, from approval to start the next phase.

### B4 — Verify session exit and live operator delivery

- **Epic:** II
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1, S4
- **Context:** A foreground loop and a queued alert do not prove session ownership or that an operator acted.
- **Scope:** D-1, D-4
- **Acceptance:**
  - Test normal and unexpected operator exit with one active and one pending ticket. Preserve the active result and leave pending work untouched. Use agent-issued ticks where a continuous loop cannot meet that contract.
  - Exercise a real PR update, disconnected subscriber, reconnect and supervisor restart. Record operator response separately from delivery acknowledgment and verify no duplicate work.
  - Document tested fallbacks and the exact unsupported combinations for each harness.

### A2 — Guide a single issue through five phases

- **Epic:** I
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** A1
- **Context:** Interactive auto-dev currently chains stages. A first run needs a person to set boundaries and inspect each result.
- **Scope:** D-1, D-2, D-3
- **Acceptance:**
  - Reuse intake, plan, implementation, review and finalize. Preserve preflight and PR hygiene. Run without a dispatcher or CW event servers.
  - Show proposed side effects before each phase, wait for the person and show resulting artifacts. Demonstrate stop and resume without duplicate tracker comments, pushes or PRs. "Before each phase" is read as "before each outward side effect" (#4535).
  - Verify the final diff and open PR with auto-merge off, or the agreed local result.

### B2 — Enforce one-time approvals across retries and restarts

- **Epic:** II
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** B1, S3, S4
- **Context:** Existing recipes only control automatic release of existing parks. Successful stages can advance directly.
- **Scope:** D-1, D-3
- **Acceptance:**
  - A training ticket waits at each configured boundary while a mature client advances under the same dispatcher. Show the pending action and evidence.
  - Reuse durable queue state. Test restart, repeated ticks, automatic recovery, direct stage entry, stale approval, concurrent release and a result spanning multiple stages.
  - A single approval releases only the intended ticket and stage. Automatic recipes cannot silently release a human hold. Preserve existing signoff and finalize behavior.

### B3 — Offer automation after a complete guided run

- **Epic:** II
- **Wave:** 3
- **Sprint:** 1
- **Depends on:** A2, B2, S3
- **Context:** Completing a training issue is the right time to choose which checkpoints to keep for future issues.
- **Scope:** D-2, D-3
- **Acceptance:**
  - Offer individual stages, all stages or unchanged settings once after a complete run. Never prompt after partial, abandoned or failed training.
  - Show the actual handoff and preview the client diff. Test dismissal, selective acceptance, undo and no changes to in-flight work, other clients or merge rights.
  - Automate planning and review only. The next ticket must pause before implementation and finalize, then leave its PR open.

### A3 — Rewrite the README and linked operator guides

- **Epic:** I
- **Wave:** 4
- **Sprint:** 1
- **Depends on:** S2, B3, B4
- **Context:** The first page sends beginners through dispatch and obsolete cleanup steps before explaining the operating choices.
- **Scope:** D-1, D-2, D-4, D-5
- **Acceptance:**
  - Lead with three tasks and one worked issue. Move inventories and historical detail out of the getting-started path. Integrate the stage diagram with #4023 and coordinate command cleanup with #2131. Edit README-linked install, dispatch, configuration and recovery pages for clear language.
  - Show minimal files, effective overrides, expected output, stop, recovery and rollback for each path. Explain tick side effects and shared lock scope.
  - Validate local links, commands and examples against the wheel. Document real harness differences and remove stale instructions identified by S2.

### A4 — Rehearse fresh installs and a 1.x upgrade

- **Epic:** I
- **Wave:** 5
- **Sprint:** 1
- **Depends on:** A3, A5
- **Context:** A candidate is ready when someone can follow the published paths and verify who controls the next step and the merge.
- **Scope:** D-1, D-2, D-3, D-4
- **Acceptance:**
  - Run the documented paths on isolated clients from a clean release candidate. Record observed results, supported combinations and unresolved blockers.
  - Upgrade a 1.x fixture containing custom permissions, hooks, pending work and explicit merge settings. Verify preservation and rollback.
  - Demonstrate mixed clients and a return to guided work. Publish a go or no-go recommendation without cutting a release.

### A5 — Re-audit conformance on the release candidate

- **Epic:** none
- **Wave:** 5
- **Sprint:** 1
- **Depends on:** S3, S4, B1, B2, B3, B4, A2
- **Context:** The release test holds only if the new stops, approvals and defaults obey the decisions made for them. A4 needs a conformance result as input to its recommendation.
- **Scope:** D-2, D-3, D-5
- **Acceptance:**
  - Re-run the S4 checklist against the release candidate commit. Report each verdict as unchanged, fixed or regressed against the S4 baseline.
  - Each ADR from S3 has at least one test that fails when the invariant is broken. Link the tests.
  - Check every §8 anti-pattern against the milestone's merged diff. Record the method.
  - Trace D-1 through D-5 to the test or rehearsal evidence that proves each one.
  - Every blocks-2.0 gap from S4 is closed or explicitly accepted by the operator, with the reason on its ticket.
  - Publish a conformance verdict (pass, pass with accepted gaps, fail) as an input to A4. Do not cut a release.

## References

- `README.md:50` — onboarding and retired commands
- `docs/INSTALL.md:206` — setup side effects
- `docs/dispatch-runbook.md:521` — tick and dispatcher lock
- `config/CONFIG_REFERENCE.md:2225` — effective concurrency
- `src/cw/cli/maintenance.py:479` — onboarding writes
- `src/cw/cli/skills.py:77` — packaged installation
- `.claude/commands/auto-dev.md:1199` — interactive chain
- `.claude/scripts/prep_pr_finalize.py:622` — missing merge configuration
- `src/cw/models/orchestrator_config/lane.py:112` — manual finalize
- `src/cw/dispatch/claim/screening.py:499` — claim checks
- `src/cw/dispatch/routing/stage_walk.py:224` — multi-stage advances
- `src/cw/dispatch/loop.py:971` — single tick and shutdown
- `src/cw/reconcile/gate_recipes.py:160` — automatic approval
- `src/cw/codex_review/_context/_default_branch_config.py:43` — default branch rules
- `docs/operator-channel.md:323` — operator delivery

## Issues

Issues: Epic I #4415 · Epic II #4416 · S1 #4417 · S2 #4418 · S3 #4447 · S4 #4448 · A1 #4419 · B1 #4420 · B4 #4421 · A2 #4422 · B2 #4423 · B3 #4424 · A3 #4425 · A4 #4426 · A5 #4449

Milestone: [v2.0.0 — From guided issues to autonomous dispatch](https://github.com/mattwwarren/claude-workspace/milestone/31)

Pulled in, as of 2026-12-21:

- #4023 (stage diagram) and #2924 (preserve manual merge holds during repair).
- Dispatch, stage gates and recovery: #4230, #4304, #4354, #4442, #4443.
- Review rounds: #4153, #4389.
- Channels and operator delivery: #3992, #3993, #4031, #4446.
- Worker environment and setup: #4154, #4358, #4368, #4440, #4441, #4445.
- Changelog and release cuts: #4070, #4385.
- CI health on main: #4461, #4462.
