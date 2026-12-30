# Session Disposition Contract

How to read a `cw` session's outcome correctly. Read the recorded result first
(§1). The four gotchas in §2 apply when no result was recorded and you have to
read the transcript yourself. Each one has caused a wrong disposition before.

---

## 1. Authoritative source of truth

`session.last_result` is the authoritative outcome. A worker's result is
validated before it is written there, and cw's own consumers read that field
([ARCHITECTURE.md §5](../ARCHITECTURE.md#5-result-publishing--events)). Read it
with either command:

```bash
cw session result <session>
cw dev-queue wait <TICKET-ID> -c <client> --timeout 30
```

Do not rely on:

- Queue task status. It can lag the recorded result until a dispatch tick routes it.
- Daemon roster presence. It cannot distinguish finished from stalled.

**When no result is recorded**, the terminal `AUTO_DEV_RESULT` sentinel in the
session transcript is the salvage source. The rest of this section and §2 are
about reading it. Read it via `_parse_sentinel_from_transcript`
(`src/cw/cli/_sentinels.py`), which uses `extract_block` + `parse_stdout`
from `cw.auto_dev_result`. Never apply a raw-text regex to the transcript
file.

Transcript location is resolved by `_locate_session_transcript(session)` in
`src/cw/reconcile/_shared/_transcripts.py` (surface_ref-prefix glob, #541):

1. If `session.claude_session_id` is set: `<project_dir>/<csid>.jsonl` directly.
2. Else if `session.surface_ref` is set: newest `<project_dir>/<surface_ref>*.jsonl`
   with `mtime > session.started_at`.
3. Otherwise: None.

Do NOT fall back to an unscoped `*.jsonl` glob — that silently reads a
different session's transcript in a reused worktree.

---

## 2. The four gotchas

These apply when no result is recorded (transcript salvage).

### Gotcha 1 — Fixture/example blocks ≠ the terminal emit

A worker's transcript can contain `<<<AUTO_DEV_RESULT … >>>` blocks it wrote
as test fixtures or copied from `auto-dev.md` for sentinel-related tickets.
A naive "first match" false-terminates.

**Rule:** take the **last** block that parses to a real terminal `AutoDevResult`,
and only trust it after the worker has left the daemon roster.

`_parse_sentinel_from_transcript` now implements exactly this: it walks every
sentinel-bearing transcript block in order and keeps the **last** real result.
The last real sentinel block wins inside a single transcript block as well as
across blocks (`parse_last_block_per_chunk`, #2515), so a block that quotes an
earlier result no longer collapses to `multiple_result_blocks`. Unresolved
placeholder blocks and the illustrative example sentinel from the skill prompt
(`is_documented_example`, #591) are skipped before `parse_stdout`, so a worker
quoting the docs never false-terminates. Blocks naming a different ticket than
the session's own are skipped too: reconcile passes the session's ticket id, and
the cli scan reads it from `cw-context.json` (failing closed with no sentinel
when none is available). Other fixture blocks a worker writes can still parse —
the last-wins rule plus the roster check is what protects against those.

### Gotcha 2 — Sentinels are JSON-escaped in the transcript

Claude stores session transcripts as JSONL. Each line is a JSON object; the
`assistant` event's `message.content[].text` field holds the model output as
a JSON string, so the sentinel's quotes and newlines are `\"` and `\n` in the
raw file. A regex over the raw bytes misses sentinels that are valid only
after decoding.

**Rule:** `json.loads` each transcript line, extract the `text` field, then
parse the decoded text for sentinel blocks (never the raw line).
`_parse_sentinel_from_transcript`
does this via `_iter_sentinel_text_blocks` (`cw._util`), which scans both
assistant text blocks AND `tool_result` blocks — a worker may emit the
sentinel via `cat <<EOF`, landing it in Bash stdout rather than assistant
text (#731). Never regex the raw JSONL.

### Gotcha 3 — `claude_session_id` is often None on first lookup

`session.claude_session_id` is populated by the backfill inside `reconcile()`,
which fires only after the first reconcile tick. Before that tick, the field
is None.

**Rule:** locate the transcript via `_locate_session_transcript(session)`
(`src/cw/reconcile/_shared/_transcripts.py`) — it handles `claude_session_id=None` via the
surface_ref-prefix glob (§1). Note that `_parse_sentinel_from_transcript`
takes `(cwd, claude_session_id)` and returns None when the csid is None — so
for a csid-less session, resolve the path first (or derive the csid from the
transcript filename via `_csid_from_transcript`), then parse.

### Gotcha 4 — A `cycleN-review-verdict.json` diagnostics snapshot is not automatically the session's final disposition

A codex fix loop persists one full `ReviewVerdict` snapshot **per cycle** under
the session's diagnostics bundle dir (`cycle0-review-verdict.json`,
`cycle1-...`, …, #1739). Only one of them is the verdict the returned
`Blocker.details` was actually rendered from. Opening `cycle0-...json` "by
habit" reads a file whose `rejected_must_fix` may legitimately be empty while
the reported blocker cites a MUST_FIX that a *later* cycle's re-review
mechanically rejected (#1729) — the two disagree, and neither the filename nor
the numbering says which one is authoritative. The highest-numbered file is not
a safe substitute either: a fix-invocation failure or scope violation parks
before that cycle's re-review ever persists a snapshot.

**Rule:** read `is_terminal_snapshot` (#1763). Exactly one snapshot per session
carries `true`; every superseded intermediate carries `false`. Cross-check
against the `friction_highlights` pointer, which now names the specific file
(`cycle-1 MUST_FIX findings snapshot persisted (cycle1-review-verdict.json)
[diagnostics: …]`) rather than just the bundle directory.

Two paths deliberately leave every snapshot `false`, and both are correct:

- **Unparseable re-review** (`codex_review_unparseable`): the park's details
  come from the reviewer-failure formatter, not from any persisted verdict.
- **Cycle-0 mechanical rejection** (`codex_must_fix_mechanically_rejected`
  before any fix cycle): the fix loop never engages, so no snapshot is written
  at all.

In both cases the sentinel — not a snapshot — remains the source of truth (§1).

**Caveat — the field defaults `true`.** `is_terminal_snapshot` defaults to
`true` on `ReviewVerdict` (fail-toward-trust), so any snapshot written before
#1763 shipped, or by any future caller that doesn't know to stamp it `false`,
will read as terminal/authoritative regardless of whether it actually is. Only
the codex fix loop's per-cycle persist explicitly stamps `false` at write time.
A `cycleN-review-verdict.json` from a session that predates this field carries
no reliable signal either way — cross-check the sentinel (§1) rather than
trusting `is_terminal_snapshot=true` on an old file at face value.

---

## 3. Sentinel status → operator action

"Operator" here is the orchestrator session by default (ADR-0020); a human is
escalated to only for a genuine product/scope fork or a gate they opted into (`signoff: operator`, a finalize force-hold, `scope_hint: large`).

| Status | Action |
|---|---|
| `shipped` | Done. PR live, with auto-merge armed only where the repository permits it. |
| `stage_complete` | No action — one pipeline stage (HARDEN/PLAN/IMPL/REVIEW) finished cleanly; dispatch auto-advances to the next stage. Not a terminal outcome. |
| `no_op` | Done. Ticket already satisfied; the orchestrator closes it as completed, citing the merged PR/commit that satisfies it. |
| `ambiguities_pending_resolution` | The orchestrator answers the ambiguities from the ticket's sources of truth (a genuine product/scope fork goes to the human) and records the answers with `cw dev-queue resolve <T> -c <C> --file <decisions.md>`, which requeues the row itself. An answer on the ticket settles nothing. |
| `premises_pending_verification` | The orchestrator verifies the flagged premises and records the results with `cw dev-queue resolve <T> -c <C> --file <decisions.md>`, which requeues the row itself. A result on the ticket settles nothing. |
| `plan_pending_approval` | Usually released automatically by the `auto_adopt_clean_plan` gate recipe (on by default) unless it touches a forbidden area or carries `scope_hint: large`. If it stays parked: parks only for **large** (or unresolved) scope tier — small-tier plans advance unattended. For a forbidden-area or recipes-disabled park, the orchestrator reads the plan comment, then runs `cw dev-queue approve` (records `plan_approved_at` and the approved draft's fingerprint on the row — tracker-neutral; it also prints an audit-only `<!-- auto-dev-plan-approved: <sha> -->` comment for the orchestrator to post with its tracker's own tool; nothing reads it back as approval evidence). Advances to impl only once quality-reviewed, else re-queues at plan stage (#968). A `scope_hint: large` park is the operator's own opted-in human gate: the orchestrator notifies the human and does not approve it. |
| `review_pending_approval` | Usually released automatically by the `auto_approve_clean_review` gate recipe (on by default) unless health is degraded, a forbidden area is touched, or it carries `scope_hint: large`. If it stays parked: parks only for large (or unresolved) tier, except the finalize park (`stage_reached: "stage4a_merge_gate"`), which parks at any tier: a finalize Step 4.0b stale-tip park carries the ticket's real tier and is released with `cw dev-queue requeue --stage review`, which an agent may run unless the row carries `scope_hint: large` (#2911). On a lane without a review stage `cw dev-queue show` names the release that lane accepts (#2779). For a degraded-health or forbidden-area park, the orchestrator reviews the pushed branch diff, runs gates, then runs `cw dev-queue approve` (advances to FINALIZE, which ships) — or ships directly (opens the PR, then arms or merges it under this rule). Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. A `scope_hint: large` park is the operator's own opted-in human gate: the orchestrator notifies the human and neither approves nor ships it. With signoff configured (a gate the human opted into), `approve` re-routes to `AWAITING_OPERATOR_SIGNOFF`; approve again to clear. |
| `merge_pending` | PR created, CI/merge gate not yet cleared (#899). Not a failure — monitor the PR (`pr_url` is preserved on the task); do not re-dispatch. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. |
| `merge_gate_blocked` | Prior pipeline PR still open; the orchestrator merges or closes it, then re-dispatches. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. A client with `merge_gate_enabled: false` (#2851, set by the operator in `clients.yaml`) never produces this status: its sentinel instead carries `merge gate disabled by client config` in `friction_highlights`, and a conflicting sibling PR then needs a manual rebase by whichever merges second. |
| `scope_exceeded` | Scope rejection; the orchestrator relaxes the constraint, or closes the ticket only when its acceptance criteria are verified satisfied (cite the merged PR/commit in the close comment) or it is verified duplicate/obsolete (cite the superseding ticket). |
| `forbidden_area` | Forbidden-area rejection; the orchestrator updates constraints or reroutes. |
| `blocked` | Triage `blocker.reason`, `blocker.retry_eligible`, `blocker.recovery_hint`. At FINALIZE, `blocker.reason: "agent_block"` auto-regresses the ticket to IMPL for self-heal (up to 2 times, #770). A codex PLAN block (#3060) carries `stage_reached: "stage1_plan"` and `next_actions: ["user_resolve_codex_plan_failure"]`; its own reasons are `codex_plan_artifact_missing` (no plan to write), `plan_draft_unwritable` (the turn could not write its draft or questions file, #4601), `codex_plan_gate_failed` (a gate-set-B check, named in `details`), `plan_review_unconverged` (an open blocking finding after the third revision, #4254) and `plan_review_deadlock` (an unchanged section or a held dispute, #4254; both not retry-eligible; a claude-native PLAN run reports both too, from `cw dev-queue plan-ledger record`), and it otherwise reuses `plan_unreviewable`, `plan_unsound`, `plan_missing_context`, `tracker_mcp_unavailable_pre_dispatch`, `codex_error`, `no_result_emitted` and `validation_failed`. Only `codex_model_capacity` and `codex_usage_limit` are retry-eligible; dispatch requeues a `codex_usage_limit` block at its own stage behind the host-wide codex hold (#4171, see `docs/dispatch-runbook.md`). A codex IMPL block (#3061) carries `stage_reached: "stage2_impl"` and `next_actions: ["user_resolve_codex_impl_failure"]`; it reuses `impl_failed` (`details` name `merge_in_progress`, `resume_turn_made_no_change`, `review_feedback_stale`, `repair_turn_made_no_change`, the failing gate, or `Step 2.5 gate 4 failed:` for a ruff, mypy or `tests.prepare` failure, #3531), `plan_missing`, `plan_scope_drift`, `impl_not_pushed`, `codex_fix_scope_drift`, `codex_fix_dirty_start`, `codex_fix_hook_failed` and `empty_diff_blocked`/`empty_diff_no_commits`, and a refused turn's edits are pinned under `refs/cw/refused-cycles/<ticket>/cycle-0-<reason>-<stamp>` with the tree reset. A codex FINALIZE block (#3062) carries `next_actions: ["user_resolve_codex_finalize_failure"]` at `stage4a_merge_gate`, `stage4b_pr_create` or `stage5_post_create`; its own reasons are `pr_already_terminal`, `merge_conflict_post_push` and `scope_tier_unresolvable`, and it otherwise reuses `agent_block`, `external_state_block`, `impl_not_pushed`, `push_auth_failed`, `automerge_not_armed`, `operator_unavailable`, `codex_must_fix_findings` and `review_debt_unfiled`. Fix the cause in `details`, then `cw dev-queue requeue <T> -c <C>`. |
| `stale_dispatch` | This ticket already has an open, unmerged PR from an earlier dispatch — the session found it and refused rather than duplicating work already in review (#1862). `blocker.details` names the PR. The orchestrator lands or closes that PR, then runs `cw dev-queue requeue <T> -c <client>`. Do **not** re-dispatch first: it will just get the same refusal. |

Since #1927 the `stale_dispatch` park carries its own PR-state source, so the
explicit `requeue` above is only the *default*-policy instruction. Each tick,
`cw` registers the blocking PR named in `blocker.details` as a watched PR and
hydrates it alongside every other tracked PR. Once that PR is observed
`MERGED`, the park is re-validated exactly like the other stale-gate variants
(ADR-0006): under `reap_policy: signal_only` (the default) the row stamps
`stale_gate_detected_at` and emits `SESSION_REAP_PROPOSED` but stays
`BLOCKED_ON_USER` — the orchestrator runs the `requeue`; under `reap_policy: auto` for
that lane the row self-releases to `PENDING` and re-dispatches with no
operator action. Closing (rather than merging) the blocking PR is not
observed as a clearing event — that case still needs the explicit `requeue`.

`stale_dispatch_gate` is not a sentinel status but appears in the same
disposition field: it is the *code-side* twin of `stale_dispatch`, stamped
when `cw`'s pre-dispatch open-PR gate refused to spawn a session at all
(`blocked_reason: "pr_already_open_pre_dispatch"`, no session id, empty
breadcrumbs). Same operator action — the difference is only whether an agent
ever ran. See [`docs/headless-contract.md`](headless-contract.md)'s
"The `stale_dispatch_gate` Disposition" section.

`adopted_head_drift` and `adopt_pr_state_unknown` are not sentinel statuses
either: they park an RFC 0016 adopted PR (#2943) before any session runs (no
session id, empty breadcrumbs). `adopted_head_drift` means the PR's origin
head moved off the pinned head outside a cw session; release it only with
`cw dev-queue requeue <T> -c <C> --repin-adopted-head`, after reviewing the
commit range its `session.needs_attention` event names.
`adopt_pr_state_unknown` means GitHub was still computing mergeability at
intake; a plain `cw dev-queue requeue <T> -c <C>` re-reads the PR and releases
it once green, re-pinning to the fresh head and printing whether that head
descends from the old pin (`history rewritten` when it does not; the
`adoption_pin` event with `source: requeue-recheck` records the same answer).
A re-read that finds the PR now not green refuses and names `cw dev-queue
remove <T> -c <C>` then `cw dev-queue add <T> --adopt-pr <N> -c <C>`.
`adopt_pr_not_green` is no longer stamped (#2944): a CONFLICTING or red PR now
enters at impl with synthesized repair feedback instead of parking. A legacy
row a v1.87.0 queue still holds is released by the same re-reading requeue.
These parks only occur on a row that never ran a session, so a rewritten head
invalidates no review. See
[`docs/headless-contract.md`](headless-contract.md)'s "The Adoption
Dispositions" section and the runbook's "Adopt an open human PR" pattern.

`review_capability_unmet` (#3790) is not a sentinel status either: dispatch
refused to claim a PENDING REVIEW row whose lane runner lacks a runtime
capability the client's `review.engine` requires. The park is pre-claim and
uncharged (no attempt or unproductive attempt is spent; the stage stays
REVIEW), and no session ran, so there is no sentinel and no bound session.
Its `blocked_reason` is `review_capability_unmet_pre_dispatch`.

`worktree_setup_failed` (#4445) is not a sentinel status either: a command in
the client's `worktree_setup` failed or could not run after dispatch provisioned
the worktree, so no worker started. There is no sentinel, no bound session and no
`blocked_reason`, and no unproductive attempt is charged. The
`session.needs_attention` breadcrumbs name the command, its exit code and the
log, `.cw/worktree-setup.log` in the ticket's worktree. Fix the command or the
environment, then `cw dev-queue requeue <T> -c <C>`.

`plan_copy_write_failed` (#4600) is not a sentinel status either: cw could not
write its copy of a readable `.cw/plan.md`, so it held the row at PLAN instead of
advancing it. A bound session's own sentinel still reads as a finished plan. No
unproductive attempt is charged. `blocked_reason` names the path and the error.
Fix the cw state directory, then `cw dev-queue requeue <T> -c <C>`.

`plan_missing` can also be stamped with no session (#4600): an IMPL row's
`.cw/plan.md` was gone and cw's copy failed the check named in `blocked_reason`
(`plan_missing: <check>`). Run planning again with
`cw dev-queue requeue <T> -c <C> --stage plan --regress`.

`review_approval_gate` is not a sentinel status either: dispatch refused to
claim a PENDING FINALIZE row whose tier is `large` on the row because the
review approval recorded on it is missing, stale or unreadable for the branch
head, using the same predicate as finalize Step 4.0 (`cw review
check-approval`). No session ran, so there is no sentinel and no bound session.
The row is BLOCKED_ON_USER with `blocked_reason:
review_approval_missing_pre_dispatch`. Release it with `cw dev-queue requeue
<T> -c <C> --stage review` (a plain finalize requeue re-parks); fix any
environment fault named in the `session.needs_attention` `details` first. A git
timeout or error never parks: the claim is deferred and the row stays PENDING,
and only five consecutive deferred ticks park it. A lane whose pipeline has no
`review` stage is not gated: `requeue --stage review` is refused there and the
sessionless park gives `approve` nothing to act on, so Step 4.0 in the worker
parks that row (`review_pending_approval`) and the review-less `approve`
release applies (#2779).

`validation_failed` is not a sentinel status but appears in the same
disposition field when the emitted sentinel is malformed: the queue
auto-requeues the ticket to PENDING until the attempt cap. Use
`cw result validate` to inspect the raw payload if it recurs.

A ticket parked in queue status `AWAITING_OPERATOR_SIGNOFF` (RFC 0007
Phase 3) is not a sentinel outcome either — it is the operator ship gate at
REVIEW→FINALIZE, a gate the human explicitly opted into (`signoff: operator`,
ADR-0020), so clearing it stays theirs; clear it with `cw dev-queue approve` (`cw dev-queue wait`
exits 4 for it, as for every human-kept gate).

For the full status-enum semantics and `blocker` shape, see
[`docs/headless-contract.md §4`](headless-contract.md).

---

## 4. Attempts and status transitions are mechanics, not outcomes

A dev-queue task's `attempts` counter and its `running` ↔ `pending`
transitions are **pipeline mechanics, not health signals**. Reading them as
churn is a recurring false alarm — it cost a manual transcript investigation on
2026-06-21 (#817).

- **`attempts` increments on every stage transition.** auto-dev runs as staged
  sessions (plan → impl → review → ship); each stage completes by emitting an
  `AUTO_DEV_RESULT` sentinel (§1), after which the dispatcher bumps `attempts`
  and re-spawns for the next stage. So `att=4` can mean "advanced through four
  healthy stages," not "retried four times."
- **`running → pending` is the between-stage requeue.** A pure-plan session
  leaves no impl commits; the orchestrator reverts the task to `pending` and the
  next tick respawns it into the impl stage. This is correct, not a stall.

**The discriminator is the sentinel, not the counter.** An attempt bump is a
*healthy advance* if the just-ended session emitted a terminal `AUTO_DEV_RESULT`
(§1). It is *churn* only when sessions die **without** a sentinel **and** leave
**no new worktree commits and** die fast — i.e. sustained no-progress, not a
single bump. Three conditions, all required: no-sentinel + no-artifact +
fast-death.

**Use `cw queue peek` for the in-flight verdict**, not raw `cw dev-queue
tasks`. Peek resolves the transcript, parses the last sentinel into
`stage`/`status`, and emits a WAIT / PEEK / STOP recommendation via the
peek-stop ladder (see the `cw-queue-peek` skill). `att ≥ 3` and
long-stall-without-PR are already encoded there — don't re-derive them by hand.

**Transcript resolution** (#817). Peek resolves the transcript via the
session's `worktree_path` (loaded from `CW_STATE`, not the task row — dispatch
writes `worktree_path` to the Session but not to the TicketTask). This works
for any `feature_branch_prefix`: dispatch workers whose project dirs are named
after the worktree path (e.g. `…-dev-817`) are found by
`claude_project_dir(worktree_path)`, not by the old `auto-dev-{ticket_id}`
substring match that only matched `auto-dev-` prefix clients. Within the
project dir, resolution tries (1) exact `claude_session_id` match, (2)
`surface_ref`-prefix glob with mtime-after-`started_at` stale guard, (3)
newest `*.jsonl` as a degraded fallback when ids are not yet backfilled.

**Known ID-less sessions get no fallback** (#2417). When the task's Session row
exists in `CW_STATE` and both `claude_session_id` and `surface_ref` are null,
peek skips step (3), the legacy ticket-name heuristic, and the newest-`*.jsonl`
idle scan. In a reused worktree those would hand the current session an
earlier stage's transcript and its `stage_complete` sentinel. The row is blind
instead: `PEEK-BLIND`, null `stage`/`status`/`age`/`idle`, null
`jsonl_idle_min`, and reason `blind — never started`, or `blind — no Claude
transcript (local process handle present)` when the Session carries a
`local_liveness` handle (a local process such as codex may be running). Exact
`claude_session_id` and `surface_ref` matches, the OpenCode log, and the case
of no matching Session row are unchanged.

**Degraded-signal fallback.** When no worktree path is available for the
session and the heuristic name search also fails, peek returns null
`stage`/`status`/`age`/`idle` and `PEEK-BLIND` ("no resolvable transcript;
none found"). That is a **blind** signal, not a stall. If the orchestrator
encounters it, it scans the worktree's claude project dir directly: the newest
`*.jsonl`, whether its line count is still growing (liveness), and its last
parseable `AUTO_DEV_RESULT` (progress).

---

## 5. The orphan condition

A session that emits a terminal sentinel (`shipped` / `no_op`) but is reaped
as idle *before* `reconcile()` consumes the sentinel can leave its dev-queue
task reverted to **PENDING** — a phantom task for finished work. A subsequent
dispatch tick will re-spawn it.

This is now a residual case, not the common path: reconcile's salvage logic
reads the transcript sentinel before dispositioning a phantom/stalled
session — an emitted terminal status is honored (`SALVAGE_TERMINAL_STATUSES`,
#372/#431) and an emitted `stage_complete` is routed through the
stage-advance path (#716) rather than reverted as a crash. And under the
default `reap_policy: signal_only` (ADR-0006), detection parks the task
`BLOCKED_ON_USER` with a reap proposal instead of destructively reverting —
the PENDING revert requires `reap_policy: auto` (or `cw doctor --reap`) plus
an unlocatable/unparseable transcript.

**Verify true state:**

1. Read the recorded result, or the transcript sentinel when none is recorded
   (§1 above).
2. Check the PR or issue for completion evidence.
3. If the work is already done, the orchestrator cleans up:
   ```bash
   cw dev-queue remove <TICKET-ID> --client <client> --all
   ```

**Observability:** reconcile emits `queue.session_reaped` on the queue-events
bus (`cw event tail`) whenever it disposes of a session. The `reason` field
uses the `ReapReason` taxonomy; see the "queue.session_reaped Bus Event"
section of [`docs/headless-contract.md`](headless-contract.md) for the full
`ReapReason` table.

> **ADR-0014 note:** since the process-kill-timeout removal, only
> evidence-driven dispositions exist — roster-absence phantoms, recorded
> terminal results, dead local PIDs, and explicit operator commands. The
> idle watchdog, wall-clock budgets, confirm-before-reap counter, and
> liveness veto described in older revisions of this document are gone; a
> quiet-but-live worker now surfaces via the liveness distress signal
> (`session.needs_attention` with `paused_status=session_unresponsive`)
> and is never dispositioned automatically. The Stop-hook abandoned-exit
> park (#2135, §6c) joins that evidence-driven set: it fires on the park
> marker the worker itself recorded, never on elapsed time, and mutates only
> the dev-queue row.

If you need to force reconcile to re-examine state:

```bash
cw doctor --reap
```

### 5a. Branch-absence anomaly on `SESSION_TIMED_OUT` (#808) — historical

> **Historical (ADR-0014):** `SESSION_TIMED_OUT` is no longer produced —
> nothing times sessions out. This section is kept for reading *old* event
> logs and legacy `TIMED_OUT` rows in persisted state.

When a session timed out with no sentinel and no merged PR, the reaper checked
whether the feature branch still exists on origin and annotates the
`SESSION_TIMED_OUT` event with a `branch_state` field:

- `"absent_no_merged_pr"` — **anomaly**: no merged PR and the branch is gone.
  This means the worker died before pushing (or the branch was force-deleted).
  It is categorically different from a slow timeout: the worker left no
  artifacts. Investigation is warranted; do not let it churn silently through
  retries without understanding why the push never happened.
- *(key omitted)* — every other case: branch still on origin, branch check
  unavailable, or check did not run (fail-open).

**Critical invariant:** `"absent_no_merged_pr"` **never** routes a session to
COMPLETED. The session still times out and the task reverts to PENDING. Signal
#1 (`pr_is_merged_for_ticket`, §5 cross-ref) is the only safe completion
signal; branch-absence alone is not (#808 security finding). See also
[`docs/dispatch-runbook.md`](dispatch-runbook.md) for the operator breadcrumb.

---

## 6. The disposition-never-null invariant (#976)

Every operator-facing `BLOCKED_ON_USER` park carries a non-null
`TicketTask.disposition`. Before #976, three reconcile park/reroute paths
left `disposition=None` on the parked row: the idle watchdog's
silently-idle park (`idle.py`), and the SIGNAL_ONLY reroute-to-BLOCKED_ON_USER
path shared by the stalled/idle/phantom sweeps (via `_apply_queue_mutations`
in `reconcile/_shared/_routing.py`). A handful of other sites (`salvage.py`'s
LOW-path flag, `tasks.py`'s terminal-sibling park, and two config-error
fallbacks in `dispatch.py`'s `_stage_advance_unchecked`) had the same bare
`transition_task_status(task, QueueItemStatus.BLOCKED_ON_USER)` gap.

Every one of these now passes an explicit `disposition=` kwarg, drawn from
the existing `ReapReason` enum (`cw.models`) or the private reason constants
in `cw.reconcile._shared` (`_SILENTLY_IDLE_REASON`, `_STALLED_CAP_PARKED_REASON`,
`_GH_CHECK_BLOCKED_REASON`, `_NEEDS_SALVAGE_REASON`) — never a new literal
where one already existed:

| Park/reroute path | Disposition stamped |
|---|---|
| idle watchdog silently-idle park *(historical, ADR-0014)* | `_SILENTLY_IDLE_REASON` ("silently_idle") |
| stalled-sweep SIGNAL_ONLY reroute *(historical, ADR-0014)* | `ReapReason.WALL_CLOCK_BUDGET` |
| idle-sweep SIGNAL_ONLY reroute *(historical, ADR-0014)* | `ReapReason.IDLE_STALL` |
| phantom-sweep SIGNAL_ONLY reroute (clean crash) | `ReapReason.PHANTOM_SURFACE` |
| phantom-sweep unresolved-subagent-spawn reroute (#1646) | `_UNRESOLVED_SUBAGENT_SPAWN_REASON` ("unresolved_subagent_spawn") — a clean *or* dirty crash whose worktree still carries an unresolved spawn stamp. Takes precedence over both `PHANTOM_SURFACE` and `dirty_worktree`, and **overrides `reap_policy: auto`**. See §6b |
| phantom gh-check-blocked route | `_GH_CHECK_BLOCKED_REASON` |
| Stop-hook abandoned-exit park (#2135) | `_STOPPED_WITHOUT_SENTINEL_REASON` ("stopped_without_sentinel") — the Stop hook saw the worker's recorded `park_comment_marker` and no sentinel. See §6c |
| salvage LOW-path flag *(historical, ADR-0014)* | `_NEEDS_SALVAGE_REASON` |
| terminal-sibling park (`tasks.py`) | `ReapReason.TERMINAL_SIBLING` |
| unknown client / invalid pipeline stage (`dispatch.py`) | `"unknown_client"` / `"invalid_stage_config"` (deliberately excluded from concierge/escalation eligibility — config errors, not recoverable states) |
| mechanically-rejected MUST_FIX park (`dispatch/routing/stage_failure.py`, #1714) | `REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION` ("codex_must_fix_mechanically_rejected") — stamped directly by `_park_must_fix_mechanically_rejected`, Rule 5's only reason-keyed override, rather than derived via `_hold_aware_disposition`. Escalation-eligible and drain-eligible; deliberately excluded from `HOLD_DISPOSITIONS` and from concierge's false-park requeue |
| fix-dispatch unresolvable-remote-ref park (`fix_dispatch_park.py`, #2209) | `_FIX_DISPATCH_REF_UNRESOLVED_REASON` ("fix_dispatch_ref_unresolved") — stamped by `park_for_unresolved_ref` when no candidate in the reported/upstream/templated remote-ref ladder has a tip matching worktree HEAD. Escalation-eligible; excluded from `HOLD_DISPOSITIONS`, `DRAIN_DISPOSITIONS`, and concierge's false-park requeue — and, like the merge-conflict park and unlike every other row in this table, does NOT clear `pending_fix_dispatch` on park, retaining the REVIEW round's action list as evidence for the operator. That retention is not a resume point: `cw dev-queue requeue` sets the row PENDING, the retained handoff is then dropped by the #2142 stale-handoff sweep, and the ticket is claimed into a **fresh REVIEW session** (#2265 decides whether requeue should resume the handoff instead) |
| fix-dispatch base-merge-conflict park (`fix_dispatch_park.py`) | `_FIX_DISPATCH_MERGE_CONFLICT_REASON` ("fix_dispatch_merge_conflict") — stamped by `park_for_merge_conflict` when merging `origin/<base>` into the fix branch would conflict (`BaseMergeConflictError`). Escalation-eligible; excluded from `HOLD_DISPOSITIONS` and `DRAIN_DISPOSITIONS`. Retains `pending_fix_dispatch` as evidence, like the unresolved-ref park. Also emits `stage.errored` (`fix_dispatch_failed`); release is merge, commit, push, then `cw dev-queue requeue` |
| lost-session park (`cw.reconcile.lost_session_rows`, #2715) | `_SESSION_LOST_REASON` ("running_row_session_lost") — a RUNNING row bound to a `session_id` with no Session record (a `sessions.json` write that failed after launch). Parked BLOCKED_ON_USER keeping `session_id` and `pr_url`, with no unproductive charge. Escalation-eligible; excluded from `HOLD_DISPOSITIONS`, `DRAIN_DISPOSITIONS`, and concierge's false-park requeue (a requeue could re-run over a live unrecorded worker). `cw dev-queue requeue` releases it once the worktree is checked |
| unowned-running park (`cw.reconcile.unowned_running_acts`, #3328) | `ReapReason.UNOWNED_RUNNING_ROW` ("unowned_running_row") — an unbound RUNNING row whose claiming process is provably gone, with a readable roster homing no worker on its worktree and no tying `cw-context.json`. Parked BLOCKED_ON_USER under `signal_only` with `session_id` still unset, `pr_url` kept and no unproductive charge (under `auto` it is reverted PENDING instead). Excluded from `_ELIGIBLE_DISPOSITIONS`, `HOLD_DISPOSITIONS`, `DRAIN_DISPOSITIONS` and concierge's false-park requeue; `cw dev-queue requeue` or `cw doctor --reap` (class 5) releases it. ADR-0001 note: there is no Session, so ADR-0001's "the session resolves" invariant cannot hold for this park, as for `terminal_sibling` and the lost-session park; the statuses ADR-0001 names no longer exist, and an ADR-0001 refresh is a follow-up |

`cw.reconcile.escalation`'s `_ELIGIBLE_DISPOSITIONS` and
`cw.reconcile.concierge.false_park`'s `_FALSE_PARK_ELIGIBLE_DISPOSITIONS` were updated
to track these newly-non-null values so a ceiling-refused row in one of
these classes still surfaces to the operator instead of silently sticking.

### 6a. The liveness veto (#976, #1277, #1445) — historical

> **Historical (ADR-0014):** the stalled sweep's parks — and therefore the
> veto that bounded them — were removed with the process-kill timeouts. Kept
> for reading old `session.park_vetoed` events. The distress role the veto
> played (surfacing a still-live worker to the operator instead of killing
> it) is now the default behavior for every quiet worker, via the liveness
> distress signal.

The stalled sweep's pending park is additionally **vetoed** — suppressed
entirely, no disposition stamped, no queue mutation — when the session's
freshly-classified liveness bucket (`_classify_liveness_bucket`,
`cw.reconcile.liveness`) is `LivenessBucket.LIVE` at the moment the park would
otherwise fire. This stops the sweep from parking a session that is still
visibly making progress just because its budget expired. Since #1277 the veto
applies to **both** park sites: the ordinary wall-clock-budget revert
(`ReapReason.WALL_CLOCK_BUDGET`) **and** the retry-cap park
(`ReapReason.STALLED_RETRY_CAP_PARKED`, reached once `task.attempts >= cap`).

The veto is **bounded** (#1445). Each granted veto increments the session's
`consecutive_park_vetoes` latch; the veto is only granted while that count is
below `OrchestratorConfig.park_veto_cap` (default 2). Once the cap is reached
the veto stops firing and the pending park proceeds — and at **parity** across
both cap-fire sites an immediate `session.needs_attention` is emitted this same
tick so a still-live worker that has exhausted its veto budget surfaces to the
operator rather than looping silently. The retry-cap park emits it via its
existing path (`paused_status=stalled_retry_cap_parked`); the wall-clock-budget
SIGNAL_ONLY reroute emits it via a dedicated escalation loop
(`paused_status=wall_clock_budget`) that adds only the notification — the task
still routes to `BLOCKED_ON_USER` via the ordinary silent queue mutation, with
no daemon-stop or worktree removal. A "genuinely stale" session (bucket not
`LIVE`) is never misreported as a cap-fire, even if its counter happens to sit
at the cap. The counter resets for free per pipeline episode (each episode is a
fresh `Session`).

A vetoed candidate emits `session.park_vetoed` (see
[`docs/events.md`](events.md)) — carrying the post-increment
`consecutive_vetoes` — instead of `session.reap_proposed` /
`session.needs_attention`, and the session simply continues running —
the sweep re-evaluates it again next tick until the veto cap is hit.

---

### 6b. Unresolved sub-agent spawns (#1646)

A worker can die — or pause forever — while a sub-agent spawn is still in
flight. That failure is invisible to every transcript-based signal: no terminal
sentinel is written, no `tool_result` is ever recorded, and the surface simply
stops. Reconstructing it after the fact from the transcript is guesswork, and
the generic `phantom_surface` disposition it used to land under says only "the
surface is gone" — which is also what a clean, harmless crash looks like.

**Mechanism.** `spawn._write_hook_context` seeds an `agent_spawn_stamp` object
into the worktree's `.claude/cw-context.json` (schema v5):

```json
"agent_spawn_stamp": { "unresolved_count": 0, "last_stamped_at": null }
```

A `PreToolUse` hook (`cw agent-spawn-pre`, matched on
`spawn_hooks._AGENT_TOOL_MATCHER`) increments `unresolved_count` before a
sub-agent spawn starts. At the end of each turn the Stop hook (`cw signal-stop`)
sets the count to the number of entries in its payload's `background_tasks`
list, which is Claude Code's own record of what is still running, and sets it to
zero when that list is empty or only finished teammates hold the session (§6i)
(`src/cw/cli/stop_hook/agent_stamp.py`). If the
worker dies before a Stop with nothing running, the count stays above zero
**on disk, in its own worktree** — durable state, not an inference.
The phantom sweep reads it via `reconcile._shared._read_unresolved_subagent_spawn`
during candidate classification and stamps
`_UNRESOLVED_SUBAGENT_SPAWN_REASON` instead of `PHANTOM_SURFACE` /
`dirty_worktree`.

It is a **counter, not a flag**: Claude Code can dispatch several sub-agent
`tool_use` blocks in one assistant turn, so two Pre hooks can fire before the
turn ends, and a boolean would lose the second spawn. The Stop hook sets the
count rather than subtracting from it, so a missed Pre (a reused worktree, a
hook wired mid-flight) cannot drive it below zero and hide the next real crash.

**Matcher name.** The subagent tool reports `tool_name: "Agent"` — captured
empirically from a live hook payload, *not* taken from the prose, which calls it
the `Task` tool. The matcher is an anchored alternation over both names: the
alternation is version robustness, and the anchor keeps unrelated names like
`TaskStop` from adding a spurious increment.

**Fail-open, in one direction only.** A missing worktree, a missing or pre-v5
context, malformed JSON, a non-dict payload, a wrong-typed count, or any other
error all read as `False` — an ordinary phantom. The asymmetry is deliberate:
this disposition also overrides `reap_policy: auto` (below), so a false positive
parks a healthy ticket, which is strictly worse than losing one crash's
precision. The hooks themselves never block a tool call and never exit non-zero;
lock contention is a bounded non-blocking retry that skips the stamp rather than
stalling the live worker's turn.

**`reap_policy: auto` override.** This one class always parks
`BLOCKED_ON_USER`, even on a lane configured `reap_policy: auto` — a deliberate,
documented exception to that policy's silent PENDING revert. `auto` is opt-in
per lane and this crash class is rare, but silently retrying a session that has
committed work behind a verification tail that never ran compounds exactly the
failure the stamp exists to catch. The override runs *before*
`resolve_reap_policy` is consulted at all (`phantom/core.py`), so the AUTO branch
cannot reclaim the candidate. The pre-existing merged-PR / gh-blocked fast path
still wins ahead of it: if the work already landed, how the session died no
longer matters.

**Escalation, not requeue.** The reason is escalation-eligible (its own union
term in `reconcile.escalation._ELIGIBLE_DISPOSITIONS`) so splitting it off
`phantom_surface` does not cost these rows their operator page. It is
deliberately **not** in `_REAP_ELIGIBLE_DISPOSITIONS_BASE`, which would hand it
to concierge's false-park requeue — re-running a session over possibly-committed
work without the orchestrator first checking the worktree is the precise outcome this ticket forbids.

**Not to be confused with the salvage machinery.** `_NEEDS_SALVAGE_REASON` /
`TicketTask.salvage_no_sentinel_at` look like they cover this and do not: that
producer was deleted outright by ADR-0014 and the reason is marked *historical*
in the table above. Nothing sets it. Do not wire new no-sentinel detection into
it. Related: #1630, #1625.

---

### 6c. Stop-hook abandoned-exit park (#2135)

A headless worker that posts its park/blocker comment to the tracker and then
stops without emitting an `AUTO_DEV_RESULT` sentinel used to leave its row
`RUNNING` until the liveness ladder noticed it 45 minutes later. `cw
signal-stop` can now route that row itself.

> **Ships dark — default off.** The park is a state-mutating auto-actor, so it
> is gated by `park_on_abandoned_exit_enabled` in `orchestrator.yaml` (default
> `false`) plus a per-lane / per-ticket `park_on_abandoned_exit` map whose
> floor is `false`. With the park disabled, a sentinel-less Stop defers
> exactly as it did before #2135 and the marker is not even read. The
> Stop hook checks its preconditions cheapest-first — headless DAEMON session,
> empty `background_tasks`, a `RUNNING` dev-queue row for the session — and
> only then resolves the flag, so a session with no row to park never reads
> config at all. The resolved config is memoized per `(client, lane)` for the
> (short-lived) hook process, and every failure resolves to *disabled*: an
> unreadable or invalid `orchestrator.yaml` / `clients.yaml`, an unreadable
> `dev_queue.json`, a client absent from `clients.yaml`, a lane that client
> never declares, and an absent lane entry all defer, log once at WARNING with
> the names and error class, and never raise out of the hook. The undeclared-lane
> gate runs *ahead* of all three resolver tiers, so a per-ticket
> `park_on_abandoned_exit` override cannot open a lane nobody armed.
> Arming it is an operator action (the orchestrator session arms it) — see
> [`config/CONFIG_REFERENCE.md`](../config/CONFIG_REFERENCE.md)'s *Abandoned-Exit
> Park Enablement*.

Once armed, the park fires on four-part evidence:

1. the Stop fired with **no pending background tasks** (the existing
   `background_tasks` guard in `signal_stop` establishes this — with one
   narrow exception since #2458: a Stop with pending background work reaches
   the park when the session holds a staged `cw result emit` result that
   fails reconstruction, see §6d);
2. **no sentinel** was parsed from the transcript;
3. the worktree's `.claude/cw-context.json` carries a `park_comment_marker`
   matching the current cw session id, the ticket id, and the **`RUNNING`
   row's stage** — written by the worker itself with `cw signal-park` after
   its park comment posted; and
4. **no** `AUTO_DEV_RESULT` framing text — not even an unpaired open marker, a
   placeholder, or a #1692-discarded frame — appears in the transcript at or
   after the marker's `posted_at`.

This is **evidence-driven, not a timer** — the same family as ADR-0014's
"What remains" (roster-absence phantoms, recorded terminal results,
emitted-sentinel routing). `posted_at` is never compared to a wall clock: no
age, no expiry, no threshold. Its only non-audit use is as the ordering pivot
in conjunct 4, a comparison that can only ever *suppress* a park.

It mutates the dev-queue row only: `RUNNING →
BLOCKED_ON_USER`, `disposition="stopped_without_sentinel"`, no
`blocked_reason`, and **no `unproductive_attempts` charge** (the park post is
positive evidence the stage did its work).

The **session is left ACTIVE** and the daemon worker is not stopped, so a
late sentinel still routes through the #918 rescue in
`_apply_sentinel_to_task` — the row keeps its `session_id` precisely so that
rescue can re-find it. The park is therefore reversible.

Like `gh_check_blocked`, the disposition is in **neither** concierge's
`_REAP_ELIGIBLE_DISPOSITIONS_BASE` (auto-requeue would re-run a stage the
operator was just asked to look at) **nor** escalation's eligibility set.

The liveness sweep's `session_unresponsive` distress signal is **suppressed**
for a row in this state whose `session_id` matches the session being
classified — it already paged through its own `session.needs_attention`.
Signal-only and per tick: bucket latching and `session.liveness_changed` are
unaffected, every other disposition still pages, and once the row is requeued
(its status leaves `BLOCKED_ON_USER`) the signal applies again.

**Producer contract and limits.** The marker is a *recorded claim by the
worker* that it posted its park comment and is taking that exit — not an
observation by cw that any comment exists. cw never reads the tracker, which
is what makes the evidence tracker-agnostic (GitHub and Linear alike). What
follows from that:

- **One wired stage.** Only the plan stage's consolidated park stamps today:
  step 3a of `.claude/commands/auto-dev-plan-appendix.md`, after the single
  `## Pending Verification Scan` comment that `ambiguities_pending_resolution`,
  `premises_pending_verification`, `plan_pending_approval`,
  `deferred_stub_unresolved` and `ambiguity_scan_unconverged` all share. The
  impl and review park paths do not stamp yet (#2228); no impl exit posts a
  tracker comment at all, so there is nothing there for the marker to mean.
- **Crash window.** A worker that dies between deciding its exit and running
  `cw signal-park` leaves no marker, and the Stop hook defers exactly as it did
  before #2135 — the row then waits for the `stale_45m` liveness signal or an
  operator.
- **No marker means defer**, and so does a malformed one (treated as absent,
  silently — the writer is cw code, so the only routes here are a hand edit or
  corruption).
- **A missing or unreadable transcript defers.** Conjunct 4 is negative
  evidence: without a clean read, a late frame cannot be ruled out, so an
  unreadable file and a torn final line both suppress the park.
- **A `Read` of a stage doc after the stamp also defers**, because the quoted
  frame literal lands in a `tool_result` the guard sees. That fails toward
  pre-#2135 behavior.
- **Stale markers do not count.** `cw.spawn` rewrites `cw-context.json`
  wholesale on every dispatch, which is the *only* staleness guard — the
  session-id and ticket-id checks compare that file with itself. A resume of the same daemon session re-enters under the same
  session id **without** rewriting the file, so a marker stamped earlier in the
  session can still cover the row. That path is a documented limit, not closed
  in code.
- **cwd mismatch defers.** A stamp run from a subdirectory, a gate worktree or
  a nested agent worktree finds no `.claude/cw-context.json`, fails open, and
  the hook reads no marker.

**Orchestrator recovery.** Requeue a parked row with `cw dev-queue requeue`. `cw
dev-queue approve` **refuses** it (`_not_at_approval_gate`,
`src/cw/dev_queue/approval.py`: the row has neither a scope-gated `last_result`
nor an approval-gate disposition) — including when the parked comment was
asking for plan approval, which is the common plan-stage case. The parked
session stays ACTIVE, so a requeue may hit `HookContextConflictError` while it
is still live; close it first with `cw spawn close --confirmed-dead <id>`, but
only once the session is verified dead (absent from `~/.claude/daemon/roster.json`,
transcript flat, no live process).

---

### 6d. Stop-hook sentinel-unroutable attention (#2458)

A worker that runs `cw result emit` stages its result on the session
(`last_result`, `last_result_source=emit_cli`) before its turn ends. Three
authorities can route that staged result to the dev-queue row:

- **The Stop hook.** `signal_stop` routes a staged emit_cli result on the next
  Stop, **including one whose `background_tasks` is still non-empty**. A
  lock-free peek at the session decides whether anything is staged. With
  nothing staged, a running gate job blocks first (#4267): when the headless
  session's worktree has a live gate job (`.claude/scripts/gate_job.py`),
  the hook prints a `{"decision": "block"}` naming the oldest job's poll
  command, whatever `background_tasks` holds, and records the early return
  `gate_job_running`. With no live job, the deferral decision is unchanged
  (issue #151), but it now
  leaves an audit record: a log line, plus a `session.stop_hook_early_return`
  event for a DAEMON session (ADR-0003, Amendment (#4034)). With
  a staged result, the task is routed immediately, but the session's own
  completion (`SESSION_COMPLETED`, daemon stop) waits until the background work
  drains. Teammates that have finished count as drained (§6i). The one
  exception is a `BlockedResult` that lands the row
  terminal-`FAILED` (#1273). That worker is provably leaked, so its daemon is
  stopped at once.
- **The idle sweep (backstop).** A live DAEMON session holding a staged
  emit_cli result is routed as `ROUTE_EMITTED_SENTINEL` once
  `sentinel_unrouted_check_seconds` (default 300 s, measured from session
  start) has passed. This catches the shape the hook cannot: an upstream
  `claude --bg` async-completion wakeup that is dropped entirely (#1889), so
  that no further Stop ever fires for the session. It holds off while the
  worktree's `agent_spawn_stamp` shows background work outstanding and was
  last refreshed by a deferring Stop within `fix_loop_await_deadline_minutes`
  (default 30), because that session is draining normally and stopping its
  daemon would kill the subagent (#151). The sweep audits the
  staged result rather than re-emitting it through the door. A #1031
  stage-mismatch refusal leaves the row and the live session untouched, and
  stamps the #1149 refusal marker (`paused_status=sentinel_stage_mismatch_refused`)
  in place of the staged result so the candidate is not re-offered; only the
  emit's `session.result_emitted` audit event (status and payload digest)
  remains of the staged result. Since #2513 that refusal first pages once
  (`session.needs_attention`, `paused_status=sentinel_stage_mismatch_live_session`,
  recovery `cw spawn close --requeue <id>`), as the stalled and phantom sweeps'
  refusals do; the marker is stamped only after the page landed, so a failed
  page is retried next tick. That audit trace is best-effort since #2465: if
the event inbox is unwritable the append is skipped and only the logged
`payload_digest` records the staged result.
- **A stranded routed session (#2524).** Once the Stop hook has routed a
  staged result while `background_tasks` was still non-empty, it merges a
  `sentinel_partial_route_consumed` marker into `last_result`. From then on
  neither the idle sweep (the result is no longer "staged and routable") nor
  the stalled sweep (which skips emit_cli results) completes the session. A
  later Stop does, or the idle-teammate completion when only finished teammates
  hold it (§6i). Otherwise the session stays ACTIVE,
  holding a ceiling slot and its worktree. Reconcile pages it **once**
  (`session.needs_attention`, `paused_status=routed_result_session_stranded`)
  when its worker is still in the roster, no RUNNING/BLOCKED_ON_USER/
  AWAITING_OPERATOR_SIGNOFF row is bound to it, its transcript sits in the
  30m/45m liveness bucket and no background work is still draining. Apart from
  §6i and the shipped release (#2715), nothing closes it automatically, under
  any `reap_policy`. `cw doctor` reports it as
  `wedge/active-routed-result-stranded`; close it with
  `cw spawn close --confirmed-dead <id>` (this one session) or
  `cw doctor --reap` (every session of the class; in a non-TTY session use
  `cw doctor --reap --yes --routed-session-id <id>` for one). Close only after
  liveness evidence for that session: the routed result is on record, its
  transcript is flat, and no live process is working in its worktree. Either way
  the already advanced row is left alone. A session named with
  `--routed-session-id` is closed immediately, without waiting for the
  staleness bucket (#2708): the command stops the worker and confirms it gone
  from the roster before flipping the session, and otherwise refuses with
  exit 1 and the reason on stderr. It does NOT verify transcript age or live
  non-subagent processes, so the liveness check above stays yours to make
  before you order the close.
- **`cw spawn close`.** Closing a DAEMON session routes a staged result first,
  through the same `route_emitted_result` primitive the harvest uses (#2704). It
  reaches a parked row (BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF) still
  carrying the session id, but only for an auto-dev-named session, because the
  ticket comes from the name when no RUNNING row matches. The #317 cancel runs
  only when nothing is staged, the staged dict does not reconstruct, no ticket
  resolves, the result was already consumed, the page-less stage mismatch is
  refused, or the route is otherwise refused.

**The `sentinel_unroutable` page.** `sentinel_unroutable` is a narrower net
than either routing authority. It fires when an emit_cli-staged, headless
Stop hook (with or without `background_tasks` outstanding) reaches its
resolution step and lands in none of the known bails, meaning the staged
result failed reconstruction **and** the transcript fallback found no
sentinel either. In that case `signal_stop` logs a WARNING (session id,
ticket id, `last_result_source`) and fires `session.needs_attention` with
`paused_status=sentinel_unroutable`. The `cw.result` warning just before it
names the pydantic field errors.

It is **not** fired for the other bails, each of which already has its own
signal:

- a #1031 stage-mismatch refusal (`sentinel.stage_mismatch`);
- a `BlockedResult` landing terminal (#1273, daemon stopped);
- the §6c abandoned-exit park (`stopped_without_sentinel`).

It is the dropped-wakeup and `background_tasks`-defer shapes that the Stop
hook's routing and the idle sweep now close between them. This page is
defense in depth for the rarer case of a Stop hook that *did* run but found
the staged result unroutable.

It mutates **only** the event stream. There is **no task-row mutation**,
unlike §6c's park. The row stays `RUNNING`, so a later Stop, the idle sweep,
or the orchestrator can still route it. Nothing is reaped, and the row is not
concierge-eligible (there is no false park to requeue).

**Signal-only, not escalation-eligible.** `sentinel_unroutable` is the same
class as the liveness sweep's `session_unresponsive` page. It is not a
member of `cw.reconcile.escalation._ELIGIBLE_DISPOSITIONS` and must never be
added there: `_is_escalation_eligible` only considers a `BLOCKED_ON_USER`
row with an eligible disposition or an `AWAITING_OPERATOR_SIGNOFF`/`FAILED`
row, and this page leaves the row `RUNNING`, so the entry would be dead code.

**Not suppressed in the liveness sweep.** Unlike §6c, the liveness sweep's
`session_unresponsive` distress signal is **not** withheld for this state.
That suppression keys on a `BLOCKED_ON_USER` row carrying
`stopped_without_sentinel`, and this row stays `RUNNING`. A quiet session
holding an unroutable staged result can therefore page through both signals.

**Orchestrator recovery.** Read the staged result with `cw session result
<session>`, and read the `cw.result` warning for the failing fields. The row
is still `RUNNING`, so `cw dev-queue requeue` does not accept it yet. For an
unreconstructable result, `cw spawn close` cancels the row as before; then
`cw dev-queue requeue --from-cancelled` re-runs the stage.

### 6e. The liveness dead-session page (#2153)

The liveness sweep's distress signal (`session_unresponsive` and its sibling
reasons in [`docs/events.md`](events.md)) pages a quiet session **once per
death**, not once an hour. The first time a roster-present (or unobservable,
#2417) session sits at the top staleness bucket with no sentinel and no
in-deadline subagent, it emits one `session.needs_attention` and one push, and
stamps an evidence key on the session. Every
`liveness_attention_renotify_interval_minutes` the sweep re-evaluates it; it
pages again only if the evidence changed: a different reason, a newer
content-bearing transcript record that did not revive the session, or a change
in the owned queue row's status. Trailing metadata records do not count.
Recovery below the top bucket clears the key, so the next death pages again.

**The wording is evidence, not a verdict.** The page says "evidence suggests
this session is dead (confirm before closing)", names the last record of the
session's own transcript (its type, timestamp and, for an `API Error`, a
redacted snippet) and how long the transcript has been flat, then hands over
the remedy, which the orchestrator runs once it has verified the session is dead
(roster absence, flat transcript, no live process):

```bash
# Only after the orchestrator has confirmed the session is dead:
cw spawn close --confirmed-dead <session_id>
cw dev-queue requeue <ticket> -c <client> --from-cancelled
```

The same two steps fold into one command: `cw spawn close --confirmed-dead
--requeue <session_id>`. A session with no ticket gets only the close command.
`--confirmed-dead` is the orchestrator's assertion, made after it verifies the
session is dead; cw's timers never make it. **No timer
acts on the page**: nothing closes, requeues or reaps the session
automatically (ADR-0014).

**Where the page stays visible.** After the board's and the orchestrate
digest's 24-hour event window ends, two surfaces still show the condition,
each for a narrower set of sessions than the sweep pages:

- `cw dev-queue tasks` shows `dead_session_paged` in the ATTENTION column for a
  row whose own session is ACTIVE or IDLE, latched at the top bucket, with a
  stamped key. It covers ticket-owned sessions only. The cell is display only
  and can outlast the page's distress (for example a sentinel landing while
  the session stays at the top bucket).
- `cw doctor` (wedge class `wedge/active-daemon-stale-no-sentinel`) carries
  the same evidence and commands in its recipe, but lists only **ACTIVE**,
  roster-present sessions whose transcript it can locate. The sweep also
  pages IDLE sessions and unobservable (`session_age`) sessions, which doctor
  does not list.

IDLE sessions with no ticket row, unobservable sessions without one, and
ticket-less daemon sessions have no surface after the 24-hour window; the
event log still holds the page.

### 6f. Stop-hook auto-continue (#2348)

A headless worker whose turn ends in plain text, with no `AUTO_DEV_RESULT`
or `blocked` sentinel, is sent a fixed nudge instead of stalling. The Stop
hook prints `{"decision": "block", "reason": <nudge>}` on stdout and exits 0,
per the Claude Code hooks reference (Stop section). The nudge continues the
turn; it is not a timer.

It fires only when all hold: no sentinel was parsed and nothing was parked by
§6c; no staged `cw result emit` result; no pending `background_tasks` and no
`session_crons`; a non-blank `last_assistant_message` that is neither usage-limit
nor `API Error` text; the session is Claude-hosted; the row is RUNNING; and the
transcript does not end on a `tool_result` with `is_error`. The check is
fail-closed on a missing or unreadable transcript.

The action is on for every client and lane with no configuration: there is no
rollout mode, scope allowlist or environment switch. The operator decided this
(#2348 review feedback); a reviewer asking for a shadow or kill-switch mode is
asking to reopen that decision.

The counter is `TicketTask.stop_continuations` on the row. The cap is 2 per
stage: `enter_stage` resets it on a real stage change, and it survives a
same-stage requeue. After the cap the hook falls through unchanged to §6c and
§6d. The §6c park ships dark, so with default config an exhausted run is not
parked; it surfaces through the §6e liveness page, as it did before this change.

The continuation is evidence-driven and bounded, not a retry timer (ADR-0014).
The audit event is `session.stop_continued` (see `docs/events.md`) and is
emitted when the counter is persisted before the block decision is printed.

---

### 6g. Permission-wait page (#3957)

A DAEMON worker whose roster entry reads `status: waiting` with `waitingFor:
permission prompt` is blocked on a tool approval nobody answers. The
permission-wait sweep (`cw.reconcile.permission_wait`) pages it once per
distinct request as `session.needs_attention` with `paused_status:
permission_prompt_blocked`. The page does not change the session or its row.
Remedies, all operator-run: attach with `claude attach <surface_ref>` and
answer the prompt there; or close it with `cw spawn close <session_id>` when
the work is abandoned. The sweep never approves, stops, parks or requeues a
session, and a session that leaves the wait clears the latch so a later block
pages again.

### 6h. Finished fix-session completion (#4034)

A fix session (`purpose: fix`, spawned `headless=False`) emits no sentinel, so
only its own Stop hook completes it. If that Stop returns early, the session
stays ACTIVE and its review row stays RUNNING with `fix_dispatch_session_id`
set. The reconcile sweep `cw.reconcile.fix_session_finished` is the backstop.
It completes the session (COMPLETED/NORMAL, `session.completed` with `reason:
"fix_turn_ended"`) and queues its surface stop when all of these hold:

- the harness roster entry for the session reports `state == "done"` with no
  `waitingFor` (the roster `status` is not read; a real finished job reads
  `status: "busy"`);
- a RUNNING row names the session in `fix_dispatch_session_id`;
- no `agent_spawn_stamp` is still draining (an outstanding stamp younger than
  `fix_loop_await_deadline_minutes`);
- the transcript has been quiet for `sentinel_unrouted_check_seconds` (300 s);
- the session is not newer than the roster capture.

Anything unevidenced (no roster entry, missing `state`, unknown transcript
age) spares the session. The existing fix-dispatch completions phase then
moves the row to PENDING on the same tick and a fresh REVIEW round runs. The
authority is ADR-0014 `Clarification (#4034)`.

**Expected latency.** If the Stop hook deferred on `background_tasks`, its
stamp holds the sweep off until the stamp is older than
`fix_loop_await_deadline_minutes` (30 min): a release about 31 minutes after
the last deferring Stop is expected, not a miss. With the stamp in the cleared
shape, the release comes after the 300 s settle delay.

**Why did the Stop hook not complete it?** Every early return of
`cw signal-stop` now leaves a `session.stop_hook_early_return` event for a
DAEMON session (`reason` names the branch: `gate_job_running`, `background_tasks_pending`,
`no_sentinel_deferred`, `session_settled` and so on) and a line on the
`cw.cli.stop_hook` logger. Read them with
`cw event tail --type session.stop_hook_early_return --json` (filter on the
`session_id`). The full reason list is in
[`docs/events.md`](events.md#sessionstop_hook_early_return).

### 6i. Sessions only idle teammates hold open (#4597)

A subagent spawned with `name` is an in-process teammate. It goes idle instead
of returning and stays in the Stop payload's `background_tasks` while the
session lives. An idle and a working teammate look the same there, so cw reads
the harness's job state (`~/.claude/jobs/<short id>/state.json`), where an
agent's entry has `doneAt` once its turn has ended.

**The Stop hook.** With the session's result staged or already routed, a Stop
counts as drained when `background_tasks` holds only teammates and the job state
shows every agent and every background shell finished, on two reads 2 s apart.
The session completes and its daemon worker is stopped on that Stop. A gate job
still blocks as before.

**The backstop.** `cw.reconcile.idle_teammate_completion` covers a session no
further Stop will finish. It completes the session (COMPLETED/NORMAL,
`session.completed` with `reason: "idle_teammates"`) and queues its surface stop
when all of these hold:

- its result is already routed (§6d), and it is not an orchestrator or a
  local-executor session;
- the harness roster entry reads `status == "idle"` with no `waitingFor`, and
  the session is not newer than the roster capture;
- the job state, read on that tick, shows a teammate in flight, `tempo` `idle`,
  and at least one agent, all of them finished.

It covers only sessions a teammate strands. Any other routed session is still
paged once, or closed by the shipped release. It writes no queue row and is not
gated by `reap_policy`. The authority is ADR-0014 `Clarification (#4597)`.

**When it does not fire.** Anything missing or unexpected leaves the session
running. On the `cw.cli.stop_hook` logger, `idle_teammate_rule
job_state_unexpected` (WARNING) means the job state could not be read or does
not list a teammate, which is what a harness change would look like.
`idle_teammate_rule waiting` (DEBUG) means something is still working. For the
backstop, `idle_teammate_completion spared` (DEBUG) names the reason. The job
state file holds a credential: do not paste it into a ticket.

## 7. Cross-references

- [`docs/dispatch-runbook.md`](dispatch-runbook.md) — full end-to-end dispatch procedure.
- [`docs/headless-contract.md`](headless-contract.md) — `AUTO_DEV_RESULT` schema, status enum, `ReapReason` taxonomy, `queue.session_reaped` event.
- [`docs/events.md`](events.md) — `session.park_vetoed` and the full orchestrator event-bus reference.
- [`docs/events.md`](events.md) **Liveness dead-session page** — the §6e page's evidence key, suffix and payload keys (#2153).
- `src/cw/cli/_sentinels.py:_parse_sentinel_from_transcript` — transcript sentinel reader.
- `src/cw/cli/_sentinels.py:_sentinel_frame_after` — the §6c false-park guard (negative evidence only).
- `src/cw/cli/signal_park.py` — `cw signal-park`, the §6c park-marker writer.
- `src/cw/cli/stop_hook/command.py:_page_sentinel_unroutable` — the §6d page; `src/cw/cli/stop_hook/staged_emit.py:_peek_staged_emit_result` — the lock-free staged-result peek on the `background_tasks` path.
- `src/cw/reconcile/idle/_detect.py:_staged_emit_candidate` — the §6d idle-sweep backstop producer.
- `src/cw/reconcile/fix_session_finished.py:sweep_finished_fix_sessions` — the §6h finished fix-session completion; `src/cw/cli/stop_hook/early_return.py:record_stop_early_return` — the §6h Stop-hook early-return trail.
- `src/cw/cli/stop_hook/idle_teammates.py:idle_teammates_only`, `src/cw/reconcile/idle_teammate_completion.py:sweep_idle_teammate_sessions` — the §6i rule and its backstop.
- `src/cw/reconcile/emitted_result.py:route_emitted_result` — the shared staged-result router (#2704); `src/cw/cli/spawn.py:_route_staged_emit_result` is `cw spawn close`'s caller of it.
- `src/cw/models/park_comment_marker.py` — the marker model and its reader.
- `src/cw/reconcile/_shared/_transcripts.py:_locate_session_transcript` — transcript path resolver.
- `src/cw/reconcile/_shared/_transcripts.py:_csid_from_transcript` — claude_session_id derivation.
