---
name: cw-session-watch
description: Reliably determine whether a cw dispatch session has ended and what its exit status was (sentinel.status, blocker.reason, PR url, dev-queue routing). Use after `cw dev-queue add` / `cw dev-queue run --once`, or any time you spawned a daemon session and need to know its outcome without manually grepping events and transcripts. Triggers on "did 167 finish", "what was the exit status", "is the session done", "check on the session".
model: haiku
---

# cw Session Watch

Reliably answer two questions about a cw dispatch session:

1. **Has it ended?** (`cw session` reports the live status from cw state)
2. **What was the exit status?** (the AUTO_DEV_RESULT sentinel via
   `cw session result` + the dev-queue routing decision via
   `cw dev-queue status`)

This skill replaces the manual flow of grepping `inbox.jsonl` + locating the
right claude transcript + regex-extracting the sentinel block — that flow
silently misses sessions, mis-parses sentinels (the `<<<` / `>>>` markers are
ordered counterintuitively), and forgets to cross-reference dev-queue
routing.

## When to use

- After `cw dev-queue add <ticket> && cw dev-queue run --once`
- After `cw spawn ...` or any other path that creates a daemon session
- When the user asks "did 167 finish?" / "what was the exit?" / "is X done?"
- When you previously dispatched something and need to surface its outcome

Do **not** use this skill for interactive sessions. They do not emit worker
result sentinels or go through dev-queue.

## Required tools

This skill is built entirely on first-class `cw` inspection subcommands — no
external scripts:

- `cw session list --ticket <id> --client <c> --json` — resolve a ticket to its
  session id (stable JSON contract).
- `cw session show <ref> --json` — full session state, including `status`,
  `branch`, `claude_session_id`, `worktree_path`, and `last_result` (the parsed
  sentinel).
- `cw session result <ref>` — just the `last_result` sentinel JSON (exit 1 if
  none recorded).
- `cw session wait <ref> [--until ...] [--timeout SECS]` — block until the
  session reaches a terminal status; replaces any hand-rolled poll loop.
- `cw dev-queue status --client <c> --json` — the orchestrator's per-ticket
  routing decision (`completed` / `failed` / `pending`).

All five are read-only; none mutate cw state.

### Resolving a ticket to a session id

`cw session list` **excludes terminal sessions by default** (completed /
timed_out). A session you dispatched in the past may already be terminal, so a
robust resolve tries the running set first, then each terminal status. Run
the lookups in order, each as its own Bash call, and stop at the first one that
prints a non-empty JSON array; the session id is the `id` of its first
element (call it `<SID>` below and substitute it literally):

| Try | Command |
|---|---|
| 1. running set | `cw session list --ticket <T> --client <C> --json` |
| 2. completed | `cw session list --ticket <T> --client <C> --status completed --json` |
| 3. timed out | `cw session list --ticket <T> --client <C> --status timed_out --json` |

All three empty means no session was found for this ticket/client (typo,
wrong client, never spawned).

`--client` is recommended when the same ticket id could exist for multiple
clients. Omit it only if you're sure there's no collision.

## Execution

### Mode A — One-shot lookup (default)

Use when the session was dispatched in the past and you want to know its
current status (which may still be running if it hasn't terminated).

Resolve `<SID>` with the lookup above; if all three lookups are empty, report
"no session for <ID>" and stop. Otherwise:

```bash
cw session show <SID> --json        # status + last_result (sentinel) + branch
cw session result <SID>             # sentinel JSON only (exit 1 if none yet)
cw dev-queue status --client <client> --json   # per-ticket routing decision
```

**Reading the `status` field** from `cw session show`:

- `active` / `idle` / `backgrounded` — still running; no terminal outcome yet.
- `completed` — terminal; inspect `last_result` for the sentinel.
- `timed_out` — terminal; a legacy status on old rows, since cw no longer times
  sessions out (see the timed-out salvage below before recommending
  re-dispatch).

`cw session show` exits 1 if the ref doesn't resolve; all three lookups
returning empty means no spawn was ever recorded for that ticket/client.

### Mode B — Wait until done

Use when you've **just** dispatched and want a single notification when the
session terminates.

**Primary: subscribe to the operator channel.** Instead of blocking on a poll,
subscribe to `cw-operator` (see the
[operator channel](../../../docs/operator-channel.md) doc for wiring) and
react to the terminal `task.transition` push for this ticket (pushes are live
only, so check `cw dev-queue tasks` once after subscribing in case it already
fired) — read
`disposition` off its payload for the outcome (`shipped` / `blocked` /
`no_op` / etc., see the Common Patterns table below), then confirm with `cw
session show <SID> --json` as usual. **Handle `cancelled` as its own case:**
a `cancelled` `task.transition` forwards through the channel but always
carries `disposition: null` — that means the session was cancelled with
nothing to report, not an error and not a value to silently coerce into some
other outcome.

### Fallback: Poll Ladder

Use when the channel server is down. Resolve the id once (it's still active),
then block on `cw session wait` — it polls cw state internally every few
seconds, so no manual `until` loop and no `Monitor` + `tail -F | awk` pipe.

> **Why not a hand-rolled poll loop or `Monitor` + `awk`:** `awk`'s block
> buffering + `exit` action means a matching event can sit unflushed while
> Monitor times out (confirmed broken in practice 2026-05-26: two parallel
> dispatches both had matching inbox events while the awk filter hit the
> 1-hour deadline). `cw session wait` is the blessed path — it reads cw state
> directly and returns the moment the status flips.

Resolve the id first, then read `id` from the first element of the printed
JSON and substitute it for `<SID>`:

```bash
cw session list --ticket <T> --client <C> --json
```

Run the wait as its own call via `Bash` with `run_in_background: true`; the
harness notifies you when the process exits:

```bash
cw session wait <SID> --timeout 3600     # exit 0 completed, 1 timed_out, 124 hard timeout
```

Then read the outcome:

```bash
cw session show <SID> --json
```

`--timeout` is how long this command waits, nothing more: exit 124 leaves the
session running, so start the wait again. The default is 300s, which is too
short for a dispatch session.

#### Multi-session Mode B (parallel dispatch)

When you've dispatched multiple tickets in parallel and need to wait on all of
them, resolve each session id via `cw session list --ticket` per ticket —
**never** parse `cw list` (see "DO NOT" below).

Run one lookup per ticket (here 265 and 270; repeat for every ticket in the
wave), each as its own Bash call, and note each printed `id` (`<SID1>`,
`<SID2>`, ...):

```bash
cw session list --ticket 265 --client claude-workspace --json
```

```bash
cw session list --ticket 270 --client claude-workspace --json
```

Then start one wait per session, each as its own background call:

```bash
cw session wait <SID1> --timeout 3600
```

```bash
cw session wait <SID2> --timeout 3600
```

When every wait has exited, surface each result with its own call:

```bash
cw session show <SID1> --json
```

Why per-ticket lookup, not `cw list`: `cw session list --json` returns the
session id keyed to the ticket — a stable contract. `cw list` is
human-readable and unstable (see below).

#### DO NOT: parse `cw list` to find session ids

`cw list` is the human table view. Do not script against it — use
`cw session list --json` (or `cw session list --ticket ... --json`), which is
the structured contract.

**Wrong:** piping `cw list` through `grep` and `awk` to pull session ids out
of the table. It produces garbage that pollutes the polling loop.

Why this fails:

1. `cw list` is whitespace-aligned columns with a header row and no stable
   anchoring.
2. `awk '{print $NF}'` grabs the last column — typically the human-readable
   "SINCE" field (e.g. literal `"now"`), not the session id.
3. `awk '{print $4}'` still parses the header row on the first hit and
   silently breaks the moment column order changes.
4. The polling loop then asks `wait now` (or some header fragment) forever;
   sessions complete in the background but the harness never gets a completion
   signal. Observed in practice 2026-05-26 on a parallel dispatch of
   #265/#270/#246 — caught only when the user noticed manually.

Use `cw session list --ticket <id> --client <client> --json` per ticket
instead. Its JSON output is a stable contract; `cw list` text is not.

**Coverage gotcha:** if the session emits a `crashed:true` `session.completed`
with no `claude_session_id` (the reconcile-race regression — see "Salvaging
crashed-but-actually-ran" below), `cw session wait` WILL still exit (the status
flips to `completed`), but `last_result` will be absent. Always inspect
`cw session show --json`; if it shows `status: completed` with a null
`claude_session_id` and no `last_result`, run the worktree-dir-scan salvage.

### Reporting the result

After a successful lookup, report the outcome in a structured form. Read the
sentinel from `last_result` (via `cw session show --json` or `cw session
result`):

- **If `status == "shipped"`**: PR url + fix cycles + ticket cleared.
- **If `status == "blocked"`**: blocker.reason + recovery_hint + next_actions
  (what unblocks it, which the orchestrator then does).
- **If `status == "no_op"`**: explain why no work was needed (often "already
  done in upstream PR" or similar).
- **If the queue transition is `cancelled`**: this is an operator-initiated
  task cancel (`cw spawn close` / `cancel_ticket`), not a sentinel outcome —
  `disposition` is always null. Report "cancelled, nothing to report" rather
  than waiting on a sentinel or treating the null as an error.
- **If the session `status` is `timed_out` and no sentinel was recorded**:
  this is a legacy row; the session never emitted a sentinel.
  **Before recommending re-dispatch, check the impl branch for un-PR'd
  commits** — sessions routinely complete impl + push + run gates, then time
  out at the Stage 3/4 boundary (between reviewers finishing and `gh pr
  create`). Salvage path in that case is for the orchestrator to finalize the
  PR itself, not redispatch. See "Salvaging timed-out impl" below.
  Additionally, inspect the `branch_state` field on the `session.timed_out`
  event (via `cw event tail --type session.timed_out --json`):
  - `"absent_no_merged_pr"` — **anomaly**: worker died before push or branch
    was force-deleted. No artifacts left. Investigate before re-dispatching;
    pure retry churn will not fix a dead worker.
  - *(key absent)* — branch still on origin, or check unavailable (fail-open).
  See [`session-disposition.md §5a`](../../../docs/session-disposition.md#5a-branch-absence-anomaly-on-session_timed_out-808)
  for the full rationale (branch-absence ≠ merged).
- **Always include the dev-queue routing**: `cw dev-queue status --client
  <client> --json` is the cw orchestrator's final routing decision
  (`completed`, `failed`, `pending` for retry). It's the source of truth for
  whether the ticket needs another dispatch tick.

### Common patterns

| Sentinel status | session status | queue routing | meaning |
|---|---|---|---|
| `shipped` | `completed` | `completed` | PR merged or auto-merge armed; ticket done |
| `blocked` (retry_eligible: true) | `completed` | `pending` | Recovery needed (e.g. sync main); will redispatch on next tick |
| `blocked` (retry_eligible: false) | `completed` | `failed` | Orchestrator triages per blocker.recovery_hint (requeue / regress / fix / close; escalate only a product/scope fork) |
| `no_op` | `completed` | `completed` | Nothing to do (e.g. already shipped upstream) |
| `validation_failed` | `completed` | `pending`/`failed` | Producer-side sentinel bug; check attempts vs 3-cap |
| `premises_pending_verification` | `completed` | `pending` | Session surfaced premises; verify and re-dispatch |
| `ambiguities_pending_resolution` | `completed` | `pending` | Session needs more info; resolve and re-dispatch |
| (none) | `timed_out` | `pending` | Legacy status; cw no longer times sessions out. **Check impl branch first** — often impl shipped, only Stage 3/4 transition lost. Otherwise redispatch. |
| (none) | `completed` + `claude_session_id: null` | `pending` | **Reconcile-race regression.** Session actually ran fine; cw lost track. Scan worktree transcript dir for the latest sentinel (see "Salvaging crashed-but-actually-ran"). |
| (none — always `disposition: null`) | any | `cancelled` | Operator-initiated task cancel, not a sentinel outcome. Report "cancelled, nothing to report"; don't wait on a sentinel. |

If you see a combination not in this table, surface the full sentinel + the
queue routing in your report and file the bug yourself — that's likely a defect worth a ticket.

## Salvaging crashed-but-actually-ran

Triggered by: `cw session show --json` reporting `status: completed` AND a null
`claude_session_id` AND no `last_result`.

**Root cause (regression as of 2026-05-26):** the reconcile sweep in
`src/cw/reconcile/` uses `claude agents --json` as its sole liveness
oracle (post-#269 multiplexer removal). A `claude --bg` spawn has a
register-with-daemon window of >1 second. If reconcile runs in the same
dispatch tick that just spawned a session, the daemon hasn't yet
registered it and reconcile marks it phantom → records a `completed` status
with `crashed: true` and no `claude_session_id`. The actual session keeps
running and emits a real sentinel; cw just isn't listening anymore.

When you see this pattern, the actual work might be complete. Triage:

```bash
# Find the most recent transcript in the worktree's claude project dir.
# cw session show --json gives worktree_path; the transcript dir mirrors it.
TX_DIR=~/.claude/projects/-home-matthew--cw-wt-<encoded-worktree>-auto-dev-<ticket>
ls -t $TX_DIR/*.jsonl | head -1
# Parse the last AUTO_DEV_RESULT sentinel from that transcript (sentinel
# markers are <<<AUTO_DEV_RESULT ... AUTO_DEV_RESULT>>>).
```

If a recent transcript exists with a valid sentinel, the dispatched work
completed normally — cw's tracking is just wrong. Treat the sentinel as
authoritative: act on `shipped` / `blocked` / `premises_pending_*` etc.
exactly as the routing table prescribes.

If the worktree has commits ahead of main on `dev/<ticket>-<slug>`,
run the timed-out-impl salvage steps below to finalize the PR yourself.

**Filing the regression:** if this fires, link the report to the reconcile
race tracking ticket (search open issues for "reconcile race phantom
spawned" or similar). The fix is to either (a) add a registration grace
window before reconcile reaps a session, or (b) check `claude agents --json`
+ verify-by-PID-still-alive before declaring phantom.

## Salvaging timed-out impl

Before recommending a redispatch after a `timed_out`-with-no-sentinel session,
run this triage — it routinely turns a "lost session" into a 5-minute
PR-open that the orchestrator performs itself:

```bash
# 1. Are there commits on the dev branch beyond main?
git -C <main-repo> log --oneline --all --since="<spawn_time>"
# Look for: dev/<ticket>-<slug> branch with commits ahead of main

# 2. If yes, verify gates locally on the impl branch
git -C <main-repo> fetch origin dev/<ticket>-<slug>
# (impl worktree at `.claude/worktrees/agent-*` may already have the branch
#  checked out — `cw session show --json` reports worktree_path; use it if so)
cd <impl-worktree>
uv run ruff check src/ tests/
uv run mypy src/
uv run pytest tests/ -q
```

Before opening the PR, replicate `ship-it.md` Step 3a's gate check (this
recovery path has no `$TITLE` of its own, so derive it from the commit
subject about to be used below). Print the changed files first:

```bash
git -C <impl-worktree> diff --name-only origin/main...HEAD
```

Then substitute the commit subject for `<commit subject>` and the printed file
list (one path per line) for `<changed files>`:

```bash
TITLE='<commit subject>'
CHANGED_FILES='<changed files>'
GATE_FIRES=false
if printf '%s' "$TITLE" | grep -qE '^(feat|fix)\('; then
  if printf '%s\n' "$CHANGED_FILES" | grep -q '^src/'; then
    GATE_FIRES=true
  fi
fi
EXTRA_LABEL_ARGS=""
```

If `$GATE_FIRES` is `true` and the changed-file list doesn't already include
`CHANGELOG.md`, apply the same decision tree as `.claude/commands/ship-it.md`
Step 3a before opening the PR — add a real `[Unreleased]` entry by default,
or, only as a deliberate escape hatch, `gh label create no-changelog ... ||
true` and set `EXTRA_LABEL_ARGS="--label no-changelog"`. Do not duplicate or
re-derive the decision tree here; cross-reference `ship-it.md` Step 3a so the
two copies can't drift.

Open the PR. It prints the PR URL; the number after `/pull/` is `<PR#>`:

```bash
# 3. If gates green, open the PR with auto-merge
gh pr create --base main --head dev/<ticket>-<slug> \
  --title "<commit subject>" --body "<body>" ${EXTRA_LABEL_ARGS}
```

Then print the verified local HEAD, the commit the arm is pinned to:

```bash
git -C <impl-worktree> rev-parse HEAD
```

Substitute the printed 40-hex SHA for `<head-sha>` (keep the single quotes) and
the PR number for `<PR#>`, then arm. `arm-automerge` accepts only a full 40-hex
SHA and passes it to `gh pr merge --match-head-commit`; any other value
(a branch name, a prefix, or a `<head-sha>` left unsubstituted) is rejected
with exit 2 before any gh call, which lands in the `*)` arm below and arms
nothing. The script prints its own JSON result on stdout:

```bash
~/.claude/scripts/prep_pr_finalize.py arm-automerge <PR#> --repo-path <impl-worktree> --head-sha '<head-sha>'
arm_status=$?
case "$arm_status" in
  0) if gh pr view <PR#> --json state | grep -Eq '"state": ?"MERGED"'; then cw dev-queue remove <ticket> -c <client>; else echo "auto-merge armed; PR remains open pending merge"; fi ;;
  3) echo "auto-merge disabled via .claude/project-config.yaml (pr.auto_merge: false) — leaving PR open for manual merge" ;;
  1) echo "auto-merge arm failed — leaving ticket queued" ;;
  *) echo "arm-automerge refused (exit $arm_status): reason on stderr above; NOT arming auto-merge, PR left open (this is not a pr.auto_merge: false opt-out)" ;;
esac
```

This pattern fires whenever the dispatch session is in Stage 3 (reviewers
running) or between Stage 3 and Stage 4 (`gh pr create`) when the
reconcile sweep kills it. The impl + tests + commits + push all completed;
only the PR-open step is missing. The orphaned worktree at
`.claude/worktrees/agent-*` will still hold the branch checked out.

If commits exist but gates fail, the planner-side work was incomplete —
redispatch is correct, but consider posting the partial state to the issue
as context so the next attempt doesn't redo the same exploratory work.

## Notes / caveats

- `cw session` reports what cw state knows. If a session is still running but
  hasn't emitted Stop yet, `status` shows `active`/`idle` and `cw session
  result` exits 1 (no result yet). The reconcile sweep (per-tick) detects a
  dead session by its absence from the daemon roster, never by elapsed time.
  `timed_out` is a legacy status on old rows.
- The sentinel markers are `<<<AUTO_DEV_RESULT ... AUTO_DEV_RESULT>>>` —
  `<<<` opens, `>>>` closes. (Counterintuitive; ad-hoc grep usually has it
  backwards.) cw parses and stores the result in `last_result`, so prefer
  `cw session result` over re-parsing the transcript.
- If `claude_session_id` is null on a terminal session (common for
  `timed_out`), no sentinel will have been recorded — that's expected, not a
  bug.
- `cw session list/show/result/wait` and `cw dev-queue status` are all
  read-only; none mutate cw state.
