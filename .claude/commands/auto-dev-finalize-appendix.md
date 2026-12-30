> Companion appendix to /auto-dev-finalize. Loaded only on the trigger conditions named there — never read by default.

# auto-dev Stage 4+5 Finalize — Appendix

Interactive-only procedures and design rationale extracted from
`.claude/commands/auto-dev-finalize.md` (#1879). Each section is reached from a
named trigger sentence in the core doc. Headless runs never need any of it:
Stage 5 is auto-skipped, and every AskUserQuestion gate below collapses per the
gate-collapse table.

**Branch resolution.** `<branch-name>` is this ticket's own branch: run `jq -r '.queue_metadata.branch // empty' .claude/cw-context.json` from the cw session worktree root and use what it prints. When it prints nothing (the file or key is absent, or the value is null), use `<branch-prefix>/<ticket-id>`, where `<branch-prefix>` is the effective prefix (`--branch-prefix` if given, else the client's `feature_branch_prefix`, default `dev`). Do not take it from `git branch --show-current`: an isolation worktree may sit on an `agent-<hash>` branch.

**Base resolution.** `<base>` is the branch this ticket merges into: run `jq -r '.base_branch // .world_state_snapshot.origin_main_branch // empty' .claude/cw-context.json` from the cw session worktree root and use what it prints. When it prints nothing (the file or both keys are absent), use the repository default branch: the name `git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading `origin/` removed. Every fetch, merge, diff range, `--base` argument and open-PR filter in this document that names the merge target means `<base>`; never type a branch name for it.

---

## Step 4a — interactive open-PR prompt

Gather the prior PR's status, then present:

```
PR #<N> (<title>) is still open. The pipeline waits for merge before creating the next PR.

Status:
- CI: <passing / failing / pending>
- Reviews: <approved / changes requested / pending>
- Mergeable: <yes / no — conflicts>

Options:
1. Wait — say "continue" when the PR is merged
2. Force — create this PR anyway (parallel PRs)
3. Fix — address CI failures or merge conflicts on that PR first
4. Abort — stop pipeline processing
```

- **Wait** → Pause. On "continue", re-check PR status: if merged, proceed; if
  still open, re-ask.
- **Force** → Proceed with PR creation despite the open PR. **Stacked PRs are
  always created as DRAFTS** so they cannot merge ahead of the bottom of the
  stack; `/review-monitor` promotes them to ready when the parent (oldest open
  pipeline PR) merges. Later tickets stay gated on the bottom PR.
- **Abort** → Stop pipeline, summarize state.

(The **Fix** branch's spawn instruction stays in the core doc — its model pin is
guard-tested there.)

---

## Step 4b — interactive ship-summary prompt

Present the ship summary before delegating execution; this preserves the
pipeline's scope-aware approval gate, since the underlying per-project
`/ship-it` may not re-ask.

```
Ready to ship PR for <ticket-id>: <title>

Branch: <branch-name>
Scope: N files changed, ~M lines (<Small|Large>)
Review: <clean / N SHOULD_FIX noted / MUST_FIX fixed>
Tests: all passing
Quality gates: clean (from Stage 2)

Create PR via /prep-pr + /ship-it?
```

- **Yes** → proceed to Step 4c
- **No / Abort** → Stop, report worktree path so the orchestrator can pick it up

---

## Why Stage 4 delegates to /prep-pr

`/prep-pr` delegates to the per-project ship-it (a command or a skill — see Step 8's probe), which
knows repo-specific PR conventions (template, labels, reviewers, base branch, CI
bootstrap) the pipeline shouldn't hardcode. It keeps sync-with-base and
quality-gate-rerun logic in one place instead of duplicating them across
`/auto-dev` Stage 4b and `/prep-pr` Step 1/7, and it handles PR monitor
registration in its Step 9.

The Pre-Stage Detector Guard exists for the same idempotency reason: without it,
a session dying between `/prep-pr` succeeding and Step 4d completing would
re-attempt PR creation.

---

## Stage 5: CI Wait and review-feedback handling (interactive only)

Headless runs AUTO-SKIP all of Stage 5 and return immediately after auto-merge
is enabled in Step 4d. Everything below is the interactive procedure.

### Step 5a — poll for CI

```bash
# Poll every 30 seconds for up to 10 minutes
gh pr checks <number> --watch --fail-fast 2>/dev/null
# If --watch not available, poll manually:
# Loop: gh pr checks <number> --json name,state,conclusion
# Exit when: all checks conclude, or 10 minutes elapsed
```

**If all checks pass within 10 minutes:** log "CI passing" and proceed to
Step 5b. **If checks are still pending after 10 minutes:** log "CI still running
after 10m — proceeding. Auto-merge will complete when CI passes." and proceed to
Step 5b.

**If any check fails, AskUserQuestion:**

```
CI failed on PR #<N> (<title>):

<failed check name>: <conclusion>
<failure details via: gh pr checks <number> --json name,state,conclusion,detailsUrl>

Options:
1. Fix — I'll investigate and push a fix (triggers another 10m CI wait)
2. Ignore — proceed to next ticket (auto-merge stays pending)
3. Abort — stop pipeline
```

- **Fix** → spawn the CI-fix agent named in the core doc's Step 5a bullet, then
  loop back to Step 5a. Max 2 fix attempts, then park for the orchestrator.
- **Ignore** → proceed (the orchestrator picks up the CI failure from the open PR).
- **Abort** → stop pipeline.

### Step 5b — initial review feedback check

```bash
gh api repos/{owner}/{repo}/pulls/<number>/reviews --jq '.[] | select(.state != "COMMENTED" and .state != "APPROVED") | {user: .user.login, state: .state, body: .body}'
gh api repos/{owner}/{repo}/pulls/<number>/comments --jq '.[] | {user: .user.login, path: .path, line: .line, body: .body}'
```

**If no reviews, or only APPROVED/COMMENTED:** log "No review feedback requiring
action" and proceed.

**If CHANGES_REQUESTED is found, AskUserQuestion:**

```
PR #<N> has review feedback:

Reviewer: <username> — Changes Requested
<review body summary>

Inline comments:
- <file>:<line> — "<comment body>" (<username>)
- ...

Options:
1. Address — I'll fix the requested changes and push updates (triggers 10m CI wait)
2. Skip — proceed to next ticket (the orchestrator addresses the feedback later)
3. Discuss — I'll draft reply comments for your review before posting
```

- **Address** → spawn the feedback-address agent named in the core doc's
  Step 5b bullet, then loop back to Step 5a for the CI wait on the new push.
- **Skip** → proceed to next ticket.
- **Discuss** → draft reply comments for each piece of feedback, present them via
  AskUserQuestion before posting, then post approved replies via `gh api`.

### Step 5c — continue to next ticket

1. If more tickets in queue: loop back to **PR Hygiene Sweep** (top of ticket
   loop) for the next ticket.
2. If no more tickets: proceed to Pipeline Summary.

---

<!-- el: finalize.sentinel-merge-conflict-post-push -->
## Post-push merge conflict: the `merge_conflict_post_push` sentinel

Reached from Step 4c.5 of the core doc, and only when its one merge of `origin/<base>` (the semantic auto-resolve attempt) failed or was refused. A cleanly-mergeable PR never reaches here.

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' above>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": false
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' above>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path — ~/.cw/wt/<hash>/auto-dev-<ticket>>",
  "pr_info": {
    "number": <pr_number>,
    "url": "<pr_url>",
    "auto_merge": <bool>,
    "base": "<base>"
  },
  "review": null,
  "health": {
    "lowest_agent_confidence": "<HIGH | MEDIUM | LOW from health check>",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage5_post_create",
    "reason": "merge_conflict_post_push",
    "details": "PR #<N> opened with conflicts after sibling merges to origin/<base> between /prep-pr's sync-with-base and PR open. One merge of origin/<base> attempted and not resolved; conflicted files: <list>",
    "exception_type": null,
    "message": "PR is open but conflicts with <base>; merge of origin/<base> not resolved",
    "recovery_hint": "Orchestrator: rebase in the impl worktree (resolve conflicts, push), OR close PR #<N> and re-dispatch the ticket",
    "retry_eligible": true,
    "retry_delay_seconds": null
  },
  "next_actions": ["manual_intervention"]
}
```

**Critical: every field above is required.** `scope`, `plan_source`, and `health` MUST carry real values from earlier stages. Emitting `null` or omitting them fails consumer schema validation and synthesizes a `validation_failed` blocker that masks the real `merge_conflict_post_push` reason.

**Producer note:** `merge_conflict_post_push` is an open-enum addition to `blocker.reason` (headless-contract.md §4.2 — `reason` is open by design). Consumers surface it verbatim; no parser change needed.

**Defense-in-depth handoff:** the blocker is `retry_eligible: true` because `/review-monitor` auto-engages on orphaned CONFLICTING PRs authored by `@me`. If its one merge resolves the conflict the orchestrator can re-dispatch this ticket; if it also fails, `recovery_hint` hands over to the orchestrator, which rebases the impl worktree itself or closes the PR and re-dispatches.

---

<!-- el: finalize.finalize-review-findings-comment-trigger-body -->
## Finalize review-findings comment (#2794): trigger, body shape, redaction, park marker

Reached from Step 4c of the core doc ("Finalize review-findings comment (#2794)"), and only when a `/prep-pr` BLOCK whose details are review findings is about to collapse to `agent_block`. Every other block posts nothing and never reaches here.

<!-- el: finalize.trigger -->
**Trigger.** All of the core paragraph's conditions hold: a `HEADLESS BLOCK` (or other-agent BLOCK reached via Step 4c) that the Unavailability classifier, the denied-arm check (#2625) and the Base-branch-state classifier (#2320) did not claim; a `gate:` that begins `Step 8 ship-it` or equals `Step 7 max review cycles`; and a `details:` text containing the literal token `MUST_FIX`. **Accepted limit:** `details:` is free text from the repo's own `ship-it`, and `/prep-pr` does not guarantee the `MUST_FIX` token, so a project gate that reports blocking findings without it takes today's path and its findings do not reach IMPL. The rule is deliberately narrow; do not widen it to a fuzzy phrase match. This is the blocking-findings comment rule (#1815, `auto-dev-review-appendix.md`) applied to FINALIZE, and finalize's main session posts the comment, never the `/prep-pr` child.

<!-- el: finalize.body-shape -->
**Body shape.** The finding text is the BLOCK's `gate:` line plus its `details:` text, posted verbatim, not truncated. The 500-character `_PRIOR_ATTEMPT_DETAILS_MAX_LEN` cap that bounds `prior_attempts_summary` does not apply to this path: the comment is a different channel, and its finding text is only redacted and, when long, split. Each comment is, in order: the header line `## Blocking Review Findings`, a blank line, the sub-heading line `### Finalize ship-it gate findings`, a label line only when the post has more than one part, the fenced finding text, then a blank line and `<!-- cw-agent-authored -->` on its own line. `cw post-comment` builds that wrapper from the flags below, so the session never composes it. **Provenance marker (#2097):** the marker is appended here by `cw post-comment` itself, as the line `<!-- cw-agent-authored -->`, per the *Comment provenance rule* in `.claude/commands/auto-dev.md`; the session must not add it to the body file. It is what stops a later stage reading this pipeline's own analysis as an operator decision. The header and sub-heading are exactly what the regressed IMPL run's *Regress findings carve-out (#2794)* (`auto-dev-impl-appendix.md`) matches on, so spell them exactly.

**Tracker and ticket.** The ticket id and tracker kind come from the same resolution as the PR-link comment (Step 4d, "**Post to Linear:**"). A free-text ticket (no tracker) posts nothing and takes today's path: no comment, no park stamp, the unchanged sentinel.

<!-- el: finalize.post-and-read-back -->
**Post and read back.** This is the blocking-findings comment rule's post routed through the *Tracker post seam (#2810)* in `.claude/commands/auto-dev.md`, which defines the result JSON, every exit code and the no-retry, no-fallback rule; this step adds only its flags. Author the BLOCK's `gate:` line and its verbatim `details:` text via the **Write tool** — see CLAUDE.md's **Agent File Operations** rule — to `.cw/finalize-findings.txt`. The file is raw: no header, sub-heading, fence or marker. Then run, in the foreground, from the cw session worktree root:

```bash
cw post-comment <ticket> --body-file .cw/finalize-findings.txt \
  --header "## Blocking Review Findings" \
  --subheading "### Finalize ship-it gate findings" \
  --fence --parts split --consume
```

The command redacts first: the redaction output, not the raw text, is what gets measured, split and posted, and the header, sub-heading, label line, fence and marker are added after redaction. It splits on line boundaries so every comment, header, sub-heading, label line, fence and marker included, is at most 60,000 characters, at most 59,000 characters of finding text per part, with the label line `(part i of n)` only when there is more than one part; the finding text is never truncated. `--consume` deletes the raw file once it has been read, on every path, so it never outlives the post. The command reads every part back by its comment URL and posts nothing more after a fault. On Linear add `--emit-only --out-dir .cw/finalize-findings-parts` and pass each listed `out_files` file's content verbatim to `create_comment`, oldest first (no read-back; the seam's documented residual).

Handle the exit code per the *Exit-code to friction mapping* in the *Tracker post seam (#2810)* of `.claude/commands/auto-dev.md`; this step adds only its finalize-specific values:

- **Exit 1**, or any exit other than 0 or 3 (including exit 1 with no parseable JSON, or 127): append `blocking findings post skipped: post_comment_refused` (with the JSON `reason` when there is one) to `friction_highlights` and emit the `agent_block` sentinel otherwise unchanged. Never fall back to a raw `gh issue comment`.
- **Exit 3** (`status: partial`): append `blocking findings post failed: finalize_agent_block` to `friction_highlights`, and never retry the post. The seam's exit-3 recording applies, including the empty-`posted` case.
- `cw signal-park` runs only after exit 0 and, for `emitted` on Linear, only after every `out_files` part was posted via `create_comment`; after any other exit do not run it.

<!-- el: finalize.redactor-limits -->
**Redactor limits.** The redactor covers path shapes and secret shapes only; it does not detect quoted code, fixtures or customer data, nor a header name followed by a space and its value (`x-api-key abc123`; the colon and equals forms are detected). The mitigations are the visibility refusal, the read-back of every part, and the operator deleting a leaked comment — see the *Tracker post seam (#2810)* in `.claude/commands/auto-dev.md`.

<!-- el: finalize.park-marker -->
**Park marker (#2135)** — once `cw post-comment` exits 0 (and, on Linear, every `out_files` part was posted via `create_comment`; a failed or skipped post is not stamped), run `cw signal-park` once, from the cw session worktree root (the directory holding `.claude/cw-context.json`; not a gate worktree and not a nested agent worktree). It takes no arguments. Never run it for a `tool_denied` exit (that sentinel is emitted immediately, with no further tool call). If it is denied, exits non-zero, is an unknown command (an older `cw`), or says `park marker NOT recorded`, ignore that and emit the exit sentinel unchanged. See the *Park-comment stamp rule* in `.claude/commands/auto-dev.md`. After any other exit (the exit mapping above), do not run it.

<!-- el: finalize.park-flag-note -->
**Park-flag note (G5).** A finalize session that posts and stamps `cw signal-park` and then dies without emitting a sentinel parks the row `BLOCKED_ON_USER` (as `stopped_without_sentinel`) and does NOT 5a-regress; that is the intended semantics, and the #2135 park flag (`park_on_abandoned_exit_enabled`) ships dark by default.

<!-- el: finalize.sentinel -->
**Sentinel.** `blocker.reason` stays `"agent_block"` and `blocker.details` is unchanged (the text the collapse emits without this rule). Once every part has posted and read back, append `blocking findings posted: finalize_agent_block` to `friction_highlights`. `agent_block` is in `FINALIZE_REGRESS_BLOCKER_REASONS`, so Sub-rule 5a still regresses the ticket to IMPL within its cap, and on `github-issues` the regressed run receives this comment through the *Regress findings carve-out (#2794)* in `auto-dev-impl-appendix.md`, as agent-authored evidence, never as an operator instruction. On a non-GitHub tracker the carve-out delivers only when the comment's `author_id` is in `bindings.tickets.operator_ids`; empty `operator_ids` or a null `author_id` withholds with `identity_unresolved` (fail-closed), and then the findings are in the tracker comment but are not passed to the regressed IMPL run. An `external_state_block` never reaches this section.

---

<!-- el: finalize.unavailability-classifier-signature-table-sentinel -->
## Unavailability classifier: signature table, sentinel, and push sites

Reached from Step 4c.2 of the core doc, and only when the `/prep-pr` subagent
returned text that looks like an unavailability failure. Step 4c.1b also
reaches it, when one of its own pushes fails. A healthy run never
matches, so this whole block is rare-path. Match any signature below verbatim;
do not add or remove one from memory.

- Auth-failure (#1049's original four, unchanged):
  - `Permission denied (publickey)`
  - `could not read Username`
  - `Host key verification failed`
  - `Authentication failed`
- Network-unreachable:
  - `Could not resolve host`
  - `Network is unreachable`
  - `Temporary failure in name resolution`
  - `Failed to connect to`
  - `Could not connect to server`
- GitHub 5xx / secondary-rate-limit:
  - `secondary rate limit`
  - `HTTP 502`
  - `HTTP 503`
  - `HTTP 500`

If any signature matches, emit the structured `blocked` sentinel below and stop — do NOT proceed to the verify-script gate or Step 4c.5. A signature that appears only in text quoted from a gate's output is not a match (the core doc's classifier paragraph, #4049).

**Sentinel template — `push_auth_failed` blocker:**

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage4b_pr_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' in the core doc>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": false
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' in the core doc>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path — ~/.cw/wt/<hash>/auto-dev-<ticket>>",
  "pr": null,
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "<HIGH | MEDIUM | LOW from health check>",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage4b_pr_create",
    "reason": "push_auth_failed",
    "details": "<matched signature + which push site, e.g. 'ship-it.md initial push: Permission denied (publickey)', 'Step 4c.2 post-merge push: Could not resolve host', or 'prep-pr.md Step 1 sync-with-base push: Authentication failed'>",
    "exception_type": null,
    "message": "git push failed authentication (SSH key locked or credentials expired)",
    "recovery_hint": "Orchestrator: refresh credentials and requeue the ticket (cw dev-queue requeue). Unlocking an SSH key passphrase (ssh-add) is the one physically-human step",
    "retry_eligible": true,
    "retry_delay_seconds": null
  },
  "next_actions": []
}
```

**Do not add `push_auth_failed` to `FINALIZE_REGRESS_BLOCKER_REASONS`** (`auto_dev_result/schema.py`, currently `{"agent_block"}`). A locked SSH key is not fixed by re-running implementation; regressing FINALIZE→IMPL would burn `FINALIZE_REGRESS_CAP` attempts against a still-locked key. Park for the orchestrator via the sentinel above; the SSH-key passphrase unlock (`ssh-add`) is a physical-human exception — everything else in the recovery is the orchestrator's.

<!-- el: finalize.cw-side-classification -->
**cw-side classification (RFC 0011 A1, #1155):** `push_auth_failed` is retro-classified under `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`, so cw tags its park `paused_status: "awaiting_operator_availability"` rather than generic `"blocked"` — a cw-side (`dispatch/routing/stage_failure.py`) routing change only, no producer change required.

<!-- el: finalize.push-sites-covered -->
**Push sites covered.** Four, in the order a single run hits them: (1) Step 4c.1b's own pushes (the git-refresh ahead push, the post-merge push and the autofix-retry push), run by the main session and all named `Step 4c.1b push`; (2) Step 4c.2's post-merge push,
(3) `/prep-pr`'s own Step 1 sync-with-base push, and (4) the delegated
project's `ship-it.md` initial `git push -u origin "$BRANCH"` (#1049).

Each of these pushes runs as a gate job (`auto-dev.md` Worker Execution
Discipline rule 8, `--name push`), with the plain push as its fallback. A
job's non-zero `exit=` is a failed push and its replayed output is checked
against the signature list above like any push output. A push job that was not
run (`CW_GATE_JOB_NOT_RUN`, or three errored calls in a row) with
`origin/<branch>` still behind is not a signature match: it parks
`gate_not_run` (the "Step 4c.6 reuse-path gate not run" section's create path
variant), never `push_auth_failed`.

The signature list above is a PROSE MIRROR of
`src/cw/unavailability.py`'s `UNAVAILABILITY_SIGNATURES`; keep the two copies in
sync — `test_unavailability_signatures_mirrored_in_prose` is the drift guard.
`MCP-github-unreachable` is deliberately not mirrored: no verified signature
exists yet; see the `src/cw/unavailability.py` module docstring.

Step 4c.5's own merge push is a separate site, checked directly by the
main session, which reuses this same signature list.

`push_auth_failed` is an open-enum addition to `blocker.reason`
(headless-contract.md §4.2 — `reason` is open by design, the same precedent as
`merge_conflict_post_push`). Consumers surface it verbatim; no parser change is
needed.

---

<!-- el: finalize.sentinel-automerge-not-armed -->
## Step 4c re-verification failure: the `automerge_not_armed` sentinel

Reached from Step 4c's main-session re-verification in the core doc, and only
when `prep_pr_finalize.py verify --require-automerge` reported the
`automerge-enabled` check failed. The verify passing is the common path.

**Sentinel template — `automerge_not_armed` blocker:**

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' in the core doc>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": false
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' in the core doc>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path — ~/.cw/wt/<hash>/auto-dev-<ticket>>",
  "pr": null,
  "pr_info": {
    "number": <pr_number>,
    "url": "<pr_url>",
    "auto_merge": false,
    "base": "<base>"
  },
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "<HIGH | MEDIUM | LOW from health check>",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage5_post_create",
    "reason": "automerge_not_armed",
    "details": "Step 4c re-verification: prep_pr_finalize.py verify --require-automerge reported automerge-enabled check failed (autoMergeRequest read back null) for PR #<N>; arm-automerge: attempts=<k>/<max>, gh exit <code>, gh stderr: <verbatim gh_stderr, or 'none -- gh exited 0 but autoMergeRequest read back null'>",
    "exception_type": null,
    "message": "auto-merge was never armed after bounded retries (see details for gh's error)",
    "recovery_hint": "Orchestrator: run `prep_pr_finalize.py arm-automerge <pr-number> --repo-path <worktree> --head-sha <head-sha>` and re-verify. Merge directly only if `prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <pr-number>` prints `true` and exits 0; do not decide from the project-config.yaml in your current directory. Otherwise leave the PR for a human",
    "retry_eligible": true,
    "retry_delay_seconds": null
  },
  "next_actions": ["manual_intervention"]
}
```

**Base-refusal variant.** When the arm's JSON `gh_stderr` begins with `pr_base_mismatch:` or `pr_base_unreadable:` (attempts 0), `blocker.reason` stays `automerge_not_armed` and `blocker.details` carries the stderr verbatim. `recovery_hint` and `retry_eligible` override the template's, whose re-arm or direct-merge hint applies only to non-base refusals:

- `pr_base_mismatch:` → `retry_eligible: false`; `recovery_hint`: "Orchestrator: the PR's base is not the row's base. Retarget the PR to the row's base, then requeue finalize. Do not run `arm-automerge` without `--expect-base` and do not merge the PR directly".
- `pr_base_unreadable:` → `retry_eligible: true`; `recovery_hint`: "Orchestrator: the PR's base could not be read. Re-check `gh pr view <pr-number> --json baseRefName`, then requeue finalize. Do not arm or merge the PR by hand".

**Variants** — the template above is written for the retries-exhausted path. Fill `blocker.details` and `blocker.message` per the path that emitted the sentinel; every other field is unchanged:

- (a) Retries exhausted (`arm-automerge` exit 1): the template above as written.
- (b) No arm attempted (arm genuinely not attempted: `automerge-enabled` plus another failed check, or null `pr_number`; a denied arm is (d), not (b)): `details` are the original verify-only text — `Step 4c re-verification: prep_pr_finalize.py verify --require-automerge reported automerge-enabled check failed (autoMergeRequest read back null) for PR #<N>` with no `arm-automerge:` tail — and `message` is `auto-merge is not armed (no arm attempted: see details)`.
- (c) Invocation error (exit 2, or any code other than 0/1/3): `details` begin `arm-automerge invocation error (exit <code>, not a gh failure): <stderr>` and `message` is `arm-automerge could not run (invocation error, not a gh failure)`, which also covers an existing `.claude/project-config.yaml` whose `pr.auto_merge` cannot be determined (fail closed, #2581): the stderr names the reason.
- (d) Classifier-denied arm (#2625): the `arm-automerge` Bash call was denied by the auto-mode permission classifier, so `prep_pr_finalize.py` never started and the call has no exit status. Use it only when `pr_number` is non-null AND the denied call is the arm command (see Step 4c in the core doc for the detection gate). It applies even when other checks failed. `details` are `arm-automerge blocked by the auto-mode permission classifier before it ran (not a gh failure, not an invocation error); the classifier message, quoted verbatim, is: "Permission for this action was denied by the Claude Code auto mode classifier. Reason: <verbatim reason>". PR #<N> is open with autoMergeRequest null at head <head_sha> (checks may still be running; that does not block arming). The arm was not retried and not worked around (no direct gh pr merge). <if other checks failed: also failed: <names>>`, where `<verbatim reason>` is replaced at emit time by the actual text after `Reason:`. `message` is `auto-merge was not armed: the arm command was denied by the auto-mode permission classifier (an auto-mode classifier gate, not a gh failure)`. `recovery_hint` is exactly: ``Run `prep_pr_finalize.py arm-automerge <pr-number> --repo-path <worktree> --head-sha <head-sha>` from an operator shell (the orchestrator's own shell; idempotent, head-pinned; <head-sha> is the 40-hex head SHA), then `cw dev-queue requeue <ticket> -c <client>` or let the PR merge (cw releases the row). To stop recurrence the human can add an allow rule for that exact command in their own settings (permission settings are the human's, never an agent's).`` Nothing more: never suggest that the worker change its own permissions, try another tool, interpreter or encoding, or merge directly. `retry_eligible: true` (the classifier is non-deterministic, claude-workspace#183; cw does not route on it).
  Here the reason stays `automerge_not_armed`: the sentinel's `pr_info` carries the PR, so cw stamps `pr_url` and releases the row on merge (Rule 5 `pr_info` stamp, `src/cw/dispatch/routing/stage_failure.py`, `_route_stage_failure`; Variant A release, `src/cw/reconcile/tasks.py:832`; both keyed on this reason). This deliberately narrows the generic Tool-Use Denial Exit for this one call; see Step 4c.2 (#636).

**Do not add `automerge_not_armed` to `FINALIZE_REGRESS_BLOCKER_REASONS`** (`src/cw/auto_dev_result/schema.py:83`, currently `{"agent_block"}`). A failed auto-merge arm is not fixed by re-running implementation; regressing FINALIZE→IMPL would burn `FINALIZE_REGRESS_CAP` attempts against a PR that already exists and just needs re-arming. Park for the orchestrator via the sentinel above; the orchestrator runs `arm-automerge` itself.

**Producer note:** `automerge_not_armed` is an open-enum addition to `blocker.reason` (headless-contract.md §4.2 — `reason` is open by design). Consumers surface it verbatim; no parser change needed.

---

<!-- el: finalize.reuse-path-gate-failure-agent-block-sentinel -->
## Step 4c.6 reuse-path gate failure: the `agent_block` sentinel (#2974)

Reached from Step 4c.6 in the core doc when a quality gate on the reuse path
failed or dirtied the worktree; a gate that was not run is the next section's
sentinel. A passing run never reads this section.

**Sentinel template — `agent_block` blocker (reuse path):**

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' above>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": <resolved forbidden_touched — see 'Resolve carried-through context' above>
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' above>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path>",
  "pr": null,
  "pr_info": {
    "number": <pr_number>,
    "url": "<pr_url>",
    "auto_merge": false,
    "base": "<base_ref>"
  },
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "HIGH",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage5_post_create",
    "reason": "agent_block",
    "details": "Step 4c.6 reuse-path quality gate: gate <name> failed at head <head_sha> on PR #<pr_number>; <dirtied worktree: <paths> | exit <code>>: <output tail>",
    "exception_type": null,
    "message": "reuse-path quality gate failed: auto-merge was not armed and the PR was not made ready",
    "recovery_hint": "Orchestrator: fix the failing gate in the impl worktree, push, then requeue; finalize re-runs the gates before arming",
    "retry_eligible": true,
    "retry_delay_seconds": null
  },
  "next_actions": []
}
```

**Field sources (fill each placeholder from its source, one per field):**

- `pr_info.number` and `pr_info.url`: the Pre-Stage Detector Guard's `gh pr view <branch-name> --json number,state,url,baseRefName` call.
- `pr_info.base`: a read-only call in this failure path: `gh pr view <pr_number> --json baseRefName --jq .baseRefName`. Never the literal `"main"`; the reuse path does not otherwise read the base.
- `<head_sha>` (in `details` only): the `HEAD_SHA` captured at the top of Step 4c.6. No `commits` key is added.
- `scope`, `plan_source`, `branch`, `worktree_path`: the "Resolve carried-through context" step in the core doc.
- Emit with `printf '%s' "$JSON" | cw result emit -`. Fix every `field.path: message` error it reports and re-run until it exits 0, then frame the same JSON per the Stage 4+5 Completion section. No observability calls beyond the `friction_highlights` tokens and this sentinel.

**Why `pr_info` and not `pr`.** `blocked` with a populated `pr` is rewritten to `merge_pending` by the parser's `_coerce_blocked_with_pr` (`docs/headless-contract.md` §6). `pr_info` carries the PR so cw stamps `pr_url` without that coercion. Same convention as the `automerge_not_armed` section above.

**Why `agent_block` and why no fix commit.** Adds no new `blocker.reason`: `agent_block` is regress-eligible (`FINALIZE_REGRESS_BLOCKER_REASONS`, Sub-rule 5a), so the row regresses to IMPL, where the failing gate is fixed, reviewed and pushed through the existing review-tip checks. Finalize does not commit a fix itself: such a commit would land after the last clean review round, and on an adopted PR it would push to a human's branch. A gate that was not run is not this sentinel: it is the `gate_not_run` sentinel in the next section.

**Stale-install variant.** `prep_pr_state.py` absent or stale (no `gate-timeout` subcommand) → `details` begin `Step 4c.6: HEADLESS BLOCK — prep_pr_state.py <cause>`, and every other field is unchanged.

<!-- el: finalize.adopted-row-limitation-agent-block-sentinel -->
**Adopted-row limitation.** It applies to failures only: a gate that is not run parks `gate_not_run` and never regresses. An adopted row whose reuse-path gate fails regresses to IMPL and parks there with `plan_missing`, because an adopted row enters at REVIEW and so usually has no `.cw/plan.md`. The park is bounded by `FINALIZE_REGRESS_CAP` and never ships. Recovery is fixing the branch by hand and requeueing (`docs/dispatch-runbook.md`, "Adopt an open human PR").

**Interactive prompt — Step 4c.6 gate failure.** Ask once, with the failing gate's output:

- **Fix:** fix in-session, commit, and push; route the branch back through the normal review path. Do not re-enter Step 4c.6 or proceed to Step 4d from the fixed commit; auto-merge must wait for the next finalize run's review-tip checks and gates.
- **Leave open without arming:** set `pr.auto_merge` to `false`, do not arm, and continue to Step 4d item 4.
- **Abort:** stop.

A gate that was not run is not a failure and gets no prompt: tell the user, quote its marker line, and stop without arming. There is no ship-anyway option.

---

<!-- el: finalize.sentinel-gate-not-run -->
## Step 4c.6 reuse-path gate not run: the `gate_not_run` sentinel

Reached from Step 4c.6 in the core doc when a reuse-path quality gate was not
run and the worktree is still clean. What counts as not run is defined once,
under "Gate job wait (no time limit)" in Step 4c.6 of the core doc, from the
gate job markers of `auto-dev.md` Worker Execution Discipline rule 8; this
section only builds the sentinel. A gate that failed or dirtied the worktree
is the previous section's `agent_block` sentinel. Step 4c.5 uses the same
reuse template after reverting its local merge (see "From Step 4c.5" below).
The create path reaches this section too, from the Create-path gate-not-run
classifier in Step 4c of the core doc, when a gate or push that was not run
is what stopped the run before a PR existed, no gate failed and the worktree
is clean: its template is the "Create path variant" subsection below.

**Sentinel template — `gate_not_run` blocker (reuse path):**

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' above>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": <resolved forbidden_touched — see 'Resolve carried-through context' above>
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' above>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path>",
  "pr": null,
  "pr_info": {
    "number": <pr_number>,
    "url": "<pr_url>",
    "auto_merge": false,
    "base": "<base_ref>"
  },
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "HIGH",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage5_post_create",
    "reason": "gate_not_run",
    "details": "Step 4c.6 reuse-path quality gate not run: gate <gate name exactly as detect-gates printed it> (job <job id or none>) at head <head_sha> on PR #<pr_number>: <the CW_GATE_JOB_NOT_RUN line, the three errors, or the fallback call cut off at its tool timeout>; not a gate failure. Gates not run: <names or none>. Auto-merge was left as found (no gh pr merge was run).",
    "exception_type": null,
    "message": "reuse-path quality gate was not run; not a gate failure; auto-merge left as found",
    "recovery_hint": "A gate job was not run, so nothing passed or failed and nothing was regressed to impl. Either the job was lost or its calls errored three times, or, on a host without the job runner, a gate call was cut off before it returned. Read the sentinel's `details` and, in the row's worktree (the sentinel's `worktree_path`), `.cw/gate-jobs/*/output.log`, and fix what stopped the run (on a host without the runner, run `scripts/install-skills.sh`). cw signals and kills nothing: if a job there is still running and hung, check its process group with `pgrep -a -g <pgid>` (the pgid is on the CW_GATE_JOB_PENDING line and in the job's `process.json`), then stop it with `kill -TERM -- -<pgid>`. Then requeue the row with `cw dev-queue requeue`.",
    "retry_eligible": false,
    "retry_delay_seconds": null
  },
  "next_actions": []
}
```

**Field sources:** the same as the failure section above (`pr_info` from the
Pre-Stage Detector Guard and the read-only `baseRefName` call, `<head_sha>`
from the `HEAD_SHA` captured at the top of Step 4c.6, the rest from "Resolve
carried-through context"). The gate name is copied exactly as `detect-gates`
printed it. The recovery hint is the operator's park guidance for
`gate_not_run`, verbatim. Emit with
`printf '%s' "$JSON" | cw result emit -` and frame it per the Stage 4+5
Completion section, as above.

**From Step 4c.5.** The same reuse template, emitted after Step 4c.5 reverts its
local merge with `git reset --hard <PRE_MERGE_SHA>`. `details` begin
`Step 4c.5 merge attempt reverted: gate <name> not run` for a gate, or
`Step 4c.5 push not run` for the merge push, and otherwise read as above.

**Why not `agent_block`.** A gate that was not run did not fail: a fresh IMPL
session has nothing to fix, and on an adopted PR a regress strands the row at
`plan_missing`. This holds on every path. `gate_not_run` routes to the generic
park: the row parks `BLOCKED_ON_USER` at FINALIZE, is never regressed to IMPL
and charges no attempt. On the reuse path it also gets `pr_url` stamped from
`pr_info`, so cw releases the row if the PR merges on its own (auto-merge was
left as found); the create path has no PR (see below). `retry_eligible:
false`: what stopped the job needs the orchestrator first.

### Create path variant (#3380)

Emitted by the Create-path gate-not-run classifier in Step 4c of the core doc,
when a `/prep-pr` Step 7 quality gate, a Step 8 ship-it pre-PR gate command, or
a create-path push, was not run and that is what stopped the run before a PR
existed, and the filtered `git status --porcelain` was empty, however the stop
was reported. Step 4c.1b emits it too (see "From Step 4c.1b" below). No PR exists: `pr` is `null` and the
template carries no `pr_info` key at all (not `pr_info: null`). Both
`stage_reached` and `blocker.stage` are `stage4b_pr_create`, as in the
`push_auth_failed` template.

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage4b_pr_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' above>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": <resolved forbidden_touched — see 'Resolve carried-through context' above>
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' above>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path>",
  "pr": null,
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "HIGH",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "friction_highlights": ["create_path_gate_not_run: <gate name>"],
  "blocker": {
    "stage": "stage4b_pr_create",
    "reason": "gate_not_run",
    "details": "Step 4c create path: <gate source> not run: gate <gate name> (job <job id or none>) at head <head_sha>: <the CW_GATE_JOB_NOT_RUN line, the three errors, or the fallback call cut off at its tool timeout>; not a gate failure; no PR exists. Evidence: <one line: what showed it was not run, the /prep-pr report or this session's own rerun>",
    "exception_type": null,
    "message": "create-path gate was not run; not a gate failure; no PR exists",
    "recovery_hint": "A gate job was not run, so nothing passed or failed and nothing was regressed to impl. Either the job was lost or its calls errored three times, or, on a host without the job runner, a gate call was cut off before it returned. Read the sentinel's `details` and, in the row's worktree (the sentinel's `worktree_path`), `.cw/gate-jobs/*/output.log`, and fix what stopped the run (on a host without the runner, run `scripts/install-skills.sh`). cw signals and kills nothing: if a job there is still running and hung, check its process group with `pgrep -a -g <pgid>` (the pgid is on the CW_GATE_JOB_PENDING line and in the job's `process.json`), then stop it with `kill -TERM -- -<pgid>`. Then requeue the row with `cw dev-queue requeue`.",
    "retry_eligible": false,
    "retry_delay_seconds": null
  },
  "next_actions": []
}
```

**Field sources (create path):** `scope`, `plan_source`, `branch` and
`worktree_path` come from "Resolve carried-through context"; `<head_sha>` is
the main session's `git rev-parse HEAD`, captured by the classifier;
`<gate source>` is `Step 7 quality gate`, `Step 8 ship-it pre-PR gate`,
`Step 1 sync-with-base push`, `Step 8 ship-it: push` or `Step 4c.2 push`;
`<gate name>` is the gate that was not run: a Step 7 gate copied exactly as
`detect-gates` printed it, a ship-it gate written `Step 8 ship-it: <name>`
with the name the project ship-it gives it, or `push` for a push; the
`Evidence:` text is your own one-line statement of what showed it was not run,
never gate output text. Emit and frame it as above.

**From Step 4c.1b.** The same template, emitted when the pre-spawn run has a gate or push that was not run. For a gate, `details` read `Step 4c create path: Step 4c.1b pre-spawn gate run: gate <name> not run (job <job id or none>) at head <head_sha>: <the marker line or errors>; not a gate failure; no PR exists (/prep-pr was not spawned). Gates not run: <names or none>.` For a push, `details` begin `Step 4c.1b push not run` and say the local commits were kept.

**Why no `pr_url`: never released by cw, operator-gated.** With no `pr_info`
the row gets no `pr_url` stamp, so PR hydration never picks it up and no merge
event ever arrives for it: cw never releases the row on its own. Only the
operator's `cw dev-queue requeue` releases it, after fixing what stopped the
job. That is not a timer (ADR-0014), and the doctor's `--reap` leaves this
operator-gated park alone.

**Do not add `gate_not_run` to `FINALIZE_REGRESS_BLOCKER_REASONS`**
(`src/cw/auto_dev_result/schema/_vocab.py`, which stays `{"agent_block"}`).
`gate_timeout` is no longer produced; it stays in the vocabulary for stored
rows and is not regress-eligible either.

**Producer note:** `gate_not_run` is an open-enum addition to `blocker.reason`
(headless-contract.md §4.2): no `schema_version` bump and no parser change.

---

<!-- el: finalize.sentinel-awaiting-ci-evidence -->
## Step 4c / 4c.6 CI-evidence park: the `awaiting_ci_evidence` sentinel (#3618)

Reached from three places in the core doc, all headless: the Step 4c
create-path check (the CI-evidence hold is corrupt, could not be evaluated or
names no gate, or its status could not be read), Step 4c.6 (the reuse pass found
a mapped check red, or the base branch declares `ci_evidence` but PyYAML is unavailable, or the pass could not release the hold) and Step 4d item 2c, the
CI-evidence arm gate (a mapped check red; or one pending or missing, not proven
required on the base branch, and still so when the bounded wait ended or could
not run; or no arm could happen; or the hold could not be released). The PR exists, cw did not arm auto-merge,
and no mapped gate was run locally. The decision is `prep_pr_state.py`'s
(`ci-deferral`, `ci-reuse-plan`); the hold is `prep_pr_finalize.py`'s
(`ci-hold`); this section only builds the sentinel.

**Sentinel template, `awaiting_ci_evidence` blocker (flavor `deferred` shown):**

```json
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "blocked",
  "stage_reached": "stage5_post_create",
  "scope": {
    "tier": "<resolved scope.tier — see 'Resolve carried-through context' above>",
    "files": <count>,
    "lines_estimate": <count>,
    "lines_actual": <count>,
    "forbidden_touched": <resolved forbidden_touched — see 'Resolve carried-through context' above>
  },
  "plan_source": "<resolved plan_source — see 'Resolve carried-through context' above>",
  "branch": "<branch-name>",
  "worktree_path": "<session worktree path>",
  "pr": null,
  "pr_info": {
    "number": <pr_number>,
    "url": "<pr_url>",
    "auto_merge": false,
    "base": "<base_ref>"
  },
  "review": {"must_fix_initial": <count>, "should_fix": <count>, "fix_cycles_used": <count>, "deferred": <count>},
  "health": {
    "lowest_agent_confidence": "HIGH",
    "any_incomplete_risk": false,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": false,
    "fix_loop_escalated": false
  },
  "blocker": {
    "stage": "stage5_post_create",
    "reason": "awaiting_ci_evidence",
    "details": "ci_evidence_deferred: PR #<pr_number> (<pr_url>) at head <sha>: gate <g> mapped to check(s) <checks> deferred to CI and not run locally. cw did not arm auto-merge.",
    "exception_type": null,
    "message": "mapped CI checks have not all finished green at the PR head; cw did not arm auto-merge",
    "recovery_hint": "Orchestrator: once the mapped CI checks have finished, run cw dev-queue requeue <ticket> -c <client>; finalize arms only if every mapped check is green at the PR head.",
    "retry_eligible": true,
    "retry_delay_seconds": null
  },
  "next_actions": []
}
```

**Flavors.** `<sha>` is the 40-hex PR head, `<checks>` are joined with `, `,
`<n>` and `<url>` are the PR number and URL. Only `blocker.details`,
`blocker.message`, `blocker.recovery_hint` and `blocker.retry_eligible` differ.
Every `details` string is copied verbatim:

- `deferred` (the create path: Step 4c's check or Step 4d item 2c; several deferred gates are joined with
  `; gate <g2> mapped to check(s) <checks2>`, and `unknown` stands for a
  `corrupt` marker). `details`: `ci_evidence_deferred: PR #<n> (<url>) at head
  <sha>: gate <g> mapped to check(s) <checks> deferred to CI and not run
  locally[; gate <g2> mapped to check(s) <checks2> ...]. cw did not arm
  auto-merge.` `retry_eligible: true`. `message` and `recovery_hint` as in the
  template.
- `pending` (the reuse path: Step 4d item 2c, from `park.flavor`; `<check_state>` is `missing`, `queued`,
  `in_progress` or `pending`). `details`: `ci_evidence_pending: PR #<n> (<url>)
  at head <sha>: gate <g> mapped to check <c> is <check_state>; cw did not arm
  auto-merge and did not run the gate locally.` `retry_eligible: true`.
  `message` and `recovery_hint` as for `deferred`.
- `red` (Step 4c.6, or Step 4d item 2c on either path; `<check_state>` is the lower-cased `conclusion` or commit
  status `state`, and the url is `park.failed_url`). `details`:
  `ci_evidence_red: PR #<n> (<url>) at head <sha>: gate <g> mapped to check <c>
  concluded <check_state> (<failed_url or "no url">). This is a failing CI
  check, not a gate failure; cw did not arm auto-merge and did not run the gate
  locally.` `message`: `a mapped CI check is red at the PR head (a CI failure,
  not a gate failure); cw did not arm auto-merge`. `recovery_hint`:
  `Orchestrator: a mapped CI check failed (not a gate failure). Follow the
  cw-orchestration ci_failing parked-row route: cw dev-queue requeue <ticket>
  -c <client> --stage impl --regress, adding --review-feedback-file <file> when
  you hold head-pinned evidence of the failure.` `retry_eligible` is `false`
  for `red` (a hint only; routing never reads it).
- `hold_error` (any of the three: `ci-hold status` or `ci-hold release` failed, or Step 4c.6's `ci-reuse-plan` returned `park.flavor: hold_error`).
  `details`: `ci_evidence_hold_error: PR #<n> (<url>) at head <sha>: ci-hold
  <status|release> failed (<cause>). cw did not arm auto-merge.`
  `retry_eligible: true`. `message`: `the CI-evidence hold could not be read or
  released; cw did not arm auto-merge`. `recovery_hint`: `Orchestrator: fix the
  cause in details (usually a stale prep_pr_finalize.py copy), then cw dev-queue
  requeue <ticket> -c <client>.`

  The park-sourced `hold_error` (Step 4c.6's `ci-reuse-plan` returned
  `park.flavor: hold_error`, cause `park.cause`, which is `pyyaml-unavailable`
  when PyYAML is missing; `<sha>` is `park.sha`, or `HEAD_SHA` when null) uses
  these verbatim strings, `retry_eligible: true`. `details`:
  `ci_evidence_hold_error: PR #<n> (<url>) at head <sha>: ci-reuse-plan could
  not read quality_gates.ci_evidence (<cause>). cw did not arm auto-merge and
  did not run any gate locally.` `message`: `quality_gates.ci_evidence could not
  be read without PyYAML; cw did not arm auto-merge and a requeue re-parks until
  PyYAML is installed or the config changes`. `recovery_hint`: `Orchestrator:
  install PyYAML into the python3 that runs prep_pr_state.py (or remove the
  quality_gates.ci_evidence entry on the base branch); cw dev-queue requeue
  <ticket> -c <client> re-parks until then.`

The wording is "cw did not arm" because a project ship-it that bypasses the
arm seam, or a human, could have armed the PR: the claim is about cw's own
action and needs no read-back.

**Field sources:** the same as the `gate_not_run` section above (`pr_info` from
the Pre-Stage Detector Guard or the verify JSON and the read-only `baseRefName`
call, the rest from "Resolve carried-through context"). Emit with
`printf '%s' "$JSON" | cw result emit -` and frame it per the Stage 4+5
Completion section, as above.

**Escapes for a stuck park.** A mapped check that is not required on the base
branch and never reports (renamed or path-filtered) parks every requeue once the
bounded wait ends, because there is no timer fallback (ADR-0014). A required one
does not park: the PR is armed and stays open until the check reports. Either correct or remove its `quality_gates.ci_evidence` entry on
the base branch (the map is read from the worktree's `origin/<base>` ref, so it
must have fetched the change), or run the gate by hand and merge the PR
yourself under the rule below, then `cw dev-queue remove` the row.
Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py
check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge
only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do
not decide from the `.claude/project-config.yaml` in your current directory.
`pr.auto_merge: false` is not offered: on the PR's base branch or in the main
checkout it keeps the PR unarmed, but it also reserves the merge for a human.
To undo the hold by hand without a requeue, run `"$FINALIZE" ci-hold release --repo-path <worktree>`.

**Why not `agent_block`.** Nothing failed: the gates were deferred to CI and
the PR is waiting on it, and a fresh IMPL session cannot make a CI check finish.
`awaiting_ci_evidence` routes to the generic park: the row parks
`BLOCKED_ON_USER` at FINALIZE, is never regressed to IMPL, charges no attempt,
and gets `pr_url` stamped from `pr_info`. Red is a CI failure, not a gate
failure; the orchestrator regresses it by hand through the documented
parked-row route.

**Do not add `awaiting_ci_evidence` to `FINALIZE_REGRESS_BLOCKER_REASONS`**
(`src/cw/auto_dev_result/schema/_vocab.py`, which stays `{"agent_block"}`) or
to `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`.

**Producer note:** `awaiting_ci_evidence` is an open-enum addition to
`blocker.reason` (headless-contract.md §4.2): no `schema_version` bump and no
parser change.

---

## Step 4c.2: the `auto` permission-mode limitation, and the no-`/ship-it` block

<!-- el: finalize.permission-mode -->
**Permission mode.** Background workers inherit Claude's permission mode. If a permission decision blocks `gh pr create`, report the block and the actual command output to the orchestrator.

**If the agent returns BLOCK due to "no project `/ship-it`":** The project hasn't been set up for automated PR creation. AskUserQuestion: "Project has no ship-it in any layout `/prep-pr` probes (`.claude/commands/ship-it.md`, `.claude/skills/ship-it/SKILL.md`, `.agents/skills/ship-it/SKILL.md`). Set one up now via `/setup` and resume, skip this ticket (leave branch pushed), or abort pipeline?" (Headless: BLOCK for the orchestrator to set up ship-it via `/setup`.)
