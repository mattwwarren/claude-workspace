# Headless `/auto-dev` Contract

Reference for the structured output and behavioral contract that the `/auto-dev` skill emits when invoked with `--headless`. `cw` is the primary consumer; this document is the cross-repo source of truth so the producer (skill) and consumer (orchestrator) stay aligned.

| Concern | Repo | Path |
|---|---|---|
| Producer (skill) | `mattwwarren/global-claude` | `commands/auto-dev.md` |
| Consumer (orchestrator) | `mattwwarren/claude-workspace` | issues #56–#59 (P1.A–D arc) |
| This spec | `mattwwarren/claude-workspace` | `docs/headless-contract.md` |

When the skill changes, this doc and the cw parser follow. When this doc changes, the skill MUST already match — don't spec aspirational fields. The `commands/auto-dev.md` source is canonical for behavior; this doc reformulates it for parser implementers.

---

## 1. Mode Activation

Pass `--headless` anywhere in the argument list:

```
/auto-dev GEN-1234 --headless
/auto-dev --cycle current --scope-limit small --headless
```

Headless mode replaces every interactive `AskUserQuestion` call with the deterministic action defined in §2. It is independent of the input forms (Linear ID, filters, free text), but **batch mode + `--headless` is undefined behavior** — the consumer MUST NOT combine batch filters with `--headless` until that gap is specified.

**Out of scope in headless mode:**
- Batch mode (multi-ticket selection)
- PR Hygiene Sweep (Steps H1, H2)
- Stage 5b feedback fix agent
- `--resume` / restart flag (tracked separately; see §7)

---

## 2. Gate-Collapse Table

<!-- Canonical #2625 marker: arm-automerge blocked by the auto-mode permission classifier -->

All interactive gates in the pipeline collapse to one of: AUTO-SKIP, AUTO-CONTINUE, AUTO-CREATE, AUTO-APPROVE, or EXIT with a status code.

| Stage / gate | Headless behavior |
|---|---|
| S1 plan, plan in Linear | AUTO-SKIP |
| S1 plan, no Linear plan, small | Generate → AUTO-APPROVE |
| S1 plan, no Linear plan, large | Generate → EXIT `plan_pending_approval` (post to Linear, no branch) |
| S1 spec review, MUST_FIX persists after 1 revision | EXIT `blocked` with `blocker.reason: "plan_unreviewable"` |
| S1 soundness review, MUST_FIX, headless or persists after 1 revision | EXIT `blocked` with `blocker.reason: "plan_unsound"` |
| S1 ambiguity/premise scan, 2 consecutive rounds without converging | EXIT `blocked` with `blocker.reason: "ambiguity_scan_unconverged"` |
| S1 pre-branch stub check, unresolved `## Deferred Premises` entry | EXIT `blocked` with `blocker.reason: "deferred_stub_unresolved"` |
| S1 tier re-verification (Step 1g.0), stamped tier stale vs. current classification | EXIT `blocked` with `blocker.reason: "scope_tier_stale"` |
| S1 scope-limit hit | EXIT `scope_exceeded` |
| S1 forbidden-area hit | EXIT `forbidden_area` |
| S2 impl checkpoint (any scope) | AUTO-CONTINUE — never gate |
| S2 BLOCK or 2x failure | EXIT `blocked` with `blocker.reason: "impl_failed"` |
| S2.5 files outside plan, within threshold | Append `"impl_scope_growth: <files>"` to `friction_highlights`; continue |
| S2.5 files outside plan, threshold exceeded (`check_plan_scope_conformance.py` exit 1 **with a valid JSON verdict**) | EXIT `blocked` with `blocker.reason: "plan_scope_drift"`, `blocker.details` enumerating the unplanned paths (routes to BLOCKED_ON_USER; not finalize). Do NOT spawn reviewers |
| S2.5 scope-conformance script exit 1 **without** a valid JSON verdict (tooling failure, not drift) | EXIT `blocked` with `blocker.reason: "impl_failed"`, `blocker.details` explains the script exited 1 without producing a valid verdict. Do NOT spawn reviewers |
| S2.5 scope-conformance script exit 2 (plan has no parseable `## Files Modified`) | Append `"impl_scope_conformance_unparsed: <stderr>"` to `friction_highlights`; continue (fail-open) |
| S2.5 or S3b gate not run (headless): a gate job or push job was not run (`auto-dev.md` Worker Execution Discipline rule 8) and no gate failed | EXIT `blocked` with `blocker.reason: "gate_not_run"`, `retry_eligible: false`, `pr: null`. Step 2.5: `stage_reached` and `blocker.stage` `"stage2_impl"`, `details` beginning `Step 2.5 gate not run: `. Step 3b: `stage_reached` and `blocker.stage` `"stage3_review"`, `details` beginning `Step 3b fix gate not run: `, no fix cycle consumed. Not regress-eligible, charges no attempt. |
| S3 review (any scope) | Always run reviewers |
| S3 MUST_FIX (any scope) | Run fix loop; expected 2 cycles, hard-cap at 5 |
| S3 review clean / SHOULD_FIX, small | AUTO-CONTINUE → S4 |
| S3 review clean / SHOULD_FIX, large | EXIT `review_pending_approval` (post-fix-loop diff, branch pushed, no PR) |
| S3 MUST_FIX persists after 5 cycles | EXIT `blocked` with `blocker.reason: "review_blocked"` |
| S3 clean-mode review (`review.convergence: clean`) stops on `no_progress` or `oscillation` | EXIT `blocked` with `blocker.reason: "review_not_converging"`, `retry_eligible: false` (posts the convergence history comment then `cw signal-park`; routes to BLOCKED_ON_USER; release per stop in the `blocker.reason` table below, #2787) |
| S3 clean-mode confirmation round cannot run because its backend is down (`cw review confirm` exit 3) | EXIT `blocked` with `blocker.reason: "confirm_backend_unavailable"`, `retry_eligible: true` (uncharged `awaiting_operator_availability` park; posts no comment, #2787). A content-level confirm failure on a healthy backend (a prompt-size rejection, `input_too_large` or `file_too_large`, included), a confirm session that could not read the ticket (`plan_missing_context`), an interrupted or stale confirmation job and a refused `record-round` are `agent_block` instead |
| S3 non-deferrable plan-deviation finding survives fix loop or judged beyond its scope | EXIT `blocked` with `blocker.reason: "plan_deviation"` (routes to BLOCKED_ON_USER; not finalize; also posts the blocking findings that caused the exit as a tracker comment, #1817) |
| S3 accepted MUST_FIX finding whose remedy is outside the diff (`no_diff_anchor`) | EXIT `blocked` with `blocker.reason: "review_operator_actionable"` (routes to BLOCKED_ON_USER; not finalize; posts the operator checklist as a tracker comment, #1817; the orchestrator executes the checklist, ADR-0020) |
| S3 fix-loop cycle 3+ OR scope growth at any cycle | Append to `friction_highlights`, set `health.fix_loop_escalated: true`, continue |
| S4d `cw review debt file` exits 1 (deferrals still unticketed after the one re-file), or S3 `cw review debt record` exits 1 (MCP ID report failed verification) | EXIT `blocked` with `blocker.reason: "review_debt_unfiled"`, `retry_eligible: true` (`blocker.stage: "stage4_review_debt"` for the finalize gate, which runs before this run arms auto-merge; a PR an earlier run already armed stays armed; a plain charged park, #3041) |
| S4c `/prep-pr` BLOCK whose details are review findings (`gate:` begins `Step 8 ship-it` or equals `Step 7 max review cycles`, `details:` carries `MUST_FIX`, not claimed by the unavailability, denied-arm or base-branch-state classifiers) | EXIT `blocked` with `blocker.reason: "agent_block"` (also posts the blocking findings as a tracker comment under `## Blocking Review Findings` / `### Finalize ship-it gate findings`, redacted and never truncated, then `cw signal-park`; still Sub-rule 5a regress-eligible, and on `github-issues` the regressed IMPL run receives the comment as evidence; on a non-GitHub tracker the carve-out delivers it only when the comment's `author_id` is in `bindings.tickets.operator_ids` and otherwise withholds (`identity_unresolved`), so the findings stay in the tracker comment and are not passed to the regressed IMPL run, #2794) |
| S4c create-path gate not run (headless): a gate job or push job was not run (`auto-dev.md` Worker Execution Discipline rule 8: `CW_GATE_JOB_NOT_RUN`, three errored calls in a row for one gate, or, on a host without the job runner, a gate call cut off at its tool `timeout`) for a `/prep-pr` Step 7 quality gate, a Step 8 project ship-it pre-PR gate, the `/prep-pr` Step 1 or ship-it Step 2 push with `origin/<branch>` still behind, or the Step 4c.1b gates or pushes, and that is what stopped the run before a PR existed, no gate ran to completion and failed, however `/prep-pr` reported it (such a run is claimed here, not by the findings row, even when its `gate:` begins `Step 8 ship-it` and its output quotes `MUST_FIX`), not claimed by the unavailability classifier and not deferred to the denied-arm check, and the filtered worktree is clean | EXIT `blocked` with `blocker.reason: "gate_not_run"`, `pr: null` and no `pr_info`; `stage_reached` and `blocker.stage` are `"stage4b_pr_create"`; no verify gate, no `gh pr merge`; not regress-eligible (parks BLOCKED_ON_USER at FINALIZE, no `pr_url`, no attempt charged, released only by the operator's requeue). A dirty worktree falls back to `agent_block`. Defined in `auto-dev-finalize.md` Step 4c "Create-path gate-not-run classifier" (#3380, #4267). |
| S4c.1b pre-spawn quality gate (headless create path, #4064, before the S4c spawn): a gate fails (after one autofix retry, only where `detect-gates` prints an autofix) or dirties the worktree | EXIT `blocked` with `blocker.reason: "agent_block"`, `pr: null`; `/prep-pr` is not spawned, so its fix loop does not run; Sub-rule 5a regress-eligible; the Base-branch-state classifier (#2320) runs first. Defined in `auto-dev-finalize.md` Step 4c.1b. |
| S4c.1b pre-spawn git refresh (headless create path, before the S4c spawn): the merge from the git-refresh fence conflicts | EXIT `blocked` with `blocker.reason: "agent_block"`, `stage_reached` and `blocker.stage` `"stage4b_pr_create"`, `pr: null`, `details: "Step 4c.1b: HEADLESS BLOCK — merge conflict: <files>"`; `/prep-pr` is not spawned. Defined in `auto-dev-finalize.md` Step 4c.1b. |
| Any other agent BLOCK (Plan / prep-pr / etc.) | EXIT `blocked` with `blocker.reason: "agent_block"` |
| `/prep-pr` Step-7 "Ship anyway" interactive gate | EXIT `blocked` with `blocker.reason: "agent_block"` (collapses under the "Any other agent BLOCK" row above — the `--headless` flag must reach `/prep-pr` for it to fire; see `auto-dev-finalize.md` Step 4c) |
| Project `ship-it.md` interactive steps (e.g. tag-confirmation prompts) | EXIT `blocked` with `blocker.reason: "agent_block"` (collapses under the "Any other agent BLOCK" row above — never silently skipped) |
| S4a merge gate (small only — large already exited) | EXIT `merge_gate_blocked` if prior pipeline PR open |
| S4b PR creation, small | AUTO-CREATE with auto-merge |
| S4c/S4d post-arm auto-merge verification (#1140) | arm is the bounded-retry `prep_pr_finalize.py arm-automerge` (4 attempts, read-back of `autoMergeRequest`); both Step 4c's main-session re-verification (after one headless re-arm) and Step 4d's reuse-path "Enable auto-merge" sub-step re-verify via `prep_pr_finalize.py verify --require-automerge` and EXIT `blocked` with `blocker.reason: "automerge_not_armed"` on failure; `blocker.details` carries gh's stderr (#3861: after a persistent refusal on a PR GitHub reports CONFLICTING or DIRTY, the text begins `pr_conflicting:`, names the base and the `mergeable` / `mergeStateStatus` values, calls the conflict the likely cause, and keeps gh's stderr). `arm-automerge` exit 3 means `pr.auto_merge: false` in the worktree, the main checkout or the PR's base branch, and no `gh pr merge` call was made; its skipped result is exactly `status: "skipped"`, `pr_number: <n>`, `attempts: 0`, `max_attempts: <max>`, `pr_state: ""`, `gh_exit_code: null`, `gh_stderr: ""`, and callers treat it as leave-open (no BLOCK, no `automerge_not_armed`). `arm-automerge` requires `--head-sha <40-hex>` (ship-it Step 4: `git rev-parse HEAD`; Step 4c: the verify JSON `head_sha`; Step 4d: `git rev-parse HEAD` in the worktree) and passes it as `gh pr merge --match-head-commit`, tying the arm to the verified SHA at arm time (closing the verify-to-arm window); a mismatch is an exit-1 failure whose `gh_stderr` becomes `blocker.details`, never a skip, and the pin applies only to arms the call issues, not to an already-armed PR. Exit 2 can also mean an existing `.claude/project-config.yaml` whose `pr.auto_merge` cannot be determined (fail closed, #2581): no `gh pr merge` call, no JSON, stderr names the reason. A classifier-denied arm (the `arm-automerge` Bash call denied by the auto-mode permission classifier, so it has no exit status and `arm_automerge()` never ran, #2625) is variant (d) of the same `automerge_not_armed` sentinel, marker `arm-automerge blocked by the auto-mode permission classifier`, not `tool_denied`; it is not retried and not worked around. |
| S4c.6 reuse-path quality gate (headless, open-PR reuse path only, before S4d): a detected gate fails or dirties the worktree | EXIT `blocked` with `blocker.reason: "agent_block"` and `pr_info` set (no arm, no draft flip); Sub-rule 5a regress-eligible; the Base-branch-state classifier (#2320) runs first. |
| S4c.6 reuse-path quality gate not run (headless, open-PR reuse path only): a gate job printed `CW_GATE_JOB_NOT_RUN`, three calls for one gate errored in a row, or, on a host without the job runner, a gate call was cut off at its tool `timeout`, and the worktree is clean | EXIT `blocked` with `blocker.reason: "gate_not_run"` and `pr_info` set (`auto_merge: false`); no arm, no disarm, no `gh pr merge` (auto-merge left as found); stop at the first gate not run; not regress-eligible (parks BLOCKED_ON_USER at FINALIZE, `pr_url` stamped, no attempt charged). Defined in `auto-dev-finalize.md` Step 4c.6 "Gate job wait (no time limit)" (#4267). |
| S4c.6 reuse-path CI-evidence park (headless; the base branch's `quality_gates.ci_evidence` maps a gate): `ci-reuse-plan` returns a non-null `park` (a mapped check is red at the PR head, or the base branch declares `ci_evidence` but PyYAML is unavailable), or the Step 4d item 2c wait ends with a mapped check still pending or missing and not proven required on the base branch, or no arm can happen, or the Step 4c create-path check finds a corrupt or unevaluated `ci-hold`, or `ci-hold status` / `ci-hold release` fails | EXIT `blocked` with `blocker.reason: "awaiting_ci_evidence"` and `pr_info` set (`auto_merge: false`); no arm, no gate run locally; not regress-eligible (parks BLOCKED_ON_USER at FINALIZE, `pr_url` stamped, no attempt charged). The flavor is the `blocker.details` prefix. Defined in `auto-dev-finalize.md` Step 4c create-path check, Step 4c.6 and Step 4d item 2c (#3618, #4539). |
| S5 CI wait | AUTO-SKIP — return immediately after auto-merge enabled. CI watching = orchestrator concern |
| Trailing /schedule asks | suppress |

**Philosophy:** nothing reaches a human until the machine has done all deterministic cleanup it can. Two approval gates remain — both large-scope only:
- Plan approval (before work) → `plan_pending_approval`
- Review approval (after work) → `review_pending_approval`

By default the cw gate recipes (`auto_adopt_clean_plan` / `auto_approve_clean_review`, on by default; see `config/CONFIG_REFERENCE.md` "Gate Recipe Enablement") clear a clean size-only Large gate with no review (the recipes release any park whose sentinel reports `forbidden_touched: false`, a pre-v4 size-only Large; since v4 a Claude-native Large park means a forbidden area was touched; see `.claude/commands/auto-dev.md`, "Scope Tier Evolution"). A gate they decline — a forbidden area touched, degraded health, or recipes disabled — is adjudicated by the orchestrator against the ticket's sources of truth (ADR-0020); only a genuine product/scope fork reaches a human, and so do gates the human opted into: `signoff: operator`, a finalize force-hold, and `scope_hint: large` (the operator's own "gate this ticket" flag, which the gate recipes never release and the orchestrator never approves — it notifies the human).

Everything else runs to completion or exits with a structured error.

---

## 3. Structured Output

After all pipeline logic completes, the skill emits a sentinel-delimited JSON block as the **final lines of stdout**. Narrative friction reports remain above (still useful for transcript review / post-mortem); this block is the parsing contract.

### 3.1 Sentinels

```
<<<AUTO_DEV_RESULT
{ ... }
AUTO_DEV_RESULT>>>
```

Parsers should locate the LAST occurrence of `<<<AUTO_DEV_RESULT\n` in stdout and read JSON until the matching `\nAUTO_DEV_RESULT>>>` line. Anything between is valid JSON. Anything outside is narrative.

The skill emits **exactly one** sentinel block per invocation. If the parser finds multiple complete blocks in one invocation's stdout, treat it as a skill bug per §6 (6). The "LAST occurrence" rule is purely defensive — for the case where narrative text above the block happens to contain the literal sentinel string.

**Interactive mode:** this block is NOT emitted. Absence of sentinels in stdout is itself a signal that the run was not headless (or the skill failed before reaching the emit step — see §6).

**Producer push (#2382).** A Claude-backed worker records the payload on its session with `cw result emit -` immediately before framing it (the *Sentinel emit rule* in `.claude/commands/auto-dev.md`). That write is the authoritative copy: the Stop hook takes an emitted result over the transcript frame (#536), so the bytes cw routes on are the bytes cw validated, not a re-typed copy in prose. `cw result emit` validates strictly — none of the §6 parse-boundary coercions apply — and exits 1 with `field.path: message` lines on a malformed payload, which the worker fixes and re-emits. It also exits 1, recording nothing, on a `stage_complete` at `stage2_impl` whose HEAD conflicts with the session's base branch, naming the conflicted files (#4145); a probe that cannot run is logged and the emit proceeds. A non-null `plan_draft_fingerprint` is treated as a claim only; the recorded digest is recomputed by cw from `.cw/plan-draft.md` (§3.3). The framed block in stdout is still required: it is the display copy, the transcript's forensic record, and the parse path (§6) whenever nothing was recorded — a worker whose `cw` predates `result emit`, a denied call, or an opencode worker (no `cw-context.json`, so no session to push onto).

### 3.2 Schema

```json
{
  "schema_version": 9,
  "ticket_id": "GEN-1234",
  "status": "shipped",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "small",
    "files": 3,
    "lines_estimate": 42,
    "lines_actual": 47,
    "forbidden_touched": false
  },
  "plan_source": "linear_existing",
  "branch": "dev/gen-1234-fix-login",
  "worktree_path": "/home/matthew/.cw/wt/abc/auto-dev-1234",
  "fork_point_sha": "abc1234",
  "commits": ["sha1", "sha2"],
  "pr": {
    "number": 42,
    "url": "https://github.com/.../pull/42",
    "auto_merge": true,
    "base": "main"
  },
  "review": {
    "must_fix_initial": 0,
    "should_fix": 1,
    "fix_cycles_used": 0,
    "agents_run": 2
  },
  "health": {
    "lowest_agent_confidence": "MEDIUM",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "friction_highlights": [],
  "blocker": null,
  "next_actions": ["wait_for_ci"],
  "posted_comment_ids": [],
  "post_failure_reason": null,
  "plan_draft_fingerprint": null
}
```

### 3.3 Field Notes

| Field | Type | Notes |
|---|---|---|
| `schema_version` | int | Currently `9` (legacy `1` through `8` accepted during the rollout window), which is what the §3.2 example above shows — this page states one current version and nothing else. A real producer may still stamp a lower one: the §8 rollout exceptions let it keep its pre-existing version while emitting v5-v9 fields, so consumers must accept that shape too. Bump rules and full history in §8. |
| `ticket_id` | string | Linear ID, or synthetic for free-text invocations. |
| `status` | string enum | See §4. Closed set; parsers MUST treat unknown values as §6 (5) errors. |
| `stage_reached` | string enum | Pipeline-stage marker. Closed set: `stage1_pre_flight`, `stage1_plan`, `stage2_impl`, `stage3_review`, `stage4a_merge_gate`, `stage4b_pr_create`, `stage5_post_create`. Pre-flight exits (e.g. already-satisfied tickets) use `stage1_pre_flight`. Producer and parser must keep this list in lockstep — adding a stage is a `schema_version` bump (see §8). |
| `scope.tier` | `"small"` \| `"large"` \| null | Per the Guard Matrix in `commands/auto-dev.md`. `null` is accepted only on pre-impl exits (`stage_reached` of `stage1_plan` or `stage1_pre_flight`); required non-null at every later stage (#416). |
| `scope.files` | int | File count touched (or planned, if exited pre-impl). |
| `scope.lines_estimate` | int | Plan-time line estimate. |
| `scope.lines_actual` | int \| null | Actual lines touched. MUST be `null` on pre-impl exits (`stage1_plan` / `stage1_pre_flight`) and non-null at every later stage. |
| `scope.forbidden_touched` | bool | Whether any `--forbidden` area was touched. |
| `plan_source` | `"linear_existing"` \| `"github_issue_existing"` \| `"generated"` \| `"free_text"` \| `"none"` | How the plan was sourced. `"linear_existing"` and `"github_issue_existing"` are equivalent (the latter is the post-Linear, GitHub-Issues-era label — producers should emit whichever matches their tracker). `"none"` is used for pre-flight exits where no plan was produced. |
| `branch` | string \| null | The **feature branch** where the impl agent pushed (e.g. `dev/<ticket-id>`). `null` if exited before branch creation (e.g. `plan_pending_approval`). Distinct from the cw session branch (`auto-dev/<ticket>`) that hosts the orchestrating skill run. |
| `worktree_path` | string \| null | Absolute path of the **cw session worktree** (e.g. `~/.cw/wt/<hash>/auto-dev-<ticket>`). This is the worktree that cw creates on the session branch for the skill to run in — not the impl feature branch. `null` if no worktree was created. |
| `fork_point_sha` | string \| null | Base commit at branch creation. |
| `commits` | string[] | Commit SHAs created during this run. |
| `pr` | object \| null | Non-null **iff** `status` is `shipped` or `merge_pending` (#899). All other statuses — including `review_pending_approval` (whether reached via the large-scope path or the §5.1 downgrade), `merge_gate_blocked`, `plan_pending_approval`, `stage_complete`, the rejects, and `blocked` — leave `pr` as `null`. `branch` may still be non-null on these (see `branch` row). |
| `pr_created` | object \| null | **Phase D** — pre-merge PR snapshot emitted before auto-merge is triggered (§3.4). Optional; absent on payloads from older producers. When present, expected only on `status=shipped` runs. |
| `review.must_fix_initial` | int | MUST_FIX count from first review pass. |
| `review.should_fix` | int | SHOULD_FIX count carried out of the loop. |
| `review.fix_cycles_used` | int | 0 when first pass was clean. |
| `review.deferred` | int | Count of findings deferred to .cw/deferred-findings.md; 0 or absent on pre-Stage-3 exits (default). |
| `review.agents_run` | int | **v5** (#1237) — count of reviewer agents that actually produced a document. Reconciled against the executor-neutral review-verdict's `review.agents_run` (`len(documents)`) — this deliberately EXCLUDES every entry in the separate `verdict.agents_run` audit list that corresponds to a failed or skipped reviewer (timeout, error, unparseable output, budget-exhausted skip): a role that never produced usable findings must not inflate the count the clean-review gate treats as a required-non-zero signal (standing binding decision, #1236). Optional field; defaults to `0` on payloads from producers that predate v5. No longer purely advisory as of #1194: the `auto_approve_clean_review` gate recipe (RFC 0009, `cw.reconcile.gate_recipes`) requires `agents_run > 0` as part of its clean-review predicate — see Note (A9, §8). |
| `review.had_real_commit` | `"committed"` \| `"no_op"` \| `"unknown"` | **#1723, retyped in v9 by #1745** — `"committed"` iff at least one fix cycle in the run actually committed a change (OR'd across cycles); `"no_op"` when the fix loop ran but every cycle's fix invocation was a tolerated no-op; `"unknown"` when not reported. Distinguishes a fix loop that converged (no MUST_FIX survivors) because a real fix landed from one that converged purely on no-ops. Purely advisory — prose-only consumption in `render_verdict_comment`'s non-blocking headline, which compares against `"no_op"` and never reads the field for truthiness. Optional field; defaults to `"unknown"`. Legacy `true`/`false`/`null` payloads are accepted on read and mapped to `"committed"`/`"no_op"`/`"unknown"`; producers emit only the string form. See §8 version-history row 9 and Note (A18). |
| `review.rejected_count` | int \| null | **#2000** — count of findings the review's mechanical validation rejected (unknown file, invalid line reference, evidence not in diff, ...) before adjudication ever saw them, at **every** severity. Distinct from `must_fix_initial`/`should_fix`, which count only findings that SURVIVED validation: a pass that deleted findings and a pass that genuinely found nothing are otherwise indistinguishable to a consumer reading only this block. Purely advisory — nothing in cw gates on it (the review-health gate deliberately keeps meaning "no reviewer ran / coverage degraded"). Optional field; `null` means the producer did not report it (pre-#2000 payloads, and any payload where `.claude/commands/auto-dev-review.md`'s Freeze rule was not reached) — **not** "zero rejections". A producer that ran `cw review consolidate` and has a real count reports it; `0` means a confirmed zero, never an omission (#2098). No `schema_version` bump required — see Note (A13, §8). |
| `review.rejected_count_by_severity` | dict[string, int] \| null | **#2000** — the same rejections as `review.rejected_count`, broken down by the severity each finding claimed for itself (e.g. `{"SHOULD_FIX": 2, "NIT": 1}`). Keys are `Severity` values, plus `"unknown"` for a rejected payload whose severity was itself unusable. Purely advisory, same as the row above. Optional field; `null` means the producer did not report it — same not-reported-vs-zero distinction as `review.rejected_count` above (#2098). No `schema_version` bump required — see Note (A13, §8). |
| `review.reviewed_sha` | string \| null | **#2123** — the commit sha the review was actually run against, captured **after** any fix cycle converges and its fix claims are verified (per-executor timing in Note (A14, §8)). When no fix cycle ran it is simply the reviewed branch tip. Optional field; `null` means the producer did not report it — **not** "it matched". Unlike the advisory rows above, dispatch **gates** on this one: at the REVIEW→FINALIZE checkpoint it is compared against the worktree's live HEAD, and a missing, non-string, or mismatched value re-gates the ticket to `review_pending_approval` under disposition `review_artifacts_stale` rather than advancing. **#2861:** a `reviewed_sha` behind HEAD passes only for a cw-derived tolerated default-branch merge (since #2979: one git itself would write, on any loop backend): cw derives it at gate time from the worktree's convergence ledger (converged, `last_clean_sha == reviewed_sha`) and git, never from the sentinel. That evidence is worker-reachable, so the pass is not tamper-proof. The validator invariant (`final_round_clean_sha == reviewed_sha`) is unchanged. A payload carrying no `review` block at all is out of scope and does not gate. See Note (A14, §8). |
| `review.downgraded_disposition_count` | int \| null | **#2009** — count of `"fixed"` dispositions the Claude-native Step 3c `cw review verify-fixes` pass walked back to `"dropped"` because the fix-cycle diff never touched the finding's cited location; the same quantity as `ReviewVerdict.downgraded_disposition_count`. Captured at Step 3c after the fix loop settles — **not** part of the Checkpoint-3a frozen set. Each downgrade also emits one `review.fixed_disposition_downgraded` event (`docs/events.md`). Purely advisory — nothing in cw gates on it. Optional field; `null` means the producer did not report it (pre-#2009 payloads, and executors with no verify-fixes step, e.g. Codex) — **not** "zero downgrades"; `0` means a confirmed zero (#2098 convention). No `schema_version` bump required — see Note (A15, §8). |
| `review.convergence_mode` | `"blocking"` \| `"clean"` \| null | **#2787** — the review convergence mode the Claude-native review ran under. `null`/omitted in blocking mode (the sentinel is then unchanged). Optional; `null` means not reported (#2098 convention). No `schema_version` bump — see Note (A17, §8). |
| `review.rounds_run` | int \| null | **#2787** — total rounds recorded in the clean-mode convergence ledger, loop and confirm; `>= 1` when set. Optional; `null` means not reported. |
| `review.converged` | bool \| null | **#2787** — `true` only when a clean loop round and (unless opted out) an independent confirm round both recorded clean and the final tip equals the last clean round. Requires `convergence_mode: "clean"`, a non-blank `final_round_clean_sha` and a non-null `confirm_backend`. `false` on a clean-mode stop. A self-consistency field, not proof of convergence; the gate is the tip check at finalize (Note A17). |
| `review.final_round_clean_sha` | string \| null | **#2787** — the sha of the last clean round; equals `review.reviewed_sha` when both are set. |
| `review.confirm_backend` | `"codex"` \| `"claude"` \| `"none"` \| null | **#2787** — the resolved confirmation backend, so an explicit `none` opt-out and an independent codex round are distinguishable. Allowed only with `convergence_mode: "clean"`. On a codex REVIEW lane (#2791) an unset `review.confirm_backend` resolves to `"claude"`: the `cw codex run` driver runs the independent confirm round as one `claude -p` call per reviewer role. |
| `health` | object | See §5. |
| `friction_highlights` | string[] | Surfaced highlights from agent friction reports. |
| `blocker` | object \| null | See §4.2. Required non-null when `status = "blocked"`. Exception (#777): `merge_gate_blocked` MAY also carry a non-null blocker to surface the gate reason (e.g. `prior_pipeline_pr_open`); `blocker` must be `null` for every other status. |
| `next_actions` | string[] | Advisory list cw can act on without prose-parsing. See §4.3. |
| `cost_usd` | number \| null | Total USD cost of the run (#124). Optional — producers that don't track cost omit it; consumers treat `null` as "cost unknown". Must be non-negative when present. |
| `resolution_consumed` | bool | **#1896** — true iff this plan-stage pause round consumed an operator resolution, with provenance in `resolution_evidence` below. Producer: `.claude/commands/auto-dev-plan.md` Step 1c.0's settlement mechanism, on a resumed round that transcribes a dev-queue row entry (`cw dev-queue resolve`) answering a previously-parked ambiguity/premise via its own step 5, AND the round still exits paused through a Step 4c EXIT bullet. Never set by the Pre-branch integrity checks' cap-check (`ambiguity_scan_unconverged`) or stub-check (`deferred_stub_unresolved`) hard-exits, whatever the round settled (#2154) — that ceiling protection is deliberate; see the emission rule in `auto-dev-plan.md`. Scoped to that mechanism only (#2098) — a Step 1b `## Binding Pre-flight Resolutions` merge (an operator comment folded into the plan-agent prompt before generation) is a *different* mechanism and never sets this field; its trace is the plan's own `## Pre-flight Resolution Conformance` section and `friction_highlights`. Consumer: `cw.dispatch.productivity` treats a bare `true` with no `resolution_evidence` as not credited (anti-gaming; widening this field's emission would let any re-dispatch of a ticket carrying a pre-flight comment emit `true` forever, defeating the crashloop ceiling). Defaults to `false` when omitted. |
| `resolution_evidence` | object \| null | **#1896** — provenance for `resolution_consumed` above: the settlement round's source and the settled item ids. For a row entry `comment_id` is `row:<round>`. `null` when `resolution_consumed` is `false` or absent. |
| `plan_draft_fingerprint` | string \| null | **#2102** — SHA-256 (full lowercase hex) of `.cw/plan-draft.md` with its bookkeeping lines stripped, per the *Plan-draft fingerprint rule* in `.claude/commands/auto-dev-plan.md` (the sole definition of the computation). Producer: every plan-stage sentinel emission that has a draft in hand — the Stage 1 completion sentinel and every park exit — emitting `null` explicitly when no draft exists. Consumer: `cw dev-queue approve` copies it onto the dev-queue row as `plan_approved_fingerprint` (schema v36), which `spawn.py` threads to the next worker in `queue_metadata`, where Checkpoint 1's Large-scope carve-out requires it to equal the freshly-computed fingerprint of the ticket plan or resumed draft before the recorded approval counts as evidence. `null` is absent evidence, never a wildcard match. Defaults to `null` when omitted (pre-#2102 producers). |
| `posted_comment_ids` | string[] | **#4598** — the ids of the tracker comments this session posted itself, as its tracker tool returned them (on GitHub the comment's `node_id`, or its URL). Optional, default `[]`. An integer is read as text; a blank or non-text entry is dropped with a warning and never fails the payload. |
| `post_failure_reason` | string \| null | **#4598** — why a comment this session tried to post did not land. Optional, default `null`. cw logs it; it never blocks or parks a stage. |

**Note (reported comments, #4598, RFC 0028 H2):** cw keeps every reported id on the ticket's queue rows (dev-queue schema 70) and carries it to the next worker as `queue_metadata.posted_comment_ids` (context schema 28, present only when non-empty). A reported comment supplies no resolutions and does not serve as a quoted ticket source; its prohibitions still constrain the codex fix loop. A GitHub id that is not a node id is looked up when the result arrives and again on each dispatch tick. Until it is found or a successful lookup shows no such comment, `queue_metadata.posted_comment_hold` is `true` and no comment on that ticket binds; `cw dev-queue approve` and `cw dev-queue resolve` still work. Both fields are optional additions, so there is no sentinel `schema_version` bump.

**Note (gate releases, #4605, RFC 0028 P5):** `queue_metadata.gate_releases` (context schema 29, dev-queue schema 71) lists every approval gate a gate recipe released on the ticket: `{recipe, from_stage, session_id, predicate_snapshot, released_at}`, oldest first, `[]` when there is none. The key is always present and the list is never cleared. `from_stage` is the stage whose gate was released. cw posts no comment about a release. The claude-native PLAN and IMPL stages name a `plan` release, and FINALIZE names a `review` release, in the comment they post themselves; codex IMPL names a `plan` release in its own comment (#4602), and codex FINALIZE names a `review` release in its PR-link comment (#4604). The opencode lane does not name one yet. The list is a record, never approval evidence.

**Note (A8, #1130):** `commits`, `friction_highlights`, and `next_actions` array items must be non-empty, non-whitespace strings; blank items are dropped at the parse boundary. Unlike A6/A7, no placeholder is injected when filtering leaves the array empty — none of these fields is gated behind a status-specific "must be non-empty" invariant (contrast `ambiguities`/`premises`, §4.4), so an empty result here is simply a valid empty list.

**Note (codex REVIEW session round, #4603):** On a codex REVIEW lane without `codex_review_per_role: true` and without a repo review engine, the review session posts its own findings comment. `posted_comment_ids` holds the ids every session of the run reported, fix-loop re-reviews included, and `post_failure_reason` says why a post failed; a failed post does not change the result. A session that could not read the ticket fails every reviewer with `plan_missing_context`: a round with no usable document blocks with that `blocker.reason`, and when documents came back the block names the unread reviewers as for any partial review. The friction line `codex review ticket snapshot not refreshed: ...` says that a round off GitHub recorded no fresh ticket, so ticket constraints came from the stored snapshot, if any.

**Note (confirm rounds as one session, #4702):** On the same lanes a confirm round, on either backend, is one session too: the clean-mode Claude confirm of a codex REVIEW run, `cw review confirm` and `cw review converge delta-confirm`. The two commands add `posted_comment_ids` and `post_failure_reason` to their exit-0 JSON (absent on a per-role or engine round), store the ids on the ticket's dev-queue rows whatever the exit code, and exit 4 with cause `plan_missing_context` when the session could not read the ticket. Both changes are additive; the schema version is unchanged.

**Note (codex PLAN resume round, #3464):** On the codex PLAN lane the model never emits the sentinel: the turn returns a strict `{sentinel, settlements, posted_comment_ids, post_failure_reason}` document and cw stamps every field it owns. The plan text is in `.cw/plan-draft.md`, which the turn writes together with `.cw/plan-questions.json` before it posts its own comment (#4601). `settlements` is a required model-facing list of `{item_id, token, source}` claims (a closed token vocabulary; `source` is the id of the binding pre-flight resolutions comment, or `row:<round>`); cw validates each one against the settled-line grammar, the park ordinal and the newest park (its comment, or a decision park that is not on the ticket, whose item a source settles only by naming its exact id), and writes the `plan-stage-settled` line itself. `resolution_consumed` and `resolution_evidence` are cw-stamped from the accepted settlements only, on an `ambiguities_pending_resolution` or `premises_pending_verification` park; `resolution_evidence.comment_id` is the comment id, `row:<N>` for a row resolution, or the distinct sources joined with `,`. The friction token `plan_resume_model_text_discarded` is retired: on GitHub an approved draft takes the fast path with no turn, so there is no model text to discard. Off GitHub the turn runs first, and an approved draft it leaves unchanged completes with the friction token `plan approval status read as stage_complete: the resumed draft is approved` when the turn reported a pending approval (#4601). On the codex PLAN lane, cw revokes a standing plan approval only on positive evidence of a changed input (a new row resolution, or a marker comment or body section that is new or different while the persisted applied comment or body source is itself still observed in the payload); a previously applied source that is merely absent from the fetched payload (whatever other marker sources it carries), or a partial snapshot, leaves the approval standing and routes the round to a fail-closed park for the operator (blocked and retry-eligible), not to a re-scan.

**Note (codex PLAN station records, #4246, RFC 0024 P2):** Every codex PLAN exit that ran the review stations appends two kinds of `friction_highlights` token. One per station spec, deduplicated across a revision round: `plan spec: <role> source=<repo|global|none> sha256=<first 12 hex>`. One per Plan Reviewer `MUST_FIX` the rule classifier would downgrade, never deduplicated: `plan rule downgrade: Plan Reviewer finding=<i> check=<c> rule=<id|none> reason=<missing|unknown|wrong_check|no_evidence> MUST_FIX->SHOULD_FIX`, where `<i>` is the 0-based index among the findings that passed validation and `check`/`rule` render `other` for any value that is not id-shaped. These tokens are records; gating is decided on the findings ledger. With `RULE_BAR_ACTIVE` enabled, the ledger, its views and its comments use the effective severity on both PLAN lanes (RFC 0024 P10). The codex station's own advisory finding lines always show the reviewer's severity.

**Note (codex PLAN findings ledger, #4245, RFC 0024 P1):** Every codex PLAN exit that ran the stations records the Plan Reviewer's findings in the ticket's findings ledger. A write that is refused (over a size or count cap) or fails (an OSError, a lock timeout, a row that moved underneath it) on an advisory review never changes the result's status: it appends the friction token `plan_ledger_not_recorded: <exception class>` (the class name only, never text). Since #4254 a failed write on a binding review (the Plan Reviewer review that gates the plan) blocks the stage with `codex_error`, `retry_eligible: false` and `blocker.details` `plan ledger not recorded: <exception class>`, and writes no `.cw/plan.md`. A ledger whose context cannot be read before the Plan Reviewer runs appends `plan_ledger_context_unavailable: <exception class>` on either kind of review; the reviewer still runs and the record step decides. On an advisory review a ledger that fails its integrity check keeps the park like any other failure (`plan_ledger_not_recorded: LedgerUntrustedError`, #4397). The token appears in `friction_highlights` only, not on the ticket (#4601). On a binding review it blocks the stage with the existing `codex_error` reason, `retry_eligible: false` and `blocker.details` `plan ledger untrusted: <missing|mismatch|invalid|too_new>`, with exactly one `stage.errored`. No new blocker reason or event type.

**Note (codex PLAN review rounds, #4254, RFC 0024 P3):** The PLAN review loop runs up to 3 revision turns on both PLAN lanes: codex counts its own turns, and the claude-native lane counts them in the ledger's `revisions_used` (`cw dev-queue plan-ledger`). The Plan Reviewer returns one status per open ledger id (`open` or `resolved`, and `reopened` with a cause for a resolved id a change broke again); a missing, duplicate or unknown status blocks `plan_unreviewable`. The reviser may dispute a finding with `{id, evidence}`; a disputed finding stays open until the reviewer resolves it. After the first review, a new finding in a section the revision did not change, with no cited cause, is downgraded `MUST_FIX` to `SHOULD_FIX` and does not gate; the friction token is `plan delta downgrade: Plan Reviewer <id> reason=<outside_changed_sections|reopened_without_cause> MUST_FIX->SHOULD_FIX`, distinct from the `plan rule downgrade` token above. A blocking finding whose section is unchanged across two post-revision reviews, or whose dispute is held twice, parks `plan_review_deadlock`; one still open after the third revision parks `plan_review_unconverged`. Open decisions park `ambiguities_pending_resolution` (RFC 0024 P4) at the first binding review that leaves one open, after the deadlock check and before any gap revision; a deadlock block still lists them under `Plan Reviewer open decisions:`, and lines under it never start with `- Plan Reviewer [MUST_FIX] `, so `cw usage-report --flow` counts gap lines only. The ledger schema is 2: findings recorded under schema 1 are record-only and do not gate, and a cw older than this change reads a v2 ledger as `too_new`. The ledger's optional `decision_park` field (the park's ordinal, time and item-to-finding map) and its `revisions_used` count (default 0) are additive, so the schema stays 2 with no version bump; a cw older than them reads a ledger carrying either field as `invalid`. The same holds for the optional `decision_park.session_id` (the claude-lane session that parked, `null` on the codex lane) and the ledger finding's optional `advisory_raised_at` (when an advisory review first recorded a decision).

**Note (plan obligations, #4255, RFC 0024 P7):** `queue_metadata.plan_obligations` (context schema 27) carries the plan findings still open on the ticket to an IMPL or REVIEW run: `{text, count}` when the row's findings ledger holds open SHOULD_FIX findings (carried ones first, resolved ones left out), `null` when the row has no ledger or nothing is open or the stage is not IMPL or REVIEW, and `{error: <reason>}` (`missing`, `mismatch`, `invalid` or `too_new`) when the ledger could not be read, so an unknown list differs from an empty one. The key is always present. An IMPL run that sees `{error}` ends `blocked` with `blocker.reason: "impl_failed"` and `blocker.details: "plan_obligations_unreadable: <error>"`, and the codex IMPL lane blocks the same way before its turn. For each listed id the implementation agent reports one `friction_highlights` line: `plan_obligation: <id> handled code=<path> test=<path::name>`, `plan_obligation: <id> not_needed: <reason>` or `plan_obligation: <id> out_of_scope: <path> <reason>`. An `out_of_scope` obligation leaves its file untouched, and a `stage_complete` result adds the `next_actions` entry `scope_owner_plan_obligation: <id> <path>` for the scope owner. cw checks none of these lines and adds no result field, park verb or scope grant. A review run receives the same list as an `## Open Plan Obligations` prompt block, or a line saying the list could not be read. Both PLAN lanes write the ledger (RFC 0024 P8): the claude-native lane records each review through `cw dev-queue plan-ledger record`, which also stores its decision park.

**Note (stage-local counts, #4259, RFC 0024 M1)** — Plan Reviewer `plan-ledger record`, `plan-ledger revise` and the corresponding Codex PLAN writes emit `plan.ledger_recorded` after committing the ledger. This best-effort event carries counts for the usage report. An event failure cannot fail the ledger write. The parent retains responsibility for stage events.

**Plan approval is on the row (#3465, #4654).** On the codex PLAN lane a large plan is approved by a row approval only, and it holds only while the plan's fingerprint equals `plan_approved_fingerprint`. A scan rewrite, a Plan Reviewer revision or an answer that changes the plan needs a new `cw dev-queue approve`. No ticket comment approves a plan, on any lane, and no absence of newer comments carries an approval over to a changed plan.

### 3.4 `pr_created` — Phase D pre-merge PR snapshot (issue #174)

**Gap addressed:** Small-scope tickets reach S4 (PR creation) and immediately enable auto-merge. The sentinel block previously landed after the merge completes, so the orchestrator had no window to observe the PR number or CI state at PR-creation time — only the merged state in `pr`.

**`pr_created`** captures the PR state *before* auto-merge is triggered, giving the orchestrator a hook to attach CI watchers or make merge decisions:

```json
"pr_created": {
  "number": 171,
  "url": "https://github.com/mattwwarren/claude-workspace/pull/171",
  "ci_status_at_creation": "pending",
  "auto_merge_enabled": true
}
```

| Field | Type | Notes |
|---|---|---|
| `number` | int | PR number on the hosting platform. |
| `url` | string | Full URL to the PR. |
| `ci_status_at_creation` | string | CI state at the moment the PR was opened — before any merge. Open-ish enum; observed values: `"pending"`, `"passing"`, `"failing"`. Consumers MUST treat unknown values as opaque strings and surface verbatim. |
| `auto_merge_enabled` | bool | Whether the skill successfully enabled auto-merge on the PR. |

**Advisory optional field.** Absent on payloads from producers that predate Phase D. No schema version bump required (§8: "purely advisory optional field"). When present, expected only for `status=shipped` runs.

---

## 4. Status Enum

The `status` field is a closed set. Consumers MUST treat unknown statuses as a parse error (skill version drift) and surface verbatim to the user.

### 4.1 Statuses

| Status | Meaning |
|---|---|
| `shipped` | PR created with auto-merge normally enabled; CI wait skipped. When `pr.auto_merge` is `false`, auto-merge is not enabled, the PR does not merge on CI success and the orchestrator's job is not done (cases in §4.3, `wait_for_ci`). |
| `stage_complete` | Staged pipeline (cw dev-queue stages, RFC 0005 B2, #699) — one stage (HARDEN/PLAN/IMPL/REVIEW) finished cleanly. **Not a terminal outcome**: cw auto-advances the ticket to the next stage. PR-less by design — IMPL pushes a branch but FINALIZE creates the PR, so `pr` is `null` (`branch` may be non-null). Never a salvage-terminal status: a crashed worker whose last sentinel was `stage_complete` is routed through the stage-advance path, not dispositioned. Accepted under all supported schema versions (rollout exception, same treatment as the v4 statuses) until the producer bumps its emitted `schema_version`. |
| `plan_pending_approval` | Large scope (v4: a forbidden-area touch, never size) — plan generated and posted to Linear; no branch created; awaiting approval (auto-cleared by the `auto_adopt_clean_plan` gate recipe by default; a forbidden-area or recipes-disabled park is approved by the orchestrator, a `scope_hint: large` park is a human gate the orchestrator notifies the human about). |
| `review_pending_approval` | Large scope (v4: a forbidden-area touch, never size) — fix loop complete, branch pushed, no PR; awaiting review approval (auto-cleared by the `auto_approve_clean_review` gate recipe by default; a forbidden-area, degraded-health or recipes-disabled park is approved by the orchestrator, a `scope_hint: large` park is a human gate the orchestrator notifies the human about). The finalize park (`stage_reached: "stage4a_merge_gate"`) is the exception to "Large scope": the Step 4.0b stale-tip park carries the ticket's resolved tier, which can be `small`; cw never auto-advances a finalize park, and releases it with `requeue --stage review`. On a lane without a review stage `cw dev-queue show` names the release that lane accepts (#2779). A stale-tip park whose reason is `tip_check_fetch_failed` (origin could not be fetched, #2910) is not a review problem: it carries `next_actions: ["requeue_stage_finalize"]` and is released with `requeue --stage finalize`. |
| `merge_gate_blocked` | Small scope — prior pipeline PR still open; cannot create next PR until gate clears. |
| `merge_pending` | PR created but the CI/merge gate hasn't cleared yet (#899). **Not a failure** — cw does not re-dispatch the ticket; the orchestrator just monitors the PR. `pr` MUST be non-null (the only status besides `shipped` that carries one); `blocker` and `next_actions` are empty. Note the parse-boundary coercion: a `blocked` sentinel arriving with a non-null `pr` is auto-coerced to `merge_pending` to preserve the PR URL (see "Parse-boundary coercions", §6). Accepted under all supported schema versions (rollout exception). |
| `scope_exceeded` | `--scope-limit small` rejected a Large ticket before impl started. |
| `forbidden_area` | `--forbidden` constraint matched a planned file; ticket rejected before impl started. |
| `blocked` | Unrecoverable error mid-pipeline; see `blocker` field for details. |
| `no_op` | Pre-flight detected the ticket already satisfied (or otherwise not work-bearing); no plan, no branch, no PR. Introduced at `schema_version=2`. Rationale: terse, neutral wording — does not presume the cause (already-merged dupe, invalid ticket, code already covers it). The actor (skill / cw) decides what to do via `next_actions` (typically `close_issue_as_completed`). Emitted at `schema_version=3` with `stage_reached='stage1_pre_flight'` and `plan_source='none'`. (During the rollout window, parsers also accept this shape under `schema_version=2`.) |
| `ambiguities_pending_resolution` | Planning halted because the ambiguity scan surfaced clarifying questions that exceed the auto-resolve threshold; no branch created. The `ambiguities` array is non-empty. On a codex PLAN lane it is also the decision park: the Plan Reviewer left an open decision, and each item is one decision, with `next_actions: ["user_resolve_ambiguities"]`. Introduced at `schema_version=4`. |
| `empty_diff_blocked` | The branch exists but measures **zero commits ahead of `origin/<default_branch>`** — there is no diff to review and nothing for a PR to carry, so the run parks for orchestrator triage instead of presenting an empty diff at the Stage 4 approval prompt as if it were an ordinary scope-tier decision (#1870). Post-branch, unlike `scope_exceeded`/`forbidden_area`: `branch` is non-null and a `blocker` MAY be present (typically `empty_diff_no_commits`, naming the branch and base measured). `next_actions` is empty (terminal-reject). Legal at both `stage2_impl` and `stage3_review` — whichever stage detected it. Dispatch independently re-verifies this condition with its own git measurement at the REVIEW→FINALIZE checkpoint, so a producer that never emits this status is still caught. Accepted under all supported schema versions (rollout exception) until the producer skills bump their emitted `schema_version` to 6. |
| `stale_dispatch` | This ticket **already has an open, unmerged PR** from an earlier dispatch, so the run refuses rather than re-implementing on top of work already in review (#1862). Distinct from `no_op` (nothing is complete — the PR is unmerged and unreviewed) and from `blocked` (nothing is broken — the PR is healthy, just not this session's to duplicate). The discovered PR's identity travels in `blocker.details` (number/URL/review state), NOT in `pr`, which stays null: this run did not create it. `next_actions` is empty (terminal-reject). Legal at `stage1_pre_flight` (the Stage 0 intake self-check, the common case) and at any later stage a resume path discovers it — pre-branch or post-branch, so `branch` is unconstrained. Dispatch runs an independent pre-dispatch gate for the same condition (see §"The `stale_dispatch_gate` Disposition" below), so a producer that never emits this status is still caught. Accepted under all supported schema versions (rollout exception) until the producer skills bump their emitted `schema_version` to 7. |
| `premises_pending_verification` | Planning halted because the Plan Soundness Reviewer flagged unverified premises; no branch created. The `premises` array is non-empty. Promoted from §4.4 interim state at `schema_version=4`. (A sentinel whose every premise is fully resolved — `verified: true` + a non-empty `resolution` string — is rewritten to `stage_complete` at the parse boundary before this status is ever observed by a consumer; see the "resolved premise items downgrade" row in §6's coercion table, #1325.) |

### 4.2 `blocker.reason` (when `status = "blocked"`)

The same object shape MAY also appear on a `merge_gate_blocked` result to surface the gate reason (e.g. `prior_pipeline_pr_open`, issue #777) — `blocker = null` remains accepted for that status. Since #1870 the same applies to `empty_diff_blocked` (typically `empty_diff_no_commits`), on identical terms.

Minimum shape (v1+; `stage` and `reason` are required, `details` is optional):

```json
{"stage": "stage2_impl", "reason": "agent_block", "details": "<verbatim blocker text>"}
```

Full v3 shape with Phase B and Phase E fields (issue #174):

```json
{
  "stage": "stage4a_merge_gate",
  "reason": "ci_timeout",
  "details": "<verbatim blocker text>",
  "exception_type": "CITimeoutError",
  "message": "CI did not complete within 30 minutes",
  "recovery_hint": "Re-dispatch after CI watchers settle",
  "retry_eligible": true,
  "retry_delay_seconds": 120
}
```

| Reason | Meaning |
|---|---|
| `impl_failed` | Implementation agent returned BLOCK or failed quality gates after 2 attempts. `details` starting `scope_retry_stale` or `scope_retry_unreadable` is the retry boundary check ("Plan Scope Drift Recovery: Worker Contract (#4042)"). |
| `review_blocked` | MUST_FIX findings persisted after 5 fix-loop cycles (the hard cap). Also posts the still-unresolved blocking findings as a tracker comment (#1815). In clean mode (`review.convergence: clean`, #2787) it is also the `max_cycles` backstop stop (its `blocker.details` says so); a same-tip `cw dev-queue requeue` releases it once the operator has raised `review.max_cycles`. The posted comment body is also saved to `.cw/review-park-findings.json` so a REVIEW regress into IMPL delivers it (#3762). |
| `review_not_converging` | **#2787** — a clean-mode review (`review.convergence: clean`) stopped because the new-accepted-finding count failed to fall across the no-progress window (a window whose smallest count is 1 is noise and never stalls) (`no_progress`) or a finding was fixed and came back (`oscillation`). Posts the convergence history comment then `cw signal-park`; `blocker.stage` is `"stage3_review"`, `retry_eligible: false`; routes to BLOCKED_ON_USER. Release per stop: `no_progress` is released only by a commit (`cw dev-queue requeue <T> -c <C> --stage impl --regress`); `oscillation` by `cw review converge operator-settle` for every recurring finding and then a same-tip `cw dev-queue requeue <T> -c <C>`, or by a commit. Open-enum addition. |
| `confirm_backend_unavailable` | **#2787** — the clean-mode independent confirmation round could not run because its backend is down: codex missing, an auth failure or another non-zero exit the backend itself reported, or a crash (`cw review confirm` exit 3). A member of `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`: an uncharged `awaiting_operator_availability` park with `retry_eligible: true`, so the backend must be restored before the requeue. It means backend-down only: content-level reviewer failures (a partial review, reviewers failing, unparseable output, findings discarded unread, a prompt-size rejection (`input_too_large`, `file_too_large`), a one-session round that could not read the ticket (`plan_missing_context`, #4702)) and an interrupted or stale confirmation job are `agent_block`, and the fourth same-cause failure at one sha escalates to `agent_block`. Open-enum addition. On a codex REVIEW lane (#2791) the confirm backend is Claude: `claude` missing from PATH, the confirm session (on a per-role or manifest lane, every reviewer role) failing on the backend side (an `is_error` envelope, an auth failure or another non-zero exit), or a crashed call. A session whose reviewers all report `failed` is not an outage. `blocker.details` then starts with `backend=claude;`. Content-level Claude failures there return the synthesized `codex_*` reason, or `plan_missing_context` with `retry_eligible: false`, instead, and nothing is recorded against the ledger. |
| `codex_convergence_ledger_error` | **#2791** — a ledger, git or file step failed after a completed codex review under `review.convergence: clean`: an unreadable, corrupt or foreign convergence ledger (one stamped for another loop backend that holds no codex loop round), a `git merge-base` failure, a codex verdict whose `reviewed_sha` is not HEAD, or a failed ledger save. `blocker.stage: "stage3_review"`, `retry_eligible: true`. It parks the row to BLOCKED_ON_USER and the orchestrator may requeue it: dispatch never reads `retry_eligible`, so the flag is advice and nothing auto-retries. The advice is conditional on cause: a failed save is transient, but a foreign or corrupt ledger or a `reviewed_sha` that is not HEAD repeats identically, so triage `blocker.details` before the requeue (`cw dev-queue requeue <T> -c <C> --stage review`). The park is charged; it is not an uncharged operator-availability park. The completed codex review and its verdict are kept, so the verdict comment still posts on a per-role or manifest lane. On a lane that runs one session per review round (#4603, #4702) cw posts no verdict, codex-built or Claude-built: the worktree renders and the session's own findings comment remain. Open-enum addition, no version bump (A17 precedent). |
| `codex_fix_gate_failed` | **#3056** — a codex fix cycle changed files, but a repo quality gate refused it before the commit: a gate (from `prep_pr_state.py detect-gates`, pinned at cycle start) exited non-zero or left the worktree changed, or `prep_pr_state.py` was missing, stale (no `gate-timeout`) or failing. `blocker.stage: "stage3_review"`, `retry_eligible` unset. The cycle's edits are pinned under `refs/cw/refused-cycles/` (named in `recovery_hint`) and the worktree is reset; fix what the gate reports (or install `prep_pr_state.py`), then `cw dev-queue requeue <T> -c <C> --stage review`. A gate with a declared autofix (#3412) is first autofixed and re-checked; it parks only if that re-check still fails, with the original output. Open-enum addition, no version bump. |
| `plan_missing` (codex IMPL, #3530) | No `.cw/plan.md`, plan copy or outbox entry holds the plan; a ticket comment is never read as one (#4654). On a row with `plan_copy_fingerprint` set (#4600) its `details` name the check cw's own plan copy failed: `copy_missing`, `copy_unreadable`, `copy_identity_mismatch`, `copy_corrupt` or `fingerprint_mismatch`. The claim path parks an IMPL row of any backend `plan_missing` for the same checks before a worker starts, with `blocked_reason` `plan_missing: <check>`. Open-enum addition, no version bump. |
| `impl_failed` (codex IMPL, #3061) | At `stage2_impl` on the codex IMPL executor this reason also covers cw-run checks, named in `blocker.details`: `merge_in_progress` (#3529: a worktree arrived mid-merge with no regress into IMPL, an adopted merge's conflict markers or untouched unmerged path survived the turn, or `MERGE_HEAD` outlived cw's commit), `resume_turn_made_no_change` (#3529: a resumed branch's turn left the tree unchanged; off GitHub, a turn on a branch already marked impl-complete may change nothing and completes, #4602), `Pre-Stage Detector Guard: HEADLESS BLOCK` (#3529: the staleness script's marker is missing or stale), `could not restore` (#3920: the turn changed `.cw/plan.md` and cw could not put the pre-turn plan back), `review_feedback_stale` (repair feedback no longer matches the live PR, repo, head or branch, or a lookup failed), `repair_turn_made_no_change`, a failing quality gate (its output follows; a red gate, ruff or mypy on the touched files first gets one gate repair turn, RFC 0024 I1, #4248, and only a refusal that survives it parks), a gate 4 ruff, mypy, mypy-baseline or `tests.prepare` failure (#3531, `details` start `Step 2.5 gate 4 failed:`) and a scope-conformance tooling failure. `next_actions: ["user_resolve_codex_impl_failure"]`. Fix the cause, then `cw dev-queue requeue <T> -c <C>`. Reasons reused unchanged, no version bump: `plan_missing_context` (the turn could not read the ticket, and `details` name the tool, #4602; or cw could not render the prompt), `plan_missing`, `plan_scope_drift`, `empty_diff_no_commits` (status `empty_diff_blocked`), `impl_not_pushed`, `codex_fix_scope_drift`, `codex_fix_dirty_start`, `codex_fix_hook_failed`. |
| `codex_plan_artifact_missing` | **#3060 (RFC 0018 C1)** — the codex PLAN executor had no plan to write: the turn left `.cw/plan-draft.md` missing or empty, a review revision or re-emit turn left it unchanged (#4601), or `.cw/plan.md` could not be written or did not carry both sign-off markers after cw stamped them. `blocker.stage: "stage1_plan"`, `retry_eligible: false`, `next_actions: ["user_resolve_codex_plan_failure"]`. Read `blocker.details`, fix the cause, then `cw dev-queue requeue <T> -c <C>`. Open-enum addition, no version bump. |
| `plan_draft_unwritable` | **#4601** — a codex PLAN turn could not write `.cw/plan-draft.md` or `.cw/plan-questions.json`, so there is no plan to review. `details` name the write and the error. cw passes no sandbox flag: the host's codex configuration must let the turn write the dispatch worktree. `blocker.stage: "stage1_plan"`, `retry_eligible: false`, `next_actions: ["user_resolve_codex_plan_failure"]`. Fix the cause, then `cw dev-queue requeue <T> -c <C>`. Open-enum addition, no version bump. |
| `codex_plan_gate_failed` | **#3060 (RFC 0018 C1)** — a codex PLAN gate-set-B check refused the plan the turn left: no `## Files Modified` section with a path, not exactly one `**Scope tier:**` line, or the sentinel's `scope.tier` disagreeing with the plan's tier line. `details` names the gate (`files_modified`, `scope_tier_line`, `scope_tier_match`, or `plan_questions` when `.cw/plan-questions.json` is unreadable or contradicts the sentinel's status, #4601). The model classifies the tier; cw only cross-checks it. `blocker.stage: "stage1_plan"`, `retry_eligible: false`. Requeue at plan to regenerate. A codex PLAN may first spend one format re-emit turn per dispatch when the defect is only one of the named mechanical gates (`scope_tier_line`, `files_modified_heading`, `working_plan_heading`); the re-emit keeps every other line unchanged, and every gate reruns on its result. Its friction tokens are `plan_format_reemit: applied gates=<list>` and `plan_format_reemit: not applied gates=<list> (<reason>)`. The block means the defect was not on that list, the re-emit failed or changed content, or the dispatch's one re-emit was already spent. Open-enum addition, no version bump. |
| `codex_review_worktree_mutated` | **#2791** — a Claude confirm role changed the task worktree's HEAD or `git status` while `claude -p` ran. The reviewer subprocess loads the user's and the branch's settings, so their hooks run, and a hook that writes into the worktree trips this reason too (gitignored paths and anything outside the worktree are invisible to it). `blocker.stage: "stage3_review"`, `retry_eligible: false`; it parks the row to BLOCKED_ON_USER and nothing auto-retries. `blocker.details` starts `backend=claude; role=<role>;` and names the HEAD change or the first changed `git status` lines. Since #4249 the role's read-only guard restores an attributable write (a clean before-state on the same branch): the commit and the changed files are pinned under `refs/cw/read-only-role-writes/<ticket>/<role>-<stamp>`, audited by one `read_only_role.refused` event, and reset, so the worktree is back at its before-state; anything not attributable is left as found. Read `cw event tail --type read_only_role.refused` for the ref (`git log <ref>` shows committed work, `git stash apply <ref>` recovers uncommitted work), remove whatever wrote to the worktree, then `cw dev-queue requeue <T> -c <C> --stage review`. Nothing is recorded against the ledger and no outage is counted. Open-enum addition. |
| `read_only_role_wrote` | **#4249 (RFC 0024 S1)** — a read-only role wrote during its turn: a codex reviewer role, the one-session codex review round (`codex-review-session`, #4603; every reviewer of that turn fails with this reason), the one-session Claude confirm round (`claude-review-session`, #4702; details `unverifiable`), a plan station, an engine role, the aggregator or the one-turn engine turn (`engine-turn`, #4332), the codex PLAN or FINALIZE turn, or (details `unverifiable`) a Claude confirm role whose after-state could not be read. cw snapshots the worktree before and after every such turn (HEAD, branch, index, `git status`, content digests of every status path, the authoritative `.cw/` artifacts and every ignore source); gitignored caches are not a change. An attributable write (clean before-state, same branch, HEAD unchanged or a descendant) is pinned under `refs/cw/read-only-role-writes/<ticket>/<role>-<stamp>`, audited by one `read_only_role.refused` event and reset; anything else is left untouched (preserve and stop). Exception (#4397): an advisory codex plan station whose write was verifiably restored does not produce this reason; the park is kept, with `plan_station_write_restored: <role>` in `friction_highlights`. A codex PLAN turn may write `.cw/plan-draft.md` and `.cw/plan-questions.json`; any other write is refused (#4601). Producers: the codex reviewer lane via `ReviewerRunFailure.reason` (`blocker.stage: "stage3_review"`), the codex PLAN executor via its plan block, the codex FINALIZE executor via `FinalizeBlock`. `retry_eligible: false`, `retry_delay_seconds: null` (ADR-0002: the role would write again); not transient. `blocker.details` is `role=<role>; head=<a> -> <b>|unchanged; paths=<up to 10 C-quoted paths>` and never carries diff text or the ref; the ref is in the event, the WARNING log and the `cw review confirm` exit-4 payload (`recovery_refs`). Parks BLOCKED_ON_USER; the orchestrator reads `cw event tail --type read_only_role.refused`, recovers anything worth keeping from the ref, then `cw dev-queue requeue <T> -c <C>`. A failed before-snapshot does not launch the role and parks the stage's `codex_error` with details `read_only_guard_snapshot_failed`. Open-enum addition. |
| `codex_usage_limit` | **#4171** — a codex turn failed because the codex account hit its usage limit (the turn's terminal message contains "hit your usage limit"). Producers: every codex turn path — the PLAN, IMPL and FINALIZE turns, the plan revision, resolutions revision and format re-emit turns, the plan stations, the IMPL gate repair, the fix cycle and its hook repair, the reviewer roles, the engine roles, aggregator and one-turn engine turn. `blocker.details` names the turn and carries the redacted terminal message (for example `the IMPL turn hit a codex usage limit: <message>`). `retry_eligible: true`. The failing turn arms the host-wide codex hold (`codex_usage_limited_until` in `dispatch_state.json`), and dispatch requeues the row PENDING at the same stage: uncharged while that hold is live, charged (one unproductive attempt, with a WARNING) when it is not, so the attempt ceiling still bounds a relaunch loop. The claim leaves codex-backend rows PENDING until the hold lapses or `cw dev-queue usage-limit clear-codex` lifts it; Claude and opencode rows are not held. Open-enum addition. |
| `clean_review_unsupported_backend` | **#2797** — under `review.convergence: clean`, a REVIEW-stage spawn on a backend that declares REVIEW but whose REVIEW lane writes no convergence ledger, so finalize Step 4.0b would park the ticket anyway. No live producer remains: `local` (aider), the only backend it covered, parked REVIEW as `stage_unsupported` first since RFC 0019 H2 (#3709) and was removed in #3995. The name stays documented for rows already parked under it and for a future harness that declares REVIEW without clean-mode support. The executor's pre-flight returns it before any agent runs; nothing is launched. `blocker.stage: "stage3_review"`, `retry_eligible: false`; it parks the row to BLOCKED_ON_USER and nothing auto-retries. `blocker.details` names the backend (`backend=<name>`) and the ways out. A bare `cw dev-queue requeue` does not clear it: change the config first (set `review.convergence: blocking`, or give the lane a `claude-native`, `codex` or `opencode` REVIEW executor), then requeue. Open-enum addition, no version bump (A17 precedent). |
| `stage_unsupported` | **RFC 0019 H2 (#3709)** — the generic stage pre-flight refused a spawn whose stage the routed harness does not declare (`cw schema show harness-capabilities`). Producers: opencode HARDEN and FINALIZE (the claude-native `auto-dev-finalize.md` runs steps an opencode subprocess cannot run, and no real run has verified it, RFC 0018 B1, #3059), and codex HARDEN. The executor refuses after claim, before the binary or endpoint probe and before any agent runs; nothing is launched. `blocker.details` names the harness and the stage (`harness=<name>`, the stage, the declared stages) and the way out: route the stage to a harness that declares it (change the lane's `executors.<stage>`), then `cw dev-queue requeue`. `retry_eligible: false`, except a HARDEN park, which leaves it unset; `stage_reached` and `blocker.stage` are the dispatched stage's entry marker (`stage1_plan`, `stage3_review`, or `stage4a_merge_gate` for FINALIZE and HARDEN). A bare requeue does not clear it. It replaces three older reasons, which readers still accept (see the alias table below). Open-enum addition, no version bump. |
| `pr_already_terminal` | **#3062 (RFC 0018 C3)** — the codex FINALIZE executor's Detector Guard found the ticket's feature-branch PR already CLOSED (not merged), so there is nothing to ship and cw never reopens or recreates it. `blocker.stage: "stage4a_merge_gate"`, `retry_eligible: false`; a bare requeue does not clear it. Read `blocker.details`, decide whether the closure was intended, then reopen the PR or requeue after the branch is dealt with. Open-enum addition, no version bump. |
| `merge_conflict_post_push` | **#3062 (RFC 0018 C3), #3542** — the codex FINALIZE executor found a conflict between the feature branch and `origin/<base>` that it did not resolve. Before the push the default-branch merge probe reports it and cw makes no merge. After the push cw makes at most one merge of `origin/<base>`: the #3861 CHANGELOG-union repair into a non-default base (the arm-time `pr_conflicting:` repair, #3939, can supply it, and the #3190 release-cut sync is not counted), or, on a run that created the PR, the semantic auto-resolve with `classify_merge_conflict.py`. It parks this reason when the resolver refuses or cannot run, a gate fails on the resolved merge (cw reverts the merge, or says `NOT reverted` and leaves it in the local worktree), or the PR is still not mergeable; `blocker.details` says which. Before a PR exists `retry_eligible: false` (the branch is not pushed) and `blocker.stage: "stage4b_pr_create"`; once a PR exists `retry_eligible: true`, `blocker.stage: "stage5_post_create"` and the payload carries `pr_info` (`number`, `url`, `auto_merge: false`, `base`). The exception is the `NOT reverted` park: cw could not revert the merge it made, so it is `retry_eligible: false` and the unpushed merge commit stays in the local worktree; do not push it, and inspect and reset the worktree as `blocker.details` says first. Tracked edits a revert would discard are pinned under `refs/cw/finalize-preserved/<sha>` first and named in `blocker.details`; if that pin fails the reset is refused and the park is `NOT reverted`. Resolve the conflict on the branch, then `cw dev-queue requeue <T> -c <C> --stage finalize`. Open-enum addition, no version bump. |
| `scope_tier_unresolvable` | **#3062 (RFC 0018 C3)** — the codex FINALIZE executor could not resolve the review scope tier from the carried-through context (plan and sentinel), and the Large-tier approval gate must not be skipped on a guess. `blocker.stage: "stage4a_merge_gate"`, `retry_eligible: true`. Restore the plan or tier source, then `cw dev-queue requeue <T> -c <C> --stage finalize`. Open-enum addition, no version bump. |
| `repair_entry_unsupported_backend` | **#2944, RFC 0018 B1 (#3059)** — an IMPL spawn of a row carrying repair feedback (`queue_metadata.review_feedback`) on a backend that does not read it. The opencode pre-flight refuses any such row (`repair_entry: blocks_any_feedback`); the removed local executor (#3995) refused only an adopted row (`blocks_adopted`). Refused before any agent runs by the stage pre-flight (RFC 0019 H2, #3709), with its name unchanged; `blocker.details` names the backend. Parity was decided fail-closed by #2983. |
| `base_unsupported_backend` | **#3781, RFC 0020 A1** — an IMPL/REVIEW/FINALIZE spawn of a row with a non-null `base_branch` on a harness that does not deliver the base (claude-native and codex deliver it; opencode does not, RFC 0020 S3b #3840). Refused before any agent runs by the stage pre-flight, `retry_eligible: false`; `blocker.details` names the backend. |
| `plan_deviation` | A non-deferrable Stage-3 finding (impl deviates from an explicit plan requirement/prohibition) survived the fix loop or was judged beyond fix-loop scope. The pipeline does not assign plan-vs-impl blame — it exits `blocked`; the orchestrator uses `cw dev-queue requeue --regress` to send it back to impl, or revisits the plan. Also posts the blocking findings that caused the exit — regardless of severity — as a tracker comment (#1817). The posted comment body is also saved to `.cw/review-park-findings.json` so a REVIEW regress into IMPL delivers it (#3762). |
| `review_operator_actionable` | An accepted MUST_FIX finding carrying `no_diff_anchor: true` — valid and in-scope, but its remedy lies outside this diff entirely (a follow-up ticket that was never filed, an artifact that exists nowhere), so the fix loop structurally cannot act on it. Adjudicated `outcome: "operator_action"` at Checkpoint 3a and posted to the ticket as a `## Operator-Actionable Review Findings` checklist, which the orchestrator executes (ADR-0020). `blocker.stage` is `"stage3_review"`; routes to BLOCKED_ON_USER, not finalize. A finding that is both `no_diff_anchor` and NON_DEFERRABLE never reaches this reason — it exits `plan_deviation` instead (#1817). In clean mode (#2787) a same-tip `cw dev-queue requeue` after the orchestrator has executed the checklist releases the stop. |
| `review_debt_unfiled` | **#3041** (RFC 0017 (pending merge)) — deferred review findings are still without a review-debt ticket: finalize Step 4d's one `cw review debt file` re-file exited 1 (`incomplete` or `mcp_pending`), or a Linear (MCP) client's `cw review debt record` failed ID verification at Checkpoint 3a. `blocker.stage` is `"stage4_review_debt"` for the finalize gate, which runs before cw arms auto-merge, so a blocked run never arms the PR; a PR an earlier run already armed stays armed (cw does not disarm it) and `pr_info.auto_merge` reports its armed state. `retry_eligible: true`. A plain charged `blocked` park: it is not a member of `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`. Re-running `cw review debt file -c <C> --ticket <T>` dedupes and completes the filing (cw lists a queue ticket's findings in one `review-debt` roll-up issue, so the retry appends only the findings not yet listed; several `ticket:` lines and several debt records can name the same issue, an additive change that alters no field of this contract). On a codex or opencode lane this is also the one place the review rounds' deferrals are filed (#3137 follow-up); an unticketed defer that none of the last two recorded rounds raised is skipped, not counted as unfiled. The codex FINALIZE executor runs the same gate (#3543, Step 4d) before the arm. **Accepted per-backend hard-fail:** on a Linear (MCP) tracker the codex lane has no agent that can file the payloads `cw review debt file` emits, so a codex FINALIZE run with unfiled deferrals ends `blocked` / `review_debt_unfiled` (status `mcp_pending`) until an operator releases it. Release: in the ticket worktree run `cw review debt emit -c <C> --ticket <T> --deferred-findings .cw/deferred-findings.md` and take the payload paths from its JSON `files` list, not a directory listing. For each payload, search the tracker for its `marker`, file a ticket with its `title` and `body` verbatim when none carries it, and write `[{"key": ..., "ticket_id": ..., "url": ...}]`, one entry per key, to a JSON file. Then run `cw review debt record --ids <file> -c <C> --ticket <T> --deferred-findings .cw/deferred-findings.md`, and when it exits 0, `cw dev-queue requeue <T> -c <C> --stage finalize`. A `github-issues` lane with `auto_create_issues` off is not affected (`emitted_only` exits 0). Open-enum addition, no version bump. |
| `review_confirm_must_fix` | The Claude-native review stage's clean-mode confirm round after a repo review engine pass (RFC 0017 I3, #3042) raised a new MUST_FIX or a never-deferrable `coverage.*`/`acceptance.*` SHOULD_FIX: `cw review converge record-round` decided `stop_confirm_must_fix` (ledger stop `confirm_must_fix`, event `review.confirm_escalated`). The round is never adjudicated and charges no fix cycle; its SHOULD_FIX findings are deferred and filed as review debt. The stop identities are posted under `## Blocking Review Findings`. `blocker.stage` is `"stage3_review"`, `retry_eligible: false`; routes to BLOCKED_ON_USER, not finalize. Released by the operator: `cw dev-queue approve <T> -c <C> --override-must-fix --reason "<why>"` (reads the parked round's saved verdict and converges the ledger) then `cw dev-queue requeue <T> -c <C> --stage finalize`, or `cw dev-queue requeue <T> -c <C> --stage impl --regress` for a real defect or a never-deferrable finding. Since RFC 0018 A4 (#3216) the codex review lane parks with the same reason when the confirm round after its engine pass decides `stop_confirm_must_fix`; it saves the decided verdict, so the same `approve --override-must-fix` release applies. Open-enum addition, no version bump. The posted comment body is also saved to `.cw/review-park-findings.json` so a REVIEW regress into IMPL delivers it (#3762). |
| `review_engine_unsupported_backend` | **#3216** (RFC 0018 A4) — the client sets `review.engine`, but this REVIEW lane cannot run it. `blocker.details` names the backend and one cause: `backend_unsupported` (an `opencode` REVIEW lane; its pre-flight refuses before any agent runs), `no_codex_manifest` (no longer emitted since #4332: a skill with no `cw-engine.json`, including a single-file `.claude/commands/<n>.md` engine, now runs the one-turn round of section 12.10, though rows parked before that change still carry it), `codex_not_declared` (the manifest's `backends` does not list `codex`) or `manifest_invalid` (any other manifest rejection, with `<reason>: <field_path>`). The codex lane checks at the start of its background run, before any codex call; the dispatch tick reads no git. `blocker.stage` is `"stage3_review"`, `retry_eligible: false`; routes to BLOCKED_ON_USER (disposition `review_engine_unsupported_backend`). Fix the lane config or repair the manifest (`cw review engine validate --kind manifest`), then `cw dev-queue requeue <T> -c <C>`; a row parked as `no_codex_manifest` before #4332 is released by the requeue alone. Open-enum addition, no version bump. |
| `plan_scope_drift` | Step 2.5 gate 2: the delivered diff touched more unplanned files than `.claude/scripts/check_plan_scope_conformance.py`'s allowance — `max(abs_floor, round(plan_file_count * (ratio - 1)))`, v1 defaults `ratio=1.5` / `abs_floor=5`, overridable per-repo via `[tool.cw.scope_conformance]` in `pyproject.toml` (#1779). Mechanical and pre-review: a file-set measurement taken *after impl, before review*, where `plan_deviation` is a reviewer's judgment about content raised during Stage 3. `blocker.stage` is `"stage2_impl"`, and `blocker.details` enumerates the specific unplanned paths — the operator's entire authorization surface. Distinct from the `scope_exceeded` **status**, which fires *before impl started* from the Stage-1 plan's own estimate and carries no blocker at all. |
| `agent_block` | Any other agent returned friction level BLOCK that the pipeline could not auto-resolve. A FINALIZE `/prep-pr` BLOCK whose details are review findings also posts the blocking findings as a tracker comment first (#2794); the reason and `blocker.details` are unchanged. A codex REVIEW lane's cycle-0 review prompt that cannot be sharded under the codex prompt limit (`file_too_large` or `input_too_large`) is also `agent_block`, with `retry_eligible: false`, raised before any codex call (#2867): `blocker.details` names the cause, the file when one is set and `actual_chars=<n> max_chars=<m>`. So is a fix-loop re-review delta that cannot be sharded, raised before any codex call for that cycle; its `blocker.details` also names the cycle (#2877) and notes that the fix commits through that cycle (including the commit whose delta went unreviewed) stay pushed on the branch while a requeue restarts at cycle 0 over the whole diff, re-planned from scratch. |
| `plan_unreviewable` | Plan Reviewer (spec station) returned invalid or unparseable review output, or a Step 1f.4 revision left no usable plan — needs orchestrator triage, not another auto-revision. No branch created. `blocker.stage` is `"stage1_plan"`. Also posts the persisting blocking findings as a tracker comment (#1815). On either PLAN lane (#4254) it is also the reason for invalid Plan Reviewer statuses |
| `plan_review_unconverged` | Both PLAN lanes (#4254). The Plan Reviewer still held an open blocking finding after the third revision turn. No branch created. `blocker.stage` is `"stage1_plan"`; `retry_eligible: false`; `blocker.details` lists the open findings. Also posts the findings as a tracker comment |
| `plan_review_deadlock` | Both PLAN lanes (#4254). A blocking finding's section stayed unchanged across two post-revision reviews, or the planner's dispute of it was held twice. No branch created. `blocker.stage` is `"stage1_plan"`; `retry_eligible: false`; `blocker.details` carries both sides of each deadlocked finding and the `cw dev-queue resolve <T> -c <C> --file <decisions.md>` command that releases it. Also posts the findings as a tracker comment |
| `plan_unsound` | Plan Soundness Reviewer returned a MUST_FIX (direction contradicts a codified `ARCHITECTURE.md` §7/§8 rule) in a headless run (no revision cycle runs for it). No branch created. `blocker.stage` is `"stage1_plan"`. Also posts the persisting blocking findings as a tracker comment (#1815) |
| `ambiguity_scan_unconverged` | Step 1c's ambiguity/premise scan parked for 2 consecutive rounds without converging (round cap reached). No branch created. `blocker.stage` is `"stage1_plan"`; `retry_eligible: true`; the still-open item(s) and round count are named verbatim in `blocker.details` (#1683) |
| `deferred_stub_unresolved` | Step 1c's pre-branch stub check found a `## Deferred Premises` entry still marked `PENDING` after the scan required to classify it. No branch created. `blocker.stage` is `"stage1_plan"`; `retry_eligible: true`; the unresolved stub(s) are named verbatim in `blocker.details` (#1683) |
| `scope_tier_stale` | Step 1g.0's tier re-verification found the tier last computed this invocation differs from the tier freshly recomputed from the plan's current state, which could otherwise silently skip the Large-tier operator-approval gate. No branch created. `blocker.stage` is `"stage1_plan"`; `retry_eligible: true`; `blocker.details` names both tiers with their `(files, lines, forbidden_touched)` tuples (#1815, #1897) |
| `automerge_not_armed` | Auto-merge was never armed: `arm-automerge` exhausted its bounded retries, or `gh pr merge --auto` reported success but the read-back (`autoMergeRequest`) came back null, or gh refused the `--match-head-commit` pin because the PR head differed from the verified SHA. `blocker.details` carries gh's stderr (or states the exit-0 null read-back). A `pr_conflicting:` prefix (#3861) names a PR GitHub reports conflicting; its text calls the conflict the likely cause, not a certain one. Codex's arm-time repairs (#3939), for a `changelog_merge_freeze:` or a `pr_conflicting:` refusal, change the details when they fail: a sync that did not move (a clean freeze sync re-arms instead), or moved with no `head_sha`, prefixes them with `<refusal prefix> changelog-sync ...`; a failed fetch (`pr_conflicting:` only) appends `repair not attempted: ...` with no prefix; a failed push keeps the original details and appends the push error and the local-only note (`retry_eligible: false`), with no prefix. Fires from `auto-dev-finalize.md` Step 4c's re-verification or Step 4d's reuse-path arm+verify (#1140, #2576). Variant (d) (#2625): the arm Bash call was denied by the auto-mode permission classifier before `prep_pr_finalize.py` started; `blocker.details` begins `arm-automerge blocked by the auto-mode permission classifier` and quotes the denial verbatim, and `recovery_hint` carries the head-pinned command for the orchestrator to run. |
| `gate_not_run` | **#4267** — headless impl, review or finalize: a gate job was not run, so nothing passed or failed and nothing is regressed (`auto-dev.md` Worker Execution Discipline rule 8). Emitted when a gate or push job printed `CW_GATE_JOB_NOT_RUN` (three lost jobs for one gate), when three calls for one gate errored in a row, or, on a host without the job runner, when a gate call was cut off at its tool `timeout`. A gate that ran and failed, whatever its exit code, is `agent_block`, never this reason. Impl and review: Step 2.5, Mitigation 1 and the Step 3b fix gate emit it with the values in the S2.5 or S3b gate-not-run row, and the row parks BLOCKED_ON_USER at the stage it was in. Reuse path: Step 4c.6, `pr: null` with `pr_info` set, `blocker.stage` `"stage5_post_create"`, auto-merge left as found; Step 4c.5 parks the same shape after reverting its local merge with `git reset --hard <PRE_MERGE_SHA>`. Create path: finalize's Create-path gate-not-run classifier (Step 4c) and Step 4c.1b emit it with `stage_reached` and `blocker.stage` `"stage4b_pr_create"`, `pr: null` and no `pr_info` (a dirty worktree falls back to `agent_block`). `retry_eligible: false`; `blocker.details` names the gate or push, the head, the job id and the gates not run. Parks BLOCKED_ON_USER at FINALIZE (disposition `gate_not_run`); not regress-eligible and charges no attempt. Released by the orchestrator: read `details` and `.cw/gate-jobs/*/output.log` in the row's worktree, fix what stopped the run, then `cw dev-queue requeue <T> -c <C>`. Open-enum addition, no version bump. |
| `gate_timeout` | **Legacy: no longer produced; kept for stored rows** (#3372, #3380). A row parked with it before gate jobs existed had a headless finalize gate call cut off at the foreground ceiling with the worktree clean: on the reuse path (Step 4c.6) `blocker.stage` `"stage5_post_create"`, `pr: null` with `pr_info` set and auto-merge left as found; on the create path `stage_reached` and `blocker.stage` `"stage4b_pr_create"`, `pr: null` and no `pr_info`. `retry_eligible: false`. Parks BLOCKED_ON_USER at FINALIZE (disposition `gate_timeout`); not regress-eligible and charges no attempt. Released by the orchestrator: if the row has a PR, confirm required CI is green at the head; run the gate by hand with no time limit; on a clean tree run `prep_pr_state.py gate-pass record <gate>` for a gate `detect-gates` names (record nothing for a `Step 8 ship-it` gate); then `cw dev-queue requeue <T> -c <C>`. |
| `awaiting_ci_evidence` | **#3618** — headless finalize: the base branch's committed `quality_gates.ci_evidence` maps one or more detected gates to CI checks, those gates were not run locally, and cw could not show that arming was safe, so it did not arm auto-merge. A check required on the base branch with no bypass does not on its own park the row while it is pending, missing or green (#4539). For any other mapped check, claude finalize first waits up to 30 minutes for green at the PR head; codex finalize does not wait. Fires from the Step 4c create-path check (a corrupt or unevaluated per-worktree `ci-hold`), from Step 4c.6 (`ci-reuse-plan` found a red mapped check, or the base branch declares `ci_evidence` but PyYAML is unavailable), and from Step 4d item 2c (red, or the wait ended with no green, or no arm can happen); any of them also parks when `ci-hold status` / `ci-hold release` failed. `pr: null` with `pr_info` set, `blocker.stage` is `"stage5_post_create"`, `blocker.details` begins `ci_evidence_deferred:`, `ci_evidence_pending:`, `ci_evidence_red:` or `ci_evidence_hold_error:` (one reason, four flavors); `retry_eligible: true` except `red`. Parks BLOCKED_ON_USER at FINALIZE (disposition `awaiting_ci_evidence`); not regress-eligible and charges no attempt. Released by `cw dev-queue requeue <T> -c <C>` once the mapped checks have finished; red is a CI failure, not a gate failure, and follows the `ci_failing` parked-row route. Open-enum addition, no version bump. |
| `empty_diff_no_commits` | The branch measures zero commits ahead of `origin/<default_branch>` — nothing to review or ship (#1870). Usable with the `empty_diff_blocked` status (its canonical pairing) and with plain `blocked`, for a producer that detects the condition but has not adopted the new status. `details` names the branch and the base it was measured against; `blocker.stage` is whichever of `stage2_impl`/`stage3_review` detected it. |
| `pr_already_open` | An open, unmerged PR already exists for this ticket's own feature branch (#1862). Canonical pairing for the `stale_dispatch` status; also usable with plain `blocked` for a producer that detects the condition but has not adopted the new status. `details` MUST name the discovered PR (number, URL, and review state if known) — that identity is the whole triage signal, since `pr` stays null for this status. `blocker.stage` is whichever stage detected it (`stage1_pre_flight` for the Stage 0 intake self-check). Deliberately distinct from cw's own `pr_already_open_pre_dispatch`, the `blocked_reason` its *code-side* pre-dispatch gate stamps when no agent ever ran. |
| `ticket_helper_failed` | `cw ticket snapshot --json` exited non-zero or printed unusable output. Nothing is granted. `details` carries the helper's error text and the `cw dev-queue` commands. `retry_eligible: false`. At an approval gate the stage parks with the gate status instead. See section 14. |
| `operator_unavailable` | Operator/dependency currently unreachable (e.g. locked push key, network/GitHub outage) — not a broken implementation leg. cw classifies this via `OPERATOR_UNAVAILABLE_BLOCKER_REASONS` and tags the park distinctly (RFC 0011 A1). |
| `dependency_unmerged` | This ticket was split from a dependency chain (#2233/#2213 precedent) and cannot proceed until an upstream PR merges — not a broken implementation leg. cw classifies this via `OPERATOR_UNAVAILABLE_BLOCKER_REASONS` and tags the park distinctly (RFC 0011 A1); `retry_eligible: true` (#2260). Producer prose: the intake appendix's `intake.sentinel-dependency-unmerged` section (#2321). When `blocker.depends_on_pr` carries a positive same-repo PR number, or `blocker.depends_on_pr_ref` an `"owner/repo#N"` ref naming this client's own repo (Phase F below, #3634), routing parks the row as disposition `dependency_hold` with `blocked_on_pr` set: the row frees its lane slot, and the serve tick releases it once that PR merges (a worker park follows the lane's `reap_policy`). A `depends_on_pr_ref` naming any other repo, or both fields set, arms nothing: the park ends up `awaiting_operator` with no id, and the operator holds it with `cw dev-queue hold --until-pr-merged owner/repo#N`. Without the id the park stays `awaiting_operator` and has no automatic release trigger; since #3774 it frees its lane slot once its worker is settled (its session terminal, or none named) and stays visible as `parked=` in `cw dev-queue status` until an operator requeues it. |
| `impl_comments_unreadable_after_regress` | Orientation's live tracker-comment fetch failed after this IMPL entry was reached via `_stage_regress` (`.claude/commands/auto-dev-impl.md`) — continuing on stale cached comments would defeat the regress. cw classifies this via `OPERATOR_UNAVAILABLE_BLOCKER_REASONS` and tags the park distinctly (RFC 0011 A1); `retry_eligible: true` (#2415). |
| `tracker_tool_unavailable` | **#3055** (RFC 0018 S3) — an opencode PLAN or IMPL session needed a tracker **write** (the plan audit-copy comment, the IMPL marker fallback) on a non-GitHub tracker, and no tool for that tracker was exposed in the session, or the call failed. The prompt forbids improvising or skipping the write. `retry_eligible: false`; `blocker.details` names the tracker, the operation and the error. A failed tracker **read** stays `plan_missing_context`. Also emitted when the tracker is unset (no `tracking.primary.system`): the prompt then says "Tracker unknown", and `cw doctor` reports the tickets binding as unknown on the lane's `harness-capabilities/<client>/<lane>/opencode` row (the `tracker-mcp/...` row before RFC 0019 H2b, #3744). |

**Old to new reason aliases (RFC 0019 H2, #3709).** `blocker.reason` is an open enum, so the rename needs no `schema_version` bump. Writers emit only the new name; every reader that classifies a reason (`is_known_blocker_reason`, and through it the warn-only validator, the `SESSION_NEEDS_ATTENTION` breadcrumb and `cw dev-queue tasks`) maps an old one through `cw.stage_preflight.canonical_reason`, so a row parked before H2 is still known. The aliases are removed one release after H2.

| Old reason | Read as |
|---|---|
| `finalize_unsupported_backend` | `stage_unsupported` |
| `codex_review_only` | `stage_unsupported` |
| `opencode_harden_not_implemented` | `stage_unsupported` |
| `opencode_plan_not_implemented` | `stage_unsupported` |
| `opencode_impl_not_implemented` | `stage_unsupported` |
| `opencode_review_not_implemented` | `stage_unsupported` |
| `opencode_finalize_not_implemented` | `stage_unsupported` |
| `tracker_mcp_gate` (a disposition, RFC 0019 H2b #3744) | `binding_unreachable` |
| `tracker_mcp_gate_blocked` (a `dispatch.tick` skip reason, #3744) | `binding_blocked` |

RFC 0019 H2b (#3744) registers `binding_unbound`, `binding_unreachable` and `binding_tool_missing` (the tick-side binding reachability park dispositions, see `docs/events.md`) and the skip reason `binding_blocked` beside `stage_unsupported` in the advisory known-reason registry, so the two legacy strings above resolve to known names. They are dispositions and skip reasons, not emitted `blocker.reason` values: the row's `blocked_reason` stays `tracker_mcp_unavailable_pre_dispatch`.

The capability reasons keep their names: `clean_review_unsupported_backend`, `review_engine_unsupported_backend` and `repair_entry_unsupported_backend` and `base_unsupported_backend`.

`blocker.reason` is an **open enum** — the producer may add new reasons without a `schema_version` bump. Consumers MUST treat unknown reasons as opaque strings and surface verbatim. (Unlike `status`, which is closed: see §4 and §8.)

**Warn-only known-reason registry (#2097).** `cw.auto_dev_result.schema` carries `KNOWN_BLOCKER_REASONS`, the set of reasons cw and the producer skills are known to emit today. It is **advisory, never a gate**: a reason outside it still parses, is still stored, and is still surfaced verbatim exactly as the open-enum contract requires — cw additionally logs `blocker_reason_unknown reason=<value>` at WARNING, appends ` (unrecognized)` to the `session.needs_attention` breadcrumb, and prefixes the value with `?` in `cw dev-queue tasks`' REASON column. This exists because an *invented* reason reads exactly like a documented routing code to an operator, which is how #2097 escalated. A producer that genuinely wants a reason outside the registry declares it by prefixing the value with **`x_`** — the explicit freeform namespace, which suppresses the warning and the flags. Adding a registered reason requires no `schema_version` bump (the enum is still open); it is an edit to `KNOWN_BLOCKER_REASONS` plus the table above. `tests/test_agent_comment_provenance.py`'s `test_every_documented_reason_is_registered` enforces only one direction — every reason documented in `.claude/commands/auto-dev.md`'s table must be a member of `KNOWN_BLOCKER_REASONS` — not the reverse: registering a reason here does not require a matching row in that table (several registered reasons, including `push_auth_failed`/`operator_unavailable`, currently have none; `dependency_unmerged` has had a row since #2321).

#### Phase B fields (orchestrator routing context)

| Field | Type | Notes |
|---|---|---|
| `exception_type` | string \| null | Producer-side exception class name when the blocker originated from a raised exception. Free-form; consumers surface verbatim. |
| `message` | string \| null | Single-line summary of the blocker suitable for notification text. Distinct from `details` (which is verbatim multi-line context). |
| `recovery_hint` | string \| null | Producer's suggestion for the recovery action — typically what the orchestrator should try next. Free-form text. |

All three are optional. Producers SHOULD populate them when the underlying failure has a structured exception; they MAY remain null for blocker reasons that don't map to an exception (e.g. soft-blocks like `review_blocked`).

#### Phase E fields (queue-aware retry semantics)

| Field | Type | Notes |
|---|---|---|
| `retry_eligible` | bool \| null | `true` when the orchestrator MAY re-dispatch this ticket without triage. `false` when orchestrator triage is required (MUST_FIX persistence, scope ambiguity, etc.). `null` means the producer didn't commit either way — consumer defaults to orchestrator triage. |
| `retry_delay_seconds` | int \| null | Suggested backoff before re-dispatch when `retry_eligible=true`. Non-negative. Set to `null` to mean "no specific delay required". Invariant: a non-null `retry_delay_seconds` REQUIRES `retry_eligible=true`. |

The pair encodes three policies:
- **Retry now**: `retry_eligible=true`, `retry_delay_seconds=null` — transient or no-backoff failures.
- **Retry after delay**: `retry_eligible=true`, `retry_delay_seconds=N` — CI timeouts, classifier non-determinism (issue #183), rate-limit hits.
- **Orchestrator triage required**: `retry_eligible=false`, `retry_delay_seconds=null` — semantic blockers where another try with the same input won't help.

#### Phase F field (dependency id, #2321)

| Field | Type | Notes |
|---|---|---|
| `depends_on_pr` | int \| null | Only meaningful with `blocker.reason: "dependency_unmerged"`. The bare same-repo number of the upstream PR that must merge first: a positive integer (not a string, not `owner/repo#N`; `bool`, `0`, negatives, floats and digit strings are rejected). Defaults to `null`. Routing reads it from the raw blocker dict, never from `details` prose, and ignores it for any other reason. When set, the park is stamped disposition `dependency_hold` with `blocked_on_pr` set and frees its lane slot; omit it and the park stays an `awaiting_operator` hold that keeps its slot only while its worker is live or its claim unsettled (#3774). For a PR named as `owner/repo#N`, use `depends_on_pr_ref` instead (never both). A ticket id is not supported. |
| `depends_on_pr_ref` | string \| null | Only meaningful with `blocker.reason: "dependency_unmerged"` (#3634). The upstream PR as `"owner/repo#N"` (N a positive number with no leading zero). Mutually exclusive with `depends_on_pr`: both set and routing stamps no id. Defaults to `null`. Accepted for an auto-release only when `owner/repo` is the holder's own repo (compared case-insensitively); routing stamps it as given and the stale-dispatch registrar normalises an own-repo ref to a same-repo hold. A ref to any other repo leaves the park `awaiting_operator` with no id and pages `session.needs_attention` with `paused_status: dependency_ref_not_own_repo`; the operator holds it with `cw dev-queue hold <T> --until-pr-merged owner/repo#N -c <C>`. A worker may cite a cross-repo dependency in `details`, but only an own-repo ref arms the auto-release. Ticket ids are not supported. |

### 4.3 `next_actions` Vocabulary

Advisory only. cw acts on these without parsing prose.

| Action | When | Consumer behavior |
|---|---|---|
| `wait_for_ci` | `status = shipped` (always — `shipped` normally implies auto-merge enabled per §4.1) | cw polls CI; on success the orchestrator job is done, unless `pr.auto_merge` is `false`: then CI success does not merge the PR and the job is not done. If the UI-evidence gate held the arm, act on the accompanying `attach_ui_evidence_and_enable_automerge` or `attach_ui_evidence` entry and its friction (next rows). If the repo's `.claude/project-config.yaml` declares `pr.auto_merge: false`, the PR is left open for a manual merge; that case adds no `next_actions` entry or friction of its own. |
| `attach_ui_evidence_and_enable_automerge` | `status = shipped` after the UI-evidence gate held the arm on an unarmed PR, and the repo allows auto-merge (`check-automerge-allowed`, #3997) (#3543): `pr.auto_merge: false`, friction `ui_evidence_missing` or `ui_evidence_unreadable` (the diff, or the PR body when there are UI files, could not be read) | Always follows `wait_for_ci`. The PR has UI files and no embedded media. The orchestrator embeds the evidence in the PR description and arms with `~/.claude/scripts/prep_pr_finalize.py arm-automerge <PR number> --repo-path <worktree> --head-sha <head-sha>`; if that refuses, the PR stays open for a human. |
| `attach_ui_evidence` | codex FINALIZE (#3543): the gate fired on a PR that was already armed, `pr.auto_merge: true`, friction `ui_evidence_missing_on_armed_pr` beside `ui_evidence_missing` or `ui_evidence_unreadable`; or the gate held an unarmed PR and the repo disallows auto-merge (`pr.auto_merge: false`, or an enforced CI-evidence hold, #3997), friction `ui_evidence_missing` or `ui_evidence_unreadable` only | Always follows `wait_for_ci`. cw does not disarm an armed PR. The orchestrator embeds the evidence in the PR description; on a disallowed PR it must not enable auto-merge. |
| `user_approve_plan` | `status = plan_pending_approval` | Notify the orchestrator that a large-scope plan is in Linear awaiting approval (the gate recipe usually clears it first; for `scope_hint: large` the orchestrator notifies the human instead of approving). |
| `user_approve_review` | `status = review_pending_approval` | Notify the orchestrator that a branch is pushed for review (the gate recipe usually clears it first; for `scope_hint: large` the orchestrator notifies the human instead of approving). |
| `requeue_stage_finalize` | `status = review_pending_approval`, finalize Step 4.0b park with reason `tip_check_fetch_failed` (#2910) | The tip check could not fetch origin. Once the network or credential cause is fixed, `cw dev-queue requeue <T> -c <C> --stage finalize` re-runs finalize, which re-checks the tip. No review round runs and the convergence ledger is untouched. An agent may run it unless the row carries `scope_hint: large`. |
| `resolve_merge_gate` | `status = merge_gate_blocked` | Notify the orchestrator that the prior pipeline PR must merge first. The orchestrator then requeues the ticket (`cw dev-queue requeue`) once it lands; no blind automatic re-dispatch exists. |
| `close_issue_as_completed` | `status = no_op` | Close the ticket as already completed (the work was a no-op because the system is already in the desired state). Consumer chooses how to close — Linear "Done", GitHub `gh issue close --reason completed`, etc. |
| `user_resolve_ambiguities` | `status = ambiguities_pending_resolution` | Notify the orchestrator that the ambiguity scan surfaced questions requiring disposition. The `ambiguities` array holds the structured questions. The orchestrator answers them from the ticket's sources of truth (escalating only a genuine product/scope fork) and records the answers with `cw dev-queue resolve <T> -c <C> --file <decisions.md>`, which requeues the row itself. An answer on the ticket settles nothing. |
| `user_verify_premises` | `status = premises_pending_verification` | Notify the orchestrator that one or more premises must be verified before the plan can proceed. The `premises` array holds the structured entries. The orchestrator verifies them and records the results with `cw dev-queue resolve <T> -c <C> --file <decisions.md>`, which requeues the row itself. A result on the ticket settles nothing. |

Empty list for terminal-reject (`scope_exceeded`, `forbidden_area`, `blocked`), with two `blocked` exceptions: a pre-flight block (`stage_reached = stage1_pre_flight`, e.g. the Origin Sync gate, #226) MUST carry a non-empty `next_actions` drawn from `{sync_local_main, manual_intervention}`, and a blocked result whose actions all start with a `user_resolve_*` / `user_decide_*` / `user_verify_*` prefix is a paused-for-human shape, not a terminal reject (#328). `stage_complete` and `merge_pending` carry no defined actions (typically empty). For `shipped`, `next_actions` always contains `wait_for_ci` — and `wait_for_ci` MUST NOT appear on any other status. For `ambiguities_pending_resolution` and `premises_pending_verification`, `next_actions` is non-empty. `next_actions` is otherwise an open vocabulary — parsers MUST pass unknown actions through unchanged (do not act on them, do not reject the payload).

### 4.4 `ambiguities` and `premises` payload arrays (v4)

Both `ambiguities_pending_resolution` and `premises_pending_verification` (§4.1) carry structured context arrays at the top level of the sentinel payload.

| Field | Status | Notes |
|---|---|---|
| `ambiguities` | `ambiguities_pending_resolution` | Non-empty list of ambiguity entries. Each entry typically carries `question`, `plan_assumption`, `alternatives`, `why_it_matters`, `ticket_evidence`; **treat all keys as best-effort** (§4.4 / A3 decision, issue #191). |
| `premises` | `premises_pending_verification` | Non-empty list of premise entries. Each entry carries at minimum a description (key may be `premise` or `claim`) and producer-supplied verification context (any of `verify_by` / `plan_depends_on_it_for` / `evidence_in_ticket` / `how_to_verify` / `verified` / `resolution` / `impact` / `impact_reason`); **treat all keys as best-effort**. |

**Producer note (#1192, no schema change):** as of this ticket, a headless plan-stage run's `premises` array on a `premises_pending_verification` sentinel contains only premises the plan-stage agent could **not** self-verify with authoritative evidence in the same session (official docs, `--help` output, source, or a quoted command invocation + output). Premises the agent settled itself are excluded from this array; they are instead recorded in the persisted plan body under a `## Self-Verified Premises` section and cited in `friction_highlights`. This is a producer-side inclusion-criteria change only — the array's shape, the `claim`/`premise` key union, and the parser's shape-only validation (§4.4 A7, `_reject_empty_claim_premises`) are unchanged.

**Producer note (#2432, no schema change):** the `premises` array also excludes items the plan-stage agent classified `Impact: NONE` with a non-empty `Impact-Reason:` sub-bullet (a validly-exempting item per the Impact gate — a bare `NONE` without one, or a malformed `Impact:` token, is NOT excluded and remains subject to ordinary `Verified`-based routing). Those items are folded into `## Self-Verified Premises` and cited in `friction_highlights`, mirroring #1192's self-verified-this-session exclusion. **Wire shape when one nonetheless reaches the array (R5):** the same defense-in-depth reasoning as #1325's producer/parser split applies below — should a validly-exempting item leak onto the wire anyway (the producer-prompt partition above does not cover every path, mirroring #1325's pre-existing-resolution gap), it carries `impact: "none"` **paired with** a non-empty `impact_reason` string transcribing the plan's `Impact-Reason:` sub-bullet text; an `impact: "none"` item with no (or a blank) `impact_reason` key is not a validly-exempting item on the wire either, mirroring `verified`/`resolution`'s pairing exactly.

**Producer note (#1411, no schema change):** the `premises` array also excludes premises the plan-stage agent closed via a **pre-existing binding resolution** (the Step 4a Resolution gate in `auto-dev-plan.md`): the Product Manager Reviewer's `Resolution:` sub-bullet whose identifier (`R<n>` or `row:<round>`) exists in the live binding set — an item of the body section that binds, else of the newest binding resolutions comment, or a dev-queue `operator_resolutions` entry — and whose quoted text is a verbatim substring of it. Those items are folded into `## Self-Verified Premises` and cited in `friction_highlights` as `self-verified premise (binding resolution): …`; a `Resolution:` that fails verification is NOT excluded and follows ordinary `Verified`/`Impact` routing. **Wire shape when one nonetheless reaches the array:** `verified: true` (strict JSON boolean) paired with a non-empty `resolution` string naming the identifier and quote — the key is `resolution`; `resolves` (the key quoted in #1325's evidence) is not an alias, and a `verified`-only or `resolution`-only item stays parked.

**Producer note (#2343, no schema change):** a self-verified exclusion from the `premises` array now requires a well-formed `Observed-at`, `Kind` and `Tool-call` stamp within the dispatch window (checked by `.claude/scripts/check_premise_evidence.py`, which validates shape and freshness only, not that the quoted call ran). A stale carried-forward or unbound premise therefore appears in `premises` as an ordinary `unverified` item instead of staying excluded. This is a producer-side inclusion-criteria change only; the array's shape and key union are unchanged.

**Parser note (#1325, no schema change):** #1192 above already excludes most self-verified-this-session premises from the emitted array at the producer-skill level. The parse-boundary coercion documented in the "Parse-boundary coercions" table (§6) is defense-in-depth for the case #1192 does not cover: a premise resolved by a **pre-existing** binding resolution the producer maps onto (`verified: true` + a non-empty `resolution` string), rather than fresh in-session verification. The producer-prompt companion change landed in #1411 (see the Producer note above): the plan-stage partition now closes such premises at the source, and this coercion remains the safety net for any that still reach the wire. The identical defense-in-depth shape covers a premise item that reaches this sentinel carrying `impact: none` **paired with a non-empty `impact_reason`** despite the producer-prompt partition above — see the coercion table row and Note (A16, §8) below (#2432); an `impact: none` item missing (or with a blank) `impact_reason` is not covered by this coercion and is left in the array as an ordinary open premise item.

**Cross-field invariants (enforced by parser):**
- `status='ambiguities_pending_resolution'` requires `ambiguities` non-empty (A5).
- `status='premises_pending_verification'` requires `premises` non-empty (A5).
- Both statuses require `next_actions` non-empty (A2).
- Both statuses prohibit `branch` (pre-branch, A4) and require `scope.lines_actual=null` (pre-impl, A4).
- Both statuses require `schema_version >= 4` (A1).
- Each ambiguity item's question must be a non-empty, non-whitespace string; empty-question items are filtered at the parse boundary, and an all-empty/missing array coerces to a labeled synthetic placeholder that parks the ticket visibly as a producer glitch (**A6**, #953).
- Each premise item's claim (key `claim` or `premise`) must be a non-empty, non-whitespace string; empty-claim items are filtered at the parse boundary, and an all-empty/missing array coerces to a labeled synthetic placeholder that parks the ticket visibly as a producer glitch (**A7**, #962).

**Consumer guidance:** Key off `result.status` directly — these are now canonical statuses. Route `user_resolve_ambiguities` / `user_verify_premises` via `next_actions`. The `ambiguities` and `premises` arrays hold the structured entries for the orchestrator to adjudicate (and, for a genuine product/scope fork, to present to a human).

**Migration note:** Before v4, these values were emitted by the producer but not recognized by the parser — they routed through synthetic `BlockedResult` with `reason=status_unknown`. Skills that previously keyed off `extract_block` raw JSON (`/cw-followup`, `/cw-validate-result`) can now use the typed `result.status` directly. The `result.ambiguities` / `result.premises` fields carry the same data that was previously accessed via raw JSON. Promoted via #191.

### 4.5 Contract element manifest (RFC 0018 S1)

[ADR-0030](adr/0030-one-skill-per-stage.md) governs stage ownership. Tagging
and rendering below describe today's command paths. Once a stage migrates,
its entry commands delegate to one tracked skill and each adapter delivers
that skill and task context. Keep the manifest checks for remaining callers.
The result schema, evidence checks and publication paths still apply.

**Prepared REVIEW rounds (RFC 0030 S2).** Claude confirmation and Codex
review receive one inline procedure from `cw-stage-review/SKILL.md` and
its `references/posting.md`. cw looks for the directory under the worktree's
`.claude/skills`, then `~/.claude/skills` (including installer links), then
the wheel's `cw/data/skills`, then the editable cw checkout's `.claude/skills`.
Only absence permits moving on. The entry frontmatter requires
`name: cw-stage-review` and `cw-stage-version: 1`. cw expands the single
`{{references/posting.md}}` inclusion and binds `{{name}}` slots once as
literal data. Every shard uses the same verified snapshot. Missing, blank,
unreadable, invalid or changing assets and missing or unknown slots stop
the round before launch with `codex_review_unparseable` and the asset cause.

The session returns `SessionRoundDocument`. cw checks the pinned commit
and reviewer evidence. Only the surrounding stage publishes `AutoDevResult`.
RFC 0030 R1–R3 own roster and engine migration, fixes and the outer launcher
switch. M1–M3 own the other stages. RFC 0029 loop policy and the proof gates
in #4333 and #4608–#4611 remain in force.

The stage contract lives as prose in thirteen command docs: `.claude/commands/auto-dev.md`, the intake, plan, impl, review and finalize docs with their appendices, `prep-pr.md` and `ship-it.md`. Each contract element carries a stable id in a single-line tag, `<!-- el: <scope>.<slug> -->`. The tag is a whole line at column 0, directly above the element's heading or bold-lead, never inside a fence, a table or mid-paragraph. The scope is one of `orch`, `intake`, `plan`, `impl`, `review`, `finalize`, `prep-pr` or `ship-it`, and it names the stage rather than the file.

**Ranges (RFC 0018 A3, #3058).** An element body may be bracketed by `<!-- el-begin: <scope>.<slug> -->`, a whole column-0 line directly above the element's `el:` tag, and `<!-- el-end: <scope>.<slug> -->`, a whole line after a blank line, directly before the next tag (two adjacent ranged elements read `el-end X`, `el-begin Y`, `el: Y`). The begin and end carry the id of the tag between them. The scanner reports `range_unpaired`, `range_nested`, `range_id_mismatch` and `range_in_fence`, and a second range for one id is `tag_duplicate`; an `el-end` line is exempt from the anchor rule. `strip_doc_tags` drops all three strict tag forms. A range makes the body a *neutral block*: `cw.contract_manifest.render_stage_prompt(stage, backend, docs_root=...)` renders a codex plan, impl or finalize prompt from the ranged blocks of `auto-dev-plan.md`, `auto-dev-impl.md`, `auto-dev-finalize.md`, `prep-pr.md` and, when it is tagged, `ship-it.md`, wrapped in a small glue and the sentinel framing imported from the opencode runner. Blocks are verbatim doc text. A body that names Claude-only machinery stays unranged, and `CLAUDE_ONLY_DENYLIST` (14 literal, case-sensitive tokens) is checked at runtime on the whole output; a hit raises `RenderError`. The renderer serves codex only, for `plan`, `impl` and `finalize`. A block is rendered when its id is in the stage's needed set (`needed_element_ids`: the ids of that stage whose codex cell is not `not-applicable`) and its codex cell is not `deferred` to the RFC 0017 ticket (#3216); flipping that cell later renders the block with no doc change. Three goldens, `tests/fixtures/contract_render/<stage>-codex.txt`, pin the renders. After an intended change to a ranged block, regenerate them with `CW_UPDATE_GOLDEN=1 uv run pytest tests/test_contract_render.py`. `docs_root` is the repo-tracked `.claude/commands` copy, never `~/.claude/commands`.

`src/cw/data/contract_manifest.yaml` gives every id one disposition per backend (`claude-native`, `codex`, `opencode`): `implemented`, `fails-closed`, `deferred` or `not-applicable`, each citing a code, text, prompt or doc reference, or a ticket. Ticket references are format-checked only. Every `Status` value (§4.1) and every known `blocker.reason` (§4.2) must sit in some element's `covers` list. `src/cw/contract_manifest/` holds the models, the tag scanner, the reference resolver and the checker, and its package docstring states the element unit and id rules. `tests/test_contract_manifest.py` fails on any gap. No codex cell is `fails-closed` (RFC 0018 D1, #3064): every codex stage has an `implemented` cell citing the cw-run gate that carries it.

**The authoring rule: tag every new contract rule.** A new rule in a command doc gets a tag, plus a manifest element that lists all three backends. A new `Status` value or `blocker.reason` goes in some element's `covers`. Add the tag on its own line and change no prose, so the doc still equals its untagged text once the tags are stripped. A new neutral range must be denylist-clean and placed as described above (`el-begin` as `<!-- el-begin: <scope>.<slug> -->`, `el-end` as `<!-- el-end: <scope>.<slug> -->`), and the doc must still equal its untagged text once the tags are stripped.

---

## 5. Health Aggregation

Every agent prompt in headless mode (plan, impl, reviewers, fix-loop, prep-pr) MUST emit both the Friction Report and the Health Check block:

```
## Health Check
- **Context usage**: <rough % or HIGH/MEDIUM/LOW>
- **On-spec confidence**: HIGH | MEDIUM | LOW
- **Shortcuts taken under pressure**: [list or NONE]
- **Could work be incomplete?**: NO | MAYBE | YES (explain)
- **Recommendation**: PROCEED | EXIT_FOR_HUMAN_REVIEW
```

### 5.1 Aggregation Rule

Long `--print` sessions accumulate context silently. The skill main session aggregates across all agent reports and downgrades the outcome:

- **Small + clean review + all agents healthy** → `shipped`.
- **Small + clean review + any degraded agent** → downgrade to `review_pending_approval` (branch pushed, no PR). Set `health.downgrade_applied: true`.
- **Large path** is unchanged (already exits at S3); the full health summary still rides in the result payload.

A degraded agent is one that returned ANY of:
- `On-spec confidence: LOW`
- `Could work be incomplete?: MAYBE` or `YES`
- `Recommendation: EXIT_FOR_HUMAN_REVIEW`

**Scan scope:** every agent that ran to completion in the pipeline — plan, impl, each reviewer in the parallel review fan-out, every fix-loop cycle (cycles 1–5, all included), and prep-pr. A fix-loop cycle that itself reports degradation triggers `downgrade_applied`; this is independent from `fix_loop_escalated` (§5.2). If an agent did not emit a Health Check block at all, treat that agent as degraded — missing data is not healthy data.

### 5.2 `health` Subfields

| Field | Notes |
|---|---|
| `lowest_agent_confidence` | `HIGH` \| `MEDIUM` \| `LOW` — minimum across all agent reports. `null` accepted only on pre-impl exits (`stage1_plan` / `stage1_pre_flight`, #416); required non-null at every later stage. |
| `any_incomplete_risk` | `true` if any agent reported `MAYBE` or `YES` for `Could work be incomplete?`. |
| `shortcuts` | Flat list of all `Shortcuts taken under pressure` entries across agents. |
| `recommendation` | `PROCEED` if all agents recommended PROCEED; otherwise `EXIT_FOR_HUMAN_REVIEW`. |
| `downgrade_applied` | `true` only when the §5.1 rule actually downgraded `shipped` → `review_pending_approval`. |
| `fix_loop_escalated` | `true` when the fix loop tripped cycle 3+ or scope-grew at any cycle (see gate row in §2). Independent from `downgrade_applied`. |
| `agent_health_summary` | **Phase C** — per-agent breakdown. See §5.3. Optional; defaults to empty list. |

`downgrade_applied` and `fix_loop_escalated` are distinct signals — a run can have either, both, or neither.

`health.shortcuts` items are filtered the same way (blank entries dropped at the parse boundary, no placeholder — A8, #1130).

### 5.3 `health.agent_health_summary` — Phase C per-agent breakdown (issue #174)

For the structured Codex review and Claude confirm roles, a completed
`degraded` review contributes MEDIUM confidence and `any_incomplete_risk:
true`. Its detail remains visible. On an otherwise clean review this yields
`PROCEED`, so a missing optional mutation check cannot force a requeue.
A `failed` role contributes LOW confidence and `EXIT_FOR_HUMAN_REVIEW`.
Execution failures and blocking findings retain their own routing.

**Gap addressed:** When the §5.1 health aggregation rule downgrades to `review_pending_approval`, the orchestrator sees `health.downgrade_applied=true` and `health.lowest_agent_confidence=LOW` but cannot tell *which* agent caused the degradation — a retry targeting the specific agent is not possible without that detail.

**`agent_health_summary`** is an array of per-agent snapshots collected across all agents that ran during the pipeline (plan, impl, reviewers, fix-loop cycles, prep-pr):

```json
"health": {
  "lowest_agent_confidence": "MEDIUM",
  "any_incomplete_risk": false,
  "shortcuts": [],
  "recommendation": "PROCEED",
  "downgrade_applied": false,
  "fix_loop_escalated": false,
  "agent_health_summary": [
    {"agent_id": "plan-reviewer-xyz", "confidence": "HIGH", "scope": "small"},
    {"agent_id": "impl-agent-abc", "confidence": "MEDIUM", "scope": "large"}
  ]
}
```

Each entry:

| Field | Type | Notes |
|---|---|---|
| `agent_id` | string | Producer-assigned identifier for the agent. Free-form; consumers surface verbatim. |
| `confidence` | `"HIGH"` \| `"MEDIUM"` \| `"LOW"` | The agent's self-reported `On-spec confidence` from its Health Check block. |
| `scope` | string \| null | Scope tier the agent was operating under. Expected values `"small"` / `"large"`; free-form string to tolerate producer-side drift. `null` for agents without a scope concept (e.g. plan-reviewer). |

**Advisory optional field.** Absent (empty list) on payloads from producers that predate Phase C. No schema version bump required (§8). Consumer use case: filter entries with `confidence=LOW` or `scope=large` to target retries.

`agent_health_summary` entries with a blank `agent_id` are dropped at the parse boundary (A8, #1130) rather than coerced to a placeholder, for the same reason as above.

---

## 6. Failure Modes for the Parser

The skill can fail to emit a complete sentinel block. cw must handle:

1. **No `<<<AUTO_DEV_RESULT` sentinel anywhere** — skill crashed before the emit step, or the run was not headless. The parser first attempts the **loose fallback** (see below); if that also fails, treat as `blocked` with synthetic blocker `{stage: "unknown", reason: "no_result_emitted", details: <last-N-lines-of-stdout>}`.
2. **Opening sentinel present, closing sentinel missing** — skill crashed mid-emit. Same handling as (1), but the loose fallback does NOT apply (the open sentinel takes precedence).
3. **Block present but JSON does not parse** — skill bug. Same handling as (1); include the raw block in `details`.
4. **`schema_version` higher than parser supports** — skill upgraded ahead of cw.
   - **One-version look-ahead (`schema_version == max_supported + 1`):** best-effort parse using the current max schema. A `WARNING` is logged naming the skew. The result is usable — proceed with normal routing. This handles the self-ship skew where a schema-bump PR ships while the running parser is still at N (issue #395).
   - **Two or more versions ahead (`schema_version >= max_supported + 2`), missing, or non-int:** surface verbatim and refuse to act on `next_actions`; do not auto-merge or auto-route. Reason code: `schema_version_unsupported`.
5. **Unknown `status` value** — same as (4). The closed enum in §4.1 covers all recognized values including `ambiguities_pending_resolution` and `premises_pending_verification` (promoted to canonical status in v4 via #191). Any value outside this set routes through `reason=status_unknown`.
6. **Multiple complete sentinel blocks in one invocation's stdout** — skill bug (the contract is exactly one per invocation; see §3.1). Same handling as (1), with `reason: "multiple_result_blocks"` and `details` containing the count and the LAST block's raw payload.

### Loose fallback (GitHub #337)

The skill occasionally emits the payload in a plain code fence without the `<<<AUTO_DEV_RESULT` / `AUTO_DEV_RESULT>>>` markers:

```
All done. Emitting the headless sentinel:

```json
{"schema_version": 2, "status": "shipped", ...}
```
```

The parser tolerates this format. When no sentinel markers are found and the opening sentinel is absent, the parser scans for the **last** `` ```json `` or `` ``` `` fenced block whose inner JSON parses as a dict containing both `schema_version` and `status`. If found, it is treated identically to a normally-framed block. A warning is logged.

**The markers are still required in the skill contract.** The loose fallback is a consumer-side safeguard, not an invitation to omit markers. Skill implementations must emit `<<<AUTO_DEV_RESULT\n{...}\nAUTO_DEV_RESULT>>>`.

Parser must NEVER act on a partial parse — if any of the above fire, treat the run as blocked and require orchestrator attention.

### Parse-boundary coercions

The parser applies several pre-validation coercions before handing the payload to Pydantic. Each coercion targets a known producer-drift pattern: a field combination that the model correctly rejects, but that arises from a well-understood producer bug rather than a genuinely ambiguous payload. These coercions are scoped tightly — they fire only for the specific `status` + `stage_reached` shapes where the producer bug has been observed. They do NOT apply to `shipped` or `blocked` (where the same field contradictions are genuinely ambiguous and should fail loudly).

| Coercion | Trigger | Action | Issue |
|---|---|---|---|
| `no_op` + stray `pr` / `branch` / `commits` | `status=no_op` and `pr`, `branch`, or `commits` is non-null/non-empty | Set `pr=null`, `branch=null`, `commits=[]` | #367 |
| `blocked` + stray `next_actions` | `status=blocked` and `next_actions` is non-empty with non-user-directed verbs (not `user_resolve_*` / `user_decide_*` / `user_verify_*` prefixes; not `stage_reached=stage1_pre_flight`) | Drop `next_actions` (set to `[]`), preserve `blocker` | #371 |
| `blocked` + non-null `pr` | `status=blocked` and `pr` is non-null (FINALIZE created a PR then couldn't merge — CI pending). Skipped when `health.downgrade_applied=true` (would trade one validation failure for another under §5.1) | **Rewrite `status` to `merge_pending`**; set `blocker=null`, `next_actions=[]`, preserving the PR URL instead of recording a failure | #899 |
| `no_op` + stray `scope.lines_actual` | `status=no_op` and `stage_reached ∈ {stage1_pre_flight, stage1_plan}` and `scope.lines_actual` is non-null | Set `scope.lines_actual=null` | #399 |
| terminal-reject strays | `status ∈ {scope_exceeded, forbidden_area}` and `branch`/`commits` non-null/non-empty, or `scope.lines_actual` non-null on a pre-impl stage | Set `branch=null`, `commits=[]`; null `scope.lines_actual` (pre-impl only) | #430 |
| pre-impl `lines_actual=0` | any status; `stage_reached ∈ {stage1_pre_flight, stage1_plan}` and `scope.lines_actual` is exactly `0` (other non-null values still hard-error) | Set `scope.lines_actual=null` | #416 |
| `shipped` missing `wait_for_ci` | `status=shipped` and `next_actions` lacks `wait_for_ci` | Append `wait_for_ci` to `next_actions` | #417 |
| near-miss `stage_reached` label | `stage_reached` is non-canonical but starts with a known `stage<1-5>` prefix (e.g. `stage4_pr_creation`) | Coerce to that stage's canonical value; genuine garbage (no stage prefix) still rejects | #748 |
| empty-question ambiguity items | `status=ambiguities_pending_resolution` and one or more ambiguity items have a null/empty/whitespace question | Drop the empty item(s); if none remain, inject labeled placeholder `{"question": "(producer emitted no usable ambiguity … see #953)"}` | #953 |
| empty-claim premise items | `status=premises_pending_verification` and one or more premise items have no usable `claim`/`premise` text | Drop the empty item(s); if none remain, inject labeled placeholder `{"claim": "(producer emitted no usable premise … see #962)"}` | #962 |
| resolved premise items downgrade | `status=premises_pending_verification` and one or more premise items carry `verified: true` (strict JSON boolean, no string/int tolerance) AND a non-empty `resolution` string mapping to an adopted/binding resolution | Drop the resolved item(s); if none remain, **rewrite `status` to `stage_complete`**, clear `premises` to `[]`, drop the stale `user_verify_premises` next_action (other actions untouched), and cite each dropped premise's claim + resolution in `friction_highlights` | #1325 |
| no-impact premise items downgrade | `status=premises_pending_verification` and one or more premise items carry `impact` normalized (strip+lower) to exactly `none` **AND** a non-empty `impact_reason` string (dual-condition, mirroring #1325's `verified`+`resolution` pairing — an `impact: none` item with no/blank `impact_reason` does NOT trigger this row) | Same three-outcome shape as #1325's row: drop the impact-exempt item(s); if none remain, **rewrite `status` to `stage_complete`**, clear `premises` to `[]`, drop the stale `user_verify_premises` next_action (other actions untouched), and cite each dropped premise's claim + `impact_reason` in `friction_highlights` | #2432 |
| blank items in commits / friction_highlights / next_actions / health.shortcuts, or blank agent_id in agent_health_summary entries | any status; an array item is a blank string (or an agent_health_summary entry has a blank agent_id) | Drop the blank item(s)/entry(ies); no placeholder is injected — these fields carry no status-gated non-empty invariant | #1130 |

All coercions log a `WARNING` with the affected field names and ticket ID. The model-level invariants remain strict — coercion happens only at the parse boundary so existing test coverage for the invariants is unaffected.

---

## 7. Resume Protocol (Reserved — Not Yet Specified)

Resume (`--resume`) is **not yet specified**. Tracked in global-claude#2 and cw#59. No contract exists until those issues ship.

Until then, cw must treat all non-terminal exits as orchestrator-driven recovery: the orchestrator requeues the ticket (`cw dev-queue requeue`, `cw dev-queue drain`, or `cw session send` to the live session) or skips it. Consumers MUST NOT implement speculative resume handling against any draft mechanism (file-injection, env var, etc.) — when this section is filled in, the contract will be authoritative and will not pre-honor guesses.

---

## 8. Versioning

`schema_version: 9` is the current contract. Parsers also accept `schema_version: 1` through `8` during the rollout window.

**Version history:**

| Version | Changes |
|---|---|
| 1 | Initial contract. |
| 2 | Added `no_op` status (§4.1) and `close_issue_as_completed` advisory action (§4.3). v1-tagged payloads with `status=no_op` are rejected as `validation_failed`. |
| 3 | Added `stage1_pre_flight` value to `stage_reached` enum (§3.3) and `none` value to `plan_source` enum (§3.3). Used together for pre-flight no_op exits. Parsers also accept this pair under v2 as a one-time rollout exception (the skill emitted them at v2 before the parser caught up — see #103). Also added `github_issue_existing` to `plan_source` (the post-Linear analog of `linear_existing`; treated identically). Accepted under v2 and v3 — same rollout-exception treatment, since the producer emits this value at v2 today (see #190). |
| 4 | Promoted `ambiguities_pending_resolution` and `premises_pending_verification` from §4.4 interim states (not in closed enum) to canonical `Status` values (§4.1). Added `ambiguities` and `premises` top-level fields with cross-field invariants (non-empty when corresponding status is set, §4.4). Added `user_resolve_ambiguities` and `user_verify_premises` to §4.3 vocabulary. v3-tagged payloads with either new status are rejected as `validation_failed`. Tracked in #191. |
| 5 | Added the optional `review.agents_run` int (§3.3) — count of reviewer agents that ran, reconciled against the executor-neutral review-verdict contract's `agents_run` list (#1237). Defaults to `0`; v1-v4 payloads that omit it parse unchanged — no schema_version bump was required to introduce it (purely advisory at the time). The review-verdict model group itself (`Finding`, `EscalationMetadata`, `ReviewVerdict`, ...) lives in `cw.review_findings` / the `.claude/review-verdict.json` artifact (#1108), not the sentinel block. (#1194 later graduated `agents_run` to a required-non-zero signal for one opt-in downstream consumer — see Note A9 below; that graduation itself required no further bump.) |
| 6 | Added the `empty_diff_blocked` status (§4.1) — a branch measured with zero commits ahead of `origin/<default_branch>` — and its canonical `empty_diff_no_commits` `blocker.reason` (§4.2, open enum, no bump of its own). Required by the "new value added to a closed enum" rule below. Accepted under **all** supported schema versions (v2-v6) as a rollout exception, same precedent as v4's `ambiguities_pending_resolution`/`premises_pending_verification`: the codex-review executor and the producer skills still stamp their pre-existing `schema_version` today, and bumping every emitter in lockstep is a larger blast radius than the status itself. Tracked in #1870. |
| 7 | Added the `stale_dispatch` status (§4.1) — this ticket already has an open, unmerged PR from an earlier dispatch — and its canonical `pr_already_open` `blocker.reason` (§4.2, open enum, no bump of its own). Also widened `stage_reached='stage1_pre_flight'`'s allowed-status set (previously `no_op`/`blocked`) to admit it: the Stage 0 intake self-check that detects the condition runs before any planning, so it has no other legal stage to report. Required by the "new value added to a closed enum" rule below. Accepted under **all** supported schema versions (v2-v7) as a rollout exception, same precedent as v6's `empty_diff_blocked`. Tracked in #1862. |
| 8 | Added the optional `plan_draft_fingerprint` string-or-null (§3.3) — the content fingerprint of the plan draft a plan-stage sentinel was emitted for. Bumped despite being optional, under the "a new optional field consumers cannot ignore without a behavior change" rule below: Checkpoint 1's Large-scope carve-out now routes on its presence and value, so a producer that omits it on a park exit hands the operator's approval to the next round bound to nothing — the failure the field exists to prevent. Pre-v8 payloads that omit it parse unchanged and default to `null`. Tracked in #2102. |
| 9 | Changed the type of the existing `review.had_real_commit` (§3.3) from `bool \| null` to the string enum `"committed" \| "no_op" \| "unknown"` (default `"unknown"`). Bumped under the "Any existing field's type or semantics change" rule below. The key name and its advisory role are unchanged. Legacy `true`/`false`/`null` payloads (v1-v8, and any in-flight stamp) are accepted on read and mapped to `committed`/`no_op`/`unknown`; the string form is accepted under all supported versions as a rollout exception, same precedent as v5-v8. Tracked in #1745. |

**Note (A6, #953):** Rejecting empty-question ambiguity items and coercing an empty/missing ambiguities array to a labeled placeholder is a parser-side strictness tightening of an existing v4 invariant — **no version bump** (consistent with the #430 `_coerce_empty_pending_array` precedent).

**Note (A7, #962):** Rejecting empty-claim/premise premise items and coercing an empty/missing premises array to a labeled placeholder is a parser-side strictness tightening of an existing v4 invariant — **no version bump** (same precedent as A6/#953 and #430).

**Note (A8, #1130):** Filtering blank items from `commits`, `friction_highlights`, `next_actions`, `health.shortcuts`, and blank `agent_id` entries from `health.agent_health_summary` is a parser-side strictness tightening — **no version bump** (same precedent as A6/#953, A7/#962, and #430). Unlike A6/A7, no placeholder is injected: none of these five fields is gated behind a status-specific "must be non-empty" invariant, so an all-blank input simply filters down to an empty list/array.

**Note (A9, #1194):** Revising an *already-existing* optional field's downstream *consumption* inside cw — a new internal automation module choosing to start reading a field that was already part of the wire contract — does **not** require a `schema_version` bump, provided the field itself is not removed/renamed, its type does not change, and no new closed-enum value is added. `gate_recipes.py`'s `auto_approve_clean_review` recipe now treats `review.agents_run` as a required-non-zero signal for its own predicate, but this is distinct from the "Bump required when" bullet below about a field "consumers cannot ignore without a behavior change" (e.g. `health.downgrade_applied`): that bullet is scoped to a field's *core-parser/wire-format* role — `health.downgrade_applied` is consumed unconditionally by every parser/orchestrator instance via the §5.1 stage-routing rule, for *all* runs, making it load-bearing for the contract itself. `agents_run`'s gate-recipe consumption is categorically different: it is one downstream automation module (`OrchestratorConfig.gate_recipes_enabled` — default-off when this note was written, default-on since v1.63.0, which changes nothing here because the module can still be switched off without any parser change) independently choosing to start treating an already-advisory field as load-bearing for its own internal predicate. No core parser behavior changes, and every other consumer of the sentinel (including cw's own stage-routing) remains free to ignore `agents_run` exactly as before.

**Note (A10, #1325):** Downgrading a `premises_pending_verification` sentinel whose every premise item is fully resolved (`verified: true` + a non-empty `resolution` string) to `stage_complete` at the parse boundary is a strictness **relaxation** — a previously-blocking/parked payload now proceeds — the opposite direction from A6/A7/A8's tightenings. **No version bump** is required: `stage_complete` is an existing enum value (not newly added), and no field is added, removed, renamed, or retyped. Same reasoning as the #899 `blocked` + non-null `pr` → `merge_pending` rewrite precedent.

**Note (A12, #1779):** Adding the `plan_scope_drift` `blocker.reason` for the Step 2.5 post-impl scope-conformance gate requires **no version bump**. `blocker.reason` is an *open* enum (§4.2) — the "Bump required when… a new value is added to a closed enum" rule below is scoped to `status`, which is unchanged: the new exit reuses the existing `blocked` status. No field is added, removed, renamed, or retyped, and consumers that do not recognize the reason surface it verbatim exactly as the open-enum contract already requires. Deliberately *not* modelled as a new `status` value alongside `scope_exceeded`/`forbidden_area`: those are `_PRE_BRANCH_STATUSES` that structurally never carry a blocker, so they could carry neither the enumerated extra-file list nor the `stage2_impl` stage this gate's operator triage depends on.

**Note (A11, #1723):** *Superseded in part by Note (A18, #1745): the field is now a string enum and the contract was bumped to v9. The text below is kept as history; its "defaulting `null`" wording describes the pre-v9 shape.* Adding the optional `review.had_real_commit` bool-or-null (§3.3) — same shape of change as A9/`agents_run`: a purely advisory field, prose-only consumption (it only changes wording inside `render_verdict_comment`'s non-blocking headline), defaulting `null` (historical, pre-v9) so the commit outcome of every pre-#1723 payload remains explicitly unknown while rendering exactly as it always did. **No version bump** required — same precedent as the v5 `agents_run` introduction (§8, version-history row 5).

**Note (A13, #2000):** Adding the optional `review.rejected_count` int and `review.rejected_count_by_severity` dict-of-int (§3.3) — the same shape of change as A9/`agents_run` and A11/`had_real_commit`: purely advisory fields, defaulting to `null` so every pre-#2000 payload parses unchanged and renders exactly as it always did (#2098 corrected the initial default from `0`/`{}` to `null`/`null` — a parser default of `0` is indistinguishable from a producer-confirmed zero, and every real producer omitted these keys until #2098 also landed the `.claude/commands/auto-dev-review.md` Freeze-rule and sentinel-template entries that actually populate them; see that issue). **No version bump** required — this matches the literal "No bump required when" bullet below: "A new purely-advisory optional field is added to `health`, `pr`, `review`, or the top level." Deliberately advisory and not gating: the counts exist so a mechanically-deleted finding is visible to an orchestrator reading only the sentinel, but nothing routes on them (`health.recommendation` is untouched — folding a matcher miss into a signal that means "coverage degraded" would degrade that signal, see #2000's round-1 resolution). Since #2008 the Claude-native path also surfaces sub-MUST_FIX rejections to a human via `friction_highlights` (a count line plus up to 5 detail entries) and still does not gate on them.

**Note (A14, #2123):** Adding the optional `review.reviewed_sha` string-or-null (§3.3). `review.reviewed_sha` is the sha the review was actually run against — captured after any fix cycle converges and its fix claims are verified (Claude-native: Step 3c `cw review verify-fixes`; Codex: the terminal re-review cycle's own fresh capture; OpenCode: end of the fix-loop step), not before. When no fix cycle ran, it is simply the reviewed branch tip. A session that cannot confirm this value, or whose fix-loop commits outran what was actually re-verified, must not stamp a post-fix value it cannot substantiate — the dispatch-side gate (disposition `review_artifacts_stale`) treats a missing, non-string, or stale `reviewed_sha` identically: re-gate to `review_pending_approval` rather than trust an unconfirmed tree. **No version bump** required, and this one needs its reasoning stated because the field is *not* purely advisory the way A11/A13's are. The "Bump required when… consumers cannot ignore without a behavior change" bullet below is scoped to a field's core-parser/wire-format role, as Note (A9) sets out: every parser still parses a payload with or without this key exactly as before, and every non-cw consumer may ignore it with no behavior change. What changes is one of cw's own REVIEW-stage routing decisions — and it changes in the fail-closed direction, toward an operator look, never toward an unattended advance. Producers in flight whose artifacts predate the field park once for the orchestrator; that cost was weighed and accepted on the ticket rather than paid for with a contract-wide bump. Since #2861 the gate also accepts a `reviewed_sha` behind HEAD for a cw-derived tolerated default-branch merge: cw derives it from the worktree's convergence ledger and git (worker-reachable evidence, the same `verify-tip` trusts, so not tamper-proof), never from a sentinel field. No field was added and the validator invariant is unchanged, so no version bump.

**Note (A15, #2009):** Adding the optional `review.downgraded_disposition_count` int-or-null (§3.3) — the same shape of change as A13/`rejected_count`, not A14's fail-closed one: a purely advisory field that nothing in cw gates on and that does not feed `health.recommendation`, defaulting to `null` so every pre-#2009 payload parses unchanged and a missing value reads as not-reported rather than as a confirmed zero (the #2098 convention). The Claude-native producer sources it from Step 3c's `cw review verify-fixes` output, after the fix loop settles, so it is explicitly outside the Checkpoint-3a Freeze set; executors with no verify-fixes step leave it `null`. **No version bump** required — same precedent as A9/A11/A13.

**Note (A16, #2432):** Downgrading a `premises_pending_verification` sentinel whose every remaining premise item is impact-exempt (`impact` normalized to exactly `none` AND a non-empty `impact_reason` string — R5's dual condition, mirroring A10/#1325's `verified`+`resolution` pairing) to `stage_complete` at the parse boundary is a strictness relaxation, the same direction as A10/#1325. **No version bump** is required: `impact` and `impact_reason` are two new keys inside the already-open `premises` item dict (§4.4's best-effort union) — not a change to any typed field or closed enum, and `stage_complete` is an existing enum value.

**Note (A17, #2787):** Adding the optional `review.convergence_mode`, `review.rounds_run`, `review.converged`, `review.final_round_clean_sha` and `review.confirm_backend` (§3.3) for the clean-mode review convergence — the same shape of change as A15/`downgraded_disposition_count`: purely additive, optional fields whose `null` means not reported (the #2098 convention), omitted in blocking mode so every pre-#2787 payload parses unchanged. The cross-field validator (`converged: true` requires clean mode, a non-blank `final_round_clean_sha` and a non-null `confirm_backend`; `final_round_clean_sha == reviewed_sha` when both are set) applies only to payloads that carry them. It is a self-consistency check, not proof of convergence: a session could write `converged: true` without running `cw review converge finalize`. The gate is the tip check at finalize (Step 4.0b `verify-tip`) plus dispatch's existing `reviewed_sha` staleness gate. The two new `blocker.reason` values, `review_not_converging` and `confirm_backend_unavailable`, are open-enum additions. **No version bump** required — same precedent as A9/A11/A13/A15.

**Note (A17 addendum, #2918, retired by #2979, recorded again by #2980):** A converge ledger round may carry `kind: delta`. #2918 recorded it over a merge of the default branch that overlapped the branch's files; #2979 retired that round (a textually clean merge never stales the tip any more). #2980 records `kind: delta` again: `cw review converge delta-confirm` reviews only the conflict resolution of a default-branch merge and records the round itself (a worker still cannot self-report one through `record-round`). A ledger or friction line that holds one (`review_round_<n>: kind=delta ...`) parses as before. **No version bump** — an open enum keeps the value; nothing a consumer reads was removed.

**Note (A17 addendum, #3729):** `kind: delta` is also recorded by `cw review converge delta-confirm` for plain commits after a clean round whose tree equals the repo's autofix output; `verify-tip` adds the optional `autofix_files` list beside `delta_confirm_eligible`. A worker still cannot self-report a delta round through `record-round`. **No version bump** — an open enum keeps the value and the new key is additive.

**Note (A17 addendum, #4112):** `cw review converge basis` is a read-only command that prints the review basis the next built-in roster `loop` round should record: `mode` (`full` | `delta`), `full_reason` (a closed `BasisFullReason` value on a full basis, else null), `prior_head` and `prior_round` (delta only), `diff_base` (omitted when the ledger pins none), `next_action` and `head`. A `record-round` payload may echo that whole object as an optional `basis` field; cw re-derives it before the ledger transaction and refuses a stale echo, recording nothing. A delta needs the prior round to have echoed its basis too. `RoundRecord` gains optional `basis` and `unread`, absent from dumps when unset; the accessors `round_read_mode` and `round_prior_head` read the basis for built-in and engine rounds alike. The codex lane's built-in loop rounds now store `basis` too (#4114), derived in-process at record time with two extra `full_reason` values, `loop_reentry` and `loop_baseline_mismatch`; the confirm round and engine rounds store none. `RoundView` and `cw review history` are untouched until R4. **Additive, no version bump**; `schema_version` stays 1.

**Note (A17 addendum, #4113):** `cw review converge roster` is a read-only command for a delta loop round on the claude-native lane. It takes the `converge basis` output (a file or `-`; it must be a delta) plus `--base`, `--scope-tier` and the optional `--large-diff`, `--mutates-persisted-state` and `--has-ticket-context` flags, and prints `prior_head`, `head`, `prior_round`, `roster` (the floor `Code Quality Reviewer`, the reviewers the delta's file categories or the mutation flag add, and the spawnable reviewers of still-open findings), `floor`, `categories`, `open_findings` (the prior round's accepted findings with disposition `fixed`), `friction_lines` and `instructions`. A missing or unreadable prior-round verdict file still exits 0, with empty `open_findings` and a `delta_prior_verdict_unavailable` friction line; an invalid basis or a delta git cannot diff exits 1; a usage error exits 2. The sentinel and the ledger schema are unchanged; a delta round's still-open finding re-reported with the same identity stops the loop on the existing oscillation rule (`review_not_converging`). **Additive, no version bump.**

**Note (A19, #2321):** Adding the optional `blocker.depends_on_pr` positive-int-or-null (Phase F) — purely additive, defaulting to `null` so every pre-#2321 payload parses unchanged, and ignored for every `blocker.reason` other than `dependency_unmerged`. No cross-field validator ties it to the reason. **No version bump** required — same precedent as A9/A11/A13/A15/A17.

**Note (A19 addendum, #3634):** Adding the optional sibling `blocker.depends_on_pr_ref` (`"owner/repo#N"` string or null) is the same shape of change: purely additive, defaulting to `null`, ignored for every reason other than `dependency_unmerged`. `depends_on_pr` is not widened, so an older cw that ignores the new key fails safe (no id, slot held). **No version bump** required.

**Note (A18, #1745):** Retyping the existing `review.had_real_commit` (§3.3) from `bool | null` to the string enum `"committed" | "no_op" | "unknown"` (default `"unknown"`) is covered by the "Any existing field's type or semantics change" bullet below, so it is the v9 bump (version-history row 9). A named tri-state replaces the bool because `null` and `false` both read as "no commit" under truthiness, so an unknown outcome could be mistaken for a no-op fix loop. The legacy `true`/`false`/`null` form is mapped to `committed`/`no_op`/`unknown` on read only, by a model-level validator, so it also covers `.claude/review-verdict.json` envelopes that bypass the sentinel parser; producers never emit the legacy shape. **Rollout skew:** a parser still on `bool | null` (for example a `cw dev-queue serve` loop not restarted after merge) rejects `"committed"`/`"no_op"`/`"unknown"` with a `ValidationError`, which the sentinel parser turns into a `validation_failed` blocked result and which `must_fix_override` turns into a fail-closed `ApproveGateError` for a review-verdict envelope. §6 (4)'s look-ahead rule does not help: "**One-version look-ahead (`schema_version == max_supported + 1`):** best-effort parse using the current max schema. A `WARNING` is logged naming the skew." and "**Two or more versions ahead (`schema_version >= max_supported + 2`), missing, or non-int:** ... Reason code: `schema_version_unsupported`." The look-ahead rewrites a v9 stamp to the parser's max and then runs normal field validation, so it rescues the version gate, not the field shape; and cw's own synthesizers stamp `4`, so the skew is a field-shape failure, not a version failure. It is a deploy-ordering caveat: restart `cw dev-queue serve` on the new cw immediately after merge, before further worker sessions complete. The legacy coercion is read-side only.

**Bump required when:**
- Any field is removed or renamed.
- Any existing field's type or semantics change.
- A new value is added to a closed enum (`status`, `stage_reached`).
- A new optional field is added that consumers cannot ignore without a behavior change (e.g., a new `health.*` subfield that drives routing the way `health.downgrade_applied` does today).

**No bump required when:**
- A new purely-advisory optional field is added to `health`, `pr`, `review`, or the top level (one consumers may ignore with no behavior change).
- A new `next_actions` entry is added (parsers already treat unknown actions as advisory).
- A new `blocker.reason` value is added (open enum — see §4.2).

**Cross-version status compatibility:** A status introduced at version N is invalid under any `schema_version < N`. Parsers MUST reject mismatched payloads (e.g., v1 + `no_op` → `validation_failed`). **Exception (one-time):** `stage_reached='stage1_pre_flight'`, `plan_source='none'`, and `plan_source='github_issue_existing'` are accepted under both v2 and v3. This is documented under v3 in the table above; the v2 acceptance covers in-flight skill emissions that predate the parser's v3 awareness. Similarly, the `ambiguities_pending_resolution` / `premises_pending_verification` statuses (officially v4), the `stage_complete` (#699) / `merge_pending` (#899) statuses, `empty_diff_blocked` (officially v6, #1870), and `stale_dispatch` (officially v7, #1862) are accepted under **all** supported schema versions as a rollout exception until the producer skill bumps its emitted version. Likewise the string form of `review.had_real_commit` (officially v9, #1745) is accepted under **all** supported schema versions as a rollout exception, and the legacy `true`/`false`/`null` form is accepted on read under v9 (see version-history row 9 and Note A18).

When bumping, update this doc, `commands/auto-dev.md`, and the cw parser in lockstep. **Order matters:** the parser must accept the new version BEFORE the skill emits it, otherwise in-flight emissions land in deployed parsers that don't recognize them. Parsers MUST defensively reject unknown `schema_version` values per §6 (4).

---

## BLOCKED_ON_USER Queue Task Status

`QueueItemStatus.BLOCKED_ON_USER` marks a ticket task that parked for the orchestrator to triage (ADR-0020) rather than completing or failing. It differs from `PENDING` (retry-eligible) — the dispatch loop never blindly auto-retries BLOCKED_ON_USER tasks.

**Trigger conditions (the third is historical):**

1. **Paused sentinel** — the dispatch sentinel router (`apply_staged_decision` in `cw.dispatch`) receives an `AutoDevResult` with `status` in `{ambiguities_pending_resolution, premises_pending_verification}`, or `status=blocked` with `next_actions` containing a `user_resolve_*/user_decide_*/user_verify_*` item. A `session.needs_attention` event fires.

2. **Silent exit** — the consume path sees headless exit code 0 but no AUTO_DEV_RESULT sentinel in stdout (the child self-backgrounded a subagent and exited early). A `session.needs_attention` event fires.

3. **Watchdog (historical, ADR-0014)** — no longer produced. An idle watchdog used to park a live session that passed a time budget. That sweep and its budgets are gone: cw never dispositions a session on elapsed time. A quiet but live worker is now reported by the liveness distress signal (`session.needs_attention` with `paused_status=session_unresponsive`) and is never dispositioned automatically.

### SESSION_NEEDS_ATTENTION Event

Emitted on every BLOCKED_ON_USER transition.

```json
{
  "session_id": "<string>",
  "session_name": "<string>",
  "client": "<string>",
  "ticket_id": "<string | null>",
  "claude_session_id": "<string | null>",
  "paused_status": "<string | null>",
  "breadcrumbs": "<string>",
  "crashed": false
}
```

**Re-dispatch rule:** the dispatch loop never blindly auto-retries BLOCKED_ON_USER tasks. The orchestrator reviews the Linear/GitHub issue for the posted ambiguities/premises, resolves them from the ticket's sources of truth, and requeues (`cw dev-queue requeue` / `approve`). Only a genuine product/scope fork is escalated to a human.

## AWAITING_OPERATOR_SIGNOFF Queue Task Status (RFC 0007 Phase 3, GitHub #990)

`QueueItemStatus.AWAITING_OPERATOR_SIGNOFF` marks a ticket parked for an
explicit operator signoff before it ships. This is a gate the human explicitly
opted into (`signoff: operator`), so per ADR-0020 clearing it stays with the
human rather than the orchestrator session. Distinct from `BLOCKED_ON_USER`:
the ticket isn't blocked on a producer-emitted approval-gate sentinel or a
watchdog condition — it's an operator policy decision, resolved entirely by
`cw` from configuration, with no session/last_result validation on the
clearing path.

**Resolution (3-tier precedence, highest first)** via `resolve_signoff`:

1. **Per-ticket** — `TicketTask.signoff` (`cw dev-queue add --signoff operator`).
2. **Per-lane** — `LaneConfig.signoff` on the ticket's declared lane.
3. **Global default** — `OrchestratorConfig.default_signoff` (`"none"` or `"operator"`).

**Where the gate fires:** only at the REVIEW→FINALIZE checkpoint — the point
a ticket at `Stage.REVIEW` would otherwise auto-advance (small-tier
`review_pending_approval`) or complete (`stage_complete` fired while the task
is at `Stage.REVIEW`). A small-tier `plan_pending_approval` (PLAN→IMPL) and
every other mid-pipeline `stage_complete` advance (HARDEN→PLAN, PLAN→IMPL,
IMPL→REVIEW) are never gated, even when signoff is configured — the gate is a
ship checkpoint, not a per-stage checkpoint.

**Clearing the gate:** `cw dev-queue approve` on an `AWAITING_OPERATOR_SIGNOFF`
ticket advances (or completes, at the pipeline's terminal stage) unconditionally
— no re-check. A large-tier ticket with signoff configured needs **two**
approvals at REVIEW: the first (ordinary `review_pending_approval` approval)
re-routes to `AWAITING_OPERATOR_SIGNOFF` instead of advancing to FINALIZE; the
second clears it. To reject instead of clearing forward, `cw dev-queue requeue
--stage <earlier> --regress` moves a signoff-parked ticket backward.

**Lane occupancy:** `AWAITING_OPERATOR_SIGNOFF` occupies its lane slot
(`OCCUPIED_LANE_STATUSES`) — it is not eligible for re-dispatch and must not be
double-counted as free capacity. Unlike a `BLOCKED_ON_USER` park, which since
#3774 frees its slot once its worker is settled, a signoff park keeps its slot
whatever its session's status.

**`cw dev-queue wait` exit code:** `4` (distinct from `2` for an ordinary
`BLOCKED_ON_USER` block); since #2693 `4` covers every human-kept gate (a
finalize hold and a `scope_hint: large` approval gate too) and `5` is a stuck
PENDING ticket — see the exit-code table in `cw dev-queue wait --help`.

## The `finalize_gate_held` Hold Disposition (RFC 0011 A3, GitHub #1160)

The **proactive finalize hold** stops a ticket before an *unattended* finalize.
It is not a `blocker.reason` — no producer ever emits it, and it will never
appear in an `AutoDevResult`. It is a **`disposition`** stamped by `cw` itself
onto a `BLOCKED_ON_USER` row, sitting in the same namespace as the ordinary
status-derived dispositions (`review_pending_approval`, `blocked`, …) and the
RFC 0011 A1 `awaiting_operator` hold.

**Status landed:** `BLOCKED_ON_USER` (NOT `AWAITING_OPERATOR_SIGNOFF` — see
below for why the two gates are different things).

**Resolution (4-tier precedence, highest first)** via `resolve_hold_finalize`,
which mirrors `resolve_signoff` and adds the client tier (#4424):

1. **Per-ticket** — `TicketTask.hold_finalize` (`cw dev-queue add --hold-finalize`).
2. **Per-lane** — `LaneConfig.finalize_gate` on the ticket's declared lane.
3. **Per-client** — `ClientConfig.finalize_gate`.
4. **Global default** — `OrchestratorConfig.default_finalize_gate` (`"auto"` or `"manual"`).

**Where the hold fires:** the same three REVIEW→FINALIZE checkpoints the
signoff gate covers, and only those — a small-tier `review_pending_approval`
advance, a `stage_complete` fired at `Stage.REVIEW`, and a multi-hop
stage-pointer walk crossing the REVIEW rung. Mid-pipeline advances
(HARDEN→PLAN, PLAN→IMPL, IMPL→REVIEW) are never held.

**Precedence:**

- flag on (any config / probe / tier) → **HELD** (the force hold wins outright,
  including Small-scope)
- flag off, lane/global `finalize_gate: manual` → **HELD** (including Small-scope)
- flag off, config `auto`/unset, availability probe unavailable → held via the
  RFC 0011 A5 probe's own mechanism, not this one
- flag off, config `auto`/unset, probe available → **unchanged** (Large blocks at
  the approval/signoff gate exactly as today; Small auto-advances as today)
- hold armed **and** signoff configured → a single park, `BLOCKED_ON_USER` /
  `finalize_gate_held`. The hold is checked first and the signoff branch is
  `elif`-chained behind it, so the row is never double-parked.

**Releasing the hold:** the hold is a gate the human explicitly opted into
(`hold_finalize` / `finalize_gate: manual`), so per ADR-0020 releasing it stays
with the human. Release via `cw dev-queue approve`. That command is the
only caller permitted to clear it — it passes `operator_initiated=True` into
`_approve_ticket_locked`, which skips the hold check entirely. Every *automatic*
caller (today: the RFC 0009 auto-approve gate recipe) omits that flag, gets the
fail-safe default, and its approve degrades to a no-op that mutates nothing and
emits a `gate.auto_approve_held` correction instead.

**Not batch-drainable:** `cw dev-queue drain` deliberately selects only the RFC
0011 A1 `awaiting_operator` subset of `HOLD_DISPOSITIONS` (RFC 0011 A4 R11), so
a force hold is never released en masse — only one ticket at a time, by hand.

### queue.session_reaped Bus Event (GitHub #380)

Emitted on the **queue-events channel** (the `cw-queue-events` MCP/SSE server, event string `queue.session_reaped`) whenever reconcile disposes of a session. The channel server polls `session.reap_reason` off the state snapshot and fires exactly once per new reason stamp. Note: this is a channel-server event, NOT written to the orchestrator inbox — it does **not** appear in `cw event tail` (the inbox carries the related `session.reap_proposed` / `session.timed_out` / `session.needs_attention` events instead).

Event string: `queue.session_reaped`

**Payload:**

| Field | Type | Notes |
|---|---|---|
| `session_id` | string | The cw session ID. |
| `surface_ref` | string \| null | Daemon surface short-id; null when the surface is gone (backstop paths). |
| `origin` | string | `"daemon"` or `"user"`. |
| `reason` | string | See ReapReason enum below. |
| `from_status` | string | Session status before the reap (e.g. `"active"`, `"idle"`). |
| `to_status` | string | Session status after the reap (e.g. `"completed"`, `"timed_out"`). |

**`reason` values (ReapReason enum):**

Current producers (post-ADR-0014 — every one evidence-driven, never a timer):

| Value | Trigger |
|---|---|
| `phantom_surface` | Daemon surface absent from roster (`_reconcile_locked` phantom sweep). |
| `usage_limit_cutoff` | Transcript of a dead/phantom session contained a Claude usage-limit message; drives dispatch back-off. |
| `terminal_sibling` | A PENDING row was parked/cancelled because the same (client, ticket) already has a COMPLETED or CANCELLED sibling row (#876). Queue-only disposition — surfaces via `session.reap_proposed` and the task's `disposition`, not via a session reap. |
| `unowned_running_row` | An unbound RUNNING row whose launch marker proves the claiming process gone, with a readable roster homing no worker on its worktree and a `cw-context.json` that ties it to no session (#3328). Parked BLOCKED_ON_USER under `signal_only`, reverted PENDING under `auto` (never on an empty roster). Queue-only disposition — surfaces via `session.reap_proposed` (`session_id: ""`) and the task's `disposition`, never stamped as a session's `reap_reason`. |
| `codex_orphan_live_writer_at_boot` | The boot pass over crash-orphaned codex reviews found a codex process still running in the worktree, or could not rule one out (an inconclusive process scan), so it parked the task and left the session ACTIVE; it never signals the writer, under any `reap_policy` (#2285). Proposal-only — surfaces via `session.reap_proposed`, not via a session reap. |
| `completed_backstop` | Backstop path (`revert_timed_out_tasks` / `revert_completed_silent_tasks`) found a TIMED_OUT (legacy) or COMPLETED DAEMON session with a still-RUNNING queue task and no prior reap_reason. |
| `routed_result_stranded` | A live DAEMON session whose staged result a #2458 partial route already routed (the row advanced), still in the roster with no occupied row bound to it and a stale transcript (#2524). Two uses: the `reason` of reconcile's proposal-only `session.reap_proposed` (`close_routed_result_session`), which pages but never closes; and the `reap_reason` stamped on the session when the orchestrator closes it via `cw doctor --reap --yes --routed-session-id <id>` (`completed_reason=user`, no queue row touched) — only after confirming the routed result is on record, the transcript is flat, and no live process is working in the session's worktree. That named close (#2708) skips the 30-minute staleness bucket, so it may stamp `routed_result_stranded` on a session whose transcript is still fresh: the command itself enforces the routed result on record, no occupied row, no draining subagent-spawn stamp and a worker stopped and confirmed gone from the roster; it does not enforce the transcript-flat or no-live-process conditions, which remain the orchestrator's check. |

Historical-only values (no longer produced — removed with the process-kill
timeouts, ADR-0014 — but still present in old event logs and persisted rows):

| Value | Former trigger |
|---|---|
| `idle_stall` | Idle watchdog fired; task reverted to PENDING for retry. |
| `retry_cap_parked` | Idle watchdog fired; retry cap reached; task set BLOCKED_ON_USER. |
| `stalled_retry_cap_parked` | Wall-clock sweep fired at the per-tier stalled retry cap; task set BLOCKED_ON_USER. |
| `wall_clock_budget` | Wall-clock budget exceeded; task reverted for retry. |
| `finalize_blocked` | Stalled FINALIZE-stage session with commits but no PR; parked for rescue. |
| `salvage_completed` | Git-state HIGH path: draft PR auto-created, task COMPLETED. |
| `salvage_parked` | Git-state LOW path: task set BLOCKED_ON_USER for orchestrator salvage. |

---

## The `stale_dispatch_gate` Disposition (GitHub #1862)

The **pre-dispatch open-PR gate** stops `cw dev-queue` from re-claiming a
PLAN/IMPL-stage `PENDING` ticket whose own feature branch already carries an
open, unmerged PR. The incident it closes: a dispatch pushed a branch and
opened a PR, but the queue row was never advanced past PLAN/IMPL (the session
died before its sentinel landed, or the sentinel was never harvested), so the
next tick re-claimed it and a second worker re-implemented work already in
review.

Like `finalize_gate_held` above, this is a **`disposition`** stamped by `cw`
itself onto a `BLOCKED_ON_USER` row — no producer ever emits it, and it will
never appear in an `AutoDevResult`.

**Two distinct literals, deliberately not one** (the #1729 convention):

| Literal | Where it comes from | What it means |
|---|---|---|
| `stale_dispatch` | `Status` (§4.1), stamped verbatim as the disposition by `_derive_disposition` | A session **ran**, discovered the open PR itself, and refused. `blocked_reason` is the sentinel's `blocker.reason` (canonically `pr_already_open`), and it is breadcrumb-eligible — the reason travels verbatim to the attention stream (`cw orchestrate watch`). |
| `stale_dispatch_gate` | `cw.dev_queue.STALE_DISPATCH_GATE_DISPOSITION` — **never** a `Status` member | The dispatch loop refused to spawn at all. **No session ever ran**, so `breadcrumbs` is hardcoded empty and the literal stays out of `BREADCRUMB_ELIGIBLE_PAUSED_STATUSES`. `blocked_reason` is `pr_already_open_pre_dispatch`. |

**Where the gate fires:** `cw.dispatch.pr_gate.resolve_stale_pr_ticket_ids`,
called once per client per tick from `_dispatch_client_lanes` — outside every
lock, before the per-lane claim loop — and folded into `_claim_next_pending` as
a precomputed ticket-id → open-PR-URL mapping. Per-ticket probe results (the
verdict and the PR's URL) are TTL-cached (300s) in `dispatch_state.json` under
`open_pr_probe`.

**The park records the PR (#2740).** When `gh pr list` reports the open PR's
`url`, the park stamps it as the row's `pr_url` (only when the row has none),
so `cw dev-queue show` prints `pr: #N <url>` and `cw dev-queue tasks` shows
`#N` in its PR column. Stamping a new URL also resets the row's `pr_state`, since
`requeue` keeps the terminal `pr_state` hydrated for an earlier PR. A successful lookup whose item carries no usable `url`
still parks, with `pr_url` left null; a fail-open lookup never parks. `requeue`
clears `pr_url` along with the disposition, and the next claim re-runs the gate,
which reads the 300s `open_pr_probe` cache that `requeue` does not invalidate:
within 300s of the earlier probe the row can re-park on the earlier PR (and its
URL); after that window a later, different PR is recorded fresh. A cache entry written before the URL was cached parks with `pr_url` null until
it expires. With a `pr_url`, the row is also hydrated by `pr_hydrate` (one
`gh pr view` per pass, every `pr_hydration_interval_seconds`, default 150) and
can emit `pr.*` events, including the default operator-forward ones
(`pr.merged`, `pr.ci_failed`, `pr.review_received`, `pr.mergeable`), so the
operator may now be notified about the earlier PR. Review recipes act on the
row only when explicitly opted in (they are off by default).

**Scope:** `Stage.PLAN` and `Stage.IMPL` only. A `REVIEW`/`FINALIZE`-stage
ticket legitimately has an open PR — that is the artifact under review — so
gating there would park the entire healthy tail of the pipeline.

**Regressed-own-branch exemption (#3248).** An IMPL-stage row is released when
all three hold: `regressed_into_stage == IMPL` (the per-arrival regress marker),
`stage_high_water` is REVIEW or FINALIZE (the row produced its own branch work),
and it is at IMPL. Such a row owns the open PR on its branch, so the gate does not
park it. The exemption is task-only and ignores the URL `gh` reports, so a no-URL
result is released too; the adopted and review-feedback exemptions still park a
no-URL result (A11). It holds only until the first successful spawn after the
regress, because spawn success consumes the marker. If that session dies without
a sentinel and the PR is still open, the gate parks the row again (#1801, an
accepted limitation). Boundaries: a fresh or re-added row, an IMPL row whose high
water is PLAN or IMPL (or unset), and any PLAN row still park. A plain `requeue`
of a gate-parked row clears `regressed_into_stage` and `pr_url`, so it re-parks
while the PR stays open. `requeue --stage impl --regress` from IMPL is a
same-stage move and cannot restore the marker, so it also re-parks. The resolution
is to land or close the PR (land it only under the merge rule in **Resolution**
below), then requeue, or requeue to `--stage review`.

**Fail open, always.** A transient `gh` failure or an absent `gh` binary is
treated as "no open PR" and is never cached. A false positive parks a healthy
ticket and costs an operator; a false negative costs at most one duplicate
dispatch, which is the status quo this gate improves on.

**Observability:** a `dispatch.tick` event with
`skip_reason=stale_pr_blocked` (per-task, outside the per-client-tick
precedence chain, like `attempt_cap_blocked`) and a `session.needs_attention`
event with `paused_status=stale_dispatch_gate`.

**Resolution:** land or close the PR, then `cw dev-queue requeue <ticket> -c
<client>`.
Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`.
Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py
check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge
only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do
not decide from the `.claude/project-config.yaml` in your current directory.
(Not `cw dev-queue unblock` — that command's `SALVAGE_PARKED`
precondition is never satisfied by either `stale_dispatch` park, gate-side or
agent-emitted; `requeue` is the general-purpose `BLOCKED_ON_USER` release
path every sibling gate disposition already documents.) Deliberately NOT
auto-released when the PR merges — that extension of the
`#1713` Variant B machinery is tracked separately in #1902. `stale_dispatch`
and `stale_dispatch_gate` are also deliberately not `HOLD_DISPOSITIONS`
members: an open PR clears by landing or closing it, not by an operator saying
"proceed anyway", and membership would make the row eligible for concierge's
false-park auto-requeue recipe — re-dispatching the exact ticket the gate
exists to hold back.

## The Adoption Dispositions (RFC 0016, GitHub #2943)

A PR adopted with `cw dev-queue add <ticket> --adopt-pr <N>` is a row pinned
to the PR's head (`adopted_head_sha`): a green PR enters at review, and since
#2944 a CONFLICTING or red one enters at impl with synthesized repair feedback
(`review_feedback`) instead of parking. That feedback lives for the row's
IMPL round and is cleared on any exit from IMPL, and by a `--scope-drift`
grant when the branch head has moved past its `reviewed_sha` (#3637). An IMPL park and resume keeps
it). Two dispositions park such a row, and
a third, legacy one may still sit in a queue written by v1.87.0. Like
`stale_dispatch_gate`, **no session ever ran** for any of them:
`breadcrumbs` is empty and none is a `Status` member or in
`BREADCRUMB_ELIGIBLE_PAUSED_STATUSES`. Each is in the doctor's
`_OPERATOR_GATED_PARK_DISPOSITIONS`, so the dead-session reap never reverts it
to PENDING.

Two rows below are exceptions. `worktree_setup_failed` carries `breadcrumbs`
(the command's index and first argument, its exit code and the log path; for a
command that could not run, the OS error), and cw stamps no `blocked_reason`
for it. `plan_copy_write_failed` carries `breadcrumbs` (the path, the error and
the retry command), and a PLAN session has usually run and stays bound to the
row; only the claim path stamps it with no session.

| Disposition | Constant | `blocked_reason` | Stamped by | Released by |
|---|---|---|---|---|
| `adopted_head_drift` | `cw.dev_queue.ADOPTED_HEAD_DRIFT_DISPOSITION` | `adopted_head_moved_pre_dispatch` | the claim path, when the PR's origin head moved off the pin outside a cw session | `cw dev-queue requeue <ticket> -c <client> --repin-adopted-head` only (re-pins only to a descendant head) |
| `review_approval_gate` | `cw.dev_queue.REVIEW_APPROVAL_GATE_DISPOSITION` | `review_approval_missing_pre_dispatch` | the claim path, when a PENDING FINALIZE row whose tier is `large` on the row has no review approval valid for its branch head (token `missing`, `stale` or `unreadable`); not applied on a lane whose pipeline has no `review` stage, where Step 4.0 in the worker parks it instead (#2779) | `cw dev-queue requeue <ticket> -c <client> --stage review` only (operator; returns the ticket to review for a fresh approval) |
| `review_capability_unmet` | not exported from `cw.dev_queue`; `cw.dev_queue.dispositions.REVIEW_CAPABILITY_UNMET_DISPOSITION` | `review_capability_unmet_pre_dispatch` | the claim screen, before claim, when a PENDING REVIEW row's lane runner lacks a runtime capability the client's `review.engine` requires (#3790); no session ran, no attempt is charged | `cw dev-queue requeue <ticket> -c <client>` after fixing `clients.yaml`; to re-lane, `cw lane pause` the incompatible lane, `requeue`, `cw dev-queue move --to <lane>`, then `cw lane resume` (`move` needs PENDING; a tick may re-park an unpaused lane's row) |
| `worktree_setup_failed` | not exported from `cw.dev_queue`; `cw.dev_queue.dispositions.WORKTREE_SETUP_FAILED_DISPOSITION` | none | the claim path, after the worktree is provisioned and before the spawn, when a client `worktree_setup` command fails or cannot run (#4445); no session ran, no unproductive attempt is charged | `cw dev-queue requeue <ticket> -c <client>` after fixing the command or environment; the requeued claim runs the setup again |
| `plan_copy_write_failed` | not exported from `cw.dev_queue`; `cw.dev_queue.dispositions.PLAN_COPY_WRITE_FAILED_DISPOSITION` | `plan_copy_write_failed: <path and error>` | result routing or the claim path's approved-plan bypass, when `.cw/plan.md` is readable but cw could not write its copy (#4600); the row stays at PLAN and no unproductive attempt is charged | `cw dev-queue requeue <ticket> -c <client>` after fixing the cw state directory; the next release writes the copy again |
| `adopt_pr_not_green` (legacy) | `cw.dev_queue.LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION` | as stamped by v1.87.0 | no longer stamped (#2944): a non-green PR now enters at impl with synthesized repair feedback; v1.87.0 parked it here | `cw dev-queue requeue <ticket> -c <client>`, which re-reads the PR: green releases it at review and re-pins to the fresh head (`adoption_pin` event, source `requeue-recheck`); still not green refuses and names `cw dev-queue remove` then `cw dev-queue add --adopt-pr` |
| `adopt_pr_state_unknown` | `cw.dev_queue.ADOPT_PR_STATE_UNKNOWN_DISPOSITION` | `adopt_pr_state_unknown_at_intake` | `add --adopt-pr`, when `mergeable` stayed UNKNOWN after the bounded re-poll | the same re-reading `requeue` (same ancestry report, same refusal when the PR is now not green) |

**Observability:** a `session.needs_attention` event with `paused_status` set
to the disposition and additive fields `branch`, `pr_url`, `adopted_head_sha`
(the pin), `observed_head_sha`, `commit_range` (the capped
`git log --oneline pin..observed`, empty for an intake park) and `details`. A
`ticket.enqueued` event for an adoption carries `adopted_pr_url`, `branch` and
`adopted_head_sha`.

All three are deliberately **not** `HOLD_DISPOSITIONS` members: concierge's
false-park auto-requeue recipe would re-dispatch an adopted PR at an
unreviewed head or while it is still red. Auto callers of `requeue_ticket`
(`drain`, the concierge recipes, `cw spawn close --requeue`) never pass the
re-pin or re-check inputs, so they cannot release these parks.

## Plan Scope Drift Recovery: Worker Contract (#4042)

`cw dev-queue recover-plan-scope-drift` recovers an adopted row parked
`plan_scope_drift` without granting a file (operator view:
`docs/dispatch-runbook.md`, "Plan scope drift recovery (#4042)"). Two
`queue_metadata` keys carry it to a worker (cw-context schema v25). Both keys
are always present, and a context below 25 reads as neither.

`queue_metadata.plan_return` is `null` unless the row holds a returned plan that
is not yet signed:

- `transition_id`, `returned_at`: the replan transition.
- `head_sha`: the adopted head the replan was bound to.
- `park_extra_files`: the files the drift park named. Information, not a grant;
  `null` means unknown, `[]` means none.
- `historical_review_feedback`: the review record the replan removed, set only
  while the head it reviewed is still the adopted head, else `null`. It is
  untrusted evidence, never a current verdict, and never populates
  `queue_metadata.review_feedback`.

A PLAN worker on a returned plan never exits `stale_dispatch` or `no_op` for the
adopted PR, treats any earlier plan as input without approval, and completes
Step 1g after both review stations reviewed the final text
(`auto-dev-plan.md`, "Returned plan"). cw parks the finished row
`approval_gate`; a `no_op`, stage-success or scope-gated result never advances
or retires it. Markers alone do not make the plan signable: on claude-native cw
verifies the stations from the harness's subagent records.

`queue_metadata.scope_retry` is `null` unless the row has an open
`retry-original-plan` at `impl`: `{transition_id, head_sha, base_branch,
bound_base_oid, proof_base_oid}`. Before its first write the IMPL worker
requires origin's branch tip and its local `HEAD` to equal `head_sha`, and
origin's `base_branch` tip to equal `proof_base_oid`. On failure it writes
nothing and exits `blocked` with `blocker.reason: "impl_failed"` and
`blocker.details` **starting** with one of:

- `scope_retry_stale`: the values were read and differ, a missing ref included.
  cw invalidates the retry and restores the drift park.
- `scope_retry_unreadable`: a command failed. cw returns the row to PENDING,
  uncharged, for 60 seconds; a 15-minute streak pages once.

Without an open retry on the row, either report is an ordinary `impl_failed`
block. `claude-native` runs the check from the stage doc
(`impl.scope-retry-boundary`); `codex` runs it in cw before any merge or turn;
other backends are refused at the claim gate.

## The `gate_not_run` Disposition (#4267)

An IMPL, REVIEW or FINALIZE row whose sentinel carries
`blocker.reason: "gate_not_run"` parks `BLOCKED_ON_USER` at that stage with
disposition `gate_not_run`
(`cw.dev_queue.GATE_NOT_RUN_DISPOSITION`), stamped by
`_hold_aware_disposition`. A Claude-native worker runs each quality gate and
each `git push` of the impl, review and finalize sites as a gate job
(`.claude/scripts/gate_job.py`, `auto-dev.md` Worker Execution Discipline
rule 8): a detached process the worker starts and then polls, so no gate has a
time limit. The worker parks this reason when a job was not run: it printed
`CW_GATE_JOB_NOT_RUN` (three lost jobs for one gate), or three calls for one
gate errored in a row, or, on a host without the job runner, a gate call was cut
off at its tool `timeout`. It has the same reuse-path and create-path shapes as
the legacy `gate_timeout` (see §4.2). A gate that ran and failed is
`agent_block`, never this reason.

- **No regress, no charge.** The reason is not in
  `FINALIZE_REGRESS_BLOCKER_REASONS`, so Rule 5 falls through to the generic
  park: the stage stays FINALIZE, `regress_attempts` is untouched, and
  `unproductive_attempts` is not charged.
- **`pr_url` stamped** from `pr_info` on the reuse path and at Step 4c.5, as for
  `automerge_not_armed`; the Variant A release
  (`cw.reconcile.tasks._is_variant_a_gate_task`) applies to the
  (`gate_not_run`, `gate_not_run`) pair. A create-path row has no PR and no
  `pr_url`: only the operator's requeue releases it.
- **Operator-gated, never reaped.** It is in the doctor's
  `_OPERATOR_GATED_PARK_DISPOSITIONS`, so `cw doctor --reap` never reverts it
  to PENDING, and it pages nobody automatically.
- **No timer acts.** cw signals and kills nothing. A PENDING poll line carries
  `elapsed_s=` and `pgid=`, information only. An operator ends a hung job by
  hand: `pgrep -a -g <pgid>`, then `kill -TERM -- -<pgid>`; the job then reads
  as lost, never as a verdict (`docs/dispatch-runbook.md`, "Hung or slow gate
  job").
- **Release.** Read the sentinel's `details` and, in the row's worktree,
  `.cw/gate-jobs/*/output.log`; fix what stopped the run (on a host without the
  runner, re-run `scripts/install-skills.sh`); then
  `cw dev-queue requeue <T> -c <C>`.
- **Emit refusal.** While a gate job is live in the session's worktree,
  `cw result emit` refuses before writing anything:
  `cw result emit refused: gate job '<name>' (<job id>) is still running in this session's worktree. Wait for it with `python3 <script> run --job <job id>` (add `--wait-only` if a subagent of yours started it), then emit again.`
  followed by `No session state was modified.` The Stop hook likewise blocks a
  headless turn from ending while a job is live (early-return reason
  `gate_job_running`, `docs/events.md`).

## The `gate_timeout` Disposition (#3372)

**Legacy.** `gate_timeout` is no longer produced: gate calls run as gate jobs
with no time limit, and a job that was not run parks `gate_not_run` (above).
The disposition and its release are kept for rows stored before gate jobs
existed.

A FINALIZE row whose sentinel carries `blocker.reason: "gate_timeout"` (a
headless quality gate was cut off at the foreground ceiling, on the reuse path
at Step 4c.6 or, on the create path, in a `/prep-pr` Step 7 quality gate, a
Step 8 ship-it pre-PR gate or Step 4c.1b's pre-spawn run (#4064) that stopped
the run before a PR existed, claimed
by finalize's Create-path gate-timeout classifier, #3380; see §4.2) parks `BLOCKED_ON_USER` at FINALIZE with disposition
`gate_timeout` (`cw.dev_queue.GATE_TIMEOUT_DISPOSITION`), stamped by
`_hold_aware_disposition`. Unlike the gate dispositions above, a session did
run and emit the sentinel.

- **No regress, no charge.** The reason is not in
  `FINALIZE_REGRESS_BLOCKER_REASONS`, so Rule 5 falls through to the generic
  park: the stage stays FINALIZE, `regress_attempts` is untouched, and
  `unproductive_attempts` is not charged (a harness cut-off, the same rationale
  as the #2280 `codex_review_unparseable` carve-out).
- **`pr_url` stamped.** Rule 5 stamps `pr_url` from the sentinel's `pr_info`, as
  for `automerge_not_armed`, so `pr_hydrate` polls the PR. Auto-merge was left
  as found, so the PR may merge on its own; the Variant A release
  (`cw.reconcile.tasks._is_variant_a_gate_task`, keyed on the disposition and
  `blocked_reason` pair) then completes the row as `shipped` under
  `reap_policy: auto`, or stamps `stale_gate_detected_at` under `signal_only`.
  A create-path row has no PR, so its sentinel carries no `pr_info` and the row
  gets no `pr_url`: it is never hydrated, no merge event arrives for it, and no
  Variant A auto-release applies. Only the operator's requeue releases it.
- **Operator-gated, never reaped.** It is in the doctor's
  `_OPERATOR_GATED_PARK_DISPOSITIONS`, so `cw doctor --reap` never reverts it
  to PENDING (which would re-run finalize into the same timeout); the advisory
  `wedge/operator-gated-park` class reports it. It is deliberately not in
  `HOLD_DISPOSITIONS`, `DRAIN_DISPOSITIONS` or `_REAP_ELIGIBLE_DISPOSITIONS_BASE`,
  and it is not escalation-eligible, so it pages nobody automatically.
- **Release.** If the row has a PR, the orchestrator confirms required CI is
  green at the head (a create-path row has none, so there is no CI to confirm).
  It runs the timed-out gate by hand in the row's worktree with no time limit and,
  for a gate `detect-gates` names, runs `prep_pr_state.py gate-pass record <gate>`
  on a clean tree if it passes (a `Step 8 ship-it` gate is not one, so it records
  nothing), then `cw dev-queue requeue <T> -c <C>`. The stamp lives in the worktree's gitignored
  `.claude/prep-pr-state.json` and matches only the same head on a clean tree;
  otherwise finalize re-runs the gate and may park again.
- **Salvage paths.** A `gate_timeout` sentinel salvaged by the phantom, stalled
  or park-marker-poison paths also gets this disposition, but those paths stamp
  no `pr_url` and charge `unproductive_attempts` from the claim evidence; the
  routed path above is the normal one.

## The `awaiting_ci_evidence` Disposition (#3618)

A FINALIZE row whose sentinel carries `blocker.reason: "awaiting_ci_evidence"`
(the PR exists, the repo's `quality_gates.ci_evidence` maps gates to CI checks,
those gates were not run locally, and cw could not show that arming was safe;
see §4.2) parks `BLOCKED_ON_USER` at FINALIZE with
disposition `awaiting_ci_evidence`
(`cw.dev_queue.AWAITING_CI_EVIDENCE_DISPOSITION`), stamped by
`_hold_aware_disposition`. A session did run and emit the sentinel.

- **Where it comes from.** The decision is `prep_pr_state.py` only
  (`gate-ci-evidence`'s `outcome`, `ci-deferral`, `ci-reuse-plan`); the
  enforcement is `prep_pr_finalize.py`'s per-worktree `ci-hold`, which the arm
  seam (`check-automerge-allowed`, `arm-automerge`, the `verify` downgrade)
  honours. The create path (`/prep-pr` Step 7) defers a mapped gate and opens
  the PR unarmed; the reuse pass (Step 4c.6) parks on a red mapped check, or when
  the base branch declares `ci_evidence` but PyYAML is unavailable, and never
  runs a mapped gate locally on a pending, missing or red check. On both paths
  Step 4d item 2c then arms when every mapped check is green, or required on the
  base branch with no bypass, and otherwise waits for the check (at most 30
  minutes) before it parks. Codex FINALIZE applies the same rule from Python
  (`cw.stage_verification.finalize_ci_evidence`) but never waits: a check not
  proven required parks at once.
- **No regress, no charge.** The reason is not in
  `FINALIZE_REGRESS_BLOCKER_REASONS` (still `{"agent_block"}`) and not in
  `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`, so Rule 5 falls through to the
  generic park: the stage stays FINALIZE, `regress_attempts` is untouched, and
  `unproductive_attempts` is not charged. Red is a CI failure, not a gate
  failure, so it parks here too rather than collapsing to `agent_block`.
- **`pr_url` stamped.** Rule 5 stamps `pr_url` from the sentinel's `pr_info`,
  so `pr_hydrate` polls the PR. There is no automatic release when the PR is
  merged by hand: the Variant A release in `cw.reconcile.tasks` is not wired
  for this disposition, so the orchestrator runs `cw dev-queue remove <T> -c <C>`
  after a manual merge.
- **Operator-gated, never reaped.** It is in the doctor's
  `_OPERATOR_GATED_PARK_DISPOSITIONS`, so `cw doctor --reap` never reverts it to
  PENDING (which would re-run finalize into the same park); the advisory
  `wedge/operator-gated-park` class reports it. It is deliberately not in
  `HOLD_DISPOSITIONS` or `DRAIN_DISPOSITIONS`, so no automatic recipe requeues
  it (`auto_fix_ci` acts only on terminal rows).
- **Release.** Once the mapped checks have finished, the orchestrator runs
  `cw dev-queue requeue <T> -c <C>` (plain; `--from-completed` is only for a
  COMPLETED row). The requeue re-enters Step 4c.6, and finalize arms only if
  every mapped check is green at the PR head or required on the base branch. For `red`, the orchestrator follows the
  `ci_failing` parked-row route (`cw dev-queue requeue <T> -c <C> --stage impl
  --regress`, adding `--review-feedback-file <file>` with head-pinned evidence).
- **A check that never reports.** A required one leaves an armed PR open instead
  of a parked row: GitHub waits for it forever. Make the check report on the PR
  head, or correct the required-checks list on the base branch. A mapped check
  that is not required and is renamed or path-filtered parks every requeue,
  because there is no timer fallback (ADR-0014). Correct or remove its `quality_gates.ci_evidence` entry on the
  base branch (the map is read from the worktree's `origin/<base>` ref), or run
  the gate by hand and merge the PR yourself, then `cw dev-queue remove`.
  Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py
  check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge
  only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do
  not decide from the `.claude/project-config.yaml` in your current directory.
  `pr.auto_merge: false` is not an escape: on the PR's base branch or in the
  main checkout it keeps the PR unarmed, but it also reserves the merge for a
  human. To undo the hold by hand, run `"$FINALIZE" ci-hold release --repo-path <worktree>`.

---

## 9. Cross-References

- **Producer source (canonical for behavior):** `commands/auto-dev.md` in `mattwwarren/global-claude`. Sections "Headless Mode", "Health Check Protocol", "Appendix: Structured Output". Where this doc duplicates a producer value (e.g. the §2 fix-loop hard-cap, the §5 "every agent emits Health Check" requirement), the producer wins on disputes — open an issue to reconcile.
- **Consumer arc** (titles current as of this commit; canonical text lives on GitHub):
  - cw#56 — https://github.com/mattwwarren/claude-workspace/issues/56
  - cw#57 — https://github.com/mattwwarren/claude-workspace/issues/57
  - cw#58 — https://github.com/mattwwarren/claude-workspace/issues/58
  - cw#59 — https://github.com/mattwwarren/claude-workspace/issues/59
- **Substrate** (cw 0.8.0 milestone, prerequisite for #56–#59): cw#52–#55.
- **Skill-side resume implementation:** https://github.com/mattwwarren/global-claude/issues/2.

---

## 10. Stage Event Taxonomy (Producer Contract)

### 10.1 Event Types

`stage.entered` and `stage.errored` are **orchestrator events** — recorded on cw's event bus, not part of the `<<<AUTO_DEV_RESULT` sentinel block in §3. The skill records them via `cw event record …` at each stage boundary while running in headless mode. Consumers (cw status output, TUI dashboard, automation hooks) read them back through `cw event tail` and `read_events`. The codex PLAN executor (#3060, RFC 0018 C1) is the exception to who records them: its model never runs `cw event record`; the `cw codex run --stage plan` driver records `stage.entered` (`s1_plan_generated` after the turn parses, `s1_plan_reviewed` once `.cw/plan.md` verifies) and one `stage.errored` per blocked result, then `session.completed`. Its sentinel is likewise cw-emitted: the model returns the framed block in its `-o` document and cw validates it strictly and stamps its own fields.

### 10.2 Stage Identifiers (closed enum)

Every `stage` and `prev_stage` payload value MUST match one of:

- `s0_intake`
- `s1_plan_generated`
- `s1_ambiguity_scan_complete`
- `s1_ambiguity_scan_skipped`
- `s1_plan_reviewed`
- `s2_impl_started`
- `s2_impl_complete`
- `s3_review_started`
- `s3_review_complete`
- `s4_pr_created`
- `s5_ci_waiting`
- `done`

### 10.3 Payload Schema

**Required for both `stage.entered` and `stage.errored`:**

- `ticket_id` (str) — the ticket being worked.
- `stage` (str) — the stage being entered or that errored; MUST match the closed enum in §10.2.
- `started_at` (str) — ISO8601 UTC timestamp, e.g. `2026-05-23T13:01:42Z`.

`session_id` (str, the cw session that owns the run) is on every recorded `stage.entered` / `stage.errored` event but is not supplied by producers: `cw event record` fills it from the nearest `.claude/cw-context.json` (§10.4, #2651), unless that context belongs to another ticket (#3312) or another client (#3986).

**Optional:**

- `prev_stage` (str) — the stage being departed; MUST also match the closed enum in §10.2.
- `malformed_recommendation_count` (int) — `s1_ambiguity_scan_complete` only. Count of ambiguity items whose `Recommendation:` sub-bullet was missing or malformed (defaulted to `parked` per the fail-closed rule) rather than an explicit `PARK` (#1274); counted after the single Recommendation re-prompt and the tolerant prose-adoption rule, so an item typed by the re-prompt or adopted from its own prose is not counted (#1500). Advisory optional field; absent on payloads from producers that predate this ticket. No schema_version bump required — the payload is an open dict (§10.3, no `extra=forbid`). On this event's current emission (the AUTO-CONTINUE path only, where `parked` is empty) the value is always `0`; the non-zero case surfaces instead via the `## Pending Verification Scan` comment note, not this field.
- `reason` (str) — `s1_ambiguity_scan_skipped` only (#2376). Names why Step 1a.0b's fast path skipped the ambiguity/premise re-scan on a resumed round; its one value is `approved_fingerprint_match` (Checkpoint 1's row-path fingerprint equality already matched before Step 1c ran). On the codex PLAN lane (#3464) cw emits the event itself with no turn run. Open enum — consumers MUST tolerate unknown future values, mirroring `error_kind` below.
- `malformed_verified_count` (int) — `s1_ambiguity_scan_complete` only. Count of premise items whose `Verified:` sub-bullet was missing or malformed (fail-closed to `NO`), plus items whose `Impact:` sub-bullet was missing, read `NONE` with no non-empty `Impact-Reason:`, or was itself a malformed token (fail-closed to `CODE-AFFECTING`), tallied across all premise buckets (#2432). Advisory optional field; absent on payloads from producers that predate this ticket. No schema_version bump required — the payload is an open dict. Unlike `malformed_recommendation_count`, this field's AUTO-CONTINUE emission is not guaranteed always-`0` (#2432): the malformed-`Verified`-only component is (fail-closed to `NO` always lands in `unverified`, which blocks AUTO-CONTINUE), but the malformed/missing-`Impact:` component can be non-zero even on an otherwise-clean AUTO-CONTINUE round, since such an item can still settle into `self_verified`/`deferred` via a well-formed `Verified:` value; the real signal for the `unverified`-blocking case remains the comment note, while a purely Impact-driven non-zero count on AUTO-CONTINUE surfaces only via `friction_highlights`.
- `client` (str) — the client name, read from `.claude/cw-context.json`'s `client`. Producers send it (#3986) so `cw event record` can refuse to stamp another client's `session_id`: when the context names a client and this is missing, empty or different, the event is recorded without a derived `session_id`.

**`stage.errored`-only:**

- `error_kind` (str) — free-form classifier such as `agent_block`, `impl_failed`, `review_blocked`. Open enum — consumers MUST tolerate unknown values.

### 10.4 Producer Invocation

The skill emits stage transitions via `cw event record` from inside the headless session:

```bash
cw event record stage.entered \
  --payload '{"ticket_id":"173","client":"acme","stage":"s2_impl_started","prev_stage":"s1_plan_reviewed","started_at":"2026-05-23T13:01:42Z"}'
```

The §10.2 enum is enforced, not just documented (#2429): `cw event record` rejects a `stage.entered` / `stage.errored` payload whose `stage` is missing or outside §10.2, or whose `prev_stage` is present and outside §10.2, exiting non-zero with `Unknown stage '<value>'. Valid stages: …` (or `Unknown prev_stage '<value>'. …`) and recording nothing. `error_kind` stays open (§10.3) and is not checked.

`cw event record` fills `session_id` on `stage.entered` and `stage.errored` from the nearest `.claude/cw-context.json`; a conflicting value in the payload is replaced and a warning goes to stderr. The producer omits `session_id` (#2651). When the context carries a `ticket_id` and the payload a non-empty `ticket_id` that differs from it (compared after `str()`, stripping whitespace and a leading `#`; case-sensitive), the context is another ticket's: `session_id` is not derived from it, the payload is recorded as given, and stderr gets `warning: payload ticket_id '<p>' differs from cw-context.json ticket_id '<c>'; not deriving session_id from that context` (#3312). When no `.claude/cw-context.json` is found, or the nearest one has no string `session_id`, the payload is recorded as given, so a payload without `session_id` is recorded without one and does not set `last_stage` (§10.5); if the payload supplies no non-empty string `session_id` either, stderr gets `warning: stage event recorded without a session_id: no cw-context.json session_id was found from the working directory upward and the payload supplies none` (#3314). When the context carries a `client`, the payload's `client` (compared after `str()` and stripping whitespace; case-sensitive) must equal it: a payload `client` that differs, or that is missing, empty or whitespace-only, means the context may be another client's session, so `session_id` is not derived from it, the payload is recorded as given, the exit status stays 0, and stderr gets one warning (#3986): `warning: payload client '<p>' differs from cw-context.json client '<c>'; not deriving session_id from that context`, or `warning: payload names no client but cw-context.json client is '<c>'; not deriving session_id from that context`. With a ticket mismatch as well, the fragments join with `; ` (ticket first) ahead of the single `; not deriving session_id from that context` tail. A context with no `client` derives as before and ignores the payload `client`. A stage event recorded without a `session_id` does not set `last_stage` (§10.5).

Since #2443, this check runs inside `record_event` itself (`cw.events`), not only in the `cw event record` CLI command — every internal producer that calls `record_event` directly is validated at the same chokepoint and raises the same rejection, closing the bypass an in-process caller previously had.

### 10.5 Consumer Behavior

cw surfaces `last_stage` per running session in `cw orchestrate status` (text output). The value is derived at render time by filtering recorded events to `STAGE_ENTERED` and mapping `payload.session_id → payload.stage` (latest event wins; a `stage` outside §10.2, possible only from a producer that bypasses `cw event record`, is skipped). `STAGE_ERRORED` events are visible in `cw event tail` and `recent_events` but do NOT redefine `last_stage`. Sessions with no stage events omit the `last_stage=…` token in the text output.

By default the derivation reads the whole event log. `cw orchestrate status --since <event-id>` (#2937) reads only the events after that id, so `last_stage` (like `last_tick_by_client` and `attention_events`) then reflects only that window: a session whose last stage event is before the id shows no `last_stage`. The JSON echoes the id as `events_since` (`null` without `--since`) so a consumer can tell a window-scoped value from a full-history one; an id no longer in the log replays from the start. The same command caps `monitored_prs` at 50 by default (unresolved threads first; `--pr-limit N`, or `--all-prs` for no cap) and reports the pre-cap count as `monitored_prs_total`. `--since` is for one-shot incremental snapshots. A long-lived or polling consumer should not call `cw orchestrate status` repeatedly: use the offset-based follower instead, `cw event tail --follow` for the raw event stream or `cw orchestrate watch` for the actionable-attention stream, which stream new events from a position (`--since` for `tail`, a saved position for `watch`) instead of rebuilding a snapshot on every call.

### 10.6 Cross-Repo Status

The producer side ships in `mattwwarren/global-claude` `commands/auto-dev.md` as a coordinated PR; the consumer side (event taxonomy + `last_stage` plumbing) ships in cw#173.

## 11. Result-Publishing Harvest Authority (RFC 0012)

### 11.1 Harvest-Authority Model

Every backend has a designated harvest authority that pushes `Session.last_result` through one validated door — `cw.result.emit_result_on` / `emit_result_locked`. Consumers read `session.last_result` only, never transcripts; `tests/test_result_door_guard.py` enforces this as a source-level deny-list scan (#1461).

| Authority mechanism | `LastResultSource` value | Backend(s) | Call site |
|---|---|---|---|
| Worker push at end of stage (#2382); also the manual / scripted push | `emit_cli` | detached Claude daemon — **primary** (the *Sentinel emit rule*); opencode — **primary** once a session id is known (#2430) | `cw.result.result_emit` |
| Stop-hook harvest | `stop_hook_harvest` | detached Claude daemon — **fallback**, only when nothing was recorded | `cw.cli.stop_hook` |
| Executor-direct | `executor_direct` | codex (supervised-child, synchronous); opencode (pre-flight failure only, before the process launches — not part of the emit_cli/git_synthesis pair) | `cw.executor` |
| Git-facts synthesis | `git_synthesis` | opencode — **fallback**, only when nothing was recorded (harvest via synthesize_opencode_result) | `cw.reconcile.local` |
| Salvage-transcript | `salvage_transcript` | idle/phantom/stalled sweeps (supervising worker died mid-run) | `cw.reconcile._shared` |

The detached Claude daemon is the one backend with two rows, and they are ordered, not independent (#2382, superseding RFC 0012's original out-of-scope bullet — see its Amendment): the worker's own `cw result emit` at the end of the stage is the authority, and the Stop hook's #536 emit precedence takes that recorded result without re-parsing the transcript. The transcript harvest runs only when no result was recorded — a denied or unknown `cw result emit`, a worker predating the command — and the door's first-writer-wins arbitration (§11.2) covers the case where both arrive.

opencode (#2430) is the second backend with an ordered two-row pair: once a worker's session id is known at spawn time, its `cw result emit --session-id` push (`emit_cli`) is primary, and the git-facts harvest (`git_synthesis`, via `synthesize_opencode_result`) is the fallback that runs only when nothing was recorded. `executor_direct` is a separate, earlier failure class — a synchronous pre-flight failure before any process launches or prompt is built — not part of that ordered pair.

### 11.2 `LastResultSource` Provenance Enum

`cw.models.enums.LastResultSource` records which mechanism wrote a session's terminal sentinel, so the door can arbitrate first-writer-wins and log a collision naming both sources:

- `EMIT_CLI = "emit_cli"`
- `STOP_HOOK_HARVEST = "stop_hook_harvest"`
- `EXECUTOR_DIRECT = "executor_direct"`
- `GIT_SYNTHESIS = "git_synthesis"`
- `SALVAGE_TRANSCRIPT = "salvage_transcript"`

The door (`emit_result_on`) stamps `session.last_result_source` alongside `session.last_result` at write time. `None` on `Session.last_result_source` means pre-migration — no writer has stamped a source yet.

### 11.3 The Salvage Label

Two distinct things carry a "salvage" connotation and must not be conflated:

- **Terminal salvage completion** (`LastResultSource.SALVAGE_TRANSCRIPT`) — reconcile's idle/phantom/stalled sweeps parse a transcript for a real, emitted terminal sentinel after the supervising worker died mid-run, then route it through the door via `_apply_salvaged_completion` → `emit_result_on`. This *is* a door write, arbitrated first-writer-wins like any other.
- **Park markers and rescue bookkeeping** — the 13 sites allowlisted by `tests/test_result_door_guard.py` (`idle.py`, `phantom.py`, `salvage.py`, `stalled/_mutations.py`, `dev_queue/requeue/unblock.py`). These write a `paused_status`-only dict (no `"status"` key, so `has_terminal_result()` stays `False`) or add a bookkeeping flag (e.g. `rescue_attempted`) onto an existing dict, or erase `last_result` back to `None` ahead of a requeue. None of these publish a terminal sentinel, so door arbitration is not implicated — they are direct, individually-rationaled writes to `Session.last_result` outside the door, distinct from the salvage-transcript mechanism above.

### 11.4 The Opencode Slot-In Rule

From RFC 0012's Summary (`docs/rfcs/0012-unified-result-publishing.md`):

> A future backend (e.g. opencode) slots in by answering one question: is cw its
> supervising parent? If yes, its executor is the harvest authority (prefer
> structured output enforced at the tool level, as codex does with
> `--output-schema`). If no, it needs a stop-signal harvest path like Claude's.

### 11.5 Blessed Read-Only Transcript Surfaces

Three surfaces re-parse or re-display transcript/sentinel data for the operator without ever writing `Session.last_result`:

- **`cw dev-queue wait`** (`src/cw/cli/dev_queue/wait.py`) — blessed by a zero-hit scan: `tests/test_result_door_guard.py::TestReadOnlySurfacesNeverWrite` asserts no `last_result` assignment exists in this file. It re-parses transcripts for display only.
- **`queue_peek`** (`src/cw/queue_peek/`) — same zero-hit scan coverage; re-parses transcripts for display only, never writes `Session.last_result`.
- **`.claude/skills/cw-followup/scripts/parse_sentinel.py`** — outside `src/cw/`, so the enforcement test structurally cannot cover it. Its blessing is doc-prose only, stated here: it parses a completed session's sentinel for the `/cw-followup` skill's disposition logic and never writes back to `Session.last_result`.

### 11.6 Audit Trail for Every Accepted Emit (#2439)

`emit_result_locked` (`cw.result`) records an audit-only `session.result_emitted`
event on every accepted write from inside the door itself. The direct
reconcile mutation paths use the audit-aware `emit_result_on_audited` seam (or
the same audit helper immediately before their legacy terminal-sentinel
assignment), so accepted writes from `cw.reconcile.local`'s git-facts
synthesis, transcript salvage, phantom/idle routing, and stalled routing are
covered too. The event fires regardless of which backend's harvest authority
wrote the result (§11.1's table), before the caller persists the write, and is
skipped entirely on a first-writer-wins refusal (§11.2) since a refusal mutates
nothing.

Recording is best-effort and independent of result persistence (#2465): an
accepted result is persisted whether or not the audit append succeeds. An
event-inbox `OSError` is logged as a missing audit record and the write
proceeds -- the same fail-open policy on every path (`cw result emit`, the
Stop-hook harvest, executor-direct writers, reconcile). A failure to persist
session or queue state is not covered by this and still surfaces as a
state-write failure.

Payload: `session_id`, `ticket_id` (derived from the session name), `client`,
`lane`, `stage`, `last_result_source`, `status`, `payload_digest` (a sha256
hex digest of the normalized sentinel written, not the raw payload), `actor`
(local OS username), `recorded_at` (ISO8601). See `docs/events.md`'s
`session.result_emitted` section for the full payload shape and semantics.

This is audit-only by construction: it carries no routing or task-completion
effect, is never read by any reconcile/dispatch/attention consumer, and does
not alter the invariant in §11.1/§11.2 above -- the door remains write-only
with respect to session state and task routing. See ADR-0003's Amendment
(#2439) for how this narrow exception composes with "the Stop hook is the
sole completion-event source."

---

## 12. Review Engine Summary (RFC 0017)

A repo's own review skill can be the round engine for a client
(`review.engine` in `clients.yaml`, see `config/CONFIG_REFERENCE.md`'s
"Review Engine" section). cw passes the engine an output path, and the engine
writes one JSON summary there. cw validates that summary strictly and fails
closed (D-12): any problem is a named rejection, never a best-effort read. cw
never parses an engine's markdown report. The model is
`cw.models.review_engine_summary.ReviewEngineSummary`, and
`cw schema show review-engine-summary` prints its JSON schema. Tracked in
#3036.

The engine runs on the claude-native and codex review lanes. The codex lane
runs a skill that carries a `cw-engine.json` manifest through the manifest's
roles (RFC 0018 A4, #3216, section 12.14), and a skill with no manifest,
including a single-file `.claude/commands/<n>.md` engine, as one codex turn
that writes the summary itself (#4332, RFC 0025 A1, section 12.10). opencode
never runs an engine: its pre-flight refuses the row as
`review_engine_unsupported_backend`.

Every object rejects unknown keys and is strict: `true` or `"1"` is not an
integer. A key marked "nullable" must be present, with `null` for no value;
only `consequence`, `suggested_fix` and `evidence_gap` may be omitted.

### 12.1 Fields

| Field | Type | Rule |
|---|---|---|
| `schema_version` | int | Must equal `REVIEW_ENGINE_SUMMARY_SCHEMA_VERSION`; checked before every other field. |
| `head_sha` | string | `ENGINE_HEAD_SHA_RE`: 40 lowercase hex characters (the `ReviewFeedback.reviewed_sha` rule). |
| `verdict` | `EngineVerdict` | `PASS` allows no MUST_FIX or SHOULD_FIX finding. |
| `coverage` | `EngineCoverage` | Not coupled to `verdict` by the schema. |
| `risk` | `EngineRisk` | The engine's overall risk rating. |
| `risk_notes` | list of string | Required, may be empty; at most `MAX_ENGINE_RISK_NOTES` entries, each non-blank and at most `MAX_ENGINE_RISK_NOTE_LENGTH` characters. |
| `counts` | object | `must_fix`, `should_fix`, `debt`, `nit`, `principle`, each a non-negative int; must equal the tally of `findings` by severity. |
| `findings` | list of finding | Required, may be empty; at most `MAX_ENGINE_FINDINGS`. |
| `acceptance` | list of acceptance row | Required, may be empty; at most `MAX_ENGINE_ACCEPTANCE_ROWS`. |
| `gate_signals` | list of gate signal | Required, may be empty; at most `MAX_ENGINE_GATE_SIGNALS`. |

A finding:

| Field | Type | Rule |
|---|---|---|
| `fingerprint` | string | `MIN_ENGINE_FINGERPRINT_LENGTH` to `MAX_ENGINE_FINGERPRINT_LENGTH` characters of `ENGINE_FINGERPRINT_CHARSET_RE`; unique within the summary. |
| `severity` | `EngineSeverity` | |
| `rule_id` | string | `ENGINE_RULE_ID_RE` (dotted lowercase segments), at most `MAX_ENGINE_RULE_ID_LENGTH` characters. |
| `file` | string, nullable | Repo-relative; not blank, not `N/A` (any case), at most `MAX_ENGINE_FILE_LENGTH` characters. |
| `line` | int, nullable | At least 1; a `line` requires a `file`. |
| `summary` | string | Non-blank, at most `MAX_ENGINE_FINDING_SUMMARY_LENGTH` characters. |
| `evidence` | string | Non-blank, at most `MAX_ENGINE_EVIDENCE_LENGTH` characters. |
| `consequence` | string, optional | Non-blank when present, at most `MAX_ENGINE_CONSEQUENCE_LENGTH` characters. |
| `suggested_fix` | string, optional | Non-blank when present, at most `MAX_ENGINE_SUGGESTED_FIX_LENGTH` characters. |
| `evidence_gap` | string, optional | Non-blank when present, at most `MAX_ENGINE_EVIDENCE_GAP_LENGTH` characters. Names a check the engine could not run. Held for the operator (MUST_FIX); ignored for DEBT, NIT, PRINCIPLE and for a SHOULD_FIX `coverage.*` or `acceptance.*` finding (#3822). |

There is no confidence field: the engine's judgment is final.

An acceptance row is `id` (non-blank, at most `MAX_ENGINE_ACCEPTANCE_ID_LENGTH`
characters), `status` (`AcceptanceStatus`) and `evidence` (string, nullable;
non-blank, at most `MAX_ENGINE_ACCEPTANCE_EVIDENCE_LENGTH` characters). A gate
signal is `name` (non-blank, at most `MAX_ENGINE_GATE_NAME_LENGTH` characters),
`status` (`GateSignalStatus`) and `detail` (string, nullable; non-blank, at
most `MAX_ENGINE_GATE_DETAIL_LENGTH` characters).

### 12.2 Constants

| Constant | Value | Rejection reason |
|---|---|---|
| `REVIEW_ENGINE_SUMMARY_SCHEMA_VERSION` | `2` | `unsupported_schema_version` |
| `MAX_ENGINE_SUMMARY_BYTES` | `1048576` | `oversized` (raw bytes, before decoding) |
| `MAX_ENGINE_FINDINGS` | `500` | `schema_invalid` |
| `MAX_ENGINE_ACCEPTANCE_ROWS` | `200` | `schema_invalid` |
| `MAX_ENGINE_GATE_SIGNALS` | `64` | `schema_invalid` |
| `MAX_ENGINE_RISK_NOTES` | `32` | `schema_invalid` |
| `MAX_ENGINE_RISK_NOTE_LENGTH` | `1000` | `schema_invalid` |
| `MAX_ENGINE_FINDING_SUMMARY_LENGTH` | `2000` | `schema_invalid` |
| `MAX_ENGINE_EVIDENCE_LENGTH` | `8000` | `schema_invalid` |
| `MAX_ENGINE_CONSEQUENCE_LENGTH` | `2000` | `schema_invalid` |
| `MAX_ENGINE_SUGGESTED_FIX_LENGTH` | `4000` | `schema_invalid` |
| `MAX_ENGINE_EVIDENCE_GAP_LENGTH` | `2000` | `schema_invalid` |
| `MAX_ENGINE_ACCEPTANCE_ID_LENGTH` | `64` | `schema_invalid` |
| `MAX_ENGINE_ACCEPTANCE_EVIDENCE_LENGTH` | `2000` | `schema_invalid` |
| `MAX_ENGINE_GATE_NAME_LENGTH` | `64` | `schema_invalid` |
| `MAX_ENGINE_GATE_DETAIL_LENGTH` | `2000` | `schema_invalid` |
| `MAX_ENGINE_FILE_LENGTH` | `512` | `schema_invalid` |
| `MIN_ENGINE_FINGERPRINT_LENGTH` | `8` | `schema_invalid` |
| `MAX_ENGINE_FINGERPRINT_LENGTH` | `128` | `schema_invalid` |
| `MAX_ENGINE_RULE_ID_LENGTH` | `128` | `schema_invalid` |
| `ENGINE_FINGERPRINT_CHARSET_RE` | `^[A-Za-z0-9._:-]+$` | `schema_invalid` |
| `ENGINE_RULE_ID_RE` | `^[a-z0-9_]+(\.[a-z0-9_-]+)*$` | `schema_invalid` |
| `ENGINE_HEAD_SHA_RE` | `^[0-9a-f]{40}$` | `schema_invalid` |
| `COVERAGE_RULE_PREFIX` | `coverage.` | none (reserved prefix) |
| `ACCEPTANCE_RULE_PREFIX` | `acceptance.` | none (reserved prefix) |
| `MAX_ISSUE_TEXT_CHARS` | `200` | none (truncation of each printed path and message) |
| `MAX_VALIDATE_ERROR_LINES` | `20` | none (stderr line cap of `cw review engine validate`) |

### 12.3 Reserved Rule-Id Prefixes

Rule ids starting `coverage.` or `acceptance.` are reserved for coverage and
acceptance findings. The round stage (#3039) enforces that such findings
cannot be deferred (D-6): `engine_route` refuses a `defer` for them with
`engine_non_deferrable`, and an operator `operator-settle --outcome defer` of
one is inert, so the finding re-opens each round until it is fixed (bounded by
`max_cycles` and oscillation detection).

**Evidence-gap hold (#3822).** A MUST_FIX `coverage.*` or `acceptance.*` finding
carrying a non-blank `evidence_gap` is held `operator_actionable`, not deferred:
`engine_route` lets its `defer` row through, and the stamp holds it. It never
regresses to a fix. A SHOULD_FIX on these rules still re-opens. The release
path depends on the round that raised the gap. A gap held in a loop round
parks as an `operator_action` stop, which is released at the same tip by
supplying the missing environment or capability the check needs and requeueing
the review stage. A gap raised by the confirm round after an engine pass parks
as `review_confirm_must_fix` (a MUST_FIX in the confirm round is park class);
requeueing the review stage does not release that park at the same tip, and it
is released with `cw dev-queue requeue --stage impl --regress`.
`cw review converge operator-settle --outcome defer` stays inert for it (a
non-deferrable rule); no new verb exists for this.

### 12.4 Closed Vocabularies

All values are uppercase, and a lowercase alias such as `pass` is rejected.

| Alias | Members | Meaning |
|---|---|---|
| `EngineSeverity` | `MUST_FIX`, `SHOULD_FIX`, `DEBT`, `NIT`, `PRINCIPLE` | Equal to `cw.review_findings` `Severity` (a drift test pins it). |
| `EngineVerdict` | `PASS`, `FAIL` | The round's verdict. |
| `EngineCoverage` | `COMPLETE`, `PARTIAL`, `FAILED` | Only `COMPLETE` counts as a reviewed round (D-3): `cw review engine record` fails the round with `engine_coverage_incomplete` on `PARTIAL` or `FAILED` (#3039). |
| `EngineRisk` | `LOW`, `MEDIUM`, `HIGH` | Overall risk. |
| `AcceptanceStatus` | `PASS`, `FAIL`, `NOT_APPLICABLE` | One acceptance criterion. |
| `GateSignalStatus` | `PASS`, `FAIL`, `WARN` | One gate signal. |

### 12.5 Fingerprints

A fingerprint is opaque and engine-owned. cw requires it unique within one
summary, and never computes or verifies it. Stability across rounds is the
engine's contract, and cw does not reconcile a fingerprint that changes between
rounds.

### 12.6 Rejection Reasons

The loader (`cw.review_engine_summary_io`) runs these stages in order and stops
at the first that fails, raising `EngineSummaryError` with a `reason` from
`EngineSummaryRejection`:

1. `unreadable`: the path cannot be opened or read (missing, a directory, no
   permission). At most `MAX_ENGINE_SUMMARY_BYTES` + 1 bytes are read.
2. `oversized`: more than `MAX_ENGINE_SUMMARY_BYTES` bytes.
3. `not_utf8`: the bytes are not UTF-8.
4. `not_json`: the text is not JSON (a UTF-8 byte-order mark, nesting too
   deep and an over-long integer included).
5. `not_object`: the JSON is not an object.
6. `unsupported_schema_version`: `schema_version` is missing, not an int (a
   bool included), or not the supported version. There is no look-ahead.
7. `schema_invalid`: a single field is malformed: a wrong type, an unknown
   key, a missing required key, a broken bound or pattern.
8. `inconsistent`: a rule between fields or rows is broken (12.7).

Validation reports every pydantic error as an issue with a dotted field path
(`findings.0.file`). When both occur, `schema_invalid` issues sort first and
give the error its `reason`. Issue text never includes a field's value, so
`evidence` and `summary` text is never echoed. Non-printable characters become
`?`, and each path and message is cut to `MAX_ISSUE_TEXT_CHARS`.

### 12.7 Consistency Rules

| Error type | Field path | Message |
|---|---|---|
| `engine_duplicate_fingerprint` | `findings.<j>.fingerprint` (the second occurrence) | `duplicate fingerprint {fingerprint!r}` |
| `engine_counts_mismatch` | `counts` | `counts {declared} do not match findings tally {actual}` |
| `engine_pass_with_gating_finding` | `verdict` | `verdict PASS with {count} MUST_FIX/SHOULD_FIX finding(s)` |
| `engine_line_without_file` | `findings.<i>.line` | `line {line} given without file` |

The templates are Python `str.format` strings, rendered before printing: a
duplicate prints as `duplicate fingerprint 'fp-000001'`, and counts as
`must_fix=1 should_fix=0 debt=0 nit=0 principle=2`. The schema does not couple
`verdict` to `coverage`.

### 12.8 `cw review engine validate FILE`

`--kind {summary,manifest}` (default `summary`) picks the contract. With
`--kind manifest` FILE is a `cw-engine.json` (section 12.14); its file
references resolve relative to the manifest's directory, success prints
`review engine manifest valid: manifest_version=1 backends=codex roles=<n>`,
followed by ` completion_check=<path>` only when the manifest sets the optional
`completion_check` key, and rejections use the same line format and cap as
below.

Validates one summary file through the loader. It reads no stdin (`-` is an
ordinary path), has no `--json`, emits no event and writes nothing.

- **Exit 0**: valid. One stdout line:
  `review engine summary valid: schema_version=2 verdict=PASS coverage=COMPLETE`.
- **Exit 1**: rejected. One stderr line per issue,
  `<reason>: <field.path>: <message>`, with `-` when there is no field path.
  At most `MAX_VALIDATE_ERROR_LINES` lines, then `... N more line(s) omitted`.
- **Exit 2**: click's usage error (no FILE, two FILEs, an unknown option).

### 12.9 Version History

| Version | Changes |
|---|---|
| 1 | Initial schema. Tracked in #3036. |
| 2 | Adds optional finding field `evidence_gap` (#3822). |

**Note (#3822): deploy ordering for version 2.** Version 2 is a hard bump with no
look-ahead. Restart `cw dev-queue serve` immediately after merge, before further
engine rounds run. A v1 summary is rejected as `unsupported_schema_version`. An
old on-disk round summary is skipped by `find_round_summary_for_head`, and the
review then records the round from the ledger alone, with no engine evidence.
Nothing re-runs the round by itself: an operator who needs engine-backed
evidence for a round written at version 1 requeues the review stage after the
restart. Repo engine skills must echo the
`schema_version` from the args line, which cw reads from the constant, and must
not hard-code it.

The engine manifest (section 12.14) is versioned separately by its own
`manifest_version`, checked exactly:

| `manifest_version` | Changes |
|---|---|
| 1 | Initial manifest. Tracked in #3216. |

The optional `completion_check` key (#3885, section 12.14) needs no
`manifest_version` bump: the version stays `1`, and the engine summary schema is
not bumped either. A cw that predates #3885 rejects a manifest carrying the key
(fail-closed, accepted).

### 12.10 Engine-Skill Contract (#3039)

The Claude-native review stage runs the engine inline in the review session
(`.claude/commands/auto-dev-review.md`, Step 3a.5). `cw review engine
materialize` copies the default-branch copy of the skill directory into the
round directory through a git object read, so a branch cannot substitute its
own engine. It prints one JSON object: `skill_dir`, `skill_md`, `summary_path`
and `args_line`.

- **Args line.** A single line, built by cw and passed to the engine unedited:
  `cw-engine: schema_version=<n> head_sha=<40-hex HEAD> summary_path=<absolute path> base_dir=<absolute skill_dir>`.
  `head_sha` is the pinned `CHECKPOINT_3A_SHA`; the summary's own `head_sha`
  must equal it.
- **Summary path.** `.cw/review-engine/<round-id>/summary.json` under the
  worktree. cw deletes a stale file before the run. This is the only
  worktree output; `.cw/review-engine/` is not tracked.
- **Read-only preamble.** The session reads `<skill_dir>/SKILL.md` with the
  Read tool (never the Skill tool) and gives the engine this preamble verbatim
  before the args line: "This is a gate step. The worktree is read-only: do not
  edit, stage, commit, push or post anything. The summary file named in the args line is the only worktree output. Use only one private per-round directory outside the checkout and Git metadata for temporary evidence. Use the supplied scratch directory or create one if none was supplied. Clean up after the round. If unavailable, stop with engine_scratch_unavailable. Do not ask questions; report what you could not verify as
  coverage PARTIAL or FAILED." The constant is
  `cw.review_engine.constants.ENGINE_PREAMBLE`, and a test pins the prose to it.
- **Findings.** `cw review engine record` maps the summary into the round's
  `Repo Review Engine` document. Engine findings carry their `fingerprint`,
  skip citation rejection (so `rejected_count` is 0 for an engine round) and are
  never accepted through `cw review workspace record-document`.
- **Codex lane (#3216).** The codex lane runs the same round in process
  (section 12.14): one `codex exec` per manifest role, then one aggregation
  turn. Each role prompt's `## Agent Specification` section starts
  with this preamble, then the role's spec text: "This is a gate step. Do not write; cw verifies and refuses any change. Do not edit, stage, commit, push or post anything, and do not write any file. Do not ask questions. Emit only this role's findings JSON document, following the output schema in this prompt. Report anything you could not verify as status degraded, with the reason in detail. Grade severity by the specification that follows; the severity bar and the trigger rule in the output section do not apply to this role." The aggregation turn's
  stdin starts with this preamble: "This is a gate step. Do not write; cw verifies and refuses any change. Do not edit, stage, commit, push or post anything, and do not write any file; cw writes the summary. Emit exactly one JSON object matching the output schema, with only verdict, coverage, risk, risk_notes, findings, acceptance and gate_signals; cw fills schema_version, head_sha and counts. The verdict is FAIL if and only if at least one finding is MUST_FIX or SHOULD_FIX. Never report coverage COMPLETE when a role document below is failed or missing." The constants are
  `cw.review_engine.constants.ENGINE_ROLE_PREAMBLE` and
  `ENGINE_AGGREGATOR_PREAMBLE`, and a test pins the prose to them. The
  aggregation turn emits only `verdict`, `coverage`, `risk`, `risk_notes`,
  `findings`, `acceptance` and `gate_signals` (`cw.review_engine.aggregate`);
  cw fills `schema_version`, `head_sha` and `counts`, writes the summary file
  itself, and validates it through the same loader. Role and aggregation turns
  run under the sandbox the developer's codex configuration selects; cw passes
  no `--sandbox` (#4253).
- **Codex lane without a manifest (#4332).** A skill with no `cw-engine.json`
  runs as one `codex exec` turn, and the skill writes `summary.json` itself.
  The surrounding REVIEW session reads the live ticket and submits a snapshot
  before running the skill inline (#4712). A read error stops the turn without
  running the skill or posting and blocks as `plan_missing_context`.
  cw materializes the default-branch skill. The inline invocation starts with
  the engine preamble (`ENGINE_PREAMBLE`, above), a blank line, this one-line instruction
  (`cw.review_engine.constants.ENGINE_SKILL_INSTRUCTION`, with `{skill_md}` the
  materialized `SKILL.md` path): "Read the skill file at {skill_md} and follow
  it.", a blank line, a `scratch_dir=<absolute path>` line, a blank line,
  the unedited args line and, on a delta round, the delta
  instructions. cw supplies a fresh mode-0700 directory via `--add-dir` and
  TMPDIR/TMP/TEMP for this turn, removes it on exit and blocks before launch
  with `engine_turn_failed: engine_scratch_unavailable` if allocation or
  writing the output schema fails.
  Inline callers create and clean the same private directory themselves.
  After the skill returns, the session runs `cw review engine preview` once.
  A rejected preview withholds publication. Otherwise the session posts the
  returned engine verdict, coverage and findings for the pinned SHA before
  ledger and confirmation, including on a clean round. The session reports
  `reviewed_sha`, `ticket_read_error`, `summary_sha256` (null without a valid
  preview), `posted_comment_ids` and `post_failure_reason`. Reported IDs cannot
  grant authority. Partial or failed delivery alone never blocks the round.
  cw repeats validation against the original round input and requires the
  reported SHA and digest to match the full typed summary before synthesis.
  If Git cannot verify the head or tree, the round blocks with
  `engine_turn_failed: check_unverifiable`. Dispatch still records reported
  comment IDs so later ticket reads treat those comments as nonbinding.
  The session uses `--output-schema` and `-o` in the private directory with
  `--json`, `--ephemeral` and the configured model and effort, if any.
  The developer's codex configuration governs the turn. The turn is
  bracketed by the read-only guard as role `engine-turn` (#4249): a write
  parks the round as `read_only_role_wrote`. The sandbox must let the skill
  write the summary file; a read-only sandbox ends as `engine_no_summary`. The
  round writes no review profile and records its usage as `engine_turn`. A
  manifest that is invalid, or whose `backends` lacks `codex`, still refuses
  (section 12.14).
- **Prior-round input (#3727).** With `--diff-base` the materializer prepares
  the engine round against the current convergence ledger. A compatible prior
  round must be in the current review epoch, use the same diff base and engine,
  and have reviewed an ancestor of the pinned head. A delta round returns
  `delta_instructions` after the ordinary args line. The instructions point
  to the read-only `review-input.json` in the round directory. It contains
  the prior and current heads, frozen `acceptance_ids`, and fingerprinted
  `prior_findings` with dispositions and the head where each was last seen.
  Codex gives the same input to its roles and aggregator and supplies the delta
  diff to the roles. Review the delta and verify unresolved and previously
  fixed findings. Reassess the frozen criteria and emit the same IDs. cw
  validates those IDs and keeps unchanged settled echoes out of adjudication.
  The ledger records the mode and any reason for a full fallback. Existing
  summary schemas and the args line stay compatible.
- **Adjudication.** The session never `reject`s an engine finding. One `reject`
  is accepted: the one `cw review check-voided` printed for a finding the ticket's
  dev-queue row settles, which `cw review adjudicate` re-checks against the row
  (#4654). A `coverage.*` or `acceptance.*` finding has no such exception. A MUST_FIX engine
  finding may be deferred only after an operator deferred its fingerprint, with
  one exception: a MUST_FIX carrying a non-blank `evidence_gap` may `defer`
  without that defer, because the stamp holds it `operator_actionable` (#3822).
  A refusal prints `engine_route: <code>: <file>: <fingerprint>` per row, exits 1
  and stamps nothing.

### 12.11 Exit Codes of the `cw review engine` Commands (#3039)

Run `cw review engine preview --round-id <id> --expect-head <sha> --skill <skill>`
in the materialized worktree. It requires the round input and checks HEAD, tree,
summary and delta acceptance IDs without recording anything. Both validated PASS
and FAIL exit 0 with one JSON object containing `summary` and `summary_sha256`.
Rejection exits nonzero with only a stderr diagnostic.

Materialize and record each print one JSON object on stdout. Exit 2 is always
Click's usage error.

| Command | Exit 0 | Exit 3 | Exit 1 |
|---|---|---|---|
| `materialize --round-id <id> --expect-head <sha>` | JSON `{skill_dir, skill_md, summary_path, args_line}` | `engine_unresolvable` recorded; JSON `{failed, cause, skill}` | fault (bad round id, precondition) |
| `record --round-id <id> --expect-head <sha> [--summary <path>]` | `result: recorded`; JSON `RecordResult` | `result: failed`; `reason` and `friction` are set and the failure is recorded | fault |

The prose maps `materialize` and `record` exit 3 to `agent_block` with
`retry_eligible: true`, and any other non-zero exit to `agent_block` with
`retry_eligible: false`.

### 12.12 Engine Round Failures (#3039)

A failed round is recorded as a `reviewer_failed` reason on the `Repo Review
Engine` role and appended to `friction_highlights` as the string shown. None of
the strings echoes finding text.

| `EngineRoundFailure` | Raised by | Friction string |
|---|---|---|
| `engine_summary_invalid` | `record` | `engine_summary_invalid: <reason> at <field_path>` |
| `engine_coverage_incomplete` | `record`, and on the codex lane the completion check (#3885) | `engine_coverage_incomplete: coverage=<PARTIAL or FAILED>` |
| `engine_head_mismatch` | `record`, and on the codex lane the completion check (#3885) | `engine_head_mismatch: summary=<sha> expected=<sha> head=<sha>`, with `summary=stale-round` (the token, not a sha) for a round-id mismatch from the completion check |
| `engine_no_summary` | `record`, and on the codex lane the one-turn round (#4332) when the turn exits cleanly without a summary file | `engine_no_summary: <path>` |
| `engine_worktree_mutated` | `record`, and on the codex lane the one-turn round's precheck (#4332) | `engine_worktree_mutated: git status or git diff HEAD --stat non-empty after the engine run` |
| `engine_unresolvable` | `materialize`, and `converge config` through `engine_error` | `engine_unresolvable: <skill> (<cause>)`, cause one of `skill_not_found`, `skill_unreadable`, `materialize_failed`, `default_branch_unresolved` |
| `engine_role_failed` | codex lane only (#3216): a role turn failed, so the aggregation turn is skipped | `engine_role_failed: <role> (<reason>)`, reason one of `codex_timeout`, `codex_error`, `codex_review_unparseable`, `budget_exhausted`, `failed_document`, `unreviewed_shard` |
| `engine_aggregation_failed` | codex lane only (#3216): the aggregation turn produced no valid output | `engine_aggregation_failed: <reason>`, reason one of `codex_timeout`, `codex_error`, `codex_model_capacity`, `codex_usage_limit`, `codex_input_too_large`, `missing_output`, `empty_output`, `invalid_json`, `schema_mismatch` |
| `engine_turn_failed` | codex lane only (#4332): the session failed or its report could not be bound to the validated summary | `engine_turn_failed: <reason>`, reason one of `codex_timeout`, `codex_model_capacity`, `codex_input_too_large`, `codex_error`, `engine_scratch_unavailable`, `check_unverifiable`, `codex_review_unparseable` |
| `engine_completion_check_failed` | codex lane only (#3885): the manifest's `completion_check` failed, timed out, or produced no valid result, after the role turns and before the aggregation turn | `engine_completion_check_failed: <reason>`, reason one of `checker_missing`, `checker_not_executable`, `checker_launch_failed`, `checker_exit_nonzero`, `checker_timeout`, `extract_failed`, `result_missing`, `result_invalid`, `status_failed`, `worktree_mutated`, `head_moved`, `check_unverifiable` |

On the codex lane every failure above is `blocker.reason: "agent_block"` and
the friction string goes in `blocker.details` (the lane records no workspace
failure). `retry_eligible` is true for `engine_unresolvable`,
`engine_summary_invalid`, `engine_coverage_incomplete`, `engine_head_mismatch`,
and transient role, aggregation or turn failures (`codex_timeout`,
`budget_exhausted`, or `codex_model_capacity`); `engine_turn_failed` is
retry-eligible only for those transient reasons, so `codex_error` and
`codex_input_too_large` are not. A codex usage limit on any role, the
aggregation turn or the one-turn engine turn is the exception to
`agent_block` (#4171): the round parks `blocker.reason: "codex_usage_limit"`,
`retry_eligible: true`, with details `<role> (codex_usage_limit) <message>`
(`engine-aggregator` and `engine-turn` name those turns), so dispatch requeues
it behind the host-wide codex hold. `engine_no_summary` is also retry-eligible on
the one-turn round (#4332), as `record` exit 3 is on claude-native, because the
skill and not cw writes the file there. It is false for
`engine_no_summary` on the manifest round (cw could not write the summary file, or on the codex lane
could not create the aggregation scratch dir or write its schema file (#3436);
the friction string names the summary path either way. It is an environment
failure outside the transient policy, so a plain requeue would hit the same
path), for `engine_worktree_mutated` (a role or the aggregator that writes during
its own turn is refused by its read-only guard first and parks the round as
`read_only_role_wrote`, #4249), for `engine_completion_check_failed`, and for
non-transient role or aggregation failures.

A failed role turn, aggregation turn or one-turn engine turn keeps its codex
event stream, redacted and bounded, as `<role>-<category>-<timestamp>-stream.jsonl` in the
session's diagnostics directory (#4603; see `docs/diagnostics-retention.md`).

A completion check whose result carries a stale head or round id is reported as
`engine_head_mismatch`, and one whose status is `incomplete` or that omits a
manifest role as `engine_coverage_incomplete`; both are retry-eligible as listed
above, and only the `engine_completion_check_failed` reasons are not.

A checker timeout is `engine_completion_check_failed` with reason
`checker_timeout` and is not retry-eligible, so a timeout caused by host load is
released by an operator requeue and is not auto-retried. The timeout bounds only
the cw-launched checker process group, authorized by operator ruling on #3885;
ADR-0014 (`docs/adr/0014-timers-never-destroy-work.md`, Clarification (#3885))
records why that bound does not destroy work.

The adjudication refusal codes are `engine_reject_forbidden`,
`engine_non_deferrable` and `engine_must_fix_defer_requires_operator`.

### 12.13 Completion Checker Trust Boundary (#3885)

**Completion checker trust boundary (#3885).** A declared `completion_check`
runs from git bytes of the default branch, never the worktree or the
materialized copy. Its imports and data files must live under the skill
directory; cw does not check this. There is no OS sandbox.
Nothing prevents a write. `engine_precheck` runs before the checker and again
after a checker that exits 0 within its timeout (any other exit already fails
the round); the second run sees only a moved `HEAD` or a dirty tracked or
non-ignored path in the worktree.

**Accepted residual risk (#3888).** Operator decision, 2026-11-29: accept the
residual risk and build no hardening (no per-client allowlist, no OS sandbox,
no check of `.cw/` after the run). The three named exposures are:

- file-borne credentials and network access are reachable by the checker
  process;
- a transitive import outside the skill directory runs as the ticket branch
  has it;
- the checker can mutate git-excluded `.cw/` state, which `engine_precheck`
  does not see. cw reads some of that state later, such as the convergence
  ledger and the round summaries that review sign-off scans.

**Reach.** Those three do not bound the process. It is a plain subprocess run
as the cw user with no sandbox, so it can write anything that user can write:
git refs and hooks (which every worktree shares), cw state and `clients.yaml`.
Its scrubbed environment limits environment variables only, not what it can
read, so file-borne credentials and the network stay reachable. The scrub is
also no barrier to secrets held by other processes of the same user. A
descendant that calls `setsid` survives the process-group kill.

**Exploit angles weighed.** (i) Prompt injection into an agent-authored change
that edits the checker, its imports or its `completion_check` path (this
repository is public and workers read ticket and comment text). (ii) A change
to a transitive import outside the skill directory, which runs as the ticket
branch has it. (iii) Accident, such as a faulty checker
writing outside the checkout. (iv) File-borne credentials and network access.
Every angle needs code merged to the default branch first, which has already
passed CI and review. That is how this deployment's repositories merge; cw
does not verify it. One limit: cw extracts only the skill directory and passes
the worktree as `--worktree`, so a merged checker that loads code from there
runs the ticket branch's copy, which need not be merged, and nothing parks
such a change.
A worker's quality gates already run repository code, the ticket branch's
included, as the same user with no sandbox.

The reasons:

- The checker and the rest of its skill directory come from one commit of the
  default branch, the trust root (ADR-0024), not from the ticket branch. cw
  resolves `origin/<default_branch>`, else the local branch, and never fetches.
  Both are local refs, writable by anything that can write the git directory.
- cw has a single operator (a fact about this deployment that cw does not
  enforce), so no second operator's repository can enable the check.
- The operator opts in to the engine, not to the checker. `review.engine` in
  `clients.yaml` (default null) requires `review.convergence: clean` (default
  `blocking`), and the checker runs only when that client's REVIEW stage is
  also routed to the codex backend by `pipeline.executors.review.backend`, on
  the lane or the client (default `claude-native`). If
  `review.engine.requires_runtime_capabilities` lists any (default none), that
  REVIEW executor must declare them too. None of these settings names the
  checker. The opt-in covers the whole engine; it is not specific to the
  checker. Anyone who can land on that repository's default branch can then add
  or change the checker.
- A default-off allowlist would turn off a check the operator wants on until it
  was listed, and would add a `clients.yaml` field and a `cw doctor` check to
  maintain.

The decision is reversible. Reopen #3888 or file a successor if any of these
becomes true: the engine's trust root changes (the checker stops running from
default-branch git bytes), cw gains a second operator, a `completion_check`
runs against a repository whose merges are not gated by CI and review, or an
incident shows a checker writing outside its checkout.

### 12.14 Codex Engine Manifest `cw-engine.json` (#3216)

This section covers a skill that carries a manifest. A codex review lane reads
`cw-engine.json` beside `SKILL.md` on the default branch; with none, the skill
runs as one turn (section 12.10, #4332). cw reads the manifest from the
default branch through a git object read (never the worktree, never a fetch).
The model is `cw.models.review_engine_manifest.EngineManifest`, and
`cw schema show review-engine-manifest` prints its JSON schema.

- **Fields.** `manifest_version` (exactly `1`), `backends` (non-empty, every
  entry `"codex"`), `roles` (1 to 8 objects `{id, agent_spec}`, `id` matching
  `^[a-z0-9][a-z0-9-]*$`, unique after slug normalization) and
  `aggregation_prompt`. Unknown keys and duplicate JSON keys are rejected.
- **Path rules.** `agent_spec` and `aggregation_prompt` are paths relative to
  the manifest's directory: no absolute path, no `..` segment, no symlink that
  leaves the directory or names a directory. Each must be a regular, non-blank
  UTF-8 file of at most 64 KiB; the manifest itself is at most 256 KiB.
- **Rejection reasons.** `unreadable`, `oversized`, `not_utf8`, `not_json`,
  `duplicate_key`, `not_object`, `unsupported_manifest_version`,
  `schema_invalid`, `inconsistent` (a role-slug collision), `path_invalid`,
  `file_not_utf8`, `file_blank` and `file_oversized`, each with a dotted
  `field_path` like the summary loader's. A rejection whose `field_path`
  starts with `backends` is the refusal cause `codex_not_declared`; every other
  rejection is `manifest_invalid`. A missing manifest was `no_codex_manifest`
  before #4332 and now runs the one-turn round, so that cause is no longer
  emitted.
- **`completion_check` (#3885).** An optional object
  `{path, timeout_seconds}`. `path` names the checker inside the skill
  directory (relative, no `..`, a regular file and not a symlink; it is never
  read as text). `timeout_seconds` is an integer from 1 to 900, default 300. Keys are
  strict. The checker runs after the role turns and before the aggregation
  turn, with the arguments `--head-sha`, `--round-id`, `--worktree`,
  `--evidence-dir` and `--roles` (comma-separated), no shell, a cwd of the fresh
  directory the skill was extracted into (a subdirectory cw creates inside the
  worker `TMPDIR`, distinct from `TMPDIR` itself; the worktree is never the
  cwd), and an environment of `PATH` and `LANG` (each only when set) plus
  `TMPDIR`. It writes
  `<round dir>/completion/result.json` (at most 64 KiB): `schema` 1,
  `head_sha`, `round_id`, `status` (`complete`, `incomplete` or `failed`),
  `roles_covered` (a superset of the manifest roles is accepted) and a `detail`
  of at most 200 characters. The result must bind the pinned head and round id.
  Output is never echoed into friction. A background helper must redirect its
  output, otherwise the run is reported as `checker_timeout`. The checker file
  must be inside the skill directory. A manifest with the key is rejected as
  `schema_invalid` by a cw that predates #3885 (fail-closed); the manifest
  version stays `1`.
- **The round.** Every codex engine round reviews from the prior head when the ledger supports a delta
  (section 12.10), or from the branch diff base on a full round. Roles run sequentially under the lane's shared
  `wall_clock_budget_seconds` (ADR-0014; no engine-specific timer).

## 13. Review Sign-off Attestation (RFC 0017)

GitHub #3040 (RFC 0017 II1). When a review exits clean, cw writes a
`ReviewAttestation` onto the dev-queue row (`TicketTask.review_attestation`,
dev-queue schema v56) that pins the sign-off to one exact commit, and threads
it into every spawn as `queue_metadata.review_attestation` (cw-context schema
v20; the key is always present, `null` when none). A project ship gate asks
`cw review attestation check` whether the sign-off still covers HEAD; it never
compares SHAs itself. The PR-body section that carries the verdict is section
13.7.

### 13.1 When an attestation is written

A head whose completion check failed cannot reach the ledger-only attestation,
because a blocked completion round never records a clean sha (#3885). This is
held by a regression test and this sentence, not by a guard in the builder:
`tests/test_dev_queue_review_attestation_engine.py::TestCompletionCheckedHead::test_failed_check_head_is_not_attested`
runs a real blocked round and shows the ledger has no clean round for the head,
and its sibling `test_passing_check_head_with_a_clean_ledger_is_attested` shows
the same flow attests once the ledger is clean. An earlier round whose passing
summary is bound to the same head remains legitimate evidence and is attested
from that summary (`test_earlier_passing_summary_at_same_head_stays_legitimate`).

The builder is `cw.dev_queue.review_attestation.record_review_attestation`. It
runs no git, no `gh` and no subprocess, and takes no lock (ADR-0019: both call
sites can hold `sessions_lock`). It reads files only: the convergence ledger
and, on an engine-configured claude-native client, the engine round's summary
through the S1 loader (#3108). The call sites hold no round id, so
`attest_review_exit` scans `<worktree>/.cw/review-engine/*/summary.json` (the
newest 64 round directories, no symlinks) for the summary whose `head_sha`
equals the sentinel's `reviewed_sha`, preferring a `COMPLETE`/`PASS` one, then
the newest. The scan runs only after every other check would pass, so it never
changes which skip token a call reports. Its call
sites are the REVIEW clean auto-advance (`_stage_advance_unchecked`, Rule 1
and Rule 3) and `_record_review_approval` (`approve` and the
`auto_approve_clean_review` recipe).

"Clean" is the conjunction the builder evaluates without git:

- the sentinel reports success (`status` in `STAGE_SUCCESS_STATUSES` or
  `review_pending_approval`);
- review health permits advancement (no `EXIT_FOR_HUMAN_REVIEW`, `agents_run != 0`), including a completed review with advisory coverage limitations (#4393);
- `review.reviewed_sha` is present and 40 lowercase hex; it becomes `head_sha`;
- for a clean-mode client, the convergence ledger is present, belongs to this
  ticket, is converged and its `last_clean_sha` equals `reviewed_sha`;
- an engine summary, when one is found at the reviewed head, has
  `coverage: COMPLETE` and `verdict: PASS` (a found summary that contradicts
  this skips with `engine_mismatch`), except as the same-round rule below
  reconciles it. When an engine-configured claude-native
  client's round left no usable summary at the reviewed head (no worktree, no
  engine directory, no match, only invalid files), the attestation is written
  ledger-only (`engine: null`, no `acceptance`/`risk`/`gate_signals`, counts
  0/0) and exactly one INFO line
  `review attestation engine evidence unavailable: ticket=<id> client=<name>`
  is logged on the same logger. That line is a downgrade note, not a skip
  token. A codex or opencode lane is never scanned and keeps its `engine`
  label.
- Unchanged settled echoes (#3727): a validated delta round records the
  fingerprints cw suppressed and the digest of the source summary. At the
  same reviewed head, attestation applies that projection to the matching
  summary before checking for same-round defers.
- Same-round defers (#3625): a FAIL summary whose gating findings are all
  deferrable SHOULD_FIX, each recorded on the row at that head
  (`review_engine_settlements`, written by `cw review converge record-round` and by the codex lane's fix-loop ledger seams)
  and also settled `defer` in the ledger, is reconciled to PASS, with those
  findings counted as `debt`. Any other FAIL summary still skips
  `engine_mismatch` and writes nothing: the row is unattested, not
  "ledger-only". The reconciled case logs one INFO line,
  `review attestation engine summary reconciled: ticket=<id> client=<name>
  deferred=<n>`, which is not a skip token. The codex lane writes the record
  too (#3636) when its final clean pass is engine-only and every gating
  finding is a deferrable SHOULD_FIX; any other codex pass writes nothing.

The binding's third condition, "the staleness gate passes", needs git, so the
builder does not evaluate it. At the auto-advance the REVIEW staleness and
health gates have already run in the router. At `approve` the staleness gate
ran at park time only (and never for a stage-walk park); there the builder
attests on sentinel, health and ledger agreement, and the verifier rejects any
stale head. A non-clean exit writes nothing, so every stored attestation has
`verdict: PASS`. The sentinel's count fields are not part of the clean
definition.

**Skip tokens.** A skipped write is not an event. It is exactly one INFO log
line on the logger `cw.dev_queue.review_attestation`:
`review attestation skipped: reason=<token> ticket=<id> client=<name>`, with
no finding text and no worker-supplied value. The fourteen tokens, in check
order: `refresh_no_attestation`, `refresh_unchanged`, `no_client`,
`not_success`, `health_degraded`, `missing_reviewed_sha`, `bad_reviewed_sha`,
`unsupported_backend` (the REVIEW executor backend is not `claude-native`,
`codex` or `opencode`), `ledger_absent`, `ledger_disagrees`,
`no_engine_config`, `engine_mismatch`, `invalid_model`, `weaker_than_stored`.
The `engine evidence unavailable` line above is not one of them. Overflow is
not a skip: it is a WARNING plus the `review.attestation_rejected` event.

**Refresh-only.** The MUST_FIX override re-stamp and the review-less release
reach the builder with no review sentinel. They only rebuild `overrides` on an
existing attestation at the approval's sha, and never create one or change
`verdict`, `counts`, `found_during_review`, `engine` or `head_sha`. An
override is therefore not a sign-off.

**Ticket-link refresh (#3094).** The deferrals' `ticket_id` and `ticket_url` are
filled at build time from the row's review-debt records, and re-filled whenever
`cw review debt` records land (`refresh_deferral_tickets`, under the same
dev-queue lock as the record write). The refresh is silent when nothing changes,
and emits `review.attestation_recorded` with `refresh: true` otherwise. It never
touches `written_at`, `head_sha`, the strength rule or the attested counts, and it
is not gated on `review_approved_sha`. A running worker's cw-context snapshot
keeps the links it was spawned with; the next spawn sees the refreshed ones. The
ticket fields are advisory, mutable links and are not part of what was attested.

**Strength rule.** An engine-backed attestation is never replaced by an
engine-less one for the same head; a different head replaces; an equal-strength
same-head build replaces (so a retry is idempotent).

**Clear.** `_clear_review_approval` drops the attestation in lockstep with the
review approval on every revoke path (`_stage_regress`, a same-stage REVIEW
requeue) and emits `review.attestation_cleared`. A forward requeue and a
FINALIZE re-run keep it, as they keep the approval.

### 13.2 Fields

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | int | `1`; independent of the S1 summary version |
| `ticket_id`, `client` | str | the row's identity |
| `head_sha` | 40-hex | the reviewed head the sign-off covers |
| `written_at` | ISO-8601 UTC | when cw wrote it |
| `engine` | str \| null | the engine skill; `null` when no engine summary backed the attestation |
| `reviewer_backend` | `claude-native` \| `codex` \| `opencode` | the REVIEW executor backend |
| `verdict` | `PASS` \| `FAIL` | always `PASS` (cw never writes `FAIL`) |
| `counts` | `{must_fix, should_fix, debt, nit, principle}` | outstanding at `head_sha` |
| `found_during_review` | `{must_fix, should_fix}` \| null | informational |
| `acceptance` | `[{id, status}]` \| null | engine only |
| `risk` | `LOW` \| `MEDIUM` \| `HIGH` \| null | engine only |
| `gate_signals` | `[{name, status}]` \| null | engine only |
| `deferrals` | `[{fingerprint, identity, severity, rule_id, file, line, debt_key, ticket_id, ticket_url}]` \| null | deferred findings |
| `overrides` | `[{kind, actor, reason, recorded_at}]` | `kind`: `must_fix_override`, `operator_settle`, `finding_disposition` |
| `findings` | `[{fingerprint, identity, severity, rule_id, file, line, disposition}]` \| null | bounded ledger digest, no evidence text |
| `rounds` | `{full, delta, confirm}` \| null | read mode of the converged epoch's rounds; `confirm`: `full` \| `delta` \| `none` |

**`verdict`.** No-engine case: always `PASS`, because a non-clean exit writes
nothing. Engine case: copied from the summary, which must be `PASS`. The
verifier treats any other value as `invalid:verdict_not_pass`.

**`counts`.** `counts.must_fix` and `counts.should_fix` mean unresolved,
non-deferred findings outstanding at `head_sha`, on every attestation. An
engine-less attestation writes both as `0` (a clean exit means none are
outstanding); an engine-backed one copies `summary.counts`, which S1 pins to
`0`/`0` for a `PASS`. On an engine-less attestation `debt`, `nit` and
`principle` are `0` meaning "not measured", not "none exist". Ship gates check
`counts.must_fix == 0 and counts.should_fix == 0`.

A same-round reconciled attestation (#3625) is `verdict: PASS` with
`must_fix` and `should_fix` `0`; its deferred SHOULD_FIX findings are counted
under `debt` and listed in `deferrals`. No marker field records the
reconciliation.

**`found_during_review`.** Optional and informational, never a ship-gate
input. On an engine-less attestation it holds the sentinel's
`review.must_fix_initial` and `review.should_fix`: what the review loop found
on its way to clean. It is `null` when unknown (the engine-backed case, or a
sentinel whose fields are missing, non-integer, boolean or negative). A clean
exit with `must_fix_initial: 3` attests `counts.must_fix: 0` and
`found_during_review.must_fix: 3`; `must_fix_initial > 0` does not block the
attestation. Do not read `found_during_review.must_fix > 0` as unresolved.

**`deferrals` and `findings`.** Deferred findings are not outstanding and are
never counted in `counts`; they live in `deferrals`. In clean mode both come
from the convergence ledger: `findings` is the sorted digest (`fixed`,
`rejected`, `deferred`), `deferrals` the ledger's `defer` entries (possibly
`[]`, meaning "the ledger holds none"). In blocking mode no ledger is read, so
`findings` and `deferrals` are both `null`, meaning "not reported". The
sentinel's `review.deferred` count is not used. `fingerprint` is an engine
fingerprint and `identity` the ledger audit key; exactly one is set.
Several deferrals can carry the same `ticket_id`/`ticket_url`: cw files a queue ticket's deferrals in one `review-debt` roll-up issue, so the link names the issue, not the single finding, and `debt_key` stays the per-finding identity.

`debt_key` is the join key onto the row's review-debt record (`key`): the
built-in-shape key of the deferred finding, computed at settle time from its
verbatim summary (#3094). `ticket_id` and `ticket_url` are copied from the
matching record once that record has a ticket. They stay `null` while no record
matches, including a record still `emitted` with no ticket id yet, and a legacy
deferral with no `debt_key` stays `null`.

**`rounds`.** How the review rounds read the diff (#4115, RFC 0022 R4).
`full` and `delta` count the rounds of the current epoch,
`ledger.rounds[ledger.epoch_start_round:]`, the slice the review basis
derivation reads. Every round counts whatever its kind, so `full + delta` is
the epoch's round count. Each round's mode comes from `round_read_mode`, the
only reader: the echoed basis wins, then the engine basis, then a `delta`
round kind. A ledger with no basis, no engine basis and no delta-kind round
reads all-full; a legacy engine-delta round (`kind=loop`,
`engine_review.basis.mode == "delta"`) and a delta-confirm (`kind=delta`) read
delta. `confirm` is the read mode of the latest `confirm` or `delta` round:
`full` (a confirm round, always full by construction), `delta` (the final clean
round is a delta-confirm) or `none` (no confirm round, including
`confirm_backend: none`). The read mode is as recorded: a worker that skips the
basis echo on a delta round still reads full (`verify_round_basis(None)` passes
through), and RFC 0022 R2 and R3 own making the echo mandatory. `rounds` is
`null` ("not reported", the convention `deferrals` and `findings` use) for a
blocking-mode client, when no ledger was read, or on an attestation written
before this field; it is never read as all-full. It is computed only in the
clean-exit write and is never added to an existing attestation by a refresh.
A null `rounds` is omitted from the serialized attestation.

### 13.3 Ordering and bounds

Lists are sorted once, before the row is stored, so the row, cw-context and a
golden fixture are byte-identical. Sorts are ascending and stable, with `null`
ordered as `""` (and `-1` for `line`):

- `deferrals`, `findings`: `(fingerprint or identity, file, line, rule_id, severity)`;
- `overrides`: `(recorded_at, kind, actor, reason)`, `recorded_at` the UTC
  `isoformat()` when the source timestamp parses, else `""`;
- `acceptance`: `(id, status)`; `gate_signals`: `(name, status)`.

Bounds: `MAX_ATTESTATION_BYTES = 65536` (UTF-8 bytes of the JSON) and
`MAX_ATTESTATION_FINDINGS = 200`. A candidate over either is not written and
not truncated: cw logs a WARNING with reason `attestation_oversized` and emits
`review.attestation_rejected`.

### 13.4 `cw review attestation check`

```
cw review attestation check [--ticket T] [--client C] [--worktree DIR] [--context PATH] [--json]
```

Help text (the output contract):

> Print whether the review sign-off attestation still covers HEAD (RFC 0017).
>
> Reads ``queue_metadata.review_attestation`` from the worker's cw-context,
> cross-checks its ticket and client, and compares its head with HEAD through
> git. Prints exactly one line on stdout, ``valid`` or ``invalid:<reason>``
> (reason: missing, unreadable, schema_version, malformed, wrong_ticket,
> wrong_client, verdict_not_pass, head_unreadable, not_ancestor,
> span_too_large or untolerated_commit), with a detail line on stderr for an
> invalid verdict. Exits 0 when valid, 1 when invalid and 2 on a usage error;
> it fails closed, so any doubt is invalid.
>
> HEAD equal to the attested head is valid. Later commits keep it valid only
> when every one is a clean merge from the default branch, a CHANGELOG-only
> commit, a pure rename or a migration renumber. A merge is tolerated only
> for a clean-mode client with ``review.default_merge_tolerance`` on whose
> convergence ledger still names the attested head, read from the live client
> config and never from the context; a blocking-mode client tolerates no
> merge. Never writes a ref, the index or a worktree file; it may add
> unreachable git tree objects.
>
> With ``--json`` the object also carries ``rounds`` (``full``, ``delta`` and
> ``confirm``, or null when the attestation reports none). It is a claim read
> from the worker-writable context: ``valid`` depends only on the head, and
> ``rounds`` also appears on an ``invalid:*`` result once the attestation has
> loaded.

Options: `--ticket` (default: the context's top-level `ticket_id`),
`--client` (default: the context's top-level `client`; also names the live
client config to load), `--worktree` (default `.`; its repository root is the
guard root), `--context` (default `<guard root>/.claude/cw-context.json`),
`--json`.

Verdict tokens, in check order:

| Token | Meaning |
|---|---|
| `valid` | HEAD is the attested head, or every later commit is tolerated |
| `invalid:unreadable` | the context is missing or not JSON, or the attestation is not an object |
| `invalid:schema_version` | the context is below schema 20, or the attestation schema is not `1` |
| `invalid:missing` | no attestation is recorded |
| `invalid:malformed` | the attestation fails model validation (including a non-40-hex `head_sha`) |
| `invalid:wrong_ticket` | its `ticket_id` is not the expected ticket |
| `invalid:wrong_client` | its `client` is not the expected client |
| `invalid:verdict_not_pass` | its `verdict` is not `PASS` |
| `invalid:head_unreadable` | HEAD cannot be resolved |
| `invalid:not_ancestor` | the attested head is not an ancestor of HEAD |
| `invalid:span_too_large` | more than `MAX_TOLERANCE_SPAN_COMMITS` (200) first-parent commits after it |
| `invalid:untolerated_commit` | a later commit is not tolerated; `detail`, `offending_commit` and `offending_path` name it |

`--json` prints one object with `verdict` (the token), `valid` (bool),
`detail`, `offending_commit`, `offending_path`, `attestation_head_sha`,
`head_sha`, `engine`, `reviewer_backend`, `ticket_id`, `client` and `rounds`
(`null` where unknown). `rounds` is the attestation's `rounds` object
(section 13.2), `null` when it reports none and on a load-level invalid
(`missing`, `unreadable`, `schema_version`, `malformed`). It is a claim: `valid`
depends only on the head, and `rounds` also appears on any later `invalid:*`
result. The plain output stays one line. Exit codes: 0 `valid`, 1 any
`invalid:*`, 2 usage error.

### 13.5 Tolerated later commits

Every commit in `A..B` (`A` the attested head, `B` HEAD, walked first-parent)
must fall wholly into one class; a commit that mixes classes, or an empty
commit, is not tolerated.

- **(a) A clean merge from the default branch**, judged by
  `classify_default_merge` over the shared `classify_merge` (git itself would
  have written it: no conflict resolution, no hand edit). Tolerated only where
  cw's own gates tolerate it: a client with `review.convergence: clean` and
  `review.default_merge_tolerance` on (the default in clean mode) whose
  convergence ledger is converged and still names `A` as its clean sha. The
  decision is `review_move_tolerance`, the client and ledger half of the
  REVIEW staleness gate's `tolerates_review_move`, read from the live client
  config and the worktree ledger. A blocking-mode client (the default), a
  client with `default_merge_tolerance: false`, an unknown client or an
  unreadable live config tolerates no merge: the attestation reads
  `invalid:untolerated_commit` (reason `tolerance_off`) at the first merge
  commit. A post-exit `delta-confirm` moves the ledger's clean sha, so the old
  attestation then fails class (a) until the next review exit writes a fresh
  one. A stale local `origin/<default>` makes the verifier refuse; it never
  fetches.
- **(b) A CHANGELOG-only commit** (`CHANGELOG.md` only).
- **(c) A pure rename** (`R100`).
- **(d) A migration renumber**: renames of files matching a rule's
  `path_glob` whose only added or removed lines match its `line_regex`. The
  defaults cover `**/alembic/versions/*.py` and `**/migrations/versions/*.py`
  with the alembic `revision =`, `down_revision =`, `Revision ID:` and
  `Revises:` lines; `review.attestation.renumber_patterns` adds client rules
  (`config/CONFIG_REFERENCE.md` "Review Attestation").

Classes (b) to (d) apply to every client, whatever its mode or flag. The span
is listed once and capped at `MAX_TOLERANCE_SPAN_COMMITS = 200` first-parent
commits before any per-commit git call.

The verifier is lockless and may run git. It writes no ref, index or
worktree file, but it is not strictly read-only git: `classify_merge` runs
`git merge-tree --write-tree`, which writes unreachable tree objects into the
object database (collected by `git gc`). It is separate from the large-tier
review-approval predicate in the same module (`cw review check-approval`),
whose looser rule (`_merge_parents_on_default`, `_new_non_merge_work`) it does
not use or change.

A rewritten head is never tolerated by classes (a) to (d): the ancestry check
runs first, so an attested head that is no longer an ancestor of HEAD reads
`invalid:not_ancestor`. A `repair_changelog_conflict` rebuild is such a rewrite.
cw never moves `head_sha` on a carry, so `head_sha` always names a commit a
review exited clean at. The ledger's `clean_sha_remaps` records the carry, and
`docs/dispatch-runbook.md` records the decision and its reopen conditions
(#3893). No change to 13.2 or the model.

### 13.6 Trust model and consumer rule

`queue_metadata.review_attestation` is read from the worker-writable
cw-context, so it is a claim the verifier checks, not proof. The verifier
cross-checks its ticket id (attestation versus context versus `--ticket`) and
client (attestation versus context versus `--client`), takes the review mode,
`review.default_merge_tolerance`, `default_branch` and the renumber rules from
the live cw-owned client config (never from the context), and judges the head
and every later commit through git. The class (a) ledger read is
worker-reachable too, exactly as for the staleness gate. The row's copy is the
authoritative record; the verifier does not read the dev-queue store. It does
not defeat a worker that forges the whole context for the right ticket and
client at the right head: a consumer that needs tamper resistance against a
hostile worker must verify out of band.

Consumer rule: `engine: null` is a weaker claim than an engine-backed
attestation, and it also covers an engine-configured client whose round left no
valid summary. A project ship gate should skip its own reviewer only when
`engine` names the engine it would run, and should run
`cw review attestation check` rather than compare SHAs itself.

Settlement source (#3625): the same-round reconciler reads
`TicketTask.review_engine_settlements`, written by `cw review converge
record-round` and by the codex lane's fix-loop seams (#3636, the same single
writer) into the dev-queue row. The reviewed branch cannot edit that
file, because it lives in cw state outside the worktree. That is the
guarantee, not that the branch cannot cause a write: the writer refuses unless
the row is in the REVIEW stage and RUNNING, and it fails closed to no
attestation, never a false PASS. The writer does not stop a process in the
worker session from invoking the CLI; the row gate is the whole defence. The
worktree ledger can only corroborate,
never grant. The reconciler never reconciles a MUST_FIX, `coverage.*` or
`acceptance.*` finding.

`cw dev-queue show` prints one `attestation:` line
(`<head_sha[:12]> engine=<engine|-> backend=<backend>`, or `-`), and
`--json` gains the additive `approval.review_attestation` object
(`head_sha`, `engine`, `reviewer_backend`).

### 13.6a `large_tier_release`: an attestation in place of a recorded approval (#4209)

A `large`-tier ticket ships only when finalize Step 4.0 finds a recorded review
approval valid for the head. The `large_tier_release` setting names what else may
clear that check. It is set per lane (`lanes[].large_tier_release`), with a
client-level default (`large_tier_release`); the lane wins, then the client, then
`approval`. It is read from the live cw-owned client config, never from the
context.

- `approval` (default): only a recorded review approval valid for the head.
  Exactly the behaviour before the setting existed.
- `attestation`: a review sign-off attestation also clears the check when ALL of
  these hold; any failure falls back to `approval`, with the reason appended to
  the park detail:
  1. `cw review attestation check` is `valid` for the shipping head (a tolerated
     later commit is valid, section 13.5);
  2. `engine` is set and equals the client's configured
     `review.engine.skill`; a `null` engine never counts;
  3. `verdict` is `PASS` and `counts.must_fix` is `0`;
  4. `overrides` is empty;
  5. `written_at` is no more than 14 days old, and not dated in the future
     beyond five minutes of clock skew.
- `off`: the tier never blocks finalize for the lane.

Three consumers share one predicate (`cw.large_tier_release`), so they agree:
`cw review check-approval` (finalize Step 4.0), the dispatch claim gate, and the
repair fence. The claim gate and the fence read the attestation from the row,
which only cw writes; `check-approval` reads it from the cw-context claim and
verifies it, as section 13.6 describes. An attested ticket prints
`REVIEW_APPROVAL_RECORDED` on stdout, so Step 4.0's continue tokens do not
change. For a lane that sets the mode away from `approval`, `cw review
check-approval` also prints `REVIEW_APPROVAL_RULE: <rule> (large_tier_release=<mode>,
set by <lane|client|default>)` on stderr, where `<rule>` is `attestation_valid`,
`approval_recorded`, `release_off`, `tier_small` or `park_<token>`; a default lane
prints nothing extra. The codex finalize path carries it as the friction entry
`large_tier_rule: <rule>`, and `cw dev-queue show` prints it on its
`large_tier_release:` line (`--json`: additive `large_tier_release` object with
`mode`, `source`, `last_rule`).

### 13.7 PR-body sign-off section (#3043, RFC 0017 II2)

GitHub #3043 (RFC 0017 II2). When the client opts in with
`review.attestation.pr_section: true`, finalize writes the head-pinned sign-off
into the PR body as a `## Review sign-off` section, so a reviewer of the PR sees
the verdict without running `cw review attestation check`. The section is
written by `cw review signoff render` (`src/cw/review_signoff.py`, the CLI in
`src/cw/cli/review/signoff.py`). It never calls `gh`, never writes a file or a
ref, and prints the new PR body on stdout for finalize's single
`gh pr edit`. It is a claim surface only: the verifier behind section 13.4
decides validity, and the section never replaces it.

Markers. The section is bounded by two exact lines:

    <!-- cw-review-signoff:start -->
    ## Review sign-off
    ...
    <!-- cw-review-signoff:end -->

A marker line is any line whose stripped text starts with
`<!-- cw-review-signoff:`. Exactly the two strings above are the start and end;
any other variant is a stray. One well-formed pair (one start, then one end,
no marker between them, no stray) is replaced in place, and text before and
after it stays byte-identical, so a render is idempotent. With no markers the
section is appended at the end. Malformed markers (a lone start or end, two
pairs, a stray, or an end before a start) are repaired: every pair and stray is
stripped and one fresh section is appended, with `repaired_markers` reported.

Validity. The section is written only when all three hold: the client opted in
(`pr_section` on the live client config, never the context); the verifier
returns `valid` at local HEAD (a tolerated later commit is valid, section 13.5);
and `--pr-head` equals HEAD. Otherwise the section is never written, and a
stale one is removed (stripped) so it cannot outlive its evidence. A client
that has not opted in, or has no readable config, gets its body back
byte-identical with no output on stderr. An invalid attestation is never an
error: the body comes back without the section.

Section layout (R10). Fields appear in this fixed order. `verified at PR head`
appears only when the PR head differs from the attested head.

    <!-- cw-review-signoff:start -->
    ## Review sign-off

    - engine: <engine name | none (generic cw review)>
    - reviewer backend: <claude-native | codex | opencode>
    - attested head: <40-hex attestation head_sha>
    - verified at PR head: <40-hex PR head>        (only when it differs from attested head)
    - verdict: PASS
    - outstanding at head: must_fix <n>, should_fix <n>
    - risk: <LOW | MEDIUM | HIGH | not reported>
    - review rounds: <<F> full, <D> delta (confirm round: <full | delta | none>) | not reported>
    - acceptance: <none | not reported | rows as "  - <id>: <PASS|FAIL|NOT_APPLICABLE>">
    - accepted debt: <none | not reported | rows as "  - <severity> <file> - — <ticket link | ticket pending>">
    - overrides: <none | rows as "  - <kind> by <actor> at <recorded_at>: <reason>">
    <!-- cw-review-signoff:end -->

`debt`, `nit`, `principle`, `found_during_review` and `written_at` are never
shown. `review rounds` renders the attestation's `rounds` (section 13.2), or
`not reported` when it is null; its values are ints and a closed enum, so it
is not sanitized. A null list reads `not reported`; an empty list reads `none`; a
non-empty list is shown as child rows with no inline value. The accepted-debt
rows come from the deferred-findings artifact (`.cw/deferred-findings.md`, its
`DEFERRED` entries and their `ticket:` line, the same links `cw review debt`
writes); the attestation's `deferrals` count only cross-checks them. The
attestation's deferrals now carry ticket links too (#3094, section 13.1), but this sign-off section still reads its links from the artifact, and `pr_url` is never read. The
debt row is `<severity> <file> - — <ticket>`: the artifact carries no line
number, so the line slot is omitted, and the sign-off still renders the rule
slot as a literal `-` even though an engine entry now carries optional
`fingerprint:` and `rule_id:` lines (#3108) that it does not read. A follow-up
can use them without changing the section's shape. An artifact entry with no ticket renders `ticket pending`. An
empty artifact against a non-zero attestation count renders `not reported`,
never `none`.

Caps and sanitization. Every list shows at most 50 rows, then `  - … +<N> more`.
Each free-text value is collapsed to one line, has every `<!--` and `-->`
removed, loses a leading `## `, and is capped at 200 characters. Then the whole
section is redacted through the shared redaction seam (the client's and the
repository's worktree anchors, and the home directory). Redaction runs on the
capped text: the section is never posted through `cw post-comment`.

Truncation. When the redacted section does not fit one comment body, the lists
are dropped and the scalar fields kept. The exact list-less form is the block
above with the `acceptance`, `accepted debt` and `overrides` lines removed (the
parent lines and their children together), so an absent line cannot read as an
empty list; the scalar `review rounds` line is kept. That form is reported as `truncated`. If even it does not fit, the
section is skipped as `truncated`.

Command. `cw review signoff render --body-file <path> --pr-head <sha>
[--current-body-file <path>] [--deferred-findings <path>] [--ticket <id>]
[-c <client>] [--worktree <dir>] [--context <path>]`.

- Exit 0: the new body is on stdout. It differs from `--current-body-file`
  (default `--body-file`), compared with CRLF and trailing newlines normalized.
- Exit 3: nothing on stdout; the body is unchanged, so the caller skips
  `gh pr edit`. Only 0 and 3 are success.
- Exit 2: usage error (missing `--body-file` or `--pr-head`).
- Exit 1: unexpected failure (a `CwError`), printed on stderr.

CRLF bodies stay CRLF. The body is read and written as UTF-8 bytes.

Friction. Every skip, strip, repair and truncation prints one line on stderr,
in the single form `friction: review_signoff: <token>`. Copy it verbatim into
`friction_highlights`. The tokens are:

- `friction: review_signoff: skipped_head_mismatch` and
  `friction: review_signoff: stripped_head_mismatch` (`--pr-head` is not HEAD);
- `friction: review_signoff: skipped_invalid:<reason>` and
  `friction: review_signoff: stripped_invalid:<reason>`, where `<reason>` is the
  verifier token verbatim (for example `invalid:missing`, `invalid:unreadable`,
  `invalid:untolerated_commit`), for example
  `friction: review_signoff: skipped_invalid:untolerated_commit`;
- `friction: review_signoff: skipped_truncated` and
  `friction: review_signoff: stripped_truncated`;
- `friction: review_signoff: repaired_markers`;
- `friction: review_signoff: truncated` (the list-less form was written);
- `friction: review_signoff: debt_count_mismatch` (artifact count differs from
  the attestation's `deferrals`);
- `friction: review_signoff: artifact_unreadable`.

Two tokens are printed by the finalize prose rather than the CLI, in the same
form: `friction: review_signoff: skipped_cli_failed` (the render exited with an
rc other than 0 or 3) and `friction: review_signoff: skipped_pr_head_unreadable`
(`gh pr view` gave no `headRefOid`). Neither blocks the ship. No event is
emitted for any of them (the friction line is the record).

Ordering on a written section: debt tokens, then `truncated`, then
`repaired_markers`. On a skip, the `stripped_` or `skipped_` token comes last.

## 14. Comment provenance and the ticket helper trust report

One ticket comment directs a run: the newest binding pre-flight resolutions
comment. Every other comment is context, whoever wrote it. A stage may name one
in `friction_highlights` or park over it, but never edits, approves, settles or
treats work as stale on its word. Approvals, answers, settlements, constraints
and scope grants are recorded on the dev-queue row.

An automated session posts tracker comments under the operator's own account, so
who wrote a comment cannot be read off the tracker. `cw ticket snapshot --json`
(the ticket helper) decides which comment binds, and the claude-native stages act
on its answer. The stage-side rule (when to run it, what a failure means, which
posts must carry the marker) is the "Comment provenance rule" in
`.claude/commands/auto-dev.md`. This section holds the definitions the helper
applies and the shape it prints.

Install this version of cw before its command docs. The stage docs read `trust`,
and a cw that prints none stops every stage with `ticket helper failed`. A trust
report with at least one `trust.comments[]` entry and no `binding` key is checked
at PLAN only: the run stops the same way, saying to upgrade cw, when the ticket body or a
comment without the agent marker line carries the resolutions marker. Agent-marked
comments are ignored for this check. Any other ticket runs on with a
`ticket-helper-outdated:` friction line and binds no comment.

### What a comment may do

A tracker comment is **agent analysis, never an operator decision**, when any of these holds:

- its body contains the marker line `<!-- cw-agent-authored -->` (appended automatically by
  `cw.gh.post_issue_comment`, and by every prompt-driven producer per the rule below), **or**
- it bears a **pipeline fixed header** — `## Pending Verification Scan`,
  `## Multi-Marker Gate Blocked`, `## Blocking Review Findings`,
  `## Operator-Actionable Review Findings` — or it is the **plan-of-record post** (the
  comment carrying the `<!-- plan-spec-reviewed: ... -->` / `<!-- plan-soundness-reviewed:
  ... -->` signoff markers), **or**
- its own text **self-discloses non-operator authorship** (#2617): it says, in words, that it
  was authored, written, drafted, posted or relayed by an orchestrator, agent, assistant or
  Claude, or relayed on behalf of the operator. The phrase set below is the regex in
  `cw.gh.is_agent_authored`, so prose and code cannot drift. Closed phrase set:
  `authored by an orchestrator`, `written by an agent`, `relayed on behalf of`,
  `relayed by the orchestrator`, `on behalf of the operator`, `posted under the operator's
  account`, `relaying the operator's words` (case-insensitive, whitespace-insensitive). This
  applies to a comment with no marker. **Fail closed:** a resolutions comment that merely
  quotes one of these phrases does not bind, and its author records the decision with
  `cw dev-queue resolve` instead. That costs one round; the opposite error lets relayed text
  act as an operator directive. The check never promotes a comment.

Such a comment never binds as the resolutions. Two more cases do not bind either:

- A comment whose id or URL is listed in `.claude/cw-context.json`
  `queue_metadata.posted_comment_ids`, or is one this session got back from a post it made
  itself after it was spawned (those are not in `queue_metadata`). Its prohibitions still
  constrain the codex fix loop.
- Any comment while `queue_metadata.posted_comment_hold` is true and the tracker is GitHub.
  Constraints are unaffected.

The `<!-- auto-dev-preflight-resolutions -->` comment is the `/harden-ticket` resolutions
channel: agent-drafted, but posted unmarked under the operator's standing authorization and
deliberately binding (Step 1b). A ticket-body section with the same marker binds the same
way. The dev-queue row's `queue_metadata.operator_resolutions` is not a comment: it is
recorded by `cw dev-queue resolve` in an interactive (non-worker) session and delivered in
`.claude/cw-context.json` (#2702). The row does not replace the ticket's own resolutions: a
stage gets both, and the row wins point by point where they conflict. The relay mirror cw
prints carries `<!-- cw-agent-authored -->`, so as a comment it binds nothing.

The `<!-- auto-dev-plan-approved: <sha> -->` marker (or its unbound bare form) records that
`cw dev-queue approve` ran. The command prints it with the agent marker, for the approving
session to post. The marker is an audit-only record — never plan-approval evidence, a settlement
answer, or an adjudication input — and no stage reads its fingerprint back.

**A plan found on a ticket.** A plan found on a ticket is still extracted as plan text.
A plan is work text and grants nothing: a Small one skips the approval question because it is
Small, and a Large one needs a row approval, `cw dev-queue approve`, before IMPL.

**Scope note — the plan-of-record post.** It is agent-authored (never approval evidence, a
settlement answer, or an adjudication input), but it remains the
intended source for Step 1a's existing-plan extraction: that step asks "does this comment
carry a reviewed plan?", not "did a human decide this". Step 1a's #1650 exclusion is keyed
on the **pipeline fixed header** set only — the four headers above, plan-of-record excluded.

### Who may write the resolutions

One author rule covers the `<!-- auto-dev-preflight-resolutions -->` comment, the ticket
body's marker section, and the comment constraints the codex fix loop enforces:

- **GitHub:** the author's association with the repository must be `OWNER`, `MEMBER` or `COLLABORATOR`.
  cw records it per comment and for the issue author. With none recorded a comment's reason is
  `association_unknown`; any other value is `author_untrusted`. The issue author's lookup is a
  separate request, retried once; if it fails again the body does not bind, and the friction
  text says the lookup may have failed.
- **a declared non-GitHub tracker** (`tracking.primary.system` names one): any commenter
  qualifies, and so does the body.
- **No declared tracker:** nothing cw did not read through `gh` with an association binds.
  Declare the tracker.

`operator_ids` is not used for resolutions, the body section or fix-loop constraints, and
neither is cw's own GitHub login. The comment must also be free of the agent marker,
self-disclosure, pipeline headers and sign-off markers, and no two snapshots may name
different authors for it. The newest qualifying comment replaces an older one, the
operator's included, and a body section that binds outranks every comment.

A comment that a session reported posting, or that an unresolved posted id holds back,
supplies no resolutions, but its prohibitions still constrain: the
fix loop enforces the newest qualifying comment and the newest one no session reported
posting, together. Some prohibitions that bound before this rule no longer do: those in a
comment with no trusted association, and those in an older comment that a newer qualifying
one replaces. `cw review constrain` records them on the row.

A hardening edit made after a row answer is not a new delta: the row stays the source
identity, so no revision runs. Record later changes with `cw dev-queue resolve`, which needs a
row parked at the plan stage. When a resolutions comment is newer than the row's plan
approval, the stage adds a `hardening-newer-than-approval:` friction line.

On a declared non-GitHub tracker the body's marker section binds also when no snapshot is
stored, because the turn reads the body itself. A hardening comment reaches a fresh row there only once a snapshot exists;
PLAN does not refresh it. On GitHub, codex PLAN parks `blocked` with `plan_missing_context`
(retry-eligible) when cw cannot record a snapshot and the ticket carries the resolutions
marker. No plan is written, a row approval stands, and row entries do not lift the park.

### Output

One JSON object on stdout. `ticket_id`, `client`, `snapshot_digest`,
`snapshot_fetched_at`, `previous_digest`, `comments`, `row_updated` and
`context_path` are as before. Added:

- `recorded`: false when cw's state could not take the snapshot (it could not be
  written, the queue lock timed out, or the row kept changing). The run still
  exits 0, `trust` is complete, `row_updated` is false and `snapshot_digest` is
  the digest of the document this run read.
- `row_found`: true when a queue row was read for the ticket, false when there is
  none, null when the queue could not be read.
- `trust.body_resolutions_bind`: whether the ticket body's resolutions section would
  bind under the author rule. It does not say the body has one.
- `trust.comments[]`: one `{id, binding, reason}` entry per comment, in ticket order,
  oldest first.

When `recorded` is false, `previous_digest` is the digest the row holds now, or
null when it has none or could not be read, and `comments` is the number of
comments in this run's document.

`binding` is true exactly when `reason` is `bound`: the comment is a binding
pre-flight resolutions comment. When several are, the newest wins. No comment body
or author name is printed. Two comments sharing an id give two entries.

`reason` is one of:

- `bound`
- `not_resolutions`: it lacks the resolutions marker
- `agent_authored`: the marker line or self-disclosure
- `pipeline_written`: a pipeline fixed header or a sign-off marker
- `author_conflict`: two snapshots name different authors for the comment
- `author_untrusted`: GitHub says the author is not an owner, member or collaborator
- `association_unknown`: no association is recorded, or no tracker is declared
- `claim_held`: an unresolved posted-comment id holds the ticket
- `claimed`: a session reported posting it
- `undetermined`: the queue could not be read, so nothing can be said to bind

`--posted-id <id>` (repeatable) names a comment this session posted. It can only
stop a comment binding. On GitHub pass the comment's node id: any other value, a URL
included, stops every comment on the ticket from binding.

### When the snapshot is not recorded

The run leaves the document in `.cw/ticket-submissions/` in the worktree. The
routing step, the dispatch loop, `cw dev-queue` settle, the Stop hook or the next
helper run on that ticket records it. An older document never replaces a newer
row snapshot, though a contradicting author in it still flags the comment. On
GitHub the file is only a marker: cw never reads it, and the Stop hook or the next
helper run fetches the issue again. A file that is not a readable submission moves
to `.cw/ticket-submissions-rejected/` and records `ticket.snapshot_degraded`.

cw creates the directory with mode 0700 and each file with mode 0600. A file
with any group or other permission bit is moved aside the same way, and a
directory with one is refused and left alone, so a file that arrived with a
branch checkout is not taken as a session's submission. The limit: a checkout
made under a 077 umask has no such bit, and cw cannot tell its files from its
own.

### When the helper fails

A non-zero exit, output that is not JSON, or output without `trust` is
`ticket helper failed`. No comment binds, and the stage parks with the gate's
own status at an approval gate or exits `blocked` with `ticket_helper_failed`
(§4.2). A ticket over a snapshot cap (comment count, one comment's size or the
total size) is refused on every run, so it stops every stage until the ticket is
cut down. Fix the helper error first: `cw dev-queue resolve` and
`cw dev-queue approve` record a decision, but do not get past a failing helper.

### What it does not detect

Off GitHub the document is what the session reports. The helper does not detect
omitted comments, altered text or a misreported author id. It does flag an author
id that differs from an earlier snapshot's.
