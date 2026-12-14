---
name: cw-queue-peek
description: In-flight inspection of RUNNING cw dev-queue sessions — for each, computes age, idle gap, last sentinel status, and PR state, and recommends WAIT / PEEK / STOP via a peek-stop ladder, then the orchestrator keeps a session alive or closes it via `cw spawn close` once the STOP evidence holds. Use when watching a parallel dispatch wave, when a session is running long, or when you suspect a session is stuck (post-PR-merge wait, tool denial, retry loop). Triggers on "peek the queue", "what's running", "check long-running sessions", "is anything stuck", "should I stop session X".
model: haiku
---

# cw Queue Peek

Inspection of in-flight dev-queue sessions. Surfaces stalls and stuck
sessions before they hit the 60-min hard timeout, so the orchestrator can
stop wasteful work early (running `cw spawn close` itself once the STOP
evidence holds) and re-dispatch productively.

This skill is the **in-flight** counterpart to the orchestrator event bus
(`cw event tail --type session.needs_attention --type session.timed_out`,
which surfaces a session's exit/attention state after it ends) and
`cw-validate-result` (which inspects what a finished session produced). Use
`cw-queue-peek` *during* a wave to decide what to do with long-running
sessions.

## When to use

- Watching a parallel dispatch wave where one or more tickets are running long
- A session is past its expected wall-clock and you want to know if it's still progressing
- A PR was merged but the worker session is still alive (the canonical "stuck post-create" pattern)
- A check during orchestration of a queue ("anything need attention?"), run
  at a checkpoint, not on a timer; with the `cw orchestrate watch` Monitor
  armed, no periodic peeks
- Right before considering a `cw spawn close` — verify the peek confirms it's stuck

Do **not** use this skill for:

- Post-mortem on a session that already ended — tail the event bus
  (`cw event tail --type session.needs_attention --type session.timed_out`)
  for its exit/attention state, or use `cw-validate-result` for the sentinel
  content. For timed-out sessions, check the `branch_state` field on the
  `session.timed_out` event: `"absent_no_merged_pr"` flags a worker that died
  before push (an anomaly); absent key means ordinary slow timeout.
  See [`session-disposition.md §5a`](../../docs/session-disposition.md#5a-branch-absence-anomaly-on-session_timed_out-808).
- Deciding what to do with the sentinel result — use `cw-followup`
- Interactive (USER-origin) sessions started via `cw start` — they don't go through dev-queue

## Required tool

The skill calls `cw queue peek`, which reads `~/.local/share/cw/dev_queue.json`,
locates each RUNNING task's claude transcript jsonl, parses last-emitted sentinel
+ last activity timestamps, and calls `gh pr view` to resolve PR state.

The `cw queue peek` command never stops sessions itself — it only reports. The
orchestrator closes the session itself once the report's STOP evidence holds
and the death checks pass (see "Acting on recommendations" for which
`cw spawn close` form).

## Execution

### Default — one-shot peek for a client

```bash
cw queue peek --client claude-workspace
```

Output is a table with one row per RUNNING task, plus one row per parked task and per COMPLETED shipped PR with a failing required check. Columns:

| Column | Meaning |
|---|---|
| `ticket` | Ticket ID |
| `session` | First 12 chars of the cw session ID |
| `att` | Attempt counter (≥2 means dispatcher retried) |
| `age_m` | Minutes since the worker's first message in the transcript |
| `idle_m` | Minutes since the worker's last assistant message |
| `stage` | `stage_reached` from the last emitted sentinel |
| `status` | `status` from the last emitted sentinel |
| `pr` | PR number the session owns: its sentinel PR, the row's own `pr_url`, or a `gh pr create` PR verified on the ticket's branch in the client's repo; only a `gh pr create` the session ran with a non-error result counts, and evidence older than the session's claim is ignored; otherwise empty |
| `pr_state` | OPEN / MERGED / CLOSED / UNKNOWN (via `gh pr view`) |
| `recommend` | WAIT / PEEK / STOP / STOP-OR-PEEK, or RED_SHIPPED_PR |

Rows recommended non-WAIT print a reason on the next line. A "Suggested
stops" footer prints the exact `cw spawn close` invocation for STOP rows.
A `RED_SHIPPED_PR` row is not a stop candidate and has no transcript to peek: the session finished. Its reason line names the PR, the failing required checks and `cw dev-queue recover-red-pr <T> -c <C>`; run that command, never `cw spawn close`.
A `WAIT` row that carries `fix_agent_session` is a row held by the fix loop: its `session` column names the fix agent and its reason line is printed. To stop a stalled fix agent, use `cw spawn close <that id>`.

### JSON output

```bash
cw queue peek --client claude-workspace --json
```

For orchestrator subagents or wave-monitor automation that needs to act on
the recommendation programmatically.

### All clients

Omit `--client` to peek across all clients. Useful for cross-project wave
monitoring.

```bash
cw queue peek
```

## Peek-stop ladder

The command's recommendation is computed from this ladder. Higher rules win:

1. **Stuck post-PR-merge**: `pr_state == MERGED` and `idle_min > 5` → **STOP**.
   The canonical "worker forgot to exit" pattern. PR has shipped; further
   compute is wasted. A PR link the session merely read (a file, issue or log)
   is never attributed, so it cannot trigger this rule. Only a `gh pr create`
   the session ran with a non-error result counts, and evidence older than the
   session's claim is ignored. A command whose shell syntax cannot be read for
   certain (for example ANSI-C quoting, more words after a command substitution, or a
   quoted substitution whose end is unclear) is not
   counted, so a real create written that way also shows no PR. The same holds
   for a create the shell may skip: right of `||`, in an `if` or loop body or a
   `case` arm, after an `exit` that may succeed, or right of a `&&` whose list
   goes on to `||`. A PR created by a child
   or wrapper (`/prep-pr` then `/ship-it`'s `gh pr create`, which may not appear
   in the parent worker's transcript) shows `pr: null` until the sentinel
   carries it; do not read the resulting "idle Nmin, no PR" reasons as worker
   faults.
2. **Healthy Stage-5 wait**: `status == shipped` and `pr_state == OPEN`:
   - `idle_min ≤ 15` → **WAIT** (auto-merge waiting for CI)
   - `idle_min > 15` → **PEEK** (CI may be hung; check `gh pr checks <n>`)
3. **Approaching timeout**: `age_min > 55` → **STOP** (60-min hard ceiling
   imminent — close cleanly or accept the auto-timeout).
4. **Retry loop**: `unproductive_attempts ≥ 3` → **STOP** (systemic, not
   transient). Reads `unproductive_attempts`, not raw `attempts` — mirroring
   the dispatch admission gate's #1750 signal, since raw claim count no
   longer implies failure (#1727/#1768).
5. **Long stall without PR**: `idle_min > 15` and no PR → **STOP-OR-PEEK**
   (inspect the transcript tail before stopping — could be tool denial or
   model-side hang).
6. **Moderate stall without PR**: `idle_min > 7` and no PR → **PEEK** (check
   for tool denial or rate-limit).
7. **Mature session**: `age_min > 45` → **PEEK** (verify still progressing).
8. **Normal range**: `age_min > 30` → **WAIT** (in expected range).
9. **Early**: anything else → **WAIT** (early/healthy).
10. **Liveness gate (applied last, to every STOP above)**: if `idle_min ≤ 2`,
    any STOP verdict from rules 1-9 above is downgraded to **PEEK** with a
    caveat appended — a session demonstrably writing to its transcript is
    never told to stop, regardless of which rule fired. `idle_min` unknown
    (`None`) does not trigger this — same "no signal ≠ healthy" rule as the
    stage-high-water gate. Fixed in #2044 after rules 3 and 4 were each
    found capable of STOPping a live session (rule 3 read no idle signal at
    all; rule 4's pre-#2044 form only checked subagent activity, not the
    main session's own `idle_min`).

**Clean-mode convergence exemption (#2787).** A ticket on a client configured
`review.convergence: clean` runs a review stage that is long by design: full
re-review after every fix cycle, then an independent confirmation round. The
age rules (3 and 7) therefore do not apply while the new-finding curve falls
and the session is demonstrably live (idle at or below the peek idle threshold,
7 minutes). The exemption mirrors `queue_peek_convergence` in the code and is
restricted to the age-based verdicts: the idle-stall rules (5 and 6) and the
retry-loop rule (4) still fire, and the liveness gate in rule 10 is kept. A long
review stage with a falling new-finding count is healthy; a stalled or idle one
is still a PEEK or STOP signal. A stalled confirmation round is a peek signal,
never a cw-imposed timeout.

Rule 3's STOP reason text says "approaches" when `age_min` is still below
the referenced 60-min ceiling and "exceeded" once it's at or past it — same
rule, wording reflects how far past the trigger the session actually is.

## Cost framing

- Peek is free (~30s, no API calls beyond `gh pr view`).
- Per-session worker burn: roughly $0.05-0.15/min when actively producing.
- 30-min wasted ≈ $2-5; 60-min wasted ≈ $4-10.
- False-positive STOP cost: lose WIP, re-dispatch ≈ $2-5 + 30 min. The
  liveness gate (rule 10, #2044) exists specifically to head off this cost
  on live sessions.

Bias: peek aggressively (free), stop conservatively (real cost on false
positives). Only stop when the peek confirms the session can't produce
useful work.

## Row/session mismatch: wait vs. wedge

A dev-queue row reading `pending`/`blocked` while its resolved session shows
`active` looks identical for two opposite-severity conditions (#2077):

- **A true wedge**: the session stopped making progress and the row is stuck
  behind it.
- **A healthy self-resolving race**: the dispatcher already released its own
  claim on this ticket (the pre-claim occupancy screen, or a genuinely-live
  `HookContextConflictError` deferral) because the SAME ticket's own live
  session is genuinely working and still holds the per-ticket worktree — not
  the mismatch's fault, and it clears on its own once that session finishes.
  A `dispatch.tick` event with `skip_reason=worktree_occupied` for the ticket
  is the dispatcher's own record of this.
- **A routed-but-never-completed orphan**: the session already routed its
  result (doctor class `wedge/active-routed-result-stranded`,
  `sentinel_partial_route_consumed`) but a Stop with background work still
  running left it ACTIVE, so it never finishes and does NOT clear on its own.
  `cw dev-queue approve` / `requeue` close it once its worker is confirmed
  gone, or `cw spawn close --confirmed-dead <id>`.

Do not default to "wedge" on the mismatch alone. Corroborate with the SAME
liveness signals `cw queue peek` and `cw doctor`'s wedge detector already
compute:

- `idle_m` at or below `IDLE_LIVE_MAX_MIN` (`src/cw/queue_peek/ladder.py`,
  "demonstrably writing," #2044) — the session is actively producing.
- The session's `surface_ref` present in the daemon roster, and/or
  `Session.liveness_bucket` (`cw.reconcile.liveness._classify_liveness_bucket`,
  consulted by `cw doctor`'s wedge checks) reading live/active rather than
  stale-in-roster or roster-absent.

A live, writing session that also passes roster corroboration is **WAIT**,
never a wedge — closing it destroys real in-progress work to "fix" a state
mismatch that was never broken. Only read the mismatch as a true wedge when
`idle_m` crosses the ladder's existing stall thresholds (rules 5/6 above) OR
the session is absent from the roster altogether — the same evidence the
ladder's rule 10 liveness gate already requires before any STOP.

## Acting on recommendations

`cw queue peek` never executes stops; the orchestrator does. For each STOP row
whose evidence holds (the ladder verdict survived the rule 10 liveness gate, or
the PEEK follow-up confirmed the stall), run:

```bash
# Stop the session — ONLY after the death checks below (flag BEFORE the id)
cw spawn close --confirmed-dead <session_id>

# Remove the queue task if no retry is wanted
cw dev-queue remove <ticket_id> -c <client>

# OR leave the queue task so a future tick can re-dispatch
```

The footer's bare `cw spawn close <session_id>` is deliberately
classifier-gated (`src/cw/cli/spawn.py`); `--confirmed-dead` is the form an
allowlist rule like `Bash(cw spawn close --confirmed-dead*)` matches, and it
asserts the session is already terminal. Use it only after verifying death:

- the session is absent from `~/.claude/daemon/roster.json`,
- its transcript is flat (no new records), and
- no live process remains.

"The work is done" (a merged PR, a clean sentinel) is **not** death evidence.

For a **stalled-but-live** STOP row (still in the roster, a process alive, e.g.
the stuck post-PR-merge pattern), run the bare `cw spawn close <session_id>`
yourself. That requires the human to have allowlisted it (permission settings
are the human's, not yours to change); if it is not allowlisted, surface the
STOP recommendation with the evidence instead of working around the gate.

Decide remove-vs-leave from the ticket's state: leave the task when the stall
looks transient (a future tick re-dispatches it); remove it when the ticket is
obsolete or a duplicate. Report what was closed afterwards.

Always close the session **before** `cw dev-queue remove` — see #317 for why
(removing first races against the dispatcher loop, which can spawn att+1
between the remove and the close).

## What this skill cannot diagnose

- Whether the worker is *correctly* on the right path (only sentinel + PR
  state visible — not "should this be a no_op")
- Whether code being produced is high quality (post-mortem via review)
- API rate-limit state (no visibility into model-side throttling)
- CI failure reasons (the script reports PR_state OPEN/MERGED/CLOSED; deeper
  CI inspection requires `gh pr checks`)
- **A live session whose task has no `claude_session_id` *and* no `surface_ref`**
  (both None — can persist across attempts before reconcile backfills them).
  Peek can't resolve the transcript, so `stage`/`status`/`age_m`/`idle_m` come
  back null and `recommend` is a bare `PEEK` with reason "no transcript
  timestamps — verify session is alive." That is a **blind** signal, NOT a
  stall — do not stop the session on it. Fall back to scanning the worktree's
  claude project dir directly (newest `*.jsonl`, line-growth for liveness, last
  `AUTO_DEV_RESULT` for stage/status). Tracked by #817; see
  `docs/session-disposition.md §4`.

## Reading att / status transitions (advance vs churn)

A rising `att` and a `running → pending` flip are **stage mechanics**, not
churn — auto-dev bumps `att` and requeues on every stage transition
(plan → impl → review → ship), each ending in an `AUTO_DEV_RESULT` sentinel.
Churn requires **all three**: no terminal sentinel + no new worktree commits +
fast death. A single att bump preceded by a sentinel is a healthy advance. Use
this skill's `stage`/`status`/`recommend` for the verdict, not the raw counter.
Full contract: `docs/session-disposition.md §4`.

## Related skills

- `cw event tail --type session.needs_attention --type session.timed_out` —
  durable exit/attention state for finished or stalled sessions. The bus is
  emitted automatically by reconcile (idle/timeout
  watchdog), so it supersedes a dedicated session-watch skill.
- `cw-validate-result` — post-mortem sentinel + PR inspection
- `cw-followup` — react to a finished session's sentinel result
- `cw-smoke-test` — end-to-end dogfood validation
