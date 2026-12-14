# RFC 0024 — Stage-local recovery: settle failures where they happen

## Summary

A failure a stage can settle by itself should be settled inside that stage. The orchestrator session, and through it the developer, should be interrupted for decisions only: product behavior, scope, and human-held gates. The first all-Codex sprint (2026-12-12/13) showed the opposite. 56 of 64 PLAN sessions blocked, and the orchestrator adjudicated reviewer findings by hand round after round. A codex IMPL turn that failed a four-second lint gate threw away a 2.1M-token patch. Workers ran under a sandbox cw chose rather than the developer's own codex configuration, and environment differences between worker and host cost orchestrator time.

Three epics. Epic I makes planning converge inside the stage: every Plan Reviewer finding gets a durable id, later rounds review on a delta basis against that ledger, a MUST_FIX must name the reject rule it enforces, decisions go to the developer in one park, and the stage parks a technical deadlock for orchestrator triage instead of looping. Epic II lets a codex IMPL turn repair its own gate failures before its edits are discarded, and restore preserved edits on the next attempt only when their provenance proves they belong to it. Epic III stops cw from choosing codex sandbox modes: the developer's codex configuration decides, and cw verifies after the turn that roles meant to be read-only changed nothing.

## Motivation

**The sprint.** Window: 2026-12-12 14:14:30 UTC to 2026-12-13 11:44:23 UTC. Two of the developer's repositories (a desktop board application and its art server), all stages on codex: Sol for plan and review, Luna for impl and finalize. 107 worker sessions: 105 completed, two in flight, 81 blocked, five tickets shipped. The account's weekly usage went from 1% to 51% in the same window; that counter is account-wide and is not attributed to the sprint alone. Figures below come from cw's own `SessionUsage` and `last_result` records, aggregated by an observer session and recounted independently.

Worker usage by stage (uncached input / output tokens): plan including review stations 22.17M / 3.47M; code review roles 23.47M / 1.72M; fix 2.84M / 0.44M; impl 2.18M / 0.42M; finalize 0.38M / 0.01M. The orchestrator itself used 0.69M / 0.13M.

**Planning does not converge.** The 64 PLAN sessions ended: 47 `plan_unreviewable`, 3 `plan_unsound`, 3 `codex_plan_gate_failed`, 2 `codex_error`, 1 `plan_missing_context`, 8 completed. Ticket A reached the unproductive-attempt ceiling and was split. Its child A1 reached the ceiling again and was split again, and A2 then had one missing-context block and ten `plan_unreviewable` sessions. A1 and A2 used 47.7M gross tokens in planning.

The 47 `plan_unreviewable` blocks end with 89 terminal MUST_FIX findings; 65 are labelled Contract Specificity. Across tickets A, A1 and A2 (23 terminal blocks, 50 Plan Reviewer documents), all 94 MUST_FIX summaries are distinct. Related defects recur in different forms, and several follow from the mechanism the previous revision added (on A1, "Define reservation release after the stage has been renamed" was followed by "Define how a successor finishes an interrupted staging cleanup"). Most concern crash-recovery and interleaving semantics of a cross-process cache. The reviewer specification these stations loaded (the installed global `plan-reviewer.md`; the repository copy is resolved first and has an additional check, with the same Check 1 reject bullets) says "error handling for case X: if X is a peripheral edge case, it's SHOULD_FIX at most", and no Check 1 reject bullet covers failure-mode semantics. Some of these findings were material: a terminal finding on ticket D about media-type grammar maps to no reject bullet, yet the shipped implementation checks exactly that grammar and has a regression test for it. A finding without a rule is therefore safe to defer only if it reaches the implementation and its tests. A ledger alone is unlikely to stop this pattern; the bar, and what happens to findings below it, must change too.

The loop gives one revision per binding Plan Reviewer batch (`src/cw/codex_plan/_revise.py:15`). A batch that persists blocks the row and posts `## Blocking Review Findings`. The orchestrator answers and a resumed round reviews the whole plan again, with approval and resolution bookkeeping but no stable per-finding history. The claude-native lane has the same shape (`.claude/commands/auto-dev-plan.md` Step 1f.4 and line 35). Both of ticket C's `degraded` Plan Soundness results were verdict NO_ISSUES, caused only by a missing `ARCHITECTURE.md`; the orchestrator wrote and merged one to get past them. (A1's `plan_unsound` was a RISK verdict and stays a block.) Ticket A had two `codex_plan_gate_failed` blocks for a missing `**Scope tier:**` line, and ticket E a third.

**Impl discards work it could repair.** Ticket B's first IMPL turn used 2.1M gross tokens, changed 10 files (+254/−73), and failed Biome on an unused constant, import order and two formatting errors, a 3.9-second gate. cw preserved the edits under `refs/cw/refused-cycles/` and reset the worktree (`src/cw/codex_impl/_run.py:263`). The orchestrator forwarded the diagnostics by hand and requeued, and the next turn started from a clean tree. Restoring a preserved ref on a codex retry is a recorded operator preference, done by hand today. The current ref name carries ticket, cycle, a generic reason and a timestamp: unfinished work (ticket A) and a failed lint gate (ticket B) are both named `impl_failed`, so nothing in the ref can establish that it is safe to restore.

**cw chooses a sandbox the developer did not ask for.** Every codex launch goes through one seam that emits `--sandbox <mode> -c approval_policy=never` (`src/cw/codex_review/_const.py:90`). PLAN, FINALIZE and tracker turns are fixed at `read-only`; impl and fix accept only `workspace-write`; `danger-full-access` is excluded from the enum on purpose (`src/cw/models/enums/codex.py:54`). In the sprint, a fix worker's install recorded a temporary pnpm store, and the host gate then failed with `ERR_PNPM_ABORTED_REMOVE_MODULES_DIR_NO_TTY` until the orchestrator reinstalled; what made the worker choose that store was not recorded, so sandbox causation is a hypothesis. Tests needing tmux, npm caches and Electron failed in workers and passed on the host. On ticket C the Test Reviewer could not run pytest under `read-only` and returned `degraded` in 23 of 27 rounds. The developer's direction (2026-12-12): trust belongs to the developer and their tools. The claude-native lane already works this way: by default cw passes only `--permission-mode auto`, which a headless session needs (`src/cw/native_daemon.py:77`).

**Repeated code review is out of scope (D-X3).** Ticket C ran 27 review rounds of 8 roles (216 turns, 142.7M gross tokens) across seven sessions; every restart was a park, an operator constraint and a requeue, and each began with a full read (`src/cw/codex_fix_loop/review_pass.py:281`), six of them at a head the previous session had already reviewed. The client ran in `blocking` convergence (`src/cw/models/client.py:520`), which keeps no review ledger. That cost is real and is deferred to the tickets named in D-X3.

## Design

The line this RFC draws: a stage owns every failure it can settle with evidence it already has. It parks for a decision the developer owns, routes a technical deadlock it can show to orchestrator triage (ADR-0020), and stops when its bounded budget is spent. State, ids, budgets and gates live in cw code; what the reviewer and planner are told lives in their prompts and specifications. Every new blocker states its retry policy (ADR-0002), and every task transition uses the existing completion paths and lock order (ADR-0019).

### Epic I — Planning converges inside the stage

cw keeps a ledger of Plan Reviewer findings for each ticket, scoped to its base and plan lineage and backed by a digest cw records, so a changed or hand-edited file is detected rather than trusted. Each finding has an id unique across stations and dispatches, a kind (`gap` or `decision`), original and effective severity, a rule id, the hash of the section it concerns, evidence, a status, a dispute count and the rule-list version. Plan Soundness keeps its own verdict and is never remapped. Mechanical findings (an unmatched ticket quote, a Citation finding) stay binding as today.

Every Plan Reviewer MUST_FIX names one reject rule from a closed list cw supplies, with evidence specific to that rule's check. A MUST_FIX that names no rule, an unknown rule or a rule from the wrong check gets an effective severity of SHOULD_FIX. That downgrade is first recorded only. It gates planning only after decisions route to the developer, obligations reach both implementation harnesses, and an offline replay of the sprint's findings shows no material obligation left unhandled.

The first review pass reads the full plan. Later rounds give the reviewer the whole plan and the ledger. The reviewer must give every open id exactly one status (`resolved`, `open`, `reopened` with evidence), and may raise a new finding only in a changed section or by citing how a change broke unchanged text. There is no extra confirmation read. A round consists of one revision and one review; the stage allows one initial pass and up to three revisions per dispatch. The planner may dispute a finding with evidence. A dispute held twice, or a finding open for two consecutive rounds while its section is unchanged, is a deadlock; deadlock is checked before the budget, and parks `plan_review_deadlock` for orchestrator triage with both sides posted. A `decision` finding is kept whatever its severity. All open decisions in a round go to the developer in one ambiguity park, remaining gaps stay open, and the stage resumes only against answers attributable to those decisions. Approval requires no open decision, no open blocking gap, both stations satisfied and the existing signoff gates intact, and the resume fast paths may not bypass any pending ledger state.

Open SHOULD_FIX findings, downgraded ones included, become implementation obligations. Both implementation harnesses receive them, and the implementation records, for each id, the code and test that handle it or a reason none is needed. An obligation outside the file fence goes to the scope owner rather than widening scope silently. Code review receives the list through its existing inputs.

Two smaller blocks settle locally. A codex plan failing only a named mechanical format gate (the `**Scope tier:**` line count, a missing heading) gets one re-emit turn per dispatch that changes nothing else and is not charged as an unproductive attempt. A Plan Soundness `degraded` result with a typed NO_ISSUES verdict, whose only cause is a confirmed-missing optional repository document, passes with a friction note.

The claude-native lane gets the same ledger, rules and state machine through cw commands its stage document calls, with Steps 1f.2 to 1f.4 rewritten rather than extended, inside RFC 0022's size pins.

### Epic II — Codex impl repairs its own gate failures

When a codex IMPL turn is refused by the quality gates or gate 4 (ruff and mypy on touched files), after scope conformance passed, cw runs one repair turn on the existing edits before preserving and resetting. The file fence is enforced in code over the whole change, new files and pre-staged edits included. Diagnostics are redacted, then size-capped. Every gate runs again afterwards, and the run still makes exactly one commit and charges no extra queue attempt. Empty-diff, file-fence, scope and growth-guard refusals never get a repair turn, A refusal after a repair turn is restorable only when it was a repairable gate failure both before and after it; a repair that ends out of fence, trips the secret scanner or fails to launch is never restorable (amended by I2, #4252).

Every preserved refusal gets a versioned provenance record tied to the exact ref object: client and repository, ticket, stage, source HEAD, base commit, approved plan digest, file manifest, the specific refusal, and redacted diagnostics. The next IMPL attempt restores a preserved ref only when that record matches and the refusal was a gate failure, rechecks the full patch against its pre-restore baseline before commit, and never restores a legacy, stale, consumed, tampered, conflicting or other-stage ref. Unknown historical refs stay available for inspection.

### Epic III — Codex sandbox follows the developer's configuration

cw stops passing `--sandbox` to codex. The developer's codex configuration decides, as it does in their own sessions. `approval_policy=never` stays, because a headless turn cannot approve anything. `SandboxMode`, `reviewer_sandbox_mode` and `fix_sandbox_mode` are removed. A configuration that still sets either key fails to load with a message naming the removal, at every level it can be set. `HarnessCapabilities.sandbox_modes` becomes empty for codex, which already means "the harness manages its own sandbox" (`src/cw/models/capabilities.py:83`).

Roles that must not change the checkout (PLAN, plan stations, code reviewers, FINALIZE, the tracker courier and capability probes) are verified around their turn. Before the turn cw records branch, HEAD, index and the content of tracked and untracked non-ignored files. After it, a moved HEAD, a new commit or any changed file is refused `read_only_role_wrote` before the result is trusted, stamped or published. cw restores only changes it can attribute to that turn. When ownership is ambiguous (the tree was already dirty, or a concurrent change touched the same paths) it preserves the evidence and stops without resetting. Authoritative cw artifacts under `.cw/` (the approved plan, convergence and verdict files) are verified by digest rather than ignored; the findings ledger lives in the cw state dir, outside the checkout. The courier and capability probes run in a scratch directory, never the checkout, so their check covers that directory. Gitignored caches left by running tests are not a change. Remote tracker writes the courier is allowed to make (ADR-0023) are outside this check, since a local reset cannot retract them.

## Phasing

Not parsed; `## Tickets` is the parse source.

- Wave 0, foundations and baseline: M0 freeze the baseline · P1 findings ledger · P2 rule classifier, record-only · P5 codex format re-emit · I1 impl repair turn and provenance · S1 read-only role verification
- Wave 1: P6 degraded soundness on a missing optional document · P9 offline replay · I2 restore preserved edits · S2 stop passing `--sandbox`
- Wave 2: P3 review rounds, delta basis and deadlock · P7 implementation obligations
- Wave 3: P4 decisions park for the developer
- Wave 4: P10 activate the rule bar · P8 claude-native lane
- Wave 5: M1 measure after

## Resolved decisions

Binding but reversible: each is reversible at ticket-hardening if the code contradicts it. Each `D-*` id is citable from a ticket's `Scope:` field.

- **D-P1 — A digest-backed findings ledger.** Plan Reviewer findings are stored per ticket, scoped to base and plan lineage, with ids unique across stations and dispatches. Each records kind, original and effective severity, rule id, rule-list version, section hash, evidence, status and dispute count. cw records the ledger's digest, following RFC 0019 D-D1, so a writable file under `.cw/` is never authoritative on its own. Duplicate, missing, unknown and stale transitions are rejected.
- **D-P2 — Two finding kinds, decisions preserved.** `gap` or `decision`, set by the reviewer in P2's plan-specific schema; missing or unknown is `gap`. A `decision` is kept whatever its severity. A wrong `decision` tag costs a park with a human, the safe direction.
- **D-P3 — Delta basis after the first pass (developer decision, 2026-12-13).** The first pass reads the full plan. Later rounds see the whole plan and the ledger, give every open id exactly one status, and may raise a new finding only in a changed section or by citing how a change broke unchanged text. No final confirmation read.
- **D-P4 — Budget, deadlock and approval.** One initial pass and up to three revisions per dispatch. A dispute held twice, or a finding open two consecutive rounds with its section unchanged, is a deadlock; deadlock is checked before the budget and parks `plan_review_deadlock` for orchestrator triage (ADR-0020). All open decisions go to the developer in one ambiguity park. Approval requires no open decision, no open blocking gap, both stations satisfied and existing signoff gates intact. Both new blockers declare their retry policy (ADR-0002).
- **D-P5 — A Plan Reviewer MUST_FIX names its rule.** cw supplies the closed rule list in a plan-specific output schema, separate from the code review findings document. A MUST_FIX with a missing, unknown or wrong-check rule id, or without check-specific evidence, gets effective severity SHOULD_FIX. Plan Soundness, Citation findings and unmatched ticket quotes are not remapped. Missing, null and unknown values are normalized at one tested boundary.
- **D-P6 — SHOULD_FIX becomes an implementation obligation.** Both implementation harnesses receive open SHOULD_FIX plan findings, downgraded ones included. The implementation records, per id, the handling code and test or a reason none is needed. An obligation outside the file fence goes to the scope owner; scope is never widened silently.
- **D-P7 — Degraded for a confirmed-missing optional document passes.** Only with a typed NO_ISSUES verdict and a confirmed-missing optional document. A present document lacking sections, an unreadable document, RISK, mixed causes and rejected findings still block.
- **D-P8 — Codex format re-emit for named mechanical gates.** One re-emit per dispatch for an explicitly named list of mechanical format gates. It must leave assertions, scope and files unchanged, reruns every gate, and is not charged as an unproductive attempt; its tokens are still recorded.
- **D-P9 — Claude-native lane by rewrite.** Same ledger, rules and state machine through cw commands. Steps 1f.2 to 1f.4, including format and citation routes and marker behavior, are rewritten within RFC 0022 D-K1's pins, and RFC 0018 D-6's manifest and render tests still hold.
- **D-P10 — Downgrades gate only after their safety net.** P2 records effective severity without changing gating. Gating on it is enabled for both lanes together only after P4, P7 and P9 have landed and the replay shows no material obligation without verified downstream handling.
- **D-I1 — Which refusals get a repair turn.** Only a quality-gate or gate-4 refusal after scope conformance passed. Never empty diff, file fence, scope conformance or growth guard.
- **D-I2 — One bounded repair turn.** One per IMPL run. The fence is enforced in code over the whole change. Diagnostics are redacted, then truncated. Every gate reruns. Exactly one final commit, repair usage recorded as its own entry, no extra queue attempt. The repair logic is its own module, since `codex_impl/_run.py` is at the module-size ceiling.
- **D-I3 — Restore only on matching provenance.** Every preserved refusal has a versioned provenance record tied to the ref object. A ref is restored only when the record matches the attempt and the refusal was a gate failure, and the full patch is rechecked against the pre-restore baseline before commit. Legacy, stale, consumed, tampered, conflicting and other-stage refs are never restored automatically.
- **D-S1 — Inherit the developer's codex sandbox (developer decision, 2026-12-13).** cw stops passing `--sandbox`. `approval_policy=never` stays.
- **D-S2 — Removed keys fail loudly.** `reviewer_sandbox_mode` and `fix_sandbox_mode` fail configuration load with a message naming the removal, at every level they can be set.
- **D-S3 — Read-only roles are verified around the turn.** cw snapshots branch, HEAD, index and tracked and untracked non-ignored file content before the turn. A moved HEAD, a commit or a changed file is refused `read_only_role_wrote` before the result is used. Only attributable changes are restored; ambiguous ownership preserves evidence and stops without resetting. `.cw/` artifacts are verified by digest. The courier and probes are verified against their scratch directory. Allowed remote courier writes (ADR-0023) are outside the check.
- **D-R1 — Amendments to earlier RFCs.** P3, P5 and I1 amend RFC 0018 D-2's "one agent turn per stage" for PLAN and IMPL. S2 supersedes RFC 0018's assumption that only the impl turn gets a write-capable sandbox.
- **D-X1 — Failure classification is deferred.** Splitting the attempt ceiling by failure kind waits until M1 measures Epic I.
- **D-X2 — Splitting a ticket is not a convergence tool.** A1 reached the ceiling after A was split.
- **D-X3 — The code review loop is out of scope.** The full read when a review session re-enters belongs to open #4130 (a `sprint-buildout` pull-in candidate); roster narrowing in delta rounds to RFC 0022 R3's D-R2. RFC 0023 R2 pilots recovery of a single failed role only; reuse of review results after successful changes stays deferred.

## Tickets

### M0 — Freeze the sprint baseline

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** The RFC's claims need a fixed baseline captured before any change rolls out. This ticket records the 2026-12-12 14:14:30 to 2026-12-13 11:44:23 UTC window from recorded session data, separating the counts M1 will compare.
- **Scope:** D-P4, D-I2
- **Acceptance:**
  - A committed aggregate baseline reports station calls, revisions, queued dispatches, unique human replies and automated requeues per ticket, with no repository names or finding text.
  - It reports uncached input, output and cached reads per stage and per accepted plan.
  - Fields absent from historical records are reported as unknown, never zero.
  - The baseline is reproducible from recorded session data without a live dispatch.

### P1 — Plan findings ledger

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Plan Reviewer findings have no identity across rounds, so later rounds cannot build on earlier ones and the orchestrator re-adjudicates from scratch. This ticket adds the digest-backed ledger with lineage-scoped ids and the fields every later Epic I ticket reads.
- **Scope:** D-P1, D-P2
- **Acceptance:**
  - Each Plan Reviewer finding is recorded with an id unique across stations and dispatches, scoped to ticket, base and plan lineage.
  - Each record carries kind, original and effective severity, rule id, rule-list version, section hash, evidence, status and dispute count.
  - cw records the ledger's digest and refuses a ledger whose content does not match it.
  - Duplicate, missing, unknown and stale status transitions are rejected.
  - Tests cover cold start, crash and resume, a changed draft and a stale approval.

### P2 — Plan Reviewer rule classifier, record-only

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Most terminal MUST_FIX findings in the sprint named no reject rule, and the reviewer applied a stricter bar than its specification. This ticket adds a plan-specific output schema with a closed rule list and computes effective severity, without changing gating yet.
- **Scope:** D-P5, D-P10
- **Acceptance:**
  - Plan Reviewer stations use a plan-specific output schema; the code review findings document and its parser are unchanged.
  - The rule list is derived from the Check reject bullets and pinned by a test against the repository's `plan-reviewer.md`.
  - A missing, null, unknown or wrong-check rule id, or a rule id without check-specific evidence, yields effective severity SHOULD_FIX at one tested normalization boundary.
  - Plan Soundness findings, Citation findings and unmatched ticket quotes are never remapped.
  - Gating still uses original severity, and a friction line records each would-be downgrade.
  - Tests cover a real architecture violation, an unmatched quote, a wrong-role id, a valid id from the wrong check and a correctly mapped rejection.
  - The loaded specification's content hash is recorded with each station result.

### P5 — Codex format re-emit for mechanical gates

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Ticket A lost two attempts and ticket E one to a missing `**Scope tier:**` line. This ticket adds one re-emit turn for an explicitly named list of mechanical format gates, distinct from content errors.
- **Scope:** D-P8, D-R1
- **Acceptance:**
  - The re-emit applies only to a named list of mechanical gates; a missing file, a tier disagreement and a missing substantive section are not on it.
  - The re-emitted plan keeps every assertion, the scope and the file list unchanged, and every gate reruns after it.
  - At most one re-emit per dispatch, across all revisions.
  - The re-emit is not charged as an unproductive attempt and its tokens are recorded.

### I1 — One repair turn after a gate refusal, with provenance

- **Epic:** II
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Ticket B's IMPL turn was discarded for four lint diagnostics after 2.1M tokens, and preserved refs carry too little to restore safely. This ticket runs one fenced repair turn before preserve-and-reset and gives every preserved refusal a provenance record.
- **Scope:** D-I1, D-I2, D-I3, D-R1
- **Acceptance:**
  - A quality-gate or gate-4 refusal after scope conformance passed runs one repair turn on the existing tree.
  - The file fence is enforced in code over the whole change, including new files and pre-staged edits, and missing-manifest and adopted-repair behavior is defined and tested.
  - Diagnostics are redacted before truncation.
  - Every gate reruns, the run makes exactly one final commit, repair usage is its own stage entry, and no extra queue attempt is charged.
  - Empty-diff, fence, scope and growth-guard refusals never run a repair turn.
  - Every preserved refusal writes a versioned provenance record tied to the ref object with repository, ticket, stage, source HEAD, base, plan digest, manifest, specific refusal and redacted diagnostics.
  - The repair logic lives in its own module.

### S1 — Verify read-only roles around their turn

- **Epic:** III
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Once cw stops imposing `read-only`, a role meant not to change the checkout must be verified, without a reset that could lose someone else's work. This ticket snapshots before the turn, refuses any change after it, and restores only what the turn can be shown to own.
- **Scope:** D-S3
- **Acceptance:**
  - PLAN, plan stations, code reviewers, FINALIZE, the tracker courier and capability probes are covered, and the inventory of such paths is pinned by a test.
  - Before the turn cw records branch, HEAD, index and tracked and untracked non-ignored file content.
  - A moved HEAD, a new commit or a changed file is refused `read_only_role_wrote` before the result is trusted, stamped or published.
  - Only changes attributable to the turn are restored; a pre-dirty tree or a concurrent change to the same paths preserves evidence and stops without resetting.
  - `.cw/` artifacts are verified by digest, and gitignored caches are not a change.
  - Tests cover a commit with clean status, edits to an already dirty file, a concurrent change, a failed pin or audit, and a failed turn.

### P6 — Degraded soundness on a confirmed-missing optional document passes

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** P1
- **Context:** Ticket C blocked twice on a Plan Soundness `degraded` result with verdict NO_ISSUES caused only by a missing `ARCHITECTURE.md`. Station status has no typed verdict today. This ticket adds one and lets that single case pass.
- **Scope:** D-P7
- **Acceptance:**
  - Plan Soundness results carry a typed verdict.
  - A `degraded` result passes with a friction line only with a NO_ISSUES verdict, no findings, no rejected findings, and a confirmed-missing document from one named constant.
  - Tests cover an absent document, a present document missing sections, an unreadable document, RISK, mixed causes and rejected findings, all but the first still blocking.

### P9 — Offline replay of the rule bar

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** P2
- **Context:** The bar must be checked against real findings before it gates anything. This ticket replays the sprint's Plan Reviewer findings through P2's classifier from frozen inputs, in two strata, and reports what would change.
- **Scope:** D-P5, D-P10
- **Acceptance:**
  - Inputs are frozen: rule-list version, the 89 terminal findings as one stratum, all earlier-pass findings as a second, each paired with its plan version where available.
  - Rule-id assignments are recorded once, so the replay is deterministic without a model call; a model assigning ids is a separate, labelled experiment.
  - The report scores real matches, spurious matches, unknowns, would-be downgrades and obligation coverage.
  - Fixtures include an unchanged section, a newly introduced defect, a resolved defect, and the three named cases (media-type grammar, warm index after eviction, stranded lease after failed admission).
  - Untraceable or unshipped outcomes are reported unknown, and any material obligation with no verified downstream handling is flagged.
  - Only aggregate results and case labels are committed; finding text and session diagnostics stay private.

### I2 — Restore preserved edits on matching provenance

- **Epic:** II
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** I1
- **Context:** Preserved refused edits are never reused automatically. This ticket restores one on the next IMPL attempt only when its I1 provenance record matches.
- **Scope:** D-I3
- **Acceptance:**
  - An attempt restores the latest preserved ref only when its provenance record matches the attempt and the refusal was a gate failure.
  - Legacy, stale, consumed, tampered, conflicting and other-stage refs are never restored, and unknown historical refs stay available for inspection.
  - The full patch is rechecked against the pre-restore baseline before commit.
  - Tests cover an unchanged base with a moved branch HEAD, an out-of-scope repair, a newer non-gate refusal, a partial restore failure, and restored edits that already pass every gate.

### S2 — Stop passing `--sandbox` to codex

- **Epic:** III
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** cw chooses a codex sandbox mode for every launch, overriding the developer's codex configuration. This ticket makes the exec-policy seam emit only `approval_policy=never` and removes the sandbox settings everywhere they are read.
- **Scope:** D-S1, D-S2, D-R1
- **Acceptance:**
  - No codex argv cw builds carries `--sandbox`, and every one carries `approval_policy=never`; the PLAN, IMPL and FINALIZE argv validators and the probes are updated and tested per exec path.
  - `SandboxMode`, `reviewer_sandbox_mode`, `fix_sandbox_mode` and the capability typing that names them are removed.
  - A configuration setting a removed key fails to load with a message naming the removal, at every supported level.
  - The doctor checks, prompt text, and the automatic degraded-role exemptions in `codex_review/_verdict/_health.py` no longer assume a read-only reviewer.
  - A test runs a worker gate and then the host gate on the same checkout and both pass without operator action.
  - `config/CONFIG_REFERENCE.md` and `ARCHITECTURE.md` describe the inherited sandbox.

### P3 — Review rounds on a delta basis, with deadlock

- **Epic:** I
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** P1, P2
- **Context:** `revision_cycle` gives one revision and then blocks, so persisting findings go to the orchestrator. This ticket runs the ledger-driven state machine: delta rounds, disputes, deadlock before budget, and the new approval condition.
- **Scope:** D-P3, D-P4, D-R1
- **Acceptance:**
  - A dispatch runs one initial pass and up to three revisions.
  - cw persists the previous reviewed text or its section hashes and order, and later rounds send the whole plan, the ledger and the changed sections.
  - Every open id gets exactly one status per round; a new finding outside a changed section without a cited cause is recorded at effective severity SHOULD_FIX.
  - A dispute held twice, or a finding open two consecutive rounds with its section unchanged, parks `plan_review_deadlock` for orchestrator triage with both sides posted, before the budget is checked.
  - Approval requires no open decision, no open blocking gap, both stations satisfied and existing signoff gates intact, and the approved-draft fast paths cannot bypass pending ledger state.
  - Both new blockers declare their retry policy under ADR-0002.
  - Tests cover moved and deleted headings, ids closed separately, a causally justified reopening, a reopening without cause, the same dispute across dispatches, deadlock before the cap, success in round three and unresolved at the cap.

### P7 — Implementation obligations on both harnesses

- **Epic:** I
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** P1, P2
- **Context:** A downgraded finding is safe only if it reaches the implementation and its tests; ticket D shows one that mattered. This ticket hands open SHOULD_FIX plan findings to both implementation harnesses and records how each was handled.
- **Scope:** D-P6
- **Acceptance:**
  - Codex IMPL and the claude-native impl stage both receive open SHOULD_FIX plan findings, downgraded ones included, with their ids; resolved findings are left out.
  - The implementation records, per id, the handling code and test or a reason none is needed.
  - An obligation outside the file fence is routed to the scope owner and never widens scope silently.
  - Code review receives the obligation list through its existing inputs.
  - Transfer is tested through a resumed plan, a recovered plan, a fresh checkout and both mixed-harness directions.

### P4 — Decisions park for the developer

- **Epic:** I
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** P3
- **Context:** Only product and scope questions should reach the developer, and they should arrive together. This ticket routes all open decisions in a round into one ambiguity park and resumes only against attributable answers.
- **Scope:** D-P2, D-P4
- **Acceptance:**
  - All open `decision` findings in a round, whatever their severity, go into one ambiguity park while open gaps are retained.
  - The stage resumes only against answers attributable to those decisions, through the existing settlement and resume code.
  - Ambiguity item numbering stays separate from finding ids.
  - Tests cover a mixed round, a decision-only round, a changed answer and an unanswered park.

### P10 — Activate the rule bar

- **Epic:** I
- **Wave:** 4
- **Sprint:** 3
- **Depends on:** P4, P7, P9
- **Context:** P2 records downgrades without acting on them. This ticket makes effective severity gate planning on both lanes together, once decisions, obligations and the replay are in place.
- **Scope:** D-P10
- **Acceptance:**
  - Effective severity gates planning on the codex and claude-native lanes in the same release.
  - Activation is refused while the P9 report flags any material obligation without verified downstream handling.
  - The friction line for each downgrade is kept after activation.

### P8 — Claude-native plan lane on the same ledger and state machine

- **Epic:** I
- **Wave:** 4
- **Sprint:** 3
- **Depends on:** P3, P4, P7
- **Context:** The claude-native lane has the same one-revision shape and full re-review rule. This ticket gives it the ledger, rules and state machine through cw commands and rewrites Steps 1f.2 to 1f.4.
- **Scope:** D-P9, D-P3, D-P4, D-P5
- **Acceptance:**
  - cw commands record station findings into the ledger and render the next round's reviewer input; the stage contract stays rendered from one source.
  - Steps 1f.2 to 1f.4, including format and citation routes and marker behavior, are replaced by the ledger procedure.
  - Stage documents stay within RFC 0022 D-K1's pins, and RFC 0018 D-6's manifest and render tests pass.
  - `agents/plan-reviewer.md` requires a rule id and check-specific evidence on every MUST_FIX.
  - The claude-native lane passes the same failure fixtures as the codex lane.

### M1 — Measure after

- **Epic:** none
- **Wave:** 5
- **Sprint:** 3
- **Depends on:** M0, P8, P10, I2, S2
- **Context:** The RFC's effect needs the same measurement as M0's baseline. This ticket adds the new counts to the usage report and compares against the baseline.
- **Scope:** D-P4, D-I2
- **Acceptance:**
  - The usage report prints plan rounds, revisions, deadlock and decision parks, MUST_FIX by rule id and kind, would-be and applied downgrades, and IMPL repair turns with their outcome.
  - It separates station calls, queued dispatches, unique human replies and automated requeues, labelling requeues and resolutions as proxies.
  - It compares uncached input, output and cached reads per accepted plan, and downstream regressions, against M0.

## References

- `src/cw/codex_plan/_revise.py:15` — one revision per binding Plan Reviewer batch; `:291` `revision_cycle`; `:236` `blocking_findings_exit`.
- `src/cw/codex_plan/_stations.py:79` — `STATION_OUTPUT_INSTRUCTIONS`; `:96` `StationBlock`; `:183` the severity test both stations share; `:11` the `degraded` blocking rule.
- `src/cw/codex_review/_roles.py:535` — the shared reviewer findings schema P2 must not change; its parser is `src/cw/codex_review/_context/_prompt_render.py:403`.
- `src/cw/codex_plan/_settle.py` and `src/cw/codex_plan/_resume.py` — settlement, round bookkeeping and approved-draft fast paths P3 and P4 integrate with.
- `src/cw/codex_plan/_exits.py:83` — gate failures return the first failure only.
- `src/cw/stage_verification/plan_gates.py:92` — the `scope_tier_line` gate.
- `src/cw/codex_review/_context/_agent_spec.py:103` — agent specs resolve repo-first, then global.
- `.claude/commands/auto-dev-plan.md:35` — "run BOTH stations again"; `:502` `Decided:` labels; `:515` the `Format-Only` reviewer category.
- `.claude/agents/plan-reviewer.md:47` — Check 1 reject bullets; `:127` mechanical quote verdicts; `:206` False-Positive Discipline.
- `src/cw/codex_impl/_run.py:263` — `blocked` with preserve-and-reset; `:228` repair rows; `:464` file fence and repair manifest.
- `src/cw/codex_fix_loop/cycle_restore.py:9` — preserve-and-reset resets to current HEAD; `:124` and `:179` the pin and audit event.
- `src/cw/codex_fix_loop/gates.py:581` — diagnostic redaction.
- `src/cw/codex_review/_const.py:90` — `_exec_policy_argv`, the single sandbox and approval seam.
- `src/cw/codex_finalize/_argv.py:6` — FINALIZE fixed at `read-only`.
- `src/cw/models/enums/codex.py:54` — `SandboxMode` and the `danger-full-access` exclusion.
- `src/cw/models/orchestrator_config/stage.py:89` — `reviewer_sandbox_mode` and `fix_sandbox_mode`.
- `src/cw/models/capabilities.py:83` — empty `sandbox_modes` means the harness manages its own sandbox; `:97` the field's type.
- `src/cw/codex_review/_verdict/_health.py:25` — degraded-role exemptions that assume a read-only reviewer.
- `src/cw/native_daemon.py:77` — `resolve_permission_mode`: claude-native workers default to `--permission-mode auto`.
- `src/cw/codex_fix_loop/review_pass.py:281` — `_review_cycle_zero`, the full re-entry read #4130 covers.
- `src/cw/models/client.py:520` — `convergence` defaults to `blocking`.
- `src/cw/claim_evidence.py:1` — the attempt-ceiling progress classification D-X1 leaves unchanged.

## Handoff Brief

**Authored:** 2026-12-13 at df758d77b
**Exit:** 1 sprint block

### Decisions

See `## Resolved decisions`. D-P3 and D-S1 are the developer's own calls (2026-12-13); the rest are technical calls reversible at ticket-hardening. The draft was verified by an independent Codex session against df758d77b before filing; its blocking findings (reset safety, rule scope, terminal-state conflicts, activation order, restore provenance) are folded in.

### Rejected approaches

- **One revision, orchestrator answers in-turn through RFC 0021** — keeps the orchestrator adjudicating technical findings; RFC 0021's ask path is unavailable at this revision.
- **Guidance-only convergence** — nothing makes a later round build on an earlier one, and the reviewer already applied a stricter bar than its written one.
- **Ledger and delta basis without a rule bar** — the sprint's findings never repeated verbatim and recurred in new forms, so the ledger alone would not have converged A1 or A2.
- **Enabling downgrades as soon as the classifier lands** — a downgraded finding that mattered (ticket D) would be lost before obligations reach implementation.
- **One rule list for both stations** — Plan Soundness architecture violations have no Plan Reviewer rule and must keep blocking.
- **Blanket reset of a read-only role's changes** — loses someone else's staged work and misses a role that commits.
- **Full read every round, or a final full confirmation read** — implementation gets its own full code review.
- **Earlier or delegated ticket splitting** — A1 reached the ceiling after A was split.
- **cw execution profiles, configurable cw sandbox modes, or inheritance for write roles only** — a cw policy layer over the developer's own tool settings, which the developer rejected.

### Evidence

See `## References`. Sprint figures come from cw `SessionUsage` and `last_result` records for the frozen window; plan outcome counts and finding categories were recounted independently, and an observer session cross-checked every figure and anchor.

### Do not re-adjudicate

- **Cut from scope:** attempt-ceiling failure classification (D-X1); ticket splitting (D-X2); the code review loop (D-X3).
- **Deferred:** failure classification → revisit if planning still reaches the attempt ceiling after M1, by the developer. Review reuse after successful changes → #4130 and later RFC 0023 work.
- **Exit choice:** sprint block, because the design spans three epics in the existing RFC series.

### Orchestrator brief

- **Drives:** `sprint-buildout` on this RFC, then dispatch of wave 0 (M0, P1, P2, P5, I1, S1).
- **Gates:** the `sprint-buildout` Approve/Abort gate; the docs PR merge is the developer's. P10 activation is refused while P9 flags an unhandled material obligation.
- **Terminal state:** milestone, epics and tickets filed and linked; wave 0 queued.

## Issues

Issues: epics #4241 (I), #4242 (II), #4243 (III); tickets M0 #4244, P1 #4245, P2 #4246, P5 #4247, I1 #4248, S1 #4249, P6 #4250, P9 #4251, I2 #4252, S2 #4253, P3 #4254, P7 #4255, P4 #4256, P10 #4257, P8 #4258, M1 #4259.

Milestone: https://github.com/mattwwarren/claude-workspace/milestone/29

Pulled in: #3921 and #4174 (split the codex IMPL and FINALIZE run modules; land before I1), #3920 (gate 2 reads the plan after the write turn; with I1's fence), #4166 (resume from the preserved refused turn; closes with I2), #3956 (codex IMPL blocks on repos needing network; resolved by S2), #4118 (no-network prompt Bindings block; sequence with S2), #4071 (Test Reviewer degraded every round; with S2's degraded-role exemptions), #4171 (usage-limit failure parks as `codex_error` and charges an attempt; with I1), #4043 (redact before truncating; with I1's diagnostics).

Cross-link only: #4130 (re-entered review loop cycle 0 as a delta read; D-X3).
