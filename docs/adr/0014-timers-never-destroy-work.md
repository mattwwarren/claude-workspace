# Timers never destroy work

**Status:** Accepted — implemented (process-kill-timeout removal)
**Amended by:** [ADR-0020](0020-the-operator-is-the-orchestrator-session.md) — "operator" means the orchestrator session; a human is escalated to only for product/scope forks.
**Driven by:** operator-reported work and telemetry loss from timer-driven
kills; the long tail of patches trying to make time-based reaping safe
(#215, #265, #314, #326, #340, #384, #543, #544, #545, #756, #918, #976,
#1020, #1054, #1061, #1277, #1445, #1471) — each a better guess at *when* a
timer may kill, none of which fixed the structural problem that elapsed time
is not evidence of death.
**Builds on:** [ADR-0006](0006-reaping-is-gated-by-an-authority.md) (reaping
is gated by an authority — this ADR narrows *what may even be proposed*),
[ADR-0003](0003-stop-hook-canonical-completion-signal.md).

## Decision

No timer may destroy work. Elapsed wall-clock time and transcript quietness
are **signals for the operator**, never triggers for a disposition. Every
code path where a timeout expiry killed a process, stamped `TIMED_OUT`,
reverted RUNNING→PENDING, parked `BLOCKED_ON_USER`, stopped a daemon
surface, or removed a worktree is removed:

- the **stalled sweep**'s wall-clock budgets (`headless_timeout_by_*`),
  retry-cap park, finalize-blocked park, and liveness-veto machinery;
- the **idle watchdog** (`idle_watchdog_*`, confirm-before-reap counter,
  git-salvage, silently-idle park) and its post-lock salvage passes;
- the **Stop hook**'s budget-expiry `TIMED_OUT` transition — a sentinel-less
  headless Stop now defers unconditionally;
- the **codex executor**'s wall-clock kill deadline — executors are spawned
  with `wall_clock_budget_seconds=None` and `proc.kill()`-on-timer is
  unreachable;
- the config/CLI surface for all of the above (`--timeout`, the budget and
  cap keys — stripped with a warning from existing configs).

## What remains (and why it is allowed to act)

Dispositions survive only when driven by **evidence**, not clocks:

- **Phantom sweep** — the surface is absent from the daemon roster: the
  process is already gone; nothing is killed. Still gated by `reap_policy`
  (ADR-0006, default `signal_only`) with the mass-reap outage guard and
  spawn grace.
- **Foreign-result completion / emitted-sentinel routing / local harvest** —
  a terminal result or sentinel exists, or the local PID has exited:
  constructive completion of finished work.
- **Operator commands** (`cw spawn close`, `cw doctor --reap`, ticket
  delete) — an explicit operator command is the authority (the orchestrator
  session counts, ADR-0020).

## The signal that replaces the timers

The operator still needs to know when a worker looks wrong. That class of
signal is preserved and made multi-dimensional instead of one-dimensional
(bare elapsed time):

- the liveness-bucket ladder (RFC 0008 W2) latches transcript-staleness
  transitions and emits `session.liveness_changed`;
- a crossing into the **top bucket** by a session that is still in the
  daemon roster, has emitted **no sentinel**, and is **not awaiting a
  subagent** emits one edge-triggered `SESSION_NEEDS_ATTENTION`
  (`paused_status=session_unresponsive`) plus a push notification —
  and mutates nothing;
- `cw queue-peek` remains the rich advisory surface (age, idle gap,
  sentinel, PR state) recommending WAIT/PEEK/STOP to the orchestrator;
- the escalation latch, dispatch-loop dead-man's switch, and
  `cw dev-queue wait`'s ATTENTION exit codes are unchanged.

## Invariant

1. No code path may compare elapsed time or transcript age against a
   threshold and, on exceedance, mutate session status, the dev queue, the
   daemon roster, or a worktree. Thresholds may only debounce or delay
   *signals* and *re-checks*.
2. A destructive act requires evidence (roster absence, recorded terminal
   result, dead PID) or an explicit operator command — and remains subject
   to ADR-0006's `reap_policy` gate where applicable.
3. New health heuristics land as signals (events / notifications /
   advisories) first; promoting one to an automatic disposition requires a
   new ADR superseding this one.

## Consequences

- A genuinely hung worker occupies its lane slot until the operator acts on
  the distress signal. This is the accepted trade: an occupied slot is
  recoverable; killed in-flight work and lost telemetry are not.
- `SessionStatus.TIMED_OUT`, `ReapReason.WALL_CLOCK_BUDGET`/`IDLE_STALL`/
  `STALLED_RETRY_CAP_PARKED`, and related enum values remain for
  deserializing historical state/events but are no longer produced.
- The `tasks.py` terminal backstops still heal legacy `TIMED_OUT` rows
  (including `complete_timed_out_merged_tasks`).
- Two transcript-age vetoes predated this ADR's acceptance and survived it:
  #1406 (`session.sentinel_liveness_vetoed`, the `BlockedResult` catch-all in
  `_route_blocked_result_to_task`) and #1281
  (`session.sentinel_stage_mismatch_vetoed`, the already_refused fall-through
  in `_sentinel_mismatch_veto_candidate`). #2405 audited and remediated both
  for clients opted into the per-client rollout flags:
  no transcript-age comparison decides a `FAILED`/`PENDING`/`BLOCKED_ON_USER`
  transition on either path. The catch-all now shares #2401's
  `_requeue_blocked_result_under_cap` attempt cap (its liveness event is
  retired, kept only for deserialization); the stage-mismatch veto is gated
  solely by `sentinel_mismatch_veto_cap`, with transcript staleness kept as a
  diagnostic payload field.

## Clarification (#2910): the tick's bounded read-only fetch

A hung `git fetch` (an ssh child waiting on a credential-agent prompt)
stalled `dispatch_tick` for every client. Ticket #2910 authorizes one
narrow timer on the tick path: a bounded, read-only `git fetch` (and
`git ls-remote`), through the tick fetch gate (`cw.worktree._tick_fetch`:
15 s per call, 30 s per tick, a 120 s per-client backoff after a timeout).
That authorization is the ticket's operator ruling. This section records
it; it does not claim the ADR text above, read literally against
ARCHITECTURE §8 #13, already permits the kill. The conditions are:

- Expiry kills one `git fetch` / `git ls-remote` child; an `ssh`
  grandchild may outlive the killed child, since `subprocess.run(timeout=)`
  signals only the direct child. The call degrades to freshness unknown,
  exactly like a failed fetch: no row is parked, reverted or stamped, no
  `ticket.needs_sync` is recorded, no freshness-block latch is touched, no
  worker is killed, no daemon surface is stopped and no worktree is removed.
  The only outputs are one WARNING per distinct failure per client for the
  life of the loop process, and, for a fix-agent dispatch, a one-line
  friction note in the fix agent's prompt.
- The read-only claim covers `fetch` and `ls-remote` only. A killed fetch
  can leave repository-internal, non-worktree state: objects, `FETCH_HEAD`,
  tracking refs, maintenance output such as the commit-graph, and at worst
  a stale ref lock that makes the next fetch fail loudly. It never touches
  the index or a working tree.
- Within `cw.worktree._run_git` and the tick fetch gate, mutating commands
  never carry a timer: `git pull`, `git merge` (the tick's auto fast-forward
  is a local, untimed `merge --ff-only`), `git submodule update` and
  `git push`. `_run_git` refuses a timeout on any verb other than `fetch`
  and `ls-remote`.
- The tick fetch gate does not apply outside a dispatch tick (interactive
  the former `start` command, operator commands, a worker's `cw review converge verify-tip`).
- Two older, separate timer mechanisms exist and are not part of this
  clarification: the changelog-repair recipe
  (`cw.reconcile.review_recipes.repair_git`) runs `git fetch`, `git ls-remote`,
  `git push --force-with-lease` (`_T_NET`, 120 s) and `git rebase`
  (`_T_REBASE`, 300 s) with timeouts inside the tick's reconcile pass, in a
  disposable scratch tree, mapping expiry to typed dispositions (a push
  expiry is `push_outcome_unknown`, never retried); and `cw doctor`'s
  `git ls-remote` is a short-timeout read-only probe. Both predate #2910.
  This clarification neither widens nor authorizes them.

## Clarification (#3256): the leaked-worker sweep's age gate

The leaked-worker sweep's absent arm (#2670,
`cw.reconcile.leaked_workers`) stops a daemon roster worker only when its
roster `startedAt` is at least `LEAKED_WORKER_GRACE_SECONDS` (180 s) old.
Read literally, that is an elapsed-time comparison gating a roster mutation,
so it is an exception to invariant 1. This section records it; it does not
claim invariant 1 already permits it, and it is not a general license.

- **The trigger is evidence (invariant 2).** No cw session names the worker,
  and its `cwd` is strictly inside a configured client's cw worktree base.
- **The age is part of that evidence, not a debounce.** A `spawn_bg` worker
  is on the roster before cw records its session, so absence from cw state
  only means "orphaned" once the spawn-to-record window has passed. The
  clock alone never stops a worker: a worker that fails either evidence test
  is spared at any age.
- **Fail closed on every unevidenced case.** A worker with no or an invalid
  `startedAt`, a non-cw or out-of-base `cwd`, or any worker while
  `clients.yaml` is unreadable, is spared. `cw doctor` reports spared workers
  older than the grace as the advisory `spared-unrecorded-workers` (#3257);
  stopping them stays an operator act (`claude stop <short_id>`).
- **What stays forbidden.** The sweep never touches session status, the dev
  queue, or a worktree, and no other code path may gate a roster stop (or
  any other mutation) on age under this section. Any other age-gated
  destructive act still needs a new ADR (invariant 3).

## Clarification (#3885): the review-engine completion check's bounded process group

The review-engine `completion_check` (codex lane, manifest key) runs a
repository-declared checker between the role turns and the aggregation turn. It
is bounded by `completion_check.timeout_seconds` (default 300, at most 900).
That bound is authorized by operator ruling on #3885, and the codex PLAN origin-sync fetch is a second consumer, authorized by operator ruling on #3465. Like the #2910
Clarification, this section records that authorization; it does not claim the
ADR text above, read literally against ARCHITECTURE §8 #13, already permits it.

A bound on a child process cw itself launches does not destroy work, and it is
not the quiet-for-N-minutes disposition ARCHITECTURE §8 #13 forbids, for four
reasons:

- **(a)** The bounded process is a cw-launched subprocess, not a session, a
  row or a worktree.
- **(b)** Nothing is reverted, stamped `TIMED_OUT` or removed on expiry. The
  only effect is a blocked round that surfaces as `agent_block` and parks the
  row; an operator requeue releases it and re-runs the round.
- **(c)** The checker's result is a pure function of the reviewed head, so a
  killed run loses no operator evidence and no worker work.
- **(d)** The bound is declared in the manifest, capped at 900 seconds, and
  kills only that process group.

## Clarification (#4034): the finished fix-session completion

The finished fix-session sweep (`cw.reconcile.fix_session_finished`)
completes a live FIX-purpose DAEMON session and queues its surface stop.
Among its gates is a transcript-age comparison, so read literally it gates a
status mutation and a daemon stop on elapsed time. This section records it as
an exception class. It rests on the #4034 ticket's Expected bullet 1 ("a fix
session whose turn has ended gets completed, or a reconcile backstop
completes it, without an operator") for automatic action, and on the
operator's R1 resolution on #4034 for the evidence shape. Choosing a
clarification over a signal-first sweep or an observation latch was the plan
author's technical call, recorded as such, not an operator ruling. It is not a
general license.

- **The trigger is evidence (invariant 2).** The harness's own roster entry
  for the session reports `state == "done"` (the shape confirmed from a real
  capture, R1: `state: "done"`, `status: "busy"`), with no truthy
  `waitingFor`, for a FIX-purpose DAEMON session that a RUNNING dispatch row
  names in `fix_dispatch_session_id`. No `status` value is read or required.
- **The ages only delay; the evidence triggers** (the #2715 wording, not
  #3256's). Here the age is not evidence. The transcript quiet time
  (`sentinel_unrouted_check_seconds`) and the `agent_spawn_stamp` drain check
  are settle delays, necessary and never sufficient. A session failing the
  roster test is spared at any age. Without roster `done`, no clock acts.
- **Fail closed on every unevidenced case.** A missing or unknown transcript
  age, no roster entry, a missing `state` or `sessionId`, a `waitingFor`
  value, or a session that may be newer than the roster capture
  (`session_may_postdate_roster`) all spare the session. The
  `_background_work_still_draining` veto is fail-open by design: no readable
  stamp means "do not suppress", which matters because the stamp observed on
  #4034 was in the cleared shape. It can only delay and never evidences
  anything, so it is not one of the fail-closed gates.
- **Scope.** FIX-purpose DAEMON sessions with an outstanding RUNNING dispatch
  row, and no other purpose or origin.
- **Recoverable.** The sweep writes no queue row. The existing fix-dispatch
  completions phase then moves the row from RUNNING to PENDING on the same
  tick, the routine per-cycle unpark (`unproductive=False`, #2075), and a
  fresh REVIEW round runs. Nothing removes a worktree or reverts a row into a
  worse state. The only stop is of a worker the harness reports finished, the
  same stop the Stop hook issues at a normal completion, queued post-lock.
- **Residual risks, named.** A session between tool calls reports a harness
  `state` other than `done`, so it is spared. A session waiting on a
  background task is protected by `_background_work_still_draining`, which
  sees only `agent_spawn_stamp` snapshots (written by the Agent pre-hook and
  by Stop-hook `background_tasks` snapshots). A background Bash or Monitor
  wait that no Stop has snapshotted is not seen; for it the sweep relies on
  harness `done` plus the settle delay.
- **Latency.** If the cause is the `background_tasks` return in
  `cw signal-stop`, the stamp holds the sweep off until it is older than
  `fix_loop_await_deadline_minutes` (30 min), so a release about 31 minutes
  after the last deferring Stop is expected, not a miss. With the stamp in
  the cleared shape, the release comes after the 300 s settle delay.
- **What stays forbidden.** This does not authorize idle-timeout disposition
  of any other purpose, any worktree removal, or any `status`-based trigger.
  Any other age-gated disposition still needs a new ADR (invariant 3).

## Clarification (#4268): a quality gate job has no time limit

Every quality gate and every `git push` a worker runs at the impl, review, PR
and finalize sites runs as a gate job (`.claude/scripts/gate_job.py`): a
detached process the worker starts, then polls. No path ends a gate job because
time passed. One cut-off outside gate jobs remains: the fallback call on a host
without the job runner (`gate_not_run`, never a failed gate). cw's Python
repair-path deadlines on repo hooks and checks are gone (#4269; see below).

- **Poll waits bound a wait for evidence only.** A poll call waits up to 160s
  for a gate job, and a `confirm-job` status poll up to 20s, then returns and
  says what to run next. Neither ends the job, and neither is a verdict.
- **A lost job is evidence, not a timer.** The runner reports a job lost when
  its process is dead with no result; three lost jobs for one gate park
  `gate_not_run`. Nothing passed or failed, so nothing is regressed or charged.
- **Not on gates.** These bounds remain and are not gate clocks:
  `completion_check.timeout_seconds` (#3885), network and non-hook `git`/`gh`
  calls, and CI `timeout-minutes`.
- **Agents.** No agent spawn has a wall-clock limit either: a spawn that
  returns an error or no result is `agent_block`, and a hang is surfaced by
  liveness signals, never ended by elapsed time.

## Clarification (#4269): a repair-path command has no time limit

The conflict-repair recipes run as a detached repair job, one per repository,
started after the lock and harvested on a later tick. The repair and verify
commands, the CHANGELOG freeze gate, and `cw worktree changelog-sync`'s hooked
merges and commit run with no deadline.

- **Slow is a signal.** A job older than the sum of
  `repair_timeout_seconds` and `verify_timeout_seconds` (600 s for the
  CHANGELOG recipe), or one whose command group outlived it, pages
  `session.needs_attention` (`paused_status: repair_job_slow`) once. Nothing is
  killed; the operator decides (`kill -INT <pid>` cancels it).
- **A lost job is evidence, not a timer.** A job whose process ended without a
  result is `repair_job_lost` before its push step and `push_outcome_unknown`
  after it.
- **What stays bounded.** Network `git`/`gh` calls and local plumbing keep
  their deadlines; none runs a repo hook.

## Clarification (#4539): the finalize CI-evidence wait's bound

Headless claude finalize waits for a mapped CI check that is pending or missing
and not proven required on the base branch (`auto-dev-finalize.md` Step 4d item
2c). The bound on that wait rests on an operator ruling of 2026-12-23. This ADR's
text did not already permit it.

- **The bound.** 30 minutes in all, in foreground `gh event listen` slices of at
  most 240 seconds.
- **What expiry does.** Expiry of the wait ends only the wait and reaches the same `awaiting_ci_evidence` park the run takes today; it destroys nothing and charges no attempt.
- **What arms.** Neither an event nor the clock arms auto-merge. Only the state
  read does, and evidence that permits arming auto-merge is bound to the exact
  SHA passed to the arm; any head move invalidates it.
- **What stays forbidden.** This authorizes no other timer. Codex FINALIZE and
  every Python path still have no wait.

## Clarification (#4597): sessions only idle teammates hold open

An idle teammate stays in `background_tasks`, so a worker whose result is staged
or routed never completes. Two paths now complete it, the Stop hook and a
reconcile backstop. Both act on observed state plus a recorded result, never on
elapsed time.

- **Evidence, Stop hook.** This session's own headless Stop, a staged or routed
  result, only teammate entries in the payload, and a job state in which every
  agent and shell has finished.
- **Evidence, backstop.** A routed result, a roster entry with
  `status == "idle"` and nothing awaited, and a job state read on that tick that
  shows a teammate in flight, `tempo == "idle"`, and at least one agent, all
  finished. The fresh `tempo` spares a lead woken after the roster capture.
- **The 2 s second read can only delay.** It must agree with the first read, so
  it can withhold a completion and never causes one. The backstop reads no clock
  and no transcript age. Its roster-age check only spares a session the roster
  capture may be too old to describe.
- **Fails closed.** A missing or unexpected field, file or roster entry leaves
  the session as it was.
- **Authority.** The backstop is an automatic disposition. It rests on the
  operator's two resolutions on #4597 (2026-12-28): the first directs the
  backstop and its evidence, the second adds the `tempo` check and limits it to
  sessions stranded by a teammate. Every other consumed result stays page-only.
- **What stays forbidden.** This authorizes no timer and no other disposition.

## Alternatives considered

- **Keep timers but route everything through `signal_only`.** Rejected: the
  retry-cap park, finalize-blocked park, and Stop-hook budget path were
  structurally exempt from the ADR-0006 gate, and even the gated paths
  yanked tasks out of RUNNING — state churn that cost work and telemetry
  without killing the process.
- **Better thresholds / more veto heuristics.** Rejected: seventeen tickets
  of threshold tuning preceded this ADR; one-dimensional elapsed time keeps
  misclassifying healthy long runs.
