# cw Architecture

This document is the **Plan Soundness Reviewer's Tier-1 source of truth**
(`.claude/agents/plan-soundness-reviewer.md`, "Source of Truth" section:
`ARCHITECTURE.md` in the target repo — specifically §7 (principles) and §8
(anti-patterns)). A plan whose chosen direction contradicts a §7 principle or
§8 anti-pattern is a MUST_FIX at plan time, before any code is written.

The `§7`/`§8` numbering is a **structural contract**, not a stylistic
choice: `.claude/commands/auto-dev-plan.md` and `.claude/commands/auto-dev.md`
hard-code the literal string `§7/§8` at multiple call sites. Do not renumber
or retitle those two sections — inserting, removing, or reordering a section
elsewhere in this document is fine as long as §7 stays "Principles" and §8
stays "Anti-patterns".

## §1 System Overview

`cw` (claude-workspace) is a multi-session workspace orchestrator for Claude
Code. It lets an operator drive parallel autonomous Claude workers across
their repos — enqueue tickets, dispatch background workers, monitor progress
to terminal, triage gates, and ship with auto-merge — while the operator stays
the coordinator rather than the implementer. Per ADR-0020 the "operator" is
whoever is operating cw — by default the long-lived orchestrator Claude
session, not a human at a keyboard; a human is escalated to only for genuine
product/scope forks and for gates they explicitly opted into. The core loop is: harden a
ticket, dispatch it, let workers implement/review/ship it, then triage gates
and clean up. Workers are spawned via `claude --bg` and tracked by a short hex
session id in `~/.claude/daemon/roster.json`; no multiplexer is required.
Durable architectural decisions — the ones whose consequences ripple across
multiple modules or future tickets — are recorded as ADRs; see
`docs/adr/README.md` for the index and the criteria for writing one.

## §2 State & Locking Model

Three ADRs govern how `cw` mutates its own state and locks it; each closes a
class of bug that showed up as silent corruption or a hang before it landed.

**ADR-0005 — single state lock.** Every mutation of `sessions.json`
(`CwState`) MUST go through a `mutate_state()` helper that holds an exclusive
file lock (`STATE_DIR/.state.lock`, `fcntl.flock`) across the entire
`load_state → mutate → save_state` cycle. Bare `load_state(); …;
save_state()` sequences are no longer permitted outside that helper. This
closed a real race: the worker Stop-hook and the orchestrator loop
(`reconcile()` / `spawn_create_impl()`) are concurrent writers by design, and
without a lock spanning the read-modify-write cycle the last writer's save
silently clobbers the other's (a completion write lost, a freshly-spawned
session orphaned, a `TIMED_OUT` revert overwritten). Read-only callers may
still use bare `load_state()` — a stale read is acceptable; a lost write is
not.

**ADR-0011 — ticket-status transition seam.** Every dev-queue `TicketTask`
status change goes through one function — `transition_task_status(task,
new_status, ...)` in `src/cw/dev_queue/lifecycle.py`. Code does not assign
`task.status = ...` directly. The seam is both the single authority for
status and the one hook point for any logic that must fire on a transition
(e.g. disposition stamping/clearing), so a cross-cutting behavior change is a
one-site edit instead of an N-site sweep across scattered assignments.

**ADR-0019 — lock hierarchy.** The state-file locks are ranked
(`sessions_lock`, then the STATE locks such as `dev_queue_lock`, then the
per-worktree review ledger lock, then the leaf inbox and history locks)
and acquired in non-decreasing rank;
ADR-0005's "`state_lock` → `dev_queue_lock`" order is the first instance. A
shared guard (`cw._lock_guard`) turns a same-thread re-entry, which used to
hang forever in `flock()`, into `CwLockReentrancyError`; rank violations raise
under `CW_LOCK_DEBUG=1` and log a WARNING otherwise. No subprocess runs under
`sessions_lock` outside a ticket-tracked allowlist, and a suite-wide test
harness enforces all three.

See `docs/adr/0005-single-state-lock.md`,
`docs/adr/0011-ticket-status-transitions-through-one-seam.md` and
`docs/adr/0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md` for
the full decisions, invariants, and alternatives considered.

## §3 Session/Task Lifecycle

**ADR-0006 — reaping is gated by an authority.** `reconcile()` splits into a
**detect** phase (classify phantoms, budget-exceeded, silently-idle sessions —
no mutation) and an **act** phase (revert `TicketTask` RUNNING→PENDING, stop
the daemon surface; no reconcile act removes a worktree, ADR-0014). The act phase is gated by a
`reap_policy` that defaults to `signal_only`: detection emits a distress event
and routes the owning task to `BLOCKED_ON_USER`, but performs no destructive
mutation until an authority — the lane's long-lived `ORCHESTRATE` session, or
an explicit operator command (`cw doctor --reap`; per
ADR-0020 the orchestrator session counts as the operator) — authorizes it. Automatic reaping (`reap_policy: auto`) is opt-in per lane, not
the default. The daemon stops that are not gated (including the merged-PR,
routed-sentinel and foreign-result completions and the leaked-worker sweep) act
on workers whose owning session is terminal, or absent and evidenced orphaned
(#2670: older than the 180 s grace and homed inside a configured client's cw
worktree base; an unevidenced worker is spared). Three exceptions stop a
worker whose session was live at detect time. The shipped release (#2715,
ADR-0006 amendment) acts only on a recorded `shipped` result whose own PR is
OPEN or MERGED, and fails closed on an absent, unreadable or foreign drain
stamp. The finished fix-session completion (#4034, ADR-0006 amendment and
ADR-0014 `Clarification (#4034)`) acts only on a FIX-purpose session whose
harness roster entry reports `state == "done"` and that a RUNNING row still
names as its fix dispatch, and fails closed on every unevidenced case. The
idle-teammate completion (#4597, ADR-0006 amendment and ADR-0014
`Clarification (#4597)`) acts only on a session whose result is already routed
and that the harness roster and job state show held open by idle teammates
alone, and fails closed the same way. Callers must count `BLOCKED_ON_USER`/`REAP_PROPOSED` sessions as
occupying capacity — a stalled, signal-only session does not free its slot
just because it stopped making progress. That sentence now governs the
per-client (session) ceiling: `counts_toward_client_ceiling`
(`src/cw/models/session.py`) stays session-status based, except that a session registered as an orchestrator (`Session.is_orchestrator`, set only by `cw orchestrator-start`, #3789) is exempt; an unregistered DAEMON session still counts. So a lane slot freed
under §4 (the `terminal_sibling`, id-bearing `dependency_hold` and
settled-worker park carve-outs) never frees a ceiling slot, and a held row's still-live old Session keeps
counting toward the ceiling.

**ADR-0009 — branch-absence is diagnostic, not completion.** When the reaper
times out a headless session with no parseable sentinel and no merged PR, an
absent dev branch is surfaced only as a diagnostic annotation
(`branch_state: "absent_no_merged_pr"`) on the `SESSION_TIMED_OUT` event — it
is never used to infer the work completed. Branch-absence never routes a
session to `COMPLETED`; a timed-out session with no merged PR reverts to
`PENDING` for retry regardless of whether its branch exists. The check fails
open: a `gh` error or absent `gh` never blocks the disposition and never adds
the tag.

**ADR-0014 — timers never destroy work.** No code path may compare elapsed
time or transcript age against a threshold and, on exceedance, mutate
session status, the dev queue, the daemon roster, or a worktree. Thresholds
may only debounce or delay *signals* and *re-checks*. A destructive act
requires evidence (roster absence, a recorded terminal result, a dead PID) or
an explicit operator command (per ADR-0020, run by the orchestrator session),
and remains subject to ADR-0006's `reap_policy` gate. New health heuristics land as signals (events, notifications,
advisories) first; promoting one to an automatic disposition requires a new
ADR superseding this one. This is the constraint a plan reaches for when
asked to fix a hang — "if it has been quiet for N minutes, do X to the
session" — and it is forbidden as written. ADR-0014 records two narrow,
evidence-triggered exceptions where an age is one of the gates:
`Clarification (#3256)` (the leaked-worker sweep's 180 s grace) and
`Clarification (#4034)` (the finished fix-session completion, where roster
`state == "done"` is the trigger and the transcript quiet time only delays).
A third, `Clarification (#4539)`, is not evidence-triggered: an operator ruling
bounds the finalize CI-evidence wait by the clock, and expiry only ends the wait
in the park the run would have taken anyway. `Clarification (#4597)` (sessions
only idle teammates hold open) compares no age: it records an automatic
completion that rests on harness state and a routed result.

See `docs/adr/0006-reaping-is-gated-by-an-authority.md`,
`docs/adr/0009-branch-absence-is-diagnostic-not-completion.md`, and
`docs/adr/0014-timers-never-destroy-work.md`.

### The three session-id namespaces

A running session is identified by three different ids that all look like short
opaque strings and are **not** interchangeable. Comparing one against another is
the source of every "the dev-queue row points at the wrong session" report
(GitHub #1738, #1774, #1762) — and in each case nothing was actually wrong.

- **`TicketTask.session_id` = `Session.id`** — cw's own internal session id
  (`uuid4().hex[:8]`), stamped by the dispatch spawn path. It is the
  authoritative answer to "which cw session owns this dev-queue row," and the
  key `consume_completed_sessions` matches a `SESSION_COMPLETED` event against.
- **`Session.surface_ref`** — the short id `claude --bg` returns at spawn and
  `claude agents --json` reports. This, and only this, is comparable against the
  daemon roster. Phantom detection (`compute_drift`) works entirely in this
  namespace.
- **`Session.claude_session_id`** — the id Claude Code names its transcript
  file after. Resumed and backfilled independently of the other two, so it can
  legitimately be absent or change mid-session.

A dev-queue row's `session_id` is therefore never directly comparable to a
roster entry or a transcript filename. The correct chain is
`task.session_id → Session (by .id) → Session.surface_ref → daemon roster`,
which lives in `cw.reconcile._shared`:

- `resolve_session_for_task(task, state)` — the first two hops.
- `session_daemon_liveness(session, live_short_ids)` — the third. The roster set
  is passed in; `reconcile()` reads `claude agents --json` into one
  tick-scoped snapshot (a second lockless refresh unless a successful read
  younger than 5 s is held; a failed read is always re-read) and every
  consumer shares that result.
- `resolve_session_liveness_for_task(task, state, live_short_ids)` — both.

Do not re-derive this chain. `cw dev-queue wait` originally carried the only
correct implementation and had it duplicated three ways internally; #1762
consolidated it here. `cw dev-queue tasks`'s REASON column is the first
operator-facing surface of the signal, via `TicketTask.advisory_note` (written
by `_stamp_session_id_mismatch_advisories`); `cw status` / `cw doctor` can adopt
the same helpers rather than growing a fourth copy.

## §4 Dispatch & Admission

Two admission mechanisms gate how many sessions the dispatch loop lets run
concurrently, and both matter for correctly reading "is the queue stuck or
just full."

**Host-wide capacity budget (#1444, `src/cw/dispatch/host_capacity.py`).**
This module is "a single optional ceiling on how many DAEMON sessions may run
concurrently across the whole host, independent of (and folded into) the
existing per-client ceiling in `lanes.py`." It is a pure in-memory computation
over state and queue snapshots the caller already loaded that tick — no
subprocess, no sidecar file, nothing worth memoizing across ticks. A session
whose owning task is confirmed parked (`BLOCKED_ON_USER` or
`AWAITING_OPERATOR_SIGNOFF`, per ADR-0006) is excluded from the host-running
count via a join on `TicketTask.session_id == Session.id` — otherwise a
"ghost" session parked under `signal_only` would permanently consume one unit
of host budget until an operator intervened.

**Lane occupancy (`src/cw/dispatch/claim/lane_stats.py`).**
`_lane_stats_for_client`'s docstring states the rule directly:
"A BLOCKED_ON_USER row occupies its lane slot only while its worker is live or
claimed, so `running + blocked + signoff` is the total occupied count." The rule has
exactly three carve-outs, all in `occupies_lane_slot`
(`src/cw/models/tasks/store.py`) and nowhere else: (1) the `terminal_sibling`
park (#2100), a duplicate row for a ticket whose real row already reached a
terminal status, which is never counted; (2) the id-bearing `dependency_hold`
park (#2321), a `BLOCKED_ON_USER` row with disposition `dependency_hold` and
`blocked_on_pr` not None, which waits on a merge the serve tick observes; (3)
the settled-worker park (#3774, R4), a `BLOCKED_ON_USER` row whose named
sessions are all terminal (a named session absent from state is unsettled, so
the row still holds), with no `fix_dispatch_launched_worker` and no
`launch_marker`. Under
(3) a `dependency_unmerged` park with no `blocked_on_pr` and no live claim frees
its slot, reversing #2321's choice that such a park keeps its slot: under R4 it
stays parked and visible in status, tasks and board, and release goes through
normal admission. `merge_gate_blocked` and `stale_dispatch` parks keep their
slot only while their worker is live or claimed; every other `BLOCKED_ON_USER`
row is unchanged. This is not a general rule that parked rows are free:
`AWAITING_OPERATOR_SIGNOFF` still occupies, and a dispatch admission check that
only counts `RUNNING` tasks as occupying a lane will over-admit into a lane
that is actually full of parked, awaiting-operator work. Occupancy counting is
task-join based per ADR-0006 / RFC 0004 Phase 4a scope, plus a session-status
read for parked rows (#3774).
Every reader that counts occupants goes through `occupies_lane_slot`: dispatch
admission (`lane_stats.py`, `tick.py`), the board, `cw doctor`, and the
`cw dev-queue status` lane breakdown (`src/cw/cli/dev_queue/status.py`), so a
freed row is never reported as a lane occupant. The raw `OCCUPIED_LANE_STATUSES`
membership is kept only by row-protection and session-pinning checks, which
guard a row rather than count a slot.

See `src/cw/dispatch/host_capacity.py` and `src/cw/dispatch/claim.py` module
and function docstrings for the full reasoning, and `docs/dispatch-runbook.md`
for the operator-facing dispatch procedure.

## §5 Result Publishing & Events

**RFC 0012 — one door, per-backend harvest authorities (accepted, merged via
PR #1446).** Before this RFC, every backend delivered its `AutoDevResult` end state through a different
mechanism, each carrying its own copy of the don't-clobber guard, with no
record of which mechanism wrote the result. The invariant this RFC
establishes: "every backend has a designated harvest authority that pushes
through one validated door" — an importable `emit_result()` extracted from
`cw result emit`'s internals. Supervised-child backends (codex)
harvest directly in their executor; the detached Claude daemon harvests via
the Stop hook; reconcile's transcript scraping remains only as explicitly
labeled salvage. "Consumers read `session.last_result` only — never
transcripts." The door also stamps a `Session.last_result_source` provenance
field so operators can tell how a wedged ticket's result got there.

**Stop hook is the sole completion-event source.** The door is deliberately
write-only: "it emits no events and routes no tasks (the #536 separation —
the Stop hook remains the sole completion-event source, `_apply_sentinel_to_task`
stays with its callers)." A new mechanism that both writes `last_result` and
emits a completion event would duplicate that separation and is out of scope
for any future backend integration. One narrow exception: `emit_result_locked`
records an audit-only `session.result_emitted` event on every accepted write
(ADR-0003 Amendment, #2439) — it carries no task-routing effect and is never
consumed by any routing path, so it does not reopen this invariant.

See `docs/rfcs/0012-unified-result-publishing.md` for the full design, and
`docs/headless-contract.md` for the `AUTO_DEV_RESULT` sentinel schema and
event taxonomy that the door validates against.

## §6 Review/Ship Pipeline

**ADR-0012 — cw never grants a GitHub review approval.** No code path in
`src/` may invoke `gh pr review --approve`, the GraphQL
`addPullRequestReview` mutation with `event: APPROVE`, or REST `POST
/pulls/{n}/reviews` with `"event": "APPROVE"`. This is a tested invariant
(`tests/test_review_approval_guard.py`), not an emergent property of current
code, and it has no escape hatch: no config flag, per-lane override, or scoped
exception may reintroduce an approving-review call path. A genuinely
legitimate future need requires a new ADR that explicitly supersedes this
one. Arming auto-merge on an already-human-approved PR (`gh pr merge --auto`)
is not an approval and is unaffected by this invariant. See
`docs/adr/0012-cw-never-grants-github-review-approvals.md`.

**ADR-0022 — a clean default-branch merge never causes a review.** A branch
that is merely behind `origin/<default>` is never merged, rebased,
force-pushed or parked for that alone; `origin/<default>` is merged at most
once, and only when `cw worktree merge-probe` (`cw.merge_probe.merge_tree`,
the only spawner for the probe, the tip rule and the REVIEW gate) reports a
conflict. One exception (#3190): `cw worktree changelog-sync` merges
`origin/<default>` into a clean PR solely to re-home a CHANGELOG hunk that a
release cut misplaced; the tip rule reads that merge as a hand edit of a clean
merge and offers it to `delta-confirm`. A second trigger for that one merge (#3861): GitHub reports an epic-child PR `DIRTY` while the local probe is clean (its squash ignores the `CHANGELOG.md merge=union` driver), and `cw worktree changelog-sync --union-conflict` then makes one plain `git merge --no-ff` of `origin/<base>`, for a non-default base only. `repair_git._conflict_set`,
`cw.pr_feedback`'s conflict listing and
`.claude/scripts/check_changelog_frozen.py` (a stdlib-only script that cannot
import `cw`; its `--merge-into` mode runs its own `git merge-tree
--write-tree`, #3190) are separate `git merge-tree` callers left alone. The clean-mode
tip rule tolerates any merge git itself would write, on every loop backend. When
`verify-tip` reports `delta_confirm_eligible`, `cw review converge delta-confirm`
can review two kinds of changes in isolation. These are conflict resolutions
or hand edits in a default-branch merge (#2980), and plain commits whose
tree equals the repo's own autofix output (#3729, proved by `delta-confirm`
in a scratch worktree), with other stale tips requiring a full review round. The
`branch_behind_main` gate parks only on a probe-reported conflict, with its
probes precomputed outside `dev_queue_lock` and failing open. The separate
review-staleness gate (`review_artifacts_stale`) runs a bounded tip check of git
before `dev_queue_lock`, at most 10 checks and 30 s per tick, deferring the rest;
a verdict miss falls back to an inline check, an accepted exception to §7 item 16
(ADR-0022 invariant 3).
See `docs/adr/0022-a-clean-default-branch-merge-never-causes-a-review.md`.

**ADR-0024 — the merge target is not the trust root.** `TicketTask.base_branch`
(#3779) names the branch a row merges into; null means `client.default_branch`.
Reads that ask what a branch merges into go through `resolve_base_branch(client,
task)`. Reads that judge a branch (review engine source, attestation, review configuration, the autofix-only proof's commands, script and tool config) stay on `client.default_branch` and never use the seam.
The field is frozen once a row has spawned, and only `set_base_branch` writes
it. See `docs/adr/0024-merge-target-and-trust-root-are-different-things.md`.
The review, convergence, approval and scope-guard merge-target reads take the
row's base (RFC 0020 S3a), and the codex lane follows them (S3b, #3840); the
trust roots stay on the client default. `tests/test_default_branch_seam_guard.py` classifies
every remaining `.default_branch` read in `src/`, so an unclassified one fails CI.

**Read-only roles are verified around their own turn (#4249, RFC 0024 S1).**
Every role that must not write (codex reviewer roles, the one-session
review round (`codex-review-session`, #4603; `claude-review-session` for a
Claude confirm, #4702), plan stations, engine
roles and the aggregator, the codex PLAN and FINALIZE turns, Claude confirm
roles) runs between `before()` and a `finally: verify()` of a
`cw.read_only_guard` guard owned by the row's ticket and client. The snapshot
covers HEAD, branch, index, `git status`, per-path content digests, the
authoritative `.cw/` artifacts and every ignore source; ignored caches are not
a change. A refusal outranks the turn's own result. An attributable write is
pinned under `refs/cw/read-only-role-writes/`, audited by one
`read_only_role.refused` event and only then reset; anything else is preserved
and the stage stops (`read_only_role_wrote`). One exception (#4397): an
advisory codex plan station whose write was verifiably restored (the git state
and the `.cw/` artifacts read back equal) keeps the park, which records the
write in `friction_highlights`; its output is discarded. The codex PLAN turn is an
authoring exception (#4601): it writes `.cw/plan-draft.md` and
`.cw/plan-questions.json`, which its guard leaves out of the comparison, and every
other path stays read-only for it. The codex FINALIZE turn is another (#4604): it
writes `.cw/finalize-pr-title.txt`, `.cw/finalize-pr-body.md` and
`.cw/finalize-override.md`. A refused FINALIZE turn's text is never applied, but the
comment it reported posting is still recorded. The tracker courier runs in
a scratch directory under a git-free scratch guard. Codex reviewers run
directly without a filesystem probe.
On an unchanged checkout one before and one after snapshot suffice. Recovery
rechecks a changed checkout for concurrent edits before restoring anything.
`tests/test_read_only_guard_sites.py` classifies every launch site from the
shared scan as guarded or a write role, so an unguarded new launch fails CI.

**One codex launch policy (#4594, RFC 0028 S1).** Every codex stage turn
gets its argv from `cw.codex_runner.build_codex_exec_argv` and runs under the
developer's own Codex configuration, MCP servers and tools included. cw adds
only the output plumbing and a model or effort the operator set. The fix prompt
and built-in per-role review prompts leave posting to cw
(`cw.stage_preamble.CW_POSTS_RULE`). Manifest roles and aggregation never post.
Without a manifest the REVIEW session reads the ticket and posts the validated
engine result for the pinned commit (#4712). The read-only skill writes only
its summary. cw verifies the summary against the preview digest before synthesis.
The PLAN turns, the plan stations,
the IMPL turn, the one-session review round and the FINALIZE turn post their own
(`CODEX_SESSION_POSTS_RULE`, #4601 to #4604), and cw posts nothing for those turns. The IMPL gate repair turn is told not to post. The
tracker courier (`cw.tracker_io`) is the one exception: it builds its own
narrowed argv. `tests/test_codex_launch_argv.py` drives every caller, so a
launch that bypasses the builder fails CI.

**Worker permissions.** Codex selects the sandbox and approval policy for
each launch. Claude background sessions use Claude's permission mode unless
a caller supplies one. OpenCode selects its own approval behavior. The
post-turn checkout checks cannot prevent writes outside the checkout.
See [the review guidance](CLAUDE.md#respect-the-users-operating-choices).

**Module size.** Source modules follow the package-split convention described
in `CLAUDE.md`'s "Module Size" section (`CLAUDE.md:80-101`): keep modules
under ~1000 lines, treating that as a ceiling rather than a target, and split
an oversized module into a package with an `__init__.py` that re-exports the
public surface (`cw.cli` and `cw.reconcile` follow this shape) rather than
letting individual functions or a single file grow unbounded. The same
section carries the carve-out that a reviewer must apply with the ceiling:
**cohesion beats raw count** — do not split a cohesive module just to clear
the number (its own example is `events.py`, which is large but is
shared infrastructure for a single concern), and conversely a smaller module
mixing unrelated concerns is still a smell. A module-size finding against a
cohesive shared-infrastructure module is a false positive, not a §7/§8
violation (#1486). That section owns the full prose; this document does not
duplicate it.

## §7 Principles

Each principle below is a single quotable sentence with its source. These are
the codified rules the Plan Soundness Reviewer holds plans accountable to —
read `.claude/agents/plan-soundness-reviewer.md` for how a Tier 1 finding
cites one of these.

1. Reap-policy authority: reaping is gated by an authority; the default
   `reap_policy` is `signal_only` (no destructive mutation without
   authorization, where the orchestrator session counts as the authority per
   ADR-0020); automatic reaping is opt-in. — Source:
   `docs/adr/0006-reaping-is-gated-by-an-authority.md`
2. Harvest authority / one-door result publishing: each backend has one
   designated harvest authority pushing through one validated door;
   consumers read `session.last_result` only, never transcripts. — Source:
   `docs/rfcs/0012-unified-result-publishing.md` (accepted, merged via
   PR #1446)
3. Dispatch admission, host budget: dispatch admission enforces a single
   optional host-wide ceiling on concurrent DAEMON sessions, folded into
   the per-client ceiling. — Source: `src/cw/dispatch/host_capacity.py`
4. Dispatch admission, lane occupancy: a `BLOCKED_ON_USER` task occupies its
   lane slot only while it has a live worker or an unsettled execution claim (a
   named session that is not terminal or is missing from state,
   `fix_dispatch_launched_worker`, or `launch_marker`). A parked row whose
   worker is settled frees its slot, stays parked and visible, and is released
   through ordinary dispatch admission. Three rules in `occupies_lane_slot`
   free a `BLOCKED_ON_USER` slot, and nowhere else: `terminal_sibling` (#2100),
   id-bearing `dependency_hold` (#2321), and the settled-worker park (#3774).
   Occupied count = running + blocked + signoff over the rows
   `occupies_lane_slot` accepts for the tick's session statuses. This rule has
   no per-lane opt-out: a lane's cap bounds concurrent workers, and a settled
   parked row is not a worker. — Source: `src/cw/models/tasks/store.py` and
   `src/cw/dispatch/claim/lane_stats.py`
5. Sentinel/emit contract: the Stop hook is the sole completion-event
   source; the result-publishing door emits no events and routes no
   tasks (save for one narrow, audit-only exception with no task-routing
   effect — ADR-0003 Amendment, #2439). — Source: `docs/headless-contract.md`
6. Module-size / package-split convention: modules stay under ~1000 lines;
   exceeding it means splitting into a package with an `__init__.py` that
   re-exports the public surface — except that a cohesive module serving a
   single concern (e.g. `events.py`) is not split just to clear
   the number. — Source: `CLAUDE.md`
7. cw never grants a GitHub review approval; there is no escape hatch
   without a superseding ADR. — Source:
   `docs/adr/0012-cw-never-grants-github-review-approvals.md`
8. Single state lock: every mutation of `sessions.json` goes through
   `mutate_state()`; bare `load_state()`/`save_state()` sequences are
   disallowed outside it. — Source:
   `docs/adr/0005-single-state-lock.md`
9. Branch-absence is diagnostic, not completion: branch-absence never
   routes a session to `COMPLETED`; a timed-out session with no merged PR
   reverts to `PENDING` for retry. — Source:
   `docs/adr/0009-branch-absence-is-diagnostic-not-completion.md`
10. Ticket status transitions through one seam: every `TicketTask` status
    change goes through `transition_task_status()`; direct `task.status =
    ...` assignment is disallowed. — Source:
    `docs/adr/0011-ticket-status-transitions-through-one-seam.md`
11. Complete call-site enumeration: a plan that changes what a shared helper
    returns covers every call site of that helper, or classifies the
    exceptions with evidence; the call-site set is established by grep, not
    by reading. Where the set exceeds two or three, the change routes
    through one shared seam rather than N patched sites. — Source:
    `.claude/skills/harden-ticket/SKILL.md`
12. Cross-tenant isolation filters fail closed on resolution failure: when a
    filter's purpose is cross-tenant/cross-client isolation, resolution
    failure forwards nothing and surfaces at error level — it never silently
    falls open to the unfiltered/broadcast state; fail-open is reserved for
    diagnostic-only inference, not isolation boundaries. — Source: GitHub
    #2146 (pr-channel proxy repo filtering); see `_resolve_effective_repo`/
    `relay_upstream` in `src/cw/_events_channel_base.py`.
13. Timers never destroy work: no elapsed-time or transcript-age comparison
    may mutate session status, dev-queue state, the daemon roster, or a
    worktree; time-based heuristics land as signals only, and a destructive
    act needs evidence or an operator command (the orchestrator session
    counts, per ADR-0020). The recorded exceptions are the leaked-worker
    sweep's age gate (ADR-0014 `Clarification (#3256)`) and the finished
    fix-session completion's settle delay (ADR-0014
    `Clarification (#4034)`), and the finalize CI-evidence wait's bound
    (ADR-0014 `Clarification (#4539)`, operator ruling). The idle-teammate
    completion (ADR-0014 `Clarification (#4597)`) is evidence-triggered and
    reads no age. — Source:
    `docs/adr/0014-timers-never-destroy-work.md`
14. Lock discipline: state-file locks are acquired in non-decreasing rank
    (`sessions_lock`, then STATE locks, then the review ledger lock, then a
    leaf inbox/history lock, with nothing taken under a leaf), a held lock is
    never re-entered, and no
    subprocess runs under `sessions_lock` outside the ticket-tracked
    allowlist. — Source:
    `docs/adr/0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md`
15. No unbounded serial external-call drain on the reconcile tick path: any
    new per-item external call (daemon stop, `gh`, `git`) made over a state- or
    roster-sized collection in `reconcile()` needs a per-tick cap or a
    concurrency bound, and a drain that can run long must not delay the other
    post-lock steps; surplus work is dropped only when the next tick re-finds
    it, and is otherwise carried over. Today the post-lock drain caps only
    daemon stops (`MAX_STOP_JOBS_PER_TICK`); every other post-lock job
    (`StopKind.NOT_A_STOP`: reviewer requests and conflict repairs) is uncapped by design. — Source:
    `src/cw/reconcile/deferred.py` (`MAX_STOP_JOBS_PER_TICK`, #2551;
    `run_post_lock_jobs`, `StopKind.RECOVERABLE`/`CARRIED`/`NOT_A_STOP`); GitHub #1232
16. A lockless prefetch mirrors its candidate predicate and is bounded: it
    hoists a per-candidate external read out of `sessions_lock`, so it
    derives its candidates with the same predicate as the in-lock step that
    consumes them and carries a per-tick cap and a wall-clock budget; a
    candidate it did not capture defers to the next tick, never defaults.
    — Source: `src/cw/reconcile/gate_plan_probes.py`
    (`PLAN_PREFETCH_MAX_PER_TICK`, `PLAN_PREFETCH_BUDGET_SECONDS`, #2545),
    `src/cw/reconcile/dirty_checks.py` (`DIRTY_CHECK_MAX_PER_TICK`, #2548),
    `src/cw/reconcile/probe_store.py` (`BoundedProbeStore`); GitHub #1232
    Accepted exception (#2994): the REVIEW staleness tip sweep
    (`src/cw/dispatch/review_tip_sweep.py`) is capped and budgeted, but its
    locked consumer falls back to the tip check inline, uncapped, on a
    verdict-key miss or an unreadable sweep, because the router cannot defer
    from inside the gate. The fallback is observable by a WARNING and pinned at
    zero misses on the normal path.
17. Trust the harness: cw calls out to a harness and trusts its tools,
    configuration and skills, so a change adds no cw-side sandbox, guard or
    hardening layer that restricts what a harness can do; a problem that only
    arises because this repository develops cw is solved in this repository (a
    reviewer, review extras, repository config), not in cw. It does not change
    the operator gates. — Source: GitHub #4328
18. A new PR workflow leaves its PR open with auto-merge off for a human to
    merge unless the owner opts that repository into unattended merge, and
    relaxing a stage stop never opts it in; this applies to new setups only
    (existing setups keep current behavior), and enforcement landed with #4419
    and #4424. One exception applies to every setup, existing ones included: an
    explicit `pr.auto_merge: false` on the PR's base branch or in the main
    checkout also blocks a direct merge and binds a branch that sets `true`.
    — Source:
    `docs/adr/0026-new-pr-workflows-leave-merging-to-a-human.md`
19. A queue stage stop must be enforced by the dispatcher, never by a skill
    alone (the one exception, the orchestrator not releasing a stop by explicit
    CLI command, is an ADR-0020 conduct rule). `requeue --stage`, `add --stage`
    and `add --adopt-pr` release only the stop before the stage they name, and
    none in a dispatch worker (`unreleased_stop`,
    `src/cw/dev_queue/direct_entry.py`). The stops
    before implementation and review (#4420) are checked in the stage-advance
    functions (`require_stage_entry`, `src/cw/stage_stops.py`), so a new route
    fails closed. — Source:
    `docs/adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md`
20. A training approval must apply once and change no setting; cw must offer
    to change future settings only after a complete guided run. One approval per
    stop is enforced (#4423). The offer is claimed once per run, and a person
    saves the previewed change (`src/cw/cli/guided_offer.py`, #4424). — Source:
    `docs/adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md`
21. One dispatch loop serves a state directory, and clients differ by settings
    rather than by dispatcher. — Source:
    `docs/adr/0028-one-dispatcher-per-state-directory.md`
22. One tracked skill owns each stage's procedure. Put a new reviewer
    selection condition in the shared REVIEW skill. The session follows it,
    delegates, runs fix cycles, reads the ticket and posts its own work.
    The harness builder passes the model and output-file arguments. cw
    checks the evidence independently and enforces configured stops.
    Existing exceptions shrink as stages migrate. — Source:
    [ADR-0030](docs/adr/0030-one-skill-per-stage.md)

## §8 Anti-patterns

Each anti-pattern below is the direct inversion of the same-numbered §7
principle, grounded in the same source document.

1. Destructive reap under `signal_only` with no authority sign-off —
   force-removing a worktree, stopping a daemon, or reverting
   RUNNING→PENDING without a `reap_policy: auto` lane or an explicit
   operator command (`cw doctor --reap`; the
   orchestrator session counts, per ADR-0020) behind it.
   — Source: `docs/adr/0006-reaping-is-gated-by-an-authority.md`
2. A second `session.last_result =` write path outside the RFC 0012 door —
   any new or existing writer that assigns `last_result` directly instead
   of going through `emit_result()`, bypassing first-writer-wins
   arbitration and provenance stamping. — Source:
   `docs/rfcs/0012-unified-result-publishing.md`
3. A dispatch admission check that ignores the host-wide ceiling — code
   that computes lane/client capacity without folding in
   `resolve_host_capacity()`'s fleet-wide budget. — Source:
   `src/cw/dispatch/host_capacity.py`
4. A dispatch admission check that frees a `BLOCKED_ON_USER` row's lane slot
   by any rule other than the three `occupies_lane_slot` rules in §7.4
   (`terminal_sibling`, id-bearing `dependency_hold`, settled-worker park) —
   whether by counting only `RUNNING` tasks as occupying a lane, by patching
   one call site instead of the predicate, or by calling `occupies_lane_slot`
   or `_lane_occupants_for_client` without the tick's session statuses — and so
   admits new work into a lane that is actually full of live or claimed work.
   — Source: `src/cw/models/tasks/store.py` and
   `src/cw/dispatch/claim/lane_stats.py`
5. A new completion-event source competing with the Stop hook — any code
   path that both writes a result and emits its own completion event
   instead of routing through the existing Stop-hook /
   `_apply_sentinel_to_task` seam — a narrow audit-only event with no
   completion or task-routing effect (ADR-0003 Amendment, #2439) is not
   this anti-pattern. — Source: `docs/headless-contract.md`
6. A source module silently growing past ~1000 lines with no package
   split — accreting unrelated concerns into one file instead of
   extracting helpers or splitting into a package with a re-exporting
   `__init__.py`. (Flagging a cohesive single-concern module such as
   `events.py` purely on line count is the inverse error, not
   this anti-pattern.) — Source: `CLAUDE.md`
7. `gh pr review --approve` / GraphQL `addPullRequestReview(APPROVE)` /
   REST approve call anywhere in `src/` — reintroducing an
   approval-granting path via a flag, override, or "just this once"
   workaround. — Source:
   `docs/adr/0012-cw-never-grants-github-review-approvals.md`
8. Bare `load_state()` → mutate → `save_state()` outside `mutate_state()`
   — an inlined read-modify-write that skips the exclusive file lock,
   reopening the lost-write race between the Stop hook and the
   orchestrator loop. — Source: `docs/adr/0005-single-state-lock.md`
9. Routing a task to `COMPLETED` on branch absence — inferring "the work
   shipped" from a missing dev branch instead of treating it as a
   diagnostic-only anomaly annotation. — Source:
   `docs/adr/0009-branch-absence-is-diagnostic-not-completion.md`
10. Direct `task.status = ...` assignment outside `transition_task_status()`
    — a new call site that mutates `TicketTask.status` in place instead of
    routing through the seam, re-scattering transition logic across the
    codebase. — Source:
    `docs/adr/0011-ticket-status-transitions-through-one-seam.md`
11. A touch-point list enumerated by reading rather than grepping — a plan
    or ticket naming a subset of a helper's call sites, then patching only
    those. The specificity of a partial `file:line` list is what makes a
    worker trust it, and the unnamed sites keep the old behavior as a
    silent bypass. Equally: N independent conditionals where one shared
    seam belongs, which regresses on the N+1th call site. — Source:
    `.claude/skills/harden-ticket/SKILL.md`
13. A quiet-for-N-minutes disposition — any new sweep, watchdog, deadline,
    or "resume and emit a sentinel on timeout" path that kills a process,
    stamps `TIMED_OUT`, reverts RUNNING→PENDING, parks `BLOCKED_ON_USER`,
    stops a daemon surface, or removes a worktree because a clock ran out
    rather than because evidence arrived. The ADR's recorded clarifications
    are the only exceptions, and each is evidence-triggered except one: the
    finalize CI-evidence wait (`Clarification (#4539)`) is bounded by the
    clock, and its expiry only ends the wait. — Source:
    `docs/adr/0014-timers-never-destroy-work.md`
14. Acquiring a lock against the hierarchy (a STATE lock then
    `sessions_lock`, anything under an inbox or history lock), calling a
    function that re-takes a lock the caller already holds, or adding a
    git/gh/`claude` subprocess under `sessions_lock` without a follow-up
    ticket and allowlist entry. — Source:
    `docs/adr/0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md`
15. An unbounded serial external-call drain on the tick path — a new
    per-item daemon stop, `gh` or `git` call looped over a state- or
    roster-sized collection in `reconcile()` with no per-tick cap or
    concurrency bound, or one whose slow tail delays the other post-lock
    steps (a raised cap or removed `MAX_STOP_JOBS_PER_TICK` counts). —
    Source: `src/cw/reconcile/deferred.py`; GitHub #1232
16. A lockless prefetch that drifts from, or is unbounded relative to, its
    in-lock step — a pre-lock capture that selects candidates with a
    different predicate than the in-lock consumer (capturing candidates the
    in-lock step never consumes, or omitting ones it does, so they defer
    every tick), or one with no per-tick cap or no wall-clock budget. —
    Source: `src/cw/reconcile/gate_plan_probes.py`,
    `src/cw/reconcile/dirty_checks.py`; GitHub #1232
17. Restricting the harness from inside cw — a new or widened cw-side sandbox,
    guard, tool or permission deny, stripped configuration or skills, or other
    hardening layer that narrows what a harness can do; or a change under
    `src/cw/` whose only motivating problem arises because this repository
    develops cw, where a reviewer, review extras or repository config would
    have solved it. The operator gates are not an instance of this. — Source:
    GitHub #4328
18. Silently enabling auto-merge while relaxing a stage stop, making unattended
    merge a default for new setups, or having the orchestrator or pipeline
    merge a PR that a new setup left for a human. An existing setup that keeps
    its current merge behavior is not an instance of this, except that an
    explicit `pr.auto_merge: false` on the PR's base branch or in the main
    checkout also blocks a direct merge there and binds a branch that sets
    `true`. — Source:
    `docs/adr/0026-new-pr-workflows-leave-merging-to-a-human.md`
19. Enforcing a dispatcher stop only in a skill — a queue stage boundary that
    holds only while a skill, prompt or session is there to pause it, so the
    dispatcher would advance the row without it. — Source:
    `docs/adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md`
20. Persisting a training approval as a setting, offering to automate stages
    after a partial, failed or abandoned run, or saving settings when the offer
    is declined or dismissed. — Source:
    `docs/adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md`
21. A dispatcher per client, or `--force` as a routine way to run a second loop
    against the same state directory. — Source:
    `docs/adr/0028-one-dispatcher-per-state-directory.md`
22. After resolving the REVIEW skill, a Codex harness appends a condition
    that selects another reviewer only on Codex. Passing a model argument
    in that builder is transport. Choosing who reviews there, supplying a
    fallback workflow or counting a missing capability as success splits
    the procedure across harnesses. — Source:
    [ADR-0030](docs/adr/0030-one-skill-per-stage.md)

## Reference Table

The ADRs below are not required §7 entries — listed here for completeness.
See `docs/adr/README.md` for the full index and the criteria for writing a
new one.

| ADR | Title | Status |
|---|---|---|
| [0000](docs/adr/0000-native-supervisor-migration.md) | Migrate session lifecycle to `claude --bg` + supervisor | Accepted |
| [0001](docs/adr/0001-parked-tasks-pin-their-session.md) | Parked tasks pin their Session | Accepted |
| [0002](docs/adr/0002-blocker-retry-policy-pair.md) | Blocker carries an explicit retry policy | Accepted |
| [0003](docs/adr/0003-stop-hook-canonical-completion-signal.md) | Stop hook is the canonical worker-completion signal | Accepted |
| [0004](docs/adr/0004-stage-events-on-orchestrator-bus.md) | Stage-transition events on the orchestrator event bus | Accepted |
| [0007](docs/adr/0007-reconcile-cadence-and-ownership.md) | Reconcile cadence and ownership: on-demand, ticker, or daemon primary runner | Deferred |
| [0008](docs/adr/0008-tracker-resolution-is-a-typed-seam.md) | Tracker resolution is a declared descriptor, not bespoke code | Proposed |
| [0010](docs/adr/0010-live-dashboard-extends-orchestrate-watch.md) | The live work dashboard extends `cw orchestrate watch`, not a new surface *(superseded by `cw board`; the name was reused by #2693)* | Accepted |
| [0013](docs/adr/0013-agent-delegated-ticket-work.md) | Provider-portable ticket work is agent work; cw keeps one GitHub-only programmatic client | Accepted |
| [0015](docs/adr/0015-voided-finding-suppression-is-content-anchored.md) | Voided-finding suppression is content-anchored, never positional | Superseded by RFC 0028 D-19 |
| [0016](docs/adr/0016-ledger-claim-matching-is-gated-and-measured.md) | Ledger claim matching ships gated and measured, never on by default | Accepted |
| [0020](docs/adr/0020-the-operator-is-the-orchestrator-session.md) | The operator is the orchestrator session; a human is escalated to only for product or scope forks | Accepted |
| [0024](docs/adr/0024-merge-target-and-trust-root-are-different-things.md) | The merge target (`TicketTask.base_branch`) is not the trust root (`client.default_branch`) | Accepted |
