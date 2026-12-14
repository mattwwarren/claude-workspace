> Companion appendix to /auto-dev-review. Loaded only on the trigger conditions named there — never read by default.

# auto-dev Stage 3 Review — Appendix

Rare-branch procedures and design rationale extracted from
`.claude/commands/auto-dev-review.md` (#1879). Each section is reached from a
named trigger sentence in the core doc; nothing here is required on the common
path (reviewers spawn, findings adjudicate, fix loop converges inside its
budget).

**Branch resolution.** `<branch-name>` is this ticket's own branch: run `jq -r '.queue_metadata.branch // empty' .claude/cw-context.json` from the cw session worktree root and use what it prints. When it prints nothing (the file or key is absent, or the value is null), use `<branch-prefix>/<ticket-id>`, where `<branch-prefix>` is the effective prefix (`--branch-prefix` if given, else the client's `feature_branch_prefix`, default `dev`). Do not take it from `git branch --show-current`: an isolation worktree may sit on an `agent-<hash>` branch.

**Base resolution.** `<base>` is the branch this ticket merges into: run `jq -r '.base_branch // .world_state_snapshot.origin_main_branch // empty' .claude/cw-context.json` from the cw session worktree root and use what it prints. When it prints nothing (the file or both keys are absent), use the repository default branch: the name `git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading `origin/` removed. Every fetch, merge, diff range, `--base` argument and open-PR filter in this document that names the merge target means `<base>`; never type a branch name for it.

---

## Parent turns and subagent turns are not symmetric

A parent's turn-end is a *pause* — the completion notification resumes it. A
**subagent's** turn-end is a *return*: its final text becomes the result, and any
work it left running in the background does not survive to a later turn.

So a subagent must finish what it started inside its own turn — a subagent that
backgrounds a long command and then ends its turn reports "done" while the
command is still running. `run_in_background` remains a real and valid `Bash`
parameter; it is only the Agent-tool spawn that no longer has it.

This async-dispatch exemption is scoped to the Agent tool's subagent spawn only —
it does not extend to a raw Bash call; see `auto-dev.md`'s Worker Execution Discipline
section for the no-backgrounding rule that applies there.

<!-- el: review.why-review-station-dispatch-may-never -->
**Why review-station dispatch may never use a teammate (#2156).** The same
asymmetry rules out `SendMessage`/agent-teams teammate messaging for reviewer
dispatch, for a sharper reason than the raw-Bash case above: a teammate reply
message has no completion-notification path that resumes a coordinator, so a
coordinator that ends its turn expecting a second teammate message is never
woken. Registration is a separate matter and makes it worse, not better: a
named in-process teammate (an `Agent` spawn that set `name`) **does** keep the
Stop hook's `background_tasks` non-empty after it goes idle, so the
coordinator's session is never completed either (#2688; what that entry looks
like is not yet captured). This is why
`.claude/commands/auto-dev-review.md`'s Step 3a dispatch-shape section states
review stations are Agent-tool subagent spawns only, never a teammate.

---

## Blocking-findings comment rule: header, body shape, and the three triggers

Reached from Checkpoint 3a of the core doc, and only when a round is heading
for one of three exits — the mechanically-rejected MUST_FIX path (#1714), the
cycle-5 hard exit in Step 3b.5, or the 4a `plan_deviation` Exit rule. A round
that converges never reaches any of them.

<!-- el: review.blocking-findings-comment-rule-body-shape -->
**Blocking-findings comment rule (#1815).** When Stage 3 exits `blocked` with `blocker.reason: "review_blocked"` — the mechanically-rejected MUST_FIX path (#1714) or the cycle-5 hard exit in Step 3b.5 — post the still-unresolved MUST_FIX finding(s) as a tracker comment under the fixed header `## Blocking Review Findings`, the same surface `auto-dev-plan.md` uses for its `plan_unreviewable`/`plan_unsound` exits. Source the body from the structured finding data (`file`/`line_start`/`line_end`/`summary`/`suggested_fix`, plus `reviewer_role`) — one `### <reviewer_role> — MUST_FIX` sub-section per finding. No PR exists yet, so the comment posts to the ticket. **Post it through `cw post-comment`** per the *Tracker post seam (#2810)* in `.claude/commands/auto-dev.md`, which defines the result JSON, the exit codes and their friction (prefix `blocking findings`, site `review_blocked` or `plan_deviation`): author the sub-sections (not the header, not the marker) via the **Write tool** — see CLAUDE.md's **Agent File Operations** rule — to `.cw/review-blocking-findings.md`, then run `cw post-comment <ticket> --body-file .cw/review-blocking-findings.md --header "<the fixed header above>" --no-fence --parts split --consume` in the foreground (on Linear add `--emit-only --out-dir .cw/review-blocking-findings-parts`). Sentinel: append `blocking findings posted: review_blocked` to `friction_highlights`, mirroring `auto-dev-plan.md`'s idiom. **Provenance marker (#2097):** `cw post-comment` appends the `<!-- cw-agent-authored -->` marker itself, on its own line after a blank line, per the *Comment provenance rule* in `.claude/commands/auto-dev.md` — it is what stops a later stage reading this pipeline's own analysis as an operator decision; do not add it to the body file. **Park marker (#2228):** once this comment has posted successfully (`cw post-comment` exit 0; a failed or skipped post is not stamped), run `cw signal-park` once, from the cw session worktree root (the directory holding `.claude/cw-context.json`; not a gate worktree and not a nested agent worktree). It takes no arguments. Never run it for a `tool_denied` exit (that sentinel is emitted immediately, with no further tool call). If it is denied, exits non-zero, is an unknown command (an older `cw`), or says `park marker NOT recorded`, ignore that and emit the exit sentinel unchanged. See the *Park-comment stamp rule* in `.claude/commands/auto-dev.md`. This clause covers both triggers that share this comment-posting rule — the `review_blocked` exit above and the `plan_deviation` exit below — one comment, one stamp. **Park findings record (#3762):** when this comment is posted from the REVIEW session, `cw post-comment` also saves its redacted body to `.cw/review-park-findings.json` so a later REVIEW regress into IMPL can deliver it to the next IMPL run. Do nothing extra and never write or delete that file yourself: `cw review workspace init` clears it at the start of every review attempt.

<!-- el: review.third-trigger-plan-deviation-exit -->
**Third trigger (#1817): the `plan_deviation` exit.** The same rule, header, and structured-finding source also cover Stage 3's `blocker.reason: "plan_deviation"` exit (the 4a Exit rule in the core doc). Delta vs. the two `review_blocked` sites above, which stay MUST_FIX-worded (#1714's guarantee is MUST_FIX-specific there): the `plan_deviation` trigger posts whatever NON_DEFERRABLE finding(s) caused the exit, **regardless of severity**, because 4a's NON_DEFERRABLE test is not severity-scoped.


<!-- el: review.fourth-trigger-review-engine-modified-park -->
**Fourth trigger (RFC 0017, #3039): the `review_engine_modified` park.** The same rule, header, `cw post-comment` seam, provenance marker and `cw signal-park` stamp also cover Stage 3's `blocker.reason: "review_engine_modified"` exit, taken when `cw review engine preflight` exits 3 in Step 3a.5. Delta vs. the other triggers: there are no reviewer findings, so the body is not per-finding sub-sections. Under the same fixed header, write one `### Repo Review Engine â engine files modified` sub-section that lists every path in the preflight JSON's `touched` array, one per line, and says the branch edits the engine skill or a path it guards, so the engine round was not run. Name the release: the operator inspects the head, runs `cw review engine allow --ticket <T> --head-sha <sha> --reason "<why>" -c <C>`, then `cw dev-queue requeue <T> -c <C>`; a later commit needs a new allow. Sentinel: append `blocking findings posted: review_engine_modified` to `friction_highlights`.

<!-- el: review.fifth-trigger-review-confirm-must-fix-park -->
**Fifth trigger (RFC 0017 I3, #3042): the `review_confirm_must_fix` park.** The same rule, header, `cw post-comment` seam, provenance marker and `cw signal-park` stamp also cover Stage 3's `blocker.reason: "review_confirm_must_fix"` exit, taken when `cw review converge record-round --kind confirm` decides `stop_confirm_must_fix` after a repo review engine pass. Delta vs. the other triggers: the round was never adjudicated, so there are no `ADJUDICATIONS` entries to source from. Write one `### <severity> — <file>` sub-section per `converge status` `stop.identities` entry, with its summary, and take `line_start`/`line_end`/`evidence`/`suggested_fix` from the accepted finding in `.cw/review-convergence/round-<n>-verdict.json` that matches it (severity, file and summary), when one does. A park can carry a never-deferrable `coverage.*`/`acceptance.*` SHOULD_FIX, so this trigger, like `plan_deviation`, is not MUST_FIX-scoped. Name both releases: `cw dev-queue approve <T> -c <C> --override-must-fix --reason "<why>"` then `cw dev-queue requeue <T> -c <C> --stage finalize` to ship past the findings (refused when the park has no MUST_FIX or carries a never-deferrable finding), or `cw dev-queue requeue <T> -c <C> --stage impl --regress` for a real defect. Sentinel: append `blocking findings posted: review_confirm_must_fix` to `friction_highlights`.
<!-- el: review.informational-sub-section -->
**Informational sub-section (#2008).** When N (the Sub-MUST_FIX rejections bullet in the core doc) is above 0 and a blocking-findings comment is being posted, append a `### Mechanically rejected below MUST_FIX (informational)` sub-section under the existing header, after the per-finding sub-sections. It lists the same capped entries as the core bullet (same order, `?` fallback and `rejected_below_must_fix: +<K> more not shown` overflow line), is rendered inside a `<details>` block when N is above 5, and is never a blocking finding. It follows the `Dismissed — session-transient state (#2087)` precedent: informational, under the one header, not a new comment.

---

## Operator-actionable findings comment rule: header, checklist format, and trigger

This is the operator-actionable findings comment rule the core doc's
Checkpoint 3a defers to. It is reached only when bucket 4 landed non-empty —
i.e. `ADJUDICATIONS` carries at least one `outcome: "operator_action"` entry.

<!-- el: review.operator-actionable-findings-comment-rule-checklist -->
**Operator-actionable findings comment rule (#1817).** Post those findings as a tracker comment under the fixed header `## Operator-Actionable Review Findings` — a literal markdown checklist, one line per entry, so the operator can tick items off in place:

```
- [ ] <summary> — <suggested_fix> *(<reviewer_role>)*
```

Source the body from the structured finding data, as the blocking-findings comment rule does. The entry's `rationale` is REQUIRED and must name the concrete action the orchestrator must take — file ticket X, link the ticket discharging criterion Y — so a checklist reader never has to open the transcript. No PR exists yet, so the comment posts to the ticket. Sentinel: append `operator actionable findings posted: review_operator_actionable` to `friction_highlights`, mirroring the `blocking findings posted: <reason>` idiom. **Provenance marker (#2097):** `cw post-comment` appends the `<!-- cw-agent-authored -->` marker itself, per the *Comment provenance rule* in `.claude/commands/auto-dev.md`; do not add it to the body file. **Park marker (#2228):** once this checklist comment has posted successfully (`cw post-comment` exit 0), run `cw signal-park` once. Never run it for a `tool_denied` exit; otherwise ignore failures and continue. See the *Park-comment stamp rule* in `.claude/commands/auto-dev.md`. **Timing note:** the exit itself does not fire until Step 3c. Stamp now, exit later is safe here.

<!-- el: review.its-trigger-is-adjudications-not -->
**Its trigger is `ADJUDICATIONS`, not `blocker.reason`.** The rule fires purely on the presence of an `operator_action` entry, whatever `blocker.reason` the stage exits with. That decouples the racing-exits case: a pass carrying both an operator-actionable finding and a separate NON_DEFERRABLE finding records `plan_deviation` as the exit reason and still posts this comment. Two comments, one exit reason, no precedence ladder. A Checkpoint 3a (4e) decided-constraint contest (#2984) also triggers this rule: a MUST_FIX finding with a non-blank `contests_decision` is stamped `operator_actionable` by `cw review adjudicate` and cannot be an `operator_action` entry, so post it as a checklist line anyway, with the `rationale` quoting the decision it contests and the harm. The operator dismisses it with `cw review settle`, or changes course and requeues. An `evidence_gap` MUST_FIX (#3793) is stamped `operator_actionable` the same way and posted as a checklist line, with the `rationale` naming the check that could not run.

<!-- el: review.posting-through-seam -->
**Posting through the seam (#2810).** The checklist comment goes through `cw post-comment`, per the *Tracker post seam (#2810)* in `.claude/commands/auto-dev.md` (friction prefix `operator actionable findings`, site `review_operator_actionable`): author the checklist lines (not the header, not the marker) via the **Write tool** — see CLAUDE.md's **Agent File Operations** rule — to `.cw/operator-actionable-findings.md`, then run `cw post-comment <ticket> --body-file .cw/operator-actionable-findings.md --header "<the rule's fixed header>" --no-fence --parts split --consume` in the foreground (on Linear add `--emit-only --out-dir .cw/operator-actionable-findings-parts`). The Park marker above stamps only on its exit 0.

---

<!-- el: review.fix-loop-cycle-budget -->
## Fix loop cycle budget: escalation triggers and the cycle-5 hard exit

Reached from Step 3b.5 of the core doc, and only once the fix loop entered
cycle 3, the fix-loop friction report flagged scope growth, or the cap was
exhausted. A loop that converges inside the expected 2 cycles never reaches
here.

**Escalation triggers** (any of these counts as "an escalation event"):
- Cycle 3, 4, or 5 entered (i.e., MUST_FIX persisted past the expected 2)
- Fix-loop diff touches files outside the original Stage 1 approved plan's file list
- Fix-loop diff touches a forbidden area (scope tier Small → Large) or makes the diff `large_diff` (threshold in `auto-dev.md`; advisory only)

The fix-loop agent's friction report MUST flag scope growth explicitly so the main session can decide whether the cycle counts as an escalation event. Do not let the agent silently grow scope.

**Interactive — on each escalation event:** log a one-line notice describing the trigger (e.g. `⚠ Fix loop entered cycle 3 (expected baseline is 2)`). Do NOT block on AskUserQuestion — the user can stop the pipeline between agent dispatches, and the cycle-5 hard gate is the final decision point. A deliberate trade-off against prompt fatigue: interactive cycles 3-4 run with notice-only visibility.

**Headless — on each escalation event:** append a string to `friction_highlights` (e.g. `"fix_loop_cycle_3_entered"`, `"fix_loop_scope_growth: <files>"`) AND set `health.fix_loop_escalated: true` in the structured output. Continue the loop without any AskUserQuestion. (`health.fix_loop_escalated` is distinct from `health.downgrade_applied`, which only the Headless Mode health aggregation rule sets for confidence-driven status downgrades.)

**Hard exit (cycle 5 failed to clear MUST_FIX) — applies in both modes:**
- **Interactive:** AskUserQuestion: "MUST_FIX issues persist after 5 fix cycles: [details]. Continue fixing from worktree (the AI does it), skip ticket, or abort pipeline?"
- **Headless:** EXIT `blocked` with `blocker.reason: "review_blocked"`. The `friction_highlights` field will contain the per-cycle escalation notes from cycles 3–5; the orchestrator sees them in the structured output. Also post the still-unresolved MUST_FIX findings — verbatim — as a tracker comment per the blocking-findings comment rule above (Checkpoint 3a), through `cw post-comment`.

> **Maintenance note:** the cap values (`expected 2`, `hard-cap at 5`) appear in 6 locations: Step 3b.5 in the core doc, this section (multiple), the Checkpoint 3a Headless callout, the gate-collapse table rows for `S3 action list non-empty`, `S3 action list non-empty after 5 fix cycles`, and `S3 fix-loop cycle 3+`, and the `blocker.reason` table description for `review_blocked`. If you tune either value, update all locations atomically.

---

<!-- el: review.pre-exit-invariant -->
## Pre-exit invariant: what to do when the tree is dirty

Reached from the core doc's pre-exit invariant, and only when
`git status --porcelain` printed something. A clean tree is the common path.

You MUST either:
- **Commit and push** the staged changes (if they represent completed work), then emit the sentinel as normal, OR
- **Emit a `blocked` sentinel** using the full sentinel template from Stage 3 Completion in the core doc, with `blocker.reason: "dirty_tree_no_sentinel"`, `scope.tier: "small"` (required by the schema validator even on blocked — `auto_dev_result/schema.py`'s §3.3 validator rejects null at stage3_review), `blocker.details: "staged or unstaged changes exist but could not be committed and pushed before session end — emitting blocked rather than exiting silently with a dirty index and no sentinel"`, and `health.lowest_agent_confidence` set to a non-null value (the same §3.3 validator in `auto_dev_result/schema.py` requires it for stage3_review; omitting it causes schema rejection → `validation_failed` retries rather than `BLOCKED_ON_USER`).

---

## Interactive-only adjudication gates

**Small scope + MUST_FIX → AskUserQuestion (interactive only):**
- Present MUST_FIX findings (with file, line, description, suggested fix)
- Present SHOULD_FIX findings if any
- "MUST_FIX findings block shipping. Fix and re-review, skip fixes and ship
  anyway, skip ticket, or abort?"

**Large scope (any result) → AskUserQuestion (interactive only):**
- Present full consolidated review report
- If MUST_FIX: "Fix these issues and re-review, or abort?"
- If clean or SHOULD_FIX only: "Review complete. Proceed to PR creation?"

Headless never reaches either gate: adjudication is autonomous, per the Headless
callout in the core doc.

---

<!-- el: review.cw-deferred-findings-md-round-stamping -->
## `.cw/deferred-findings.md`: round stamping, legacy files, and hard-error refusal

A round-stamped entry additionally carries `[round <N>, <recorded_at>] ` in front
of its `Rejected` bullet, and trailing `round:` / `recorded_at:` lines inside its
`DEFERRED-REVIEW-FINDINGS` entry. Both are omitted for an unstamped entry, so the
bare shape in the core doc stays exactly what a pre-#1840 file looks like.

The `Rejected` section is omitted when there are no rejections, the
`DEFERRED-REVIEW-FINDINGS` block when there are no deferrals, and the file is not
written at all when every finding was fixed and there is no prior content to
preserve — all three handled by the command, not by you.

<!-- el: review.file-left-over-from-before -->
**A file left over from before #1840** (no round/date stamps anywhere) is read and
merged like any other prior content — it is not an error, and its entries are
never back-filled with a synthetic round. The command hard-errors (exit 1, plain
message) only on content matching *neither* the current nor the pre-#1840 shape —
foreign text, a truncated block, a half-written round/date pair. That is a
refusal to overwrite records it cannot read, not a transient failure: inspect or
the orchestrator inspects or removes the file, then re-runs.

---

## Why the fix loop hands off asynchronously

cw's worktree provisioning is one worktree per `(client, branch)`, keyed on
those two values alone — there is no per-purpose dimension. The fix session's
worktree is therefore *the same path* the review session is sitting in.
`spawn_create_impl` writes a `cw-context.json` into that worktree and refuses to
overwrite one that names a session still live in cw state, with no exemption for
"the live session is my own parent". So a review session calling the dispatch
directly is refused every time, on every cycle, forever — the failure is
structural, not flaky, and no retry or worktree cleanup gets around it.

The fix (#2017 R21) is to move the spawn out of the review session's turn
entirely. The review session's responsibility ends at writing a
`PendingFixDispatch` onto its dev-queue row — durable, outside any worktree —
and exiting. `cw.reconcile.fix_dispatch` reads it on a later tick, from the
orchestrator process, which is resident in no worktree at all; by then the
session named in the hook context has gone terminal and the guard is satisfied
without needing an exemption.

Two consequences worth knowing:

- **The worktree is never removed between review and fix.** Step 3b.1's old
  `git worktree remove --force` + `git branch -D` is gone. `create_worktree`
  now hits its idempotent-reuse branch, which checks the worktree; the
  dispatch and fix-dispatch callers pass `refresh=ReuseRefreshOptions(...)`, which
  best-effort fetches and fast-forwards an unoccupied (no live cw session or
  daemon-roster worker homed on it), clean, strictly-behind branch only (never
  a reset). "The refresh did not move the worktree" means two different things,
  handled oppositely:
  - **Not refreshed — proceed.** A worktree that is dirty, ahead, diverged,
    or behind after a failed fetch is the caller's to use as it is (a failed
    fetch skips the fast-forward entirely instead of moving HEAD to a stale
    tracking ref; a branch simply absent from origin is not a failure).
    `create_worktree` returns the path. The fix-dispatch caller reports each
    refresh failure (failed fetch with git's reason, fast-forward git refused,
    diverged, OS error) as a one-line friction note at the top of the fix
    agent's prompt.
  - **Occupied — abort.** A live cw session or daemon-roster worker homed on the
    worktree, or an occupancy that cannot be read (fail closed), means another
    worker may be operating in it. `create_worktree` RAISES
    `WorktreeOccupiedError` instead of returning the path. The dispatch claim
    path spawns nothing and leaves the row PENDING for a later tick, without
    charging an attempt; the fix dispatch stops entirely, before it fetches,
    probes `origin/<default>` against the worktree or spawns: it raises the
    transient hook-context conflict and is retried on a later tick. Unsaved
    work alone is NOT this case and does not stop either.
- **The row stays RUNNING for the whole handoff, unless the dispatch parks it (see the Fallback section).** `dispatch/claim.py` only
  claims PENDING rows, so nothing re-dispatches the ticket while the fix agent
  works. `fix_dispatch`'s completion phase reverts it to PENDING once the fix
  session goes terminal, and the fresh REVIEW session resumes at
  `s3_fix_loop, cycle_{N+1}` off the `Auto-Dev-Fix-Cycle` trailers.

---

## Fallback — direct execution from the main session's worktree

Reached only if a recorded `pending_fix_dispatch` fails to dispatch across two
observed cycles. The signal is a pair of events per failed attempt —
`stage.errored` with `error_kind: "fix_dispatch_failed"` and
`session.needs_attention` with `paused_status: "fix_dispatch_failed"`, the
latter carrying the underlying error text in `breadcrumbs` — not a session
sentinel: no session is running when an asynchronous dispatch fails, so there is
nothing to carry a `blocker.reason`. Slower than delegation but guaranteed to
work; it is a last resort, not a shortcut past the fix loop.

Two failure classes do not reach this fallback. Each parks the row `BLOCKED_ON_USER` on its first failure and **retains** `pending_fix_dispatch`. When no remote ref can be found whose tip matches the worktree's HEAD, the disposition is `fix_dispatch_ref_unresolved`, with a single `session.needs_attention` (no `stage.errored`, and no repeat per tick): there is nothing further to execute here, because the branch the fix would land on is exactly what could not be located. When merging `<base>` into the branch would conflict, the disposition and `paused_status` are `fix_dispatch_merge_conflict`; its `stage.errored` does not count as an observed cycle, and you do not run the fence below. Recovery for both is `cw dev-queue requeue`, which clears the handoff and re-runs review; for a conflict, first merge `<base>` in the worktree, commit and push.

```bash
# From the main session's worktree
git fetch origin <branch-name>
git fetch origin <base>                              # the probe never fetches: a stale origin/<base> would read up_to_date or clean
FETCH_RC=$?                                          # a failed fetch skips the probe below: a stale origin/<base> must never reach a merge decision
git checkout -B <branch-name> origin/<branch-name>   # -B: idempotent — cw provisions this worktree on <branch-name> (#712), so plain -b would fail "already exists"
# Probe: exit 0: no merge; exit 1 AND JSON state conflict (both) only: git merge origin/<base> --no-edit; exit 3 or any other combination, or PROBE_RC=skipped (the fetch failed): log merge_probe_unavailable, no merge
if [ "$FETCH_RC" -eq 0 ]; then
  PROBE_JSON="$(cw worktree merge-probe --base <base>)"; PROBE_RC=$?; PROBE_STATE="$(printf '%s' "$PROBE_JSON" | jq -r .state 2>/dev/null)"
  echo "PROBE_RC=$PROBE_RC PROBE_STATE=$PROBE_STATE"; printf '%s\n' "$PROBE_JSON"   # read the outcome from this printed line: shell variables do not survive between Bash calls
else
  echo "PROBE_RC=skipped PROBE_STATE=skipped"
  echo "git fetch origin <base> failed (exit $FETCH_RC): probe skipped, no merge"
fi
```

Apply edits via Read/Edit/Write tools, then run each quality gate as its own gate job (auto-dev.md Worker Execution Discipline rule 8). Do not run the commit or push until those jobs finish.

```bash
git add -- <changed files>
git commit -m "..."
```

Run the push separately as a gate job: `python3 <GATE_JOB> run --name push --command 'git push origin HEAD:refs/heads/<branch-name>'`. Resolve `<GATE_JOB>` with the resolver fence in the core doc's Step 3b and substitute its printed path literally. Run the final fence only after the push job prints `CW_GATE_JOB_DONE` with `exit=0`.

```bash
# From the main session's worktree, after the push job reports DONE with exit=0
git fetch origin <branch-name>
test "$(git rev-parse origin/<branch-name>)" = "$(git rev-parse HEAD)"  # verify the push landed
git checkout <original-branch>   # restore main session state
```

Run every gate and the push with a Bash tool `timeout` of at least 200000, and read the `CW_GATE_JOB_DONE` line only. A gate or push that is not run parks `gate_not_run` as the core doc's Step 3b fix gate does. The first fence fetches before probing: the probe never fetches, and a stale `origin/<base>` makes it wrongly report `up_to_date` or `clean`. If the fetch fails, do NOT probe: the fence enforces this itself and prints `PROBE_RC=skipped PROBE_STATE=skipped`; log `merge_probe_unavailable` in friction and make no merge.

The Pre-exit invariant in the core doc still applies after this path runs.

<!-- el: review.clean-mode-convergence-ledger-rounds-and -->
## Clean-mode convergence: ledger, rounds, and stop conditions

Reached from the Step 3a head of the core doc, and only when `cw review converge config` reports `clean` (a client configured `review.convergence: clean` in `clients.yaml`). A blocking-mode run never reads this section. Clean mode replaces "stop after N fix cycles" with "stop when a review round returns no new accepted findings", then confirms that with one independent round.

**What is clean.** A round is clean when, after settled-suppression, it has zero NEW accepted findings. A finding is new-accepted when its adjudicated outcome is `fix` or `operator_action` and its identity (severity, file, whitespace-normalized summary) is not already settled. A new `reject` or `defer` is settled, is recorded and shown, and does not count. NIT, PRINCIPLE and DEBT never count. A re-review is full or delta, per the core doc; the sparse-feedback skip never fires in clean mode.

<!-- el: review.ledger -->
**The ledger.** Round state lives in `<worktree>/.cw/review-convergence.json` (plus `.cw/review-convergence/round-<n>-verdict.json`), not in session memory, because the fix loop hands off across sessions. It is keyed by `(ticket_id, fork_point)`, and `converge init` reconciles it on every session start: a new fork point resets it, a requeue on the same tip reopens it, and `init` refreshes `max_cycles` from the current config. The fork point is only that identity key: the ledger's `diff_base`, pinned by `cw review converge diff-base` as the merge-base with the default branch, is the one diff base for loop rounds, `cw review consolidate --base` and `cw review confirm`. `converge status` reports `next_action` (`loop_round`, `confirm`, `fix`, `done`, `stopped`); a resumed session obeys it rather than assuming where it left off. A pending `fix` stays `fix` while HEAD moved only by merges of `<base>`, hand-resolved ones included.

**Settled memory.** Findings the adjudication rejected or deferred, and findings an operator settled with `cw review converge operator-settle`, are suppressed on a re-raise: they count toward neither oscillation nor the new-accepted total. An operator-origin settle records the actor, the reason and the sha, is refused inside a headless worker, and can only name an identity the ledger already recorded (a mis-copied anchor exits 1 with the nearest recorded identity and the `stop.settle_payload` to copy). A voided finding reaches the loop through `check-voided`, which runs before `converge suppress`.

**Confirm round.** After a clean loop round, `record-round` answers `confirm_required` and one independent full round runs through `cw review confirm` (default backend `codex`). `review.confirm_backend: none` is the only opt-out, and the sentinel records the choice. Start the round through `cw review converge confirm-job full` and poll it in bounded foreground calls by its durable job ID. The detached confirmation has no deadline (ADR-0014); a stall is a queue-peek signal. A confirm diff over the codex prompt limit is split into per-directory shards (roles x shards sequential calls); a sharded round makes `converge finalize` return a `confirm_round_sharded:` line in `friction_lines`, which the worker appends to `friction_highlights`. The full branch table is in the core doc's "Clean-mode confirm round and exits"; in brief:

| Exit | Disposition |
|---|---|
| 0 | a verdict, never a clean signal by itself; `result_blocker_reason` decides what is recorded |
| 3 | backend down: `confirm_backend_unavailable`, uncharged; the fourth same-cause failure at one sha escalates to `agent_block` |
| 4 | content-level failure on a healthy backend: `agent_block` naming the cause (`partial`, `reviewers_failed`, `worktree_mutated`, `discarded_findings`, `input_too_large`, `file_too_large`) |
| 2 | usage error: fix and re-run once; never an outage |
| 75 | The job is pending. Poll by job ID until terminal. |
| other | `agent_block` with `confirm_invocation_error` |

The engine is the choke point for unread findings: `record-round` refuses to record any round as clean while the verdict carries a mechanically rejected MUST_FIX, a reviewer failure that discarded MUST_FIX or SHOULD_FIX findings (`unread_findings:`), or a role that failed entirely (`failed_role:`). Those refusals exit `agent_block` with nothing recorded.

**Stop priority and the no-progress window.** A stop is evaluated when a round is recorded. Oscillation (a finding fixed, then back) stops immediately. No-progress stops when the last three rounds of the current window are all non-clean and the new-accepted count failed to fall in two consecutive comparisons, and the smallest of those counts is above 1 (`STALL_NOISE_FLOOR`); the window starts at the later of the epoch start and the last release. A tail of one new finding a round (such as 14, 6, 5, 1, 1, 3) is a loop still fixing small items, not a stall; `max_cycles` and oscillation bound it. `max_cycles` counts fix cycles dispatched in the current epoch and is a backstop, not the goal. `operator_action` stops when an accepted finding needs an act outside the diff. A long review stage with a falling new-finding count is healthy.

<!-- el: review.stale-ledgers-and-final-tip -->
**Stale ledgers and the final tip.** A ledger whose fork point differs, or whose last round sha is not an ancestor of HEAD, is discarded and the review restarts at round 1 (every failure direction costs an extra review, never a skipped one). The tip check is strict in clean mode: any non-merge commit after the last clean round forces another full round, and so does a merge of `origin/<default>` that git itself would not write (a conflict resolution or a hand edit: `git merge-tree --write-tree` of its parents does not reproduce its tree). A textually clean merge never does, whatever files it touches and whatever the loop backend (#2979; `review.default_merge_tolerance: false` makes every merge force one), and `verify-tip` and `finalize` fetch the origin branch themselves before they read it. `converge init` and `converge status` apply the same rule (#2861): a converged ledger whose HEAD moved past the last clean round by clean default-branch merges only stays converged (`default_merge_tolerated: true`, `next_action: done`), and any other move reopens it. A rejected move adds a `detail` naming the first offending commit and the reason (`not_textually_clean <sha7>`, `non_merge_commit <sha7>`, ...). A conflict-resolution merge is reviewed over the resolution alone by `cw review converge confirm-job delta` when `verify-tip` reports `delta_confirm_eligible: true` (finalize Step 4.0b, #2980), and gets a normal full review round whenever that round is refused or does not come back clean. The Step 4.0 approval fence and `verify-tip` answer different questions (approved-sha ancestry versus a merge git would write), so the fence can pass a tip `verify-tip` parks. A merge of `origin/<default>` moves `diff_base` but not `fork_point`, so it causes no reset: a round the tip rule forces re-pins with `converge diff-base` before it diffs. A ledger written before #2800 has no `diff_base`; the next `converge diff-base` call back-fills it, and so does `cw review confirm` itself. `head_not_origin_tip` is a push-state defect and is never cured by a review round. Nor is `tip_check_fetch_failed` (#2910), the reason for a fetch of origin that was refused or could not run: there is no demote, and the finalize re-run follows the same instructions.

**Resume across sessions.** A session resumed after a fix cycle, a confirm park or a stop re-runs the Step 3a head: `init`, then `status`, then the matching branch. A same-tip requeue never replays a persisted verdict; a release re-reviews at the same tip.

**Stop-release table.** Each stop exits with the reason in the second column and is released as shown. The `cw dev-queue` commands are run by the orchestrator, and raising `review.max_cycles` is an operator-only `clients.yaml` edit.

| Stop | Exit reason | Released by | Without a release |
|---|---|---|---|
| `max_cycles` | `review_blocked` | operator raises `review.max_cycles`, then `cw dev-queue requeue <T> -c <C>` | terminal: re-emitted until a commit lands |
| `operator_action` | `review_operator_actionable` | orchestrator runs the checklist, then `cw dev-queue requeue <T> -c <C>` | not applicable (the requeue is the signal) |
| `oscillation` | `review_not_converging` | `cw review converge operator-settle` for every recurring finding, then `cw dev-queue requeue <T> -c <C>`; or a commit | terminal while any recurring finding is unsettled |
| `no_progress` | `review_not_converging` | a commit (`cw dev-queue requeue <T> -c <C> --stage impl --regress`) | terminal, no other release |
| `confirm_must_fix` | `review_confirm_must_fix` | `cw dev-queue approve <T> -c <C> --override-must-fix --reason "<why>"` (converges the ledger), then `cw dev-queue requeue <T> -c <C> --stage finalize`; or, for a real defect or a never-deferrable finding, `cw dev-queue requeue <T> -c <C> --stage impl --regress` | terminal: `operator-settle` and a same-tip requeue never release it |

Only a commit releases `no_progress`: a same-tip requeue re-emits the stop (`convergence_stop_reemitted: no_progress`).
