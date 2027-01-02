# cw dev-queue Dispatch Runbook

Operator procedure for driving `cw dev-queue` dispatch end-to-end: enqueue,
dispatch, monitor, handle gates, and clean up. For the sentinel/disposition
contract the monitoring step reads, see
[`docs/session-disposition.md`](session-disposition.md). For the full
`AUTO_DEV_RESULT` schema and event taxonomy, see
[`docs/headless-contract.md`](headless-contract.md).

## Before you start

This page is the detailed reference for a session that runs the queue. If you are
setting up, start with a recipe:

- [One issue](recipes.md#one-issue-guided), with no dispatcher.
- [A managed queue](recipes.md#managed-queue-agent-issued-ticks), one tick at a time.
- [A connected dispatcher](recipes.md#connected-dispatcher) that keeps running.

`cw guide` prints a shorter guide that matches your installed version.

| To | Read |
|---|---|
| Stop new work, or stop the dispatcher | [Self-healing dispatch](#self-healing-dispatch-cw-dev-queue-serve) and [Supervised re-exec](#supervised-re-exec-serve---supervised-3726) |
| Run the dispatcher and both channel servers | [Running everything: `cw up`](#running-everything-cw-up-4358) |
| Recover after your session ended | [When the operating session exits](#when-the-operating-session-exits) |
| Recover a stopped or failed ticket | [Handle gates by sentinel status](#5-handle-gates-by-sentinel-status) and [Which verb for which park](#which-verb-for-which-park-2692) |
| Clean up a finished ticket | [Cleanup after terminal](#6-cleanup-after-terminal-ordering-matters) |
| Roll back a setup or a cw version | [Recipes](recipes.md) and [Roll back to an older version](INSTALL.md#roll-back-to-an-older-version) |

### Upgrading session state from before v22

1. Check `cw dev-queue status --json` for zero running tasks across all
   clients. Stop the supervisor and other writers before upgrading.
2. On the upgraded build run `cw migrate-sessions`. The preview reads
   the local file without changing it. If there are no interactive rows,
   skip confirmation.
3. Review every listed ID. If any session still needs work, keep the
   service stopped and resolve it on the prior build. Ordinary saves
   refuse to remove these rows. To retire exactly the reviewed set,
   run `cw migrate-sessions --confirm <digest>` with the preview digest.
   A changed file requires a fresh preview.
4. Keep the private `.sessions.json.v22-<digest>.backup` and matching
   JSON audit beside `sessions.json`. For recovery, stop all writers,
   preserve the current file and inspect the backup with the prior build
   in isolation before reconciling any subsequent changes.
5. Restart `cw dev-queue serve` on the upgraded build with the original
   configuration. Verify a single dispatcher owns the lock.

---

## 1. Pre-dispatch: fast-forward main

The freshness gate in `dispatch_tick` skips a ticket with:

```
WARN: main behind origin, ticket skipped
```

A **pure-behind** local `main` is auto-fast-forwarded by the gate itself
(`--auto-ff`, on by default on both `run` and `serve`; pass `--no-auto-ff`
to restore the legacy block-only behavior). In every other state the gate blocks
until the orchestrator fixes the checkout: a dirty checkout, `ahead`/`diverged`, or a
detached or non-main HEAD (see §9). To fix:

```bash
git -C <client-repo> pull --ff-only
```

`cw dev-queue refresh-all` fast-forwards every configured client repo in one
shot (untracked files are ignored — `ff-only` never rewrites the working
tree). It still refuses a repo whose checkout has uncommitted **tracked**
changes or is not on the default branch.

cw reports a client that stays blocked. After
`freshness_block_attention_threshold` (default 5) consecutive blocked ticks,
a `session.needs_attention` event fires with `paused_status:
freshness_block_escalated`. It appears in `cw event tail` and on the operator
channel.

**In-tick fetches are bounded (#2910).** Every read-only `git fetch` the tick
runs (the freshness gate's, the claim path's through `create_worktree`, and
the fix agent's) goes through one fetch gate: 15 s per call, 30 s per tick in
total, and a 120 s per-client backoff after a timeout. A fetch that times out,
or that the gate skips (`fetch skipped: tick fetch budget spent` /
`fetch skipped: client is backing off after a fetch timeout`), reads as
freshness unknown: the tick proceeds and dispatches, with no
`ticket.needs_sync` and no freshness-block latch change. The
`freshness_check_skip` WARNING is logged once per distinct failure per client
for the life of the loop process, not once per tick (the dedup is not re-armed
when a later fetch succeeds). The tick's auto-fast-forward is a local
`git merge --ff-only origin/<default>` with no timer, since the gate's fetch
has already updated that ref. Two calls stay unbounded because they mutate a
checkout: `git submodule update` on the claim path, and `refresh-all`'s
`git pull --ff-only` (an operator command).

Known limits of the gate (tracked as follow-ups filed from the #2910 PR's
deferred-review-findings block):

- **The numbers.** A 30 s fetch cap plus the default 30 s tick sleep is 60 s,
  which stays under `TICK_STALE_SECONDS` (90 s). The 120 s backoff is 4
  default ticks. The 60 s covers the gate's own `fetch`/`ls-remote` calls
  only: the changelog-repair recipe's network git carries its own 120 s
  timers outside the gate and is neither charged to the 30 s budget nor
  subject to the 120 s backoff. Aligning those read-only legs with the gate
  is tracked as a follow-up from the PR's deferred-review-findings block.
- **In-memory state.** The budget and the backoff map live in the loop
  process only. A loop restart clears the backoff, and a backoff expires by
  itself after 120 s.
- **Orphaned `ssh`.** `subprocess.run(timeout=)` kills only the `git` child.
  An `ssh` grandchild waiting on a credential prompt can outlive it, so each
  backoff expiry can raise another prompt (at most one per client per 120 s).
  Fixing it needs a process-group kill.
- **Large or slow fleets.** A fleet that spends the 30 s tick budget skips the
  clients later in the iteration order for that tick, and their freshness
  reads unknown. A skipped claim-path fetch degrades like a failed one: a
  reused worktree is not refreshed, and a missing local branch is created from
  the default start point (from `origin/<base>` for a row with a base, fetched
  through the same bounded fetch) instead of resuming pushed history.
  A fetch granted less than the 15 s per-call timeout because the tick budget
  is nearly spent can time out against a healthy remote. That timeout is
  charged to the budget and starts the client's 120 s backoff (4 default
  ticks) like any other, so its claim-path fetches are skipped too during the
  window and its freshness reads unknown.
- **Claim-path submodule update.** `git submodule update --init --recursive`
  stays unbounded (it mutates a checkout), so a credential prompt there can
  still stall the tick.

---

## 2. Enqueue

```bash
cw dev-queue add <TICKET-ID> [<TICKET-ID> ...] --client <client> \
  [--scope small|large] [--priority <n>] \
  [--lane <lane>] [--signoff operator] [--hold-finalize] \
  [--stage plan|impl|review|finalize] [--base <branch>]
```

- `-s/--scope` sets `TicketTask.scope_hint` (default `None`). One effect:
  - **Escalate-only approval gating**: at a `plan_pending_approval` /
    `review_pending_approval` sentinel, a `large` hint forces the operator
    approval gate, and a `small` hint is used only when the sentinel omits
    its own tier — a hint can ADD the gate, never remove it (`large` from
    the sentinel always wins). `--scope large` is the operator's own "gate
    this ticket" flag: an opted-in human gate (like `--signoff operator` and
    `--hold-finalize`) that the gate recipes never release and the
    orchestrator never approves — it notifies the human (ADR-0020).
- `-p/--priority` — higher dispatches sooner. An already-queued row's
  priority can be edited in place with `cw dev-queue move <T> -c <client>
  --priority <n>` (`--to <lane>`, alias `--lane <lane>`, re-lanes it in the
  same call) — no cancel+requeue needed; it takes effect on the next
  claim evaluation with no other action required.
- (The former `-t/--timeout` wall-clock budget override was removed with the
  process-kill timeouts — see ADR-0014. Sessions are never dispositioned on
  elapsed time; a quiet worker surfaces via the liveness distress signal
  instead.)
- `--lane` — target lane (must be declared for the client; default
  `default`). Move a pending ticket later with `cw dev-queue move <T> -c
  <client> --to <lane>` (`--lane <lane>` is an alias of `--to`).
- `--signoff operator` — require an explicit operator signoff before this
  ticket ships (see below). This is a gate the human opts into, so it stays a
  human's to clear (ADR-0020).
- `--base <branch>` — the merge target for this row instead of the client's
  default branch. The branch must already exist on origin. See
  [Enqueue on an epic base](#enqueue-on-an-epic-base---base-rfc-0020-b1-3783).
- `--hold-finalize` — stop this ticket before an unattended finalize (see
  below). A boolean switch, not a value option.
- `--stage plan|impl|review|finalize` — enqueue the ticket directly at a
  given pipeline stage instead of the default `plan` (GitHub #1682). Shares
  the exact same vocabulary and per-client pipeline-membership check as
  `requeue --stage` — see "Requeue at a different stage" (§7) for the
  vocabulary's origin. An unrecognized value fails loudly at parse time (exit
  code 2, no row inserted); a value not declared in the client's pipeline
  raises before the row is written. Closes a recovery gap: a row removed with
  `cw dev-queue remove` can be re-added directly at the stage it was parked
  at, instead of `add` → `cancel` → `requeue --from-cancelled --stage <x>`.
  A re-added row has crossed no stop, so on a lane with operator stops the
  command refuses when a stop lies before an earlier stage than `<x>`. Re-add it
  at the stage the refusal names (#4423); see
  [Stops before implementation and review](#stops-before-implementation-and-review-4420).

### Review-feedback handoff

`--review-feedback-file` carries one typed external review report on a single
implementation-stage queue row. Its JSON identity is the pair `repo` and
`pr_number`; `repo` must be a GitHub `owner/repo` slug, `pr_number` must be
positive, `reviewed_sha` must be a full 40-character lowercase commit SHA, and
`captured_at` must be a timezone-bearing ISO-8601 timestamp. `report` is kept
verbatim, must contain non-whitespace text, and is limited to 64 KiB in UTF-8.
Unknown fields and invalid values are rejected without repair.

Example `/path/to/review-feedback.json`:

```json
{
  "repo": "owner/repo",
  "pr_number": 42,
  "reviewed_sha": "0123456789abcdef0123456789abcdef01234567",
  "captured_at": "2026-11-04T12:30:00Z",
  "report": "Review report text, preserved verbatim."
}
```

Enqueue exactly one ticket at IMPL with:

```bash
cw dev-queue add <TICKET-ID> --client <client> --stage impl \
  --review-feedback-file /path/to/review-feedback.json
```

The option requires explicit `--stage impl` and exactly one ticket ID. It does
not generically bypass the open-PR dispatch gate: a pending PLAN/IMPL row whose
ticket already has an unrelated open PR can still be parked as
`stale_dispatch_gate`. A payload that identifies the exact open PR, on a row
at IMPL, is the explicit repair exception described below.
For an existing parked row, attach the report while requeueing it at IMPL:

```bash
cw dev-queue requeue <TICKET-ID> --client <client> --stage impl \
  --review-feedback-file /path/to/review-feedback.json
```

Before either form, read the live identity and head from the repository root,
and put those exact values in the feedback file:

```bash
gh repo view --json nameWithOwner --jq .nameWithOwner
gh pr view <PR-N> --repo <owner/repo> \
  --json number,headRefOid,headRefName,url
git rev-parse origin/<headRefName>
```

Require `number`, `url`, `headRefName`, and `headRefOid` to identify the same
`<owner/repo>#<PR-N>`, and require `headRefOid` to equal both
`reviewed_sha` and the branch tip. The attach/requeue form updates the existing
row atomically; the pre-dispatch gate releases it only for a row at IMPL whose
payload's repo and PR number identify the open PR found on that branch.

A non-green PR adopted with `--adopt-pr` needs no file: this payload is
the same `ReviewFeedback` shape that `--adopt-pr` synthesizes from the live
PR, and `--adopt-pr <N> --stage impl --review-feedback-file` takes this file
in place of the synthesis. Both share the Stage 2 guard; see "Adopt an open
human PR" below.

Both forms carry the report and its exact reviewed head. Stage 2 repeats the
live repository/PR, worktree, branch, and local-`HEAD` checks above and blocks
with `review_feedback_stale` on any mismatch; it never fetches, resets, or
re-bases to make the values match.

**Worktree routing.** Dispatch provisions the ticket's worktree on the row's
recorded branch, else `<prefix>/<ticket>` (`resolve_feature_branch`);
`create_worktree` reuses, fast-forwards, or rebuilds it from `origin/<branch>`.
`recover-red-pr` and `--adopt-pr` repairs therefore land on the PR branch: an
adopted row records the PR head branch (#2948), and a pipeline-shipped PR is
already on the conventional branch. Plain `add` and
`requeue --stage impl --review-feedback-file` record no branch, so they probe
`<prefix>/<ticket>` and work only for a PR on that branch; otherwise Stage 2
blocks with `review_feedback_stale`. The `--adopt-pr <N> --stage impl
--review-feedback-file <file>` form is the workaround only when the ticket has
no row, because `--adopt-pr` refuses a ticket that already has a row. For an
existing row on a non-conventional branch there is no in-place route today;
removing the row (`cw dev-queue remove <T> -c <C>`) and then adopting it
discards its attempt and cost history, so it is not recommended. This is
tracked in #3026.

**Lifetime.** The payload belongs to the IMPL round. It is kept across an IMPL
park and resume (`requeue`, `--reset-attempts`). It is cleared when the row
leaves IMPL by any route (advance to review, salvage stamp,
`requeue --stage <non-impl>`, regress to PLAN), whatever set it. A later IMPL
entry (a finalize self-heal regress, or `requeue --stage impl --regress` after
a review MUST_FIX) therefore starts with no feedback. The one exception is a
REVIEW regress into IMPL (#3694): the blocking REVIEW verdict's MUST_FIX findings
are delivered from the worktree's `.claude/review-verdict.json`, with or without a
PR, for claude-native and codex IMPL runs only; opencode receives nothing
(RFC 0018 D-4). Held evidence-gap findings (#3862) are delivered too. On the
claude-native clean-mode lane the findings come from the newest ledger round
(`.cw/review-convergence/round-<n>-verdict.json`) whose verdict holds a held
finding, not the last round, because the loop does not carry a held finding into
later rounds. That delivered `reviewed_sha` is pinned to the head that round
reviewed, so it can be older than the worktree's HEAD by design: the worker
verifies against current HEAD. An unsettled decision contest held in ANY listed
ledger round withholds a later round's gap finding (`withheld (not_blocking)`)
until `cw review settle`, matching the codex-lane contest rule. Decision contests
and operator checklists are not delivered. A claude-native park that posts the
`## Blocking Review Findings` comment (`review_blocked`, `plan_deviation`,
`review_confirm_must_fix`) is delivered too (#3762):
`cw post-comment` saves the redacted comment body, capped at 64 KiB and stamped
with the ticket and the head at post time, to `.cw/review-park-findings.json`,
and a REVIEW regress into IMPL delivers that text (it wins over a codex verdict
or a clean-mode ledger round on the same worktree). Parks that post no such
comment (`review_operator_actionable`, `review_not_converging`) and re-emitted
terminal stops save nothing and stay withheld. Every successful
`cw review workspace init` (a new or resumed round, in either mode) deletes the
file, so a new REVIEW attempt starts clean and a session that parks rewrites it.
The rule never checks the file against HEAD, so the worker verifies it as it does
any delivered finding. Residual: a park followed by a plain `requeue` straight to
FINALIZE, with no REVIEW attempt in between, keeps the file, so a later
FINALIZE-to-IMPL regress would deliver that park's text; the override route to
FINALIZE is guarded by `must_fix_override`. A fix outside the plan's files still needs
`cw dev-queue approve <T> -c <C> --scope-drift <paths>`. To repair the PR then,
attach a fresh head-pinned file with `requeue --stage impl
--review-feedback-file`. That applies to adopted rows too: they have no plan,
so without feedback Stage 2 parks `plan_missing`; and if the row's own PR is
still open with no `adopted_pr_url`, the pre-dispatch gate parks it as
`stale_dispatch_gate` rather than releasing it, since a row without feedback is
not the repair case. A fresh file on a row at IMPL satisfies both. One exception
(#3248): a non-adopted row regressed into IMPL after reaching REVIEW or FINALIZE
owns the open PR on its own branch, so the gate releases it at its first claim
with no feedback; see `docs/headless-contract.md`, "The `stale_dispatch_gate`
Disposition".

**Known limitation.** The clear is prospective. A row written before this
change that is already at REVIEW or FINALIZE still carries its old feedback; if
it is regressed to IMPL (finalize self-heal or `--regress`) it parks
`review_feedback_stale` at Stage 2, and a plain `requeue` parks it again. The
way out is `cw dev-queue requeue <T> -c <C> --stage impl --review-feedback-file
/path/to/fresh.json` with a payload built against the current head (the
identity steps above).

### The operator-signoff gate (RFC 0007 Phase 3, #990)

A ticket with signoff configured parks at the ship checkpoint — the
REVIEW→FINALIZE transition — in queue status `AWAITING_OPERATOR_SIGNOFF`
instead of advancing unattended. Resolution precedence: per-ticket
(`add --signoff operator`) > per-lane (`LaneConfig.signoff`) > global
(`default_signoff` in `orchestrator.yaml`, default `"none"` = no gate).

- Clear the gate with `cw dev-queue approve <T> -c <client>`. Approving a
  REVIEW-stage plan/review gate on a signoff-configured ticket re-routes it
  to `AWAITING_OPERATOR_SIGNOFF` instead of advancing — run `approve` a
  second time to clear it.
- `cw dev-queue wait` exits **4** for a signoff-parked ticket, and for every
  other human-kept gate (a finalize hold, a stage stop, a `scope_hint: large`
  approval gate) (§4).
- A signoff-parked row is escalation-eligible (§11.2) but is NOT eligible
  for re-dispatch until approved.

### The proactive finalize hold (RFC 0011 A3, #1160)

A ticket with the hold armed stops at the same ship checkpoint — the
REVIEW→FINALIZE transition — but parks in queue status `BLOCKED_ON_USER` with
disposition `finalize_gate_held`, rather than `AWAITING_OPERATOR_SIGNOFF`.
Resolution precedence: per-ticket (`add --hold-finalize`) > per-lane
(`LaneConfig.finalize_gate`) > per-client (`ClientConfig.finalize_gate`) > global
(`default_finalize_gate` in `orchestrator.yaml`, default `"auto"` = no hold).

Use it when you want a ticket to reach a reviewable state and then *stop*,
full stop — as opposed to `--signoff`, which is a second signature slot on a
ticket you already intend to ship.

Precedence, exactly:

- flag on (any config / probe / tier) → **HELD**, including Small-scope
- flag off, lane/client/global `finalize_gate: manual` → **HELD**, including Small-scope
- flag off, config `auto`/unset, availability probe unavailable → held by the
  RFC 0011 A5 probe's own mechanism, not this one
- flag off, config `auto`/unset, probe available → **unchanged** (Large blocks
  at the approval/signoff gate as today; Small auto-advances as today)
- hold armed **and** `--signoff operator` set → a single park,
  `BLOCKED_ON_USER` / `finalize_gate_held`; the hold wins outright and the row
  is never double-parked

Operating notes:

- Release via `cw dev-queue approve <T> -c <client>`. That is the only command
  that clears it — an operator-initiated approve is permitted to release the
  hold (it is a gate the human opted into, so releasing it stays the human's,
  ADR-0020), while any automatic approve (the RFC 0009 auto-approve gate recipe) declines,
  changes nothing, and emits `gate.auto_approve_held` instead.
- `cw dev-queue drain` will NOT release it: drain deliberately covers only the
  RFC 0011 A1 `awaiting_operator` availability parks (RFC 0011 A4 R11).
- To reject rather than release, `cw dev-queue requeue --stage <earlier>
  --regress` moves the row backward as usual.

### Stops before implementation and review (#4420)

`impl_gate: manual` and `review_gate: manual`, on a client or a lane, stop a
ticket before that stage. The ticket stays at the stage it finished,
`BLOCKED_ON_USER` with disposition `stage_stop_held`. See
[Stage Stops](../config/CONFIG_REFERENCE.md#stage-stops-4420) for the keys.

- See what applies with `cw config stops -c <client>`.
- Release one stop, for one ticket, with `cw dev-queue approve <T> -c <client>`.
  A stop is released only by a per-ticket approval; ADR-0027 counts an
  operator's `requeue --stage` on that ticket as one. `cw dev-queue drain --held`
  never releases it. It is a gate the human opted into (ADR-0020), so an agent
  notifies the human and does not approve it.
- It pages at once. It is not buffered into the attention digest.
- Stops are read from the row's current lane each time the ticket would advance.
  Moving a ticket to another lane, or editing the configuration, changes which
  stops apply to it. `cw dev-queue move` warns when the new lane has fewer.
- A plan that is also waiting for an ordinary plan approval parks once, as
  `approval_gate`. That one approve also releases a stop on the stage after
  plan (`impl_gate`, or `review_gate` on a pipeline without impl), so check
  `cw config stops` before approving a plan `approval_gate` park.
- `stage_stop_unenforceable` means the lane's pipeline has no boundary for the
  stop. Fix the configuration, then `cw dev-queue requeue <T> -c <client>`.
- Interactive `/auto-dev` runs outside cw's control; these stops do not apply to
  it. `cw spawn` refuses an `/auto-dev` prompt while either key is set.
- `cw dev-queue requeue --stage`, `add --stage` and `add --adopt-pr` check
  every stop they would cross, the ones before finalize included
  (`finalize_gate`, `signoff`, `scope_hint: large`). An operator's command
  releases only the stop before the stage it names. If an earlier stop is
  unreleased, the command refuses, changes nothing and names that stop. In a
  dispatch worker the stop before the named stage refuses it too (#4423).

### After you enqueue — monitor with the skills, not raw status

If you (operator or agent) add tickets to the queue, **you own watching them to
terminal.** Don't hand-read `cw dev-queue status` att/status columns — they are
pipeline mechanics and misread easily (a rising `att` + a `running → pending`
flip is normal stage advancement, **not** churn; see
[`session-disposition.md §4`](session-disposition.md)).

**Primary: subscribe to the operator channel.** With `cw queue-channel serve`
running and the `cw-operator` MCP server loaded into the session (see the
[operator channel](operator-channel.md) doc for the wiring), terminal
`task.transition` pushes (read `disposition` off the payload) and
`session.needs_attention` pushes arrive on `<channel source="cw-operator">` —
drive the wave-watch loop off those pushes and the primary path needs zero
poll turns. Pushes are live only (#3972): read `cw dev-queue tasks -c <C>`
once after connecting. A proxy reconnects with backoff and pushes
`upstream_disconnected` / `upstream_reconnected`; events from the gap are not
replayed and may not have been sent, so read state again after
`upstream_reconnected`. Sessions started before the upgrade need one restart
(#3975). A `cancelled` transition also forwards through the channel but
always carries `disposition: null`; handle it as its own case ("cancelled, no
disposition to report"), not an error. The channel also pushes everything
the `cw orchestrate watch` attention view pages on (reap proposals,
stage retries, phantom reverts, stale liveness), with the watch's repeat
suppression and a `next_command` key, plus a `task.pending_stuck` push for a
PENDING row stuck 15 minutes (#3976); see the operator channel doc's "Parity
with `cw orchestrate watch`" section.

The server filters `cw-operator` per session (#3979). The proxy subscribes
to `--client-id`, else the client inferred from the working directory; a
dispatched worker subscribes to nothing. If inference fails the session is
subscribed to nothing and gets a `subscription_empty` push: call the
`subscribe` tool. A subscribed session does not receive client-less pages
(fleet-wide `session.needs_attention`); read those with `cw event tail`. Use
the `status` tool for the parked and stuck rows in scope and the sessions that
overlap yours, and `mark` / `unmark` to tell other sessions what you are
working on (advisory; changes no row). A page sent while no session matched is
not re-sent; `status` still shows the row. After an upgrade restart
`cw queue-channel serve` first, then the sessions. See the operator channel
doc's "Subscriptions" section.

An orchestrator started with `cw orchestrator-start` gets this wiring per
session and registers as an orchestrator (`Session.is_orchestrator`, #3789),
so it uses no per-client ceiling slot. Under `reap_policy: signal_only` a dead
registered orchestrator leaves the ceiling count and the ORPHAN? annotation,
and still counts against `host_session_budget`. It writes a client-scoped `cw-operator` MCP config under the state
dir, launches with `--mcp-config <file>` and
`--dangerously-load-development-channels=server:cw-operator`, and leaves
the repo's `.mcp.json` alone (`cw spawn close` removes the file). That launch
is `claude --bg`, and push delivery in it is unconfirmed (#4031): do not rely
on its pushes alone; read `cw dev-queue tasks -c <client>`. It writes no
hook or context files (#3967), and removes cw's own stale ones left by a closed
session. On a terminal it also opens in your terminal by default; `--detach` is
the opt-out (#3667). It warns on
stderr when `cw queue-channel serve` is not reachable at launch; that session
then uses the fallback below. Pushes stop after about an hour if the session is
left unattached: stay attached or pin it with Ctrl+T in `claude agents` (#4309).
A stopped and restarted orchestrator does not get them back; start a new one
with `cw orchestrator-start`. Any other session attaches to `cw-operator` with
the inline `claude --mcp-config` command in `docs/operator-channel.md`
("Attaching one session by hand"), or needs `cw-operator` in `.mcp.json` and
the same dev-channels flag.

### Fallback: Poll Ladder

Use this ladder when `cw queue-channel serve` is down, `cw-operator` isn't
loaded into the session, or you need recovery forensics — see
[§7 "Liveness before state"](#liveness-before-state-2026-07-sprint-lesson) for
why transcript mtime, not queue rows, is authoritative for worker state on
this path. Use the purpose-built monitor skills:

- **In-flight wave watch** → the **`cw-queue-peek`** skill (`cw queue peek
  --client <client> [--json]`). Per running task it parses the last sentinel
  into `stage`/`status` and emits a WAIT / PEEK / STOP recommendation via the
  peek-stop ladder. Do not cancel a worker on a single att bump — confirm the
  ladder says STOP first.
- **Block on one ticket to terminal** → **`cw dev-queue wait`** (§4 below) — the
  sentinel-aware ticket monitor; several tickets with `--any` return on the
  first one to reach an exit state.
- **Terminal exit / attention state** → `cw event tail --type
  session.needs_attention --type session.timed_out`, or the **`cw-session-watch`**
  skill for the exit-event classification.
- **Post-mortem the sentinel a finished session produced** → the
  **`cw-validate-result`** skill.
- **`session.timed_out` with `branch_state: absent_no_merged_pr`** (old events
  only; cw no longer times sessions out) — the worker died before pushing (or
  the branch was force-deleted). Investigate the worker before letting it
  churn through retries. See [`session-disposition.md §5a`](session-disposition.md)
  for the full `branch_state` vocabulary.

If you are scripting a long-running monitor loop, prefer driving it off `cw
queue peek --json` (the recommend ladder) over re-deriving health from raw task
fields.

A row's `stop_continuations` key (`cw queue peek --json`, and the `└─ auto-continued: N`
line in the text table) appears only once the Stop hook has auto-continued a
no-sentinel turn for the row's current stage (#2348, `session-disposition.md` §6f).
Absent means none; it is not a stall signal on its own.

A finished fix session is released by reconcile without an operator
(`session-disposition.md` §6h, #4034): a held row's WAIT line names the fix agent
(`fix_agent_session`), and the row returns to PENDING on its own once the fix
session completes. Expect up to about 31 minutes after the session's last
deferring Stop when that Stop deferred on `background_tasks`, otherwise about 5
minutes. To see why its Stop hook returned early, read
`cw event tail --type session.stop_hook_early_return --json`.

---

## 3. Dispatch

```bash
# Dispatch all pending tasks (up to the concurrency cap)
cw dev-queue run

# Dispatch one tick and exit
cw dev-queue run --once

# Override concurrency cap for this run
cw dev-queue run --max-parallel <n>
```

The default concurrency cap is `OrchestratorConfig.default_ceiling`
(default: `1`). Per-client overrides live in `per_client_ceiling` in
`orchestrator.yaml`. `max_parallel_clients` also limits how many clients are
eligible per tick (default: no limit). The legacy `default_max_parallel` and
`per_client_max_parallel` keys are deprecated aliases. They still load, with a
one-time warning.

`per_client_ceiling` counts workers. An orchestrator started by
`cw orchestrator-start` is registered and uses no slot. One that was launched by
hand uses a slot until you restart it with `cw orchestrator-start`. Until then,
raise `per_client_ceiling` by one.

`OrchestratorConfig.host_session_budget` (default: `null` = off) adds a limit for
the whole host: the total number of DAEMON sessions running at once across every
client. It applies before the per-client cap.

- A client held by it gets `skip_reason=host_capacity_gated` in its
  `dispatch.tick` event. A client at its own ceiling gets `cap_full`. Read both with
  `cw event tail --type dispatch.tick`.
- The limit never kills or rejects PENDING work. That work waits for a later tick.
- A stalled session that reconcile parked as BLOCKED_ON_USER or
  AWAITING_OPERATOR_SIGNOFF does not count, so it cannot hold a slot forever.

`OrchestratorConfig.disk_pressure_gate_enabled` (default: `true`) checks the disk
that holds each client's worktrees before a claim. When free space drops below
`disk_pressure_min_free_gb` (default `5.0` GB), that client stays PENDING for the
tick with `skip_reason=disk_pressure_gate`. The disk that holds the shared
`~/.cw/tmp` fallback directory is checked too when it is a different one. Pressure
there holds every client PENDING. `disk_pressure_gate_enabled: false` turns off
both checks.

To dispatch in a planned order rather than raw priority, produce a
DispatchPlan first: `cw dev-queue plan -c <client>` spawns a one-shot
planner session and persists the plan; `run --use-plan` (also on `serve`)
then respects its ordering when claiming tasks. The planner session runs an
`/orchestrate-plan` command that cw does not package, so supply your own.

### Self-healing dispatch (`cw dev-queue serve`)

`cw dev-queue run` exits when the dispatch loop returns or crashes. For
unattended, long-running pipelines use `serve` instead — it wraps `run` in
a supervisor that restarts on crash with exponential backoff:

```bash
# Self-healing dispatch (runs until Ctrl-C or a clean stop)
cw dev-queue serve

# Limit to 5 automatic restarts, then give up
cw dev-queue serve --max-restarts 5

# All run options are also available on serve
cw dev-queue serve --max-parallel 2 --client my-client --quiet
```

Restart behaviour:

- **Clean exit / Ctrl-C**: supervisor exits without restarting.
- **Crash**: supervisor waits (5s → 10s → 20s → 40s → 60s cap) then
  restarts the loop. Backoff resets to 5s after a healthy run (≥ 60s).
- **Crash window cap**: ≥ 5 crashes within 300s → `sys.exit(1)` with a
  CRITICAL log. Use `cw doctor` to investigate the underlying cause.
- `run --once` performs **one live dispatch tick** and can start workers.
  Use `cw dev-queue tasks` to inspect the queue without dispatching.
  The same single-instance lock applies to a single tick. Only `run` accepts `--once`.
- **Single-instance lock** (#1362): both `run` and `serve` acquire one
  **global** advisory `fcntl.flock` (`~/.local/share/cw/.dispatch_loop.lock`)
  for their full lifetime — there is no `--client` keying, so exactly one
  dispatch loop runs per machine/state-dir regardless of which client(s) it
  scopes to. A second launch of either command (including `run --once`) fails
  fast, exiting non-zero with a message naming the holder's PID and command,
  e.g. `dispatch loop already running (pid 3212239: cw dev-queue serve) —
  stop it first or use --force`. The lock is advisory and kernel-released:
  a `SIGKILL`ed or crashed loop leaves **no stale lock** (the kernel drops the
  flock when the process's fd table is torn down), so no manual cleanup is
  ever needed.
- **`--force`**: both `run` and `serve` accept a bare `--force` flag that
  bypasses the lock entirely (via `contextlib.nullcontext()`) and logs a
  WARNING on every use. It exists only to override a genuinely wedged or
  foreign holder; running two real loops concurrently re-introduces the
  per-process state divergence (in-memory dedup sets, usage-limit windows)
  the lock exists to prevent, so use it deliberately and sparingly.

#### Supervised re-exec (`serve --supervised`, #3726)

A plain `serve` loop keeps the code it imported. When the checkout moves on,
`cw doctor` (`dispatch-loop-code`) and the row-writing commands report it
STALE until someone restarts it. `--supervised` hands that restart to a small
parent process. [`cw up`](#running-everything-cw-up-4358) runs the same parent together with
the channel servers; use the command below for the dispatch loop alone:

```bash
# Run under tmux or nohup (see "Terminals" below)
cw dev-queue serve --supervised --quiet
```

The parent runs `python -m cw dev-queue serve <same options>` as its child,
with `CW_DISPATCH_SUPERVISOR_PID` set. The child records `supervisor_pid` in
the lock record. The parent never takes the dispatch-loop lock: it waits for
each child to exit before it starts the next. `--supervised --force` is a
usage error.

Restart matrix:

- **Checkout moved (STALE):** every 10s the parent assesses the loop. Once the
  child has registered and has run at least 60s, the parent imports the new
  code in a probe interpreter (`import cw.cli.dev_queue.run, cw.dispatch_serve`,
  120s timeout). If the probe passes, it sends the child SIGHUP. The child
  finishes the tick in progress, returns at its next idle point (at most 1s
  into the tick sleep), and exits 75. The parent starts a fresh child from the
  code installed now.
- **Version drift** (dist-info version changed) in a supervised child exits
  75 at once, with the same restart.
- **`kill -HUP <supervisor pid>`:** forces a restart now (probe, then forward),
  overriding the 60s interval and the one-restart-per-checkout rule. A failing
  probe still refuses it, loudly.
- **`kill -HUP <child pid>`:** the child exits 75 at its idle point and the
  parent restarts it.
- **Child crash:** owned by the child's in-process backoff (`--max-restarts`,
  5 crashes in 300s), unchanged. When the child gives up and exits non-zero,
  the parent stops too; it does not stack a second supervisor on top.
- **SIGTERM to the supervisor:** the child gets SIGINT, then SIGKILL after a
  120s grace. This is an explicit operator stop, the one path that can end a
  tick early (ADR-0025).
- **SIGINT / Ctrl-C:** reaches the child through the terminal's process group;
  the parent only stops restarting and exits when the child does.

Bounds and failure policy:

- At least 60s between automatic restarts.
- One automatic restart per checkout identity. If the loop is still STALE
  against the same checkout afterwards, the parent prints once
  `supervisor: the dispatch loop is still stale against <checkout> after an
  automatic restart; ...` and waits for SIGHUP.
- A failing import probe (for example `git pull` done, `uv sync` not yet)
  keeps the old child running, prints `supervisor: not restarting the dispatch
  loop onto ...`, and re-probes after 30s, 60s, 120s, 240s, 480s, then every
  600s. A new checkout is probed at once.
- A child started after a re-exec that exits non-zero (or exits 75 without the
  supervisor having forwarded a SIGHUP to it) within 60s is a failed start,
  retried after 5s and 10s. A 75 that follows a SIGHUP the supervisor forwarded,
  including an operator `kill -HUP <supervisor pid>`, is a requested restart: it
  is respawned at once and does not count. The third consecutive failure
  stops the supervisor with `supervisor: giving up after 3 consecutive failed
  starts ...`, exit 1 and a `dispatch.loop_exited` event with
  `reason: "supervisor_gave_up"`. A child killed by a signal, or a first child
  that exits non-zero (for example the lock is held), stops it at once.
- **Stall signal:** a child that has not exited 10 minutes after the forwarded
  SIGHUP gets one `dispatch.restart_stalled` event and a stderr line. A tick is
  probably stuck on an external call. The supervisor never forces that exit;
  inspect the child. Stopping it (SIGINT) ends the supervisor too: a child
  that exits 0 is a clean stop, so re-run `cw dev-queue serve --supervised`
  afterwards. To bounce a healthy loop without ending the supervisor, send
  `kill -HUP <supervisor pid>`.

The guard commands (`constrain`, `record-plan-decisions`, `prerequisite`,
`resolve`, `approve`) wait up to 90s for a supervised STALE loop to restart
before they refuse (or, for `resolve`/`approve`, warn). A STALE loop with no
live supervisor is refused at once, as before.

Terminals: run the supervisor under tmux or `nohup`. Under `nohup` SIGHUP is
ignored, so the supervisor installs no SIGHUP handler and `kill -HUP` cannot
force a restart; it starts each child through a tiny trampoline that resets
SIGHUP to default, so automatic restarts still work. From a plain terminal
with neither, closing the window delivers SIGHUP: the parent takes one restart
cycle and then stops through the failure policy once the tty is gone. A
supervisor started from an orchestrator session dies with that session.

Not covered:

- An unsupervised loop (`serve` or `run` without `--supervised`) gets no
  SIGHUP handler; SIGHUP behaves as before (it kills the process).
- The supervisor's own code is not re-executed. After an upgrade that changes
  `cw.dispatch_supervisor` or the lock-record format, stop and restart the
  `--supervised` command by hand.
- A child whose supervisor was killed keeps its SIGHUP handler: SIGHUP then
  makes it exit 75 and nothing restarts it. Start `cw up` or
  `serve --supervised` again.

#### Running everything: `cw up` (#4358)

`cw up` is the normal way to run the servers. One foreground command starts the
supervised dispatch loop, `cw queue-channel serve` and `cw pr-channel serve`:

```bash
# Run under tmux or nohup (see "Terminals" above)
cw up --auto-ff
cw up -c my-client --max-parallel 2
```

It takes the `cw dev-queue serve` options except `--force` and `--supervised`,
and passes them to the dispatch loop. The channel servers inherit the environment
of `cw up`, so set `CW_PR_EVENTS_HMAC_SECRET` there. They run on their default
addresses (`127.0.0.1:8789` and `127.0.0.1:8788`); if you need another port or
host, or the unsigned opt-in, start those servers by hand instead of using `cw up`.

Every line a server prints is prefixed with its name, padded to one width:
`[dispatch     ]`, `[queue-channel]`, `[pr-channel   ]`. `cw up` prints each channel
server's pid when it starts it: `cw up: queue-channel started (pid 4242,
127.0.0.1:8789)`.

`cw up` refuses to start, before it starts anything, when a dispatch loop is
running or when either channel port is in use. The message names the one it found.

Restart matrix:

- **Dispatch loop:** exactly as under `serve --supervised` above. It is the only
  server whose failure stops `cw up`; the channel servers are then stopped too.
- **A channel server exits:** it is restarted at once if it had run for 60s,
  otherwise after 5s and then 10s.
- **A channel server fails fast three times in a row:** it is not restarted again.
  `cw up` prints `cw up: <channel> is NOT running: ...`, records a
  `dispatch.channel_down` event, and keeps running with the dispatch loop. A host
  without the `[mcp]` extra gets this for both channels.
- **Moving the channel servers onto new code** has three triggers: the supervisor
  finds the dispatch loop STALE (the checkout moved), you send
  `kill -HUP <cw up pid>`, or the dispatch child exits 75 on its own (version
  drift, or a SIGHUP sent to the child itself).
  - For the first two, the dispatch import probe runs first and must pass. The
    channel servers are restarted, and the dispatch child then gets its SIGHUP.
    The child can take minutes to finish its tick. If the checkout moves again
    before it exits, the channel servers are restarted once more before its
    replacement starts, so all three load the same code.
  - For the third, the dispatch child has already exited. The channel servers are
    restarted before its replacement starts.
  - A replacement that exits 75 again within 60s is a failed start of the dispatch
    loop, whichever trigger came first: it is retried after 5s and 10s, as above,
    and the channel servers are not restarted on any exit of that loop. Once a
    replacement has run for 60s, `cw up` compares the checkout with the one the
    channel servers were last restarted for, at its next 10s check, and restarts
    them once if it moved (a second install during the loop). If it did not move,
    they are left alone.
  - Each time, a separate probe first imports the two channel server modules. If it
    passes, the channel servers are stopped (SIGINT, then SIGKILL after 15s) and
    started from the new code. If it fails, only the channel restart is skipped,
    with a `cw up: not restarting the channel servers ...` line.
- **A channel that is NOT running** is tried again only by one of those three
  restarts when its channel probe passes, or when you restart `cw up`. It is never
  retried on a timer.

Stopping:

- **Ctrl-C** in the terminal reaches every server through the process group. `cw up`
  exits when the dispatch loop has, and stops any channel server still alive.
- **`kill -TERM <cw up pid>`** stops the dispatch loop (SIGINT, then SIGKILL after
  120s) and then the channel servers.
- **`kill -INT <cw up pid>` from another shell** is not forwarded to any server, as
  with `--supervised`. Use `kill -TERM`.

Recovering after `cw up` was killed with SIGKILL: its servers can stay up and keep
the dispatch lock and the ports, so the next `cw up` refuses to start.

1. Find the pids. The refusal names the dispatch loop's pid. The channel pids are in
   the `started (pid ...)` lines; if those are gone, list them with
   `lsof -nP -iTCP:8789 -sTCP:LISTEN` and `lsof -nP -iTCP:8788 -sTCP:LISTEN`.
2. Stop each one with `kill <pid>`. Do not use `pkill`: it also matches other
   worktrees' processes.
3. Run `cw up` again.

Not covered:

- The code of `cw up` and its supervisor is not re-executed. After an upgrade that
  changes `cw.up` or `cw.dispatch_supervisor`, stop and restart `cw up` by hand.
- `cw doctor` checks the code identity of the dispatch loop only, not of the channel
  servers.
- Under `nohup`, `kill -HUP` is ignored, as for `--supervised`.

### When the operating session exits

What happens to queued work depends on how the loop was started:

- **Agent-issued ticks** (`run --once`): nothing claims work between ticks. This
  is the recommended recipe for a session that dispatches.
- **`run` or `serve` as a child of the session**: it claims work until its process
  dies. The [support matrix](rfc-0026-b4-operator-delivery-2026-12.md#operator-exit-matrix)
  shows which harnesses have been tested. Use ticks until both exits have passed.
- **`cw up` or `serve --supervised` under tmux or `nohup`**: it outlives the session and keeps
  claiming work. Stop it yourself if you want no new work.
- **`cw up` or `serve --supervised` in a plain terminal**: closing the window can start one
  more child before the supervisor stops, and that child may claim a pending
  ticket. This is inferred from the restart rules above and has not been tested.

To recover a result after the exit, read it first:

```bash
cw dev-queue wait <T> -c <C> --timeout 30
```

Keep the short `--timeout`: the default is 6 hours. `wait` does not route the
row, which may still say RUNNING. It prints a recorded result only when that
result is an exit result. For `stage_complete` it prints no result, only a
timeout (exit 124), or an `ATTENTION` line (exit 3) when the transcript is stale
and the worker is not in the daemon roster. Either way, go on to the routing
steps below.

To route the row without claiming pending tickets:

The tick can still start a push-capable review fix worker. Every full tick
dispatches a recorded fix-loop handoff (`pending_fix_dispatch` on a RUNNING row).
Pausing lanes does not stop it, `-c` does not narrow it (it covers every client),
it needs no enabled review recipe, and it skips lane and host-capacity limits.

1. Stop any `serve` or `run` loop. The tick below is refused while one runs.
2. `cw dev-queue tasks --json`, for all clients: record the rows. A RUNNING row
   with a `pending_fix_dispatch` can get a fix worker in step 4. If you do not
   want that worker, stop here.
3. `cw lane ls <C>`, and pause **every** lane that is not already paused with
   `cw lane pause <C> <lane>`, with or without pending rows. Routing can return
   the row to PENDING in its own lane, where the same tick would claim it. Leave
   already-paused lanes alone.
4. `cw dev-queue run --once -c <C>`.
5. `cw dev-queue tasks --json` again: confirm that no row gained a new
   `session_id` or a new `fix_dispatch_session_id`. A fix worker shows only in
   the second field.
6. Resume the lanes you paused when you want new work.

`cw lane pause` refuses a lane the client does not declare. A row in such a lane
is not claimed while the lane stays undeclared, so do not add lanes between the
pause and the tick. This is a full tick, for example it can also reconcile rows
and fast-forward main: see
[what the recovery tick also does](rfc-0026-b4-operator-delivery-2026-12.md#what-the-recovery-tick-also-does).

### Lane serialization — cli.py and other shared files

Tickets that touch the same file conflict at merge. `cli.py` is the
most common collision point. Identify which pending tickets touch it and
**run them one at a time**: dispatch the first, wait for it to clear, then
enqueue and dispatch the next.

Do not pre-enqueue all tickets and rely on `--max-parallel 1` if you want
strict sequencing — `run --once` claims ALL pending tasks up to the cap
simultaneously. The safe pattern:

```
enqueue ticket A → dispatch → wait for terminal → enqueue ticket B → dispatch
```

### Double-spawn-at-cap

`run --once` claims all pending tasks up to `per_client_ceiling` in one
tick. If you enqueue N tickets and run once with `--max-parallel N`, all N
spawn simultaneously. To strictly sequence, do not pre-enqueue the next
ticket; wait for the prior task to reach a terminal state before adding the
next.

---

### Reading the status output

For a live, human-readable cockpit use `cw board` (lane × stage panels, with
`--detail` for a session-grouped worktree-contention view) — it is the primary
interactive read surface. `cw dev-queue status` remains the parseable snapshot
for scripting and field reads; it prints two distinct sections:

- **Top table** — live queue state. Each row reflects the current task record
  (PENDING / RUNNING / COMPLETED / FAILED columns) at the moment the command
  runs. This is the authoritative view of what is in the queue right now.

- **"Last dispatch tick per client:" footer** — a historical snapshot from the
  most recent `DISPATCH_TICK` event stored in the event history. It can be
  stale, especially after idle periods or when no dispatch has run since the
  last queue mutation.
  - `running=N/M` is session-based (a count of DAEMON sessions in ACTIVE/IDLE
    status against the client's cap) — but it is a snapshot taken **at that
    tick**, not the current live session count as of when you read the
    footer.
  - For current live session count, use the top table or `cw status` (which
    shows sessions as recorded: a dead worker stays counted until the next
    dispatch tick or `cw doctor --reap`).
  - ORPHAN? never names a registered orchestrator (#3789).
  - `[ORPHAN? — N session(s) counted against the ceiling vs M RUNNING row(s)]`
    (#2142) appears when that tick counted more sessions than the top table has
    RUNNING rows for the client. The two numbers are independent metrics by
    design — `running` is session-based, because a pre-existing DAEMON session
    is real host load whether or not the queue tracks it — so an excess is not
    itself a contradiction, and ordinary snapshot lag produces it too. It is,
    however, the exact shape an uncorrelated fix-agent session makes: it holds
    a client-ceiling slot that no task row accounts for, so the client reads
    `running=2/2 cap_full` beside a single RUNNING row and stops admitting
    work. The annotation is reporting only and never changes what is admitted;
    run `cw doctor` to see whether a real session is behind it. Since #2524 it
    also names the sessions behind the excess, read from current session
    state: `no occupied row owns: <id> (<ticket>), ...` lists each
    ceiling-counted session that no `RUNNING`/`BLOCKED_ON_USER`/
    `AWAITING_OPERATOR_SIGNOFF` row is bound to, oldest first, up to five with
    a `(+K more)` suffix. A session stranded after its result was already
    routed shows up here (see `wedge/active-routed-result-stranded` below).
    When every counted session is owned, or the state file cannot be read, the
    original generic text is shown.
  - Since #2516 the footer reads client-wide ticks only. The dispatch loop
    also records a per-ticket `dispatch.tick` (with a `ticket_id`) each time
    it passes over one PENDING row for a ticket-specific reason; that event
    no longer replaces the client's line, so `pending=` and `skip=` stop
    flipping between two ticks.
  - The indented `lane <name>: pending= running= blocked= signoff=` lines are
    read from the live queue. `blocked=` is the raw `BLOCKED_ON_USER` count.
    Since #3774 a parked row whose worker is settled (every session it names
    is terminal, or it names none, and no fix worker or launch is in flight)
    frees its lane slot, and the lane line gains `parked=N` plus a
    `parked (slot free): <ticket> (<reason>)` line naming those rows. Both
    appear only when N > 0. The reason is the row's `blocked_reason`, else its
    disposition, else `-`. A park whose worker is live still occupies and is
    listed under `lane occupants` / `lane full`. If the state file cannot be
    read, every park counts as occupying. `--json` and the `dispatch.tick`
    payload carry no `parked` key.
- **"Pending tickets held by dispatch" block** (#2516) — printed after the
  footer, only when some PENDING row has per-ticket skips. One line per row,
  per client in table order, longest run first:
  `  acme: 49: worktree_occupied x103 (last 12s ago)`. `xN` counts
  consecutive per-ticket tick events with the newest reason (normally one per
  tick); a different reason, a gap over 10 minutes or the row's creation time
  ends the run. `[stale]` marks a run whose newest event is older than 90s
  (the loop has stopped skipping it, or the row was requeued). This is where
  a ticket skipped as `worktree_occupied` every tick shows up while the
  client footer reads `skip=no_pending` with `pending=1`.

### Reading one ticket (`cw dev-queue show`, #2691)

`cw dev-queue show <T> [-c <CLIENT>]` prints one row in full: one
`key: value` per line, a fixed key order, every key always present (`-` when
absent), no truncation, ISO-8601 UTC timestamps. A multi-line `details:`
value continues on lines indented two spaces. It ends with `next:` and the
commands that are legal for the row as it stands, each runnable as printed
(`# ...` is a shell comment); `<paths>` and `"<why>"` are the only
placeholders. Without `-c` the one client queueing the ticket is used; a
ticket queued under several clients needs `-c`.

`add`, `move`, `requeue`, `approve` and `cancel` print the same block after
their usual confirmation line (one block per ticket), so the resulting row
is visible without a second command. The echo is best-effort: if the row
cannot be read it prints nothing and the verb's exit code is unchanged.

Fields worth knowing:

- `details:` is the bound session's full `blocker.details`; when the row
  names a session that is no longer in state it reads
  `- (session not found)`.
- `attempt_ceiling:` is the resolved lane-or-global ceiling that
  `unproductive_attempts` counts toward; `none` means the lane disables it.
- `session:` shows the bound session's status, latched liveness bucket and
  whether its daemon worker is in the live roster (`in_roster=unknown;
  roster: unreadable` when the roster file cannot be read).
- `fix_agent:` (only on a RUNNING row mid fix-loop handoff, #3963) names the
  fix session the row is waiting on, in the same form as `session:` (status,
  liveness bucket, `in_roster`), or `dispatch pending (no fix session yet)`
  while the handoff is recorded but no fix session exists; `-` otherwise. The
  row keeps naming the completed review session in `session:` until the fix
  session ends.
- `pr:` is the last hydrated PR state; nothing is fetched live, and
  `hydrated: no` means the PR was never hydrated.
- `skip_reason:` (PENDING rows only) says why the row is not dispatching and
  where the answer came from: `source=row` (live: spawn-error backoff, the
  attempt ceiling, or the lane's circuit breaker), `source=event` (the latest
  per-ticket dispatch tick for this client and ticket) or `source=last_tick`
  (the client-wide snapshot, with the lane's counts and occupants). Event
  and snapshot answers carry their age and are marked `stale` past 90s. A
  plain operator lane pause shows as `[lane paused]`.
- `approval:` lists the approvals recorded on the row: the plan approval
  time and bound draft (`approver: not recorded` -- no approval records who
  approved), a must-fix override with its actor and reason, a scope-drift
  grant (files and the head it is bound to; cleared by the next spawn).
  `-` means none is recorded on the row. No ticket comment approves a plan.
- `attestation:` the row's head-pinned review sign-off attestation (#3040,
  [headless-contract.md](headless-contract.md) §13) as
  `<head_sha[:12]> engine=<engine|-> backend=<backend>`, or `-` when none.
  It is a record, not a verdict: `cw review attestation check` says whether
  it still covers HEAD.
- `large_tier_release:` what clears the large-tier ship check for the row's
  lane (#4209): `<approval|attestation|off> (<lane|client|default>)
  rule=<rule|->`. The parenthesis says which config tier set the mode. `rule`
  is the rule the last finalize Step 4.0 run released or parked under, read
  from that run's `large_tier_rule:` friction entry: `attestation_valid`,
  `approval_recorded`, `release_off`, `tier_small` or `park_<token>`. It is
  `-` for a default lane, which prints no rule, and before any run. A park by
  the claim gate carries the attestation reason in its own detail text.
- `other_rows:` counts other rows for the same ticket and client; the one
  shown is the one `wait` and `requeue` bind to.

`cw dev-queue tasks` shows the first of those commands in its trailing `NEXT`
column, without the `cw dev-queue` prefix and the row's ticket and client; a
gate the human opted into reads `HUMAN GATE: approve` (#2692), and one that
`approve` cannot take reads `HUMAN GATE: requeue --stage <stage>` (#2760). Every
`approve`, `requeue`, `unblock` and `move` refusal ends with the same
information: the row's status, stage and disposition, why it is parked when
that is known, and `Run: <command>` for the legal next step (see "Which verb
for which park" in §5).

`--json` emits the `TicketView` model (`cw schema show ticket-view`):
`schema_version`, `ticket_id`, `client`, `status`, `stage`, `disposition`,
`blocked_reason`, `base_branch` (the row's stored merge target, null = the
client's default branch, #3779; the raw value, never the resolved one),
`blocked_on_pr` (the PR number a dependency hold waits on,
null when none, #2321), `blocked_on_repo` (the `owner/repo` of a cross-repo
`blocked_on_pr`, null for a same-repo one, #3634; `cw dev-queue tasks --json`
carries the same int `blocked_on_pr` and `blocked_on_repo`), `scope_decision`
(a `plan_scope_drift` park only: `owner`, `carried_paths`, `new_paths`,
`next_action`; null otherwise, #3772), `fix_agent` (null unless the row is mid fix-loop
handoff: `pending_dispatch`, and `session` with the same shape as `session`;
#3963), `blocker_details`, `advisory_note`,
`lane`, `priority`,
`scope_hint`, `attempts`, `unproductive_attempts`, `attempt_ceiling` (null =
no ceiling), `session` (null, or `id`/`status`/`liveness_bucket`/
`in_roster`/`attention_state`; `status` null = session no longer in state),
`last_result`, `pr` (`hydrated_at` null = never hydrated), `stage_base_ref`,
`dispatch` (null unless PENDING: `skip_reason`, `source` of
`row`/`event`/`last_tick`/`none`, `as_of`, `stale`, `backoff_until`,
`lane_paused`, `lane_pause` (null unless `lane_paused`: the pause `source`,
`trigger`, `since`, `trip_streak`, `recent_errors`, `auto_resume_at`,
`auto_resume_enabled` and `resume_command`, #2696), `lane_stats`,
`lane_occupants`), `approval` (null = none on
the row; no approver field; its additive `review_attestation` object, null
when none, is `head_sha`, `engine`, `reviewer_backend`, #3040),
`large_tier_release` (`mode`, `source`, `last_rule`; additive, #4209), `other_rows`, `created_at`, `completed_at`,
`next` (`command`, `purpose`, `operator_only`: true for a human-kept gate's
command, which only the human operator runs, #2760). Compatibility rule:
fields may be added without a version change; renaming or removing one bumps
`schema_version`.

---

## 4. Monitor

This section covers the **single-ticket blocking wait**. For multi-ticket wave
monitoring use the `cw-queue-peek` skill; for terminal/attention state use `cw
event tail` or the `cw-session-watch` skill (see the breadcrumb under §2).

### 4.0 Two kinds of monitoring — you need both

Every mechanism in this section and in §2 is a **negative** check: it reports a
failure the pipeline noticed and named (`session.needs_attention`,
`session.timed_out`, `reap_proposed`, a non-zero `wait` exit code). That leaves
one gap, and it is the gap most likely to waste an afternoon.

**A worker that spawns and then stalls emits nothing.** It claims the ticket,
registers in the daemon roster, increments `attempts`, reports `RUNNING`, and
then produces no further output. No attention event fires, because nothing
failed in a way the pipeline can name. On a status table it is indistinguishable
from a healthy worker doing slow work.

One case deserves naming, because it is the one most likely to cost you hours:
**a session waiting on a subagent will not page you at all, at any age.**
`session_unresponsive` fires only when there is no terminal sentinel *and* no
pending subagent spawn at the transcript tail (see
[`events.md`](events.md)) — so an outstanding spawn suppresses the distress
signal outright rather than for a bounded window. A fix-loop or review agent
that is dispatched and never reports back therefore leaves its parent silent and
unflagged indefinitely, with the queue row still reading `RUNNING`.

That suppression is deliberate: a parent legitimately goes quiet while a
subagent works, and paging on it would be noise. The gap is that it has no upper
bound. Until it does, `peek` is the only thing that will show you.

The **positive** check is `cw queue peek`:

```bash
cw queue peek --client <client>
```

Read `idle_m` (minutes since the session's last transcript **record**) against
`age_m` (minutes since spawn):

- `idle_m` well below `age_m` → the worker is producing output. Healthy.
- `idle_m ≈ age_m` → it has done nothing since spawning. This is the signature
  of a stalled or dead worker regardless of what the queue row says.
- Peek renders its own `WAIT` / `PEEK` / `STOP-OR-PEEK` / `STOP` recommendation
  from `idle_m`, PR state, failed attempts and what the session is waiting on.
  `age_m` is display only: no recommendation depends on it (#4636).
- A session with a running gate job, an open tool call or subagent, or
  background work pending at its last turn end is never recommended `STOP` for
  being idle. Its reason line says what it is waiting on. A merged PR or a
  retry loop is still a `STOP`, whatever the session is waiting on.

Run it at checkpoints — after a gate, after a merge, before reporting that a
wave is healthy — not on a timer. Event-driven monitoring covers the named
failures; peek covers the unnamed one.

This has landed (#2004): the attention stream (`cw orchestrate watch`, see
the `orchestrate-sprint` skill's Phase 4) subscribes to
`session.liveness_changed`, filtered to `stale_30m`/`stale_45m`, so a stalled
worker pages you once the reconcile liveness sweep crosses one of those
bucket boundaries. Since #2693 the stream is one persistent, silent process
under a single `Monitor` (re-armed only on the Monitor's 30-minute expiry):
it follows the inbox in process, prints one line per actionable event with
the next command to run (`| next: <cmd>`), and saves its position in the
event-bus cursor store (`events_dir()/cursors/attention-<client>-<hash>.json`)
after each printed line, so a restart or re-arm resumes exactly where it
stopped. The dedupe memory is kept only while that saved position is still in
the inbox; when it is pruned or the start is overridden with `--since`, the
memory is dropped and some pages may repeat. The first arm after upgrading
also drops the saved dedupe memory. For a human-kept gate the
`| next:` field instead reads `HUMAN GATE: cw dev-queue show <T> -c <C>`: an
operator-only stop sign to notify the human, not a command to run (#2760). Its
**first stdout line is the resolved scope** (`WATCH | scope | client=… |
lanes=… | tickets=… | source=… | start=… | cursor=…`): the default is the
caller's focus-pointer lane, else the whole client, and `--all-lanes` /
`--ticket` widen it. Lane-less events (liveness, phantom revert) are scoped
through the ticket's row lane, and a repeated page is suppressed until a
resolving event (a transition other than the one that parks the row, requeue,
row removal, lane resume, dispatch tick) clears it. A PENDING row whose
blocker will not clear on its own (a tripped breaker with no auto-resume, a
paused lane, the ssh-key or disk-pressure gate) is reported once as a
`STUCK | …` line after `--stuck-after-minutes` (default 15); that age is
counted from the watcher's first sighting and resets at a re-arm, so a
still-stuck row re-pages about once per re-arm. One watcher per scope: a
second start is refused while the recorded owner pid is alive. A recycled pid
cannot be detected, so a stale record after a restart needs `--force`.
Changing the scope at a re-arm starts a new position at `start=now`. `cw
queue peek` remains valuable as a **confirmation** step — and it still covers
the narrower residual window before the first `stale_30m` crossing — but it
is no longer the only line of defense.

A long clean-mode review stage (a client configured `review.convergence:
clean`, #2787) is not a stalled worker while its new-finding count keeps
falling, and `peek` never flags a session for its age (see "Clean-mode review
convergence" under "Review Finding Dispositions"). A stalled confirmation round is still a `peek` signal, never a cw-imposed timeout.

> **Do not hand-roll a liveness check.** `peek` already computes `idle_m`
> correctly from parsed transcript records. Substitutes based on file mtimes
> are wrong in two ways that both fail *silently*: a file's `mtime` can advance
> after its last record was written (so a silent session reads as live — see
> #1795), and `find -newermt` parses its argument in **local** time, so passing
> a UTC timestamp on a non-UTC host produces a cutoff hours in the future that
> matches nothing and yields a confident, false all-clear.

If you are driving the event bus directly rather than through a skill, note
that `cw event tail --lane <lane>` scopes the stream to that lane and drops
every other lane's events. That is intended for two operators sharing a client;
if you are the only one watching, omit it — a lane filter can only lose you
events.

Primary wave-level monitoring is now subscribe-first — see §2's operator
channel flow; this section is the single-ticket blocking-wait contract.

Use `cw dev-queue wait` — the sentinel-aware monitor (#535):

```bash
cw dev-queue wait <TICKET-ID>... --client <client> [--any] [--timeout <seconds>] \
  [--stuck-after-minutes <N>] --json
```

`--timeout` defaults to 21600 s (6 hours); `0` means no limit. Several
ticket ids need `--any` and return as soon as the first one reaches an exit
state (the result document names that ticket). `--stuck-after-minutes`
(default 15) sets when a stuck PENDING ticket exits 5. A long wait should run
as a background task, not a foreground tool call.

Internal hand-offs never exit: a `blocked` result with
`blocker.reason: fix_loop_pending_dispatch`, or a `plan_pending_approval` /
`review_pending_approval` result on a row that is still `RUNNING`, is
dispatch's own routing. The wait keeps polling until the row settles, then
the codes below apply.

Exit codes:

- `0` — `shipped` / `no_op` (or `COMPLETED` queue status)
- `1` — `scope_exceeded` / `forbidden_area` / `validation_failed` / `failed`
  dispositions, or `FAILED` / `CANCELLED` queue status
- `2` — `blocked` / `merge_pending` / `ambiguities_pending_resolution` /
  `premises_pending_verification` / `BLOCKED_ON_USER` **not** caused by a
  reap proposal, once dispatch has parked the row
- `3` — ATTENTION: transcript stale past the wait command's fixed 900 s
  reporting threshold AND worker not in daemon roster (roster absence is the
  evidence; the threshold only debounces the report — nothing is
  dispositioned); a mid-wait reap confirmed by `reap_proposed_at` on the prior
  session (#542, hardened #1557 — a bare `session_id` clear during a normal
  stage handoff no longer fires this); or a `BLOCKED_ON_USER` park that
  originated from a reap proposal (`reap_proposed_at` set on the owning
  session)
- `4` — human gate: the row is held for an action only a human can give —
  `AWAITING_OPERATOR_SIGNOFF` (§2), a finalize hold (`hold_finalize` /
  `finalize_gate: manual`), a stage stop (`stage_stop_held`), or a
  `scope_hint: large` approval gate (cleared
  by the operator's `cw dev-queue approve`)
- `5` — stuck: a `PENDING` ticket whose blocker will not clear on its own (a
  tripped lane breaker with no auto-resume, a paused lane, the ssh-key or
  disk-pressure gate) for `--stuck-after-minutes`, or a recorded plan/review
  approval result dispatch has not routed for 300 s (`handoff_unrouted`,
  usually a dead `cw dev-queue run`). Text mode prints `Stuck: <ticket>
  (<status>, <N>m): <reason> - <detail>` and, when there is one, `Next:
  <command>`
- `124` — hard timeout ceiling reached with no terminal or attention signal

With `--json`, the output is:

```json
{
  "ticket_id": "<id>",
  "client": "<client>",
  "status": "<queue-task-status>",
  "session_id": "<session-id>",
  "state": "terminal|attention|timeout|stuck",
  "sentinel_status": "<AutoDevResult.status or null>",
  "pr_url": "<url or null>"
}
```

A `stuck` document (exit 5) adds `reason` (the machine code: a skip reason
such as `lane_circuit_paused` / `ssh_key_gate` / `disk_pressure_gate`, the
synthetic `lane_paused`, or `handoff_unrouted` — branch on this), `detail`
(display text, do not parse), `age_seconds` (since this wait first saw the
state, not since enqueue) and `next_command` (the `cw lane resume …` remedy
for the two lane-pause codes, otherwise `null`). `status` is `pending`, or
`running` for `handoff_unrouted`, whose `sentinel_status` is the unrouted
result's status.

While a ticket waits `PENDING`, one `WAITING | #<ticket> | pending:
<skip_reason> (<source>, <age>s ago)` line per change (at most one per 30 s)
goes to **stderr**, with the stuck detail appended when the code needs
action; a `RUNNING` row mid hand-off prints `WAITING | #<ticket> | running:
dispatch hand-off <reason> (<n>s)`. stdout stays one result document. A
known limitation: the ticket view prefers a ticket's latest per-ticket
`dispatch.tick` over the client-wide one, so an old per-ticket tick can hide a
fresh client-wide ssh-key or disk-pressure gate until it ages out.

`sentinel_status` is non-null only when the sentinel was read directly from
the transcript (i.e., the sentinel fired before reconcile updated queue
status). `state=terminal` from a queue-status fast-path leaves
`sentinel_status: null`.

**Mid-wait reap handling (#542, hardened #1557):** the wait loop tracks the
first non-None `session_id` it observes; if a later poll sees `session_id`
cleared, it does **not** treat that bare transition as proof of a reap — a
normal inter-stage handoff clears `session_id` the same way. It surfaces
ATTENTION (exit `3`) only when the prior session also carries
`reap_proposed_at` (looked up in state on the old session id), confirming
reconcile actually reaped the session and reverted the task. Otherwise (no
evidence, or the old session has been pruned from state entirely) it falls
through to the same spawn-window grace used for fresh spawns and continues
polling toward the `--timeout` ceiling. If wait does return `124`, inspect
`cw dev-queue status` (or `cw board` for a live view) and the transcript
directly (see §6 in [`session-disposition.md`](session-disposition.md)).

---

## 5. Handle gates by sentinel status

| Sentinel status | Action |
|---|---|
| `shipped` | Done. PR is live with auto-merge armed only where the repository permits it; CI wait is orchestrator concern. |
| `stage_complete` | No action — ordinary staged advance (one of HARDEN/PLAN/IMPL/REVIEW finished cleanly); dispatch auto-advances the ticket to the next stage. Seeing it parked is abnormal — see §6/§7 recovery. |
| `no_op` | Done. Ticket already satisfied; the orchestrator closes it as completed with a citation (`/cw-followup`). |
| `ambiguities_pending_resolution` | The orchestrator resolves the ambiguities against the ticket's sources of truth (a genuine product/scope fork is batched into one question for the human), writes the answers to a decisions file, and runs `cw dev-queue resolve <T> -c <client> --file <decisions.md>` from the orchestrator session: it records them on the row as binding resolutions and requeues at the plan stage. It prints a relay block and posts nothing; posting that block with your tracker's own tool is an optional mirror. A comment on the ticket answers nothing. |
| `premises_pending_verification` | The orchestrator verifies the flagged premises and records the results with `cw dev-queue resolve <T> -c <client> --file <decisions.md>`, which requeues at the plan stage. |
| `plan_pending_approval` | Usually released automatically by the `auto_adopt_clean_plan` gate recipe (on by default) unless it touches a forbidden area or carries `scope_hint: large`. If it stays parked: only parks for **large** (or unresolved) scope tier — a small-tier plan advances unattended. For a forbidden-area or recipes-disabled park, the orchestrator reads the plan comment, verifies it is faithful to the ticket, then runs `cw dev-queue approve <T> -c <client>`. A `scope_hint: large` park is the operator's own opted-in human gate: the orchestrator notifies the human and does not approve it. The approval is recorded on the dev-queue row (`plan_approved_at`) and reaches the re-dispatched plan stage via `queue_metadata` on every tracker; `approve` also prints an audit-only `<!-- auto-dev-plan-approved: <sha> -->` comment that names the approved draft's fingerprint (the unbound `<!-- auto-dev-plan-approved -->` when no valid fingerprint is recorded). cw posts and queues nothing: post the printed text with your tracker's own tool if you want the ticket to show the approval. It ends with the agent marker, and nothing reads it back as approval evidence — the evidence is the row's `plan_approved_at` and `plan_approved_fingerprint`. Advances to impl only once the plan is quality-reviewed (both signoff markers present); otherwise `approve` re-queues at plan stage to run Plan Quality Review first (#968). |
| `review_pending_approval` | Usually released automatically by the `auto_approve_clean_review` gate recipe (on by default) unless health is degraded, a forbidden area is touched, or it carries `scope_hint: large`. If it stays parked: only parks for large (or unresolved) tier, except the finalize park (`stage_reached: "stage4a_merge_gate"`, see "Which verb for which park" below), which parks at any tier because a finalize Step 4.0b stale-tip park carries the ticket's real tier (#2911). For a degraded-health, forbidden-area or recipes-disabled park, the orchestrator verifies the pushed branch diff and gates, then runs `cw dev-queue approve` to advance to FINALIZE (which creates the PR) — or ships it directly (§9.4) and cancels the task. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. A `scope_hint: large` park is the operator's own opted-in human gate: the orchestrator notifies the human and neither approves nor ships it. With signoff configured, `approve` re-routes to `AWAITING_OPERATOR_SIGNOFF`; approve again (§2). |
| `merge_pending` | PR created but CI/merge gate not yet cleared (#899). Not a failure — the task parks with `pr_url` preserved; monitor the PR. Do **not** re-dispatch. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. |
| `scope_exceeded` | Scope rejection; the orchestrator relaxes the constraint and re-dispatches, or closes the ticket only when its acceptance criteria are verified satisfied (cite the merged PR/commit in the close comment) or it is verified duplicate/obsolete (cite the superseding ticket). |
| `forbidden_area` | Forbidden-area rejection; the orchestrator updates constraints or reroutes. |
| `blocked` | Triage `blocker.reason`. Check `blocker.retry_eligible` and `blocker.recovery_hint`. `blocker.reason: "plan_unreviewable"` / `"plan_unsound"` mean plan review needs orchestrator judgment. On either PLAN lane (codex, or claude-native through `cw dev-queue plan-ledger`), `"plan_review_unconverged"` (an open blocking finding after the third revision) and `"plan_review_deadlock"` (an unchanged section or a dispute held twice) are not retry-eligible: read the findings in `blocker.details`, then answer with `cw dev-queue resolve <T> -c <C> --file <decisions.md>` (a deadlock needs new text; see the "Review rounds" bullet of the codex PLAN section below) — if the pipeline bounces repeatedly on an intricate ticket, use the **spec-driven subagent escape hatch** (§7) rather than retrying. A `blocked` at FINALIZE with `blocker.reason: "agent_block"` self-heals: dispatch auto-regresses the ticket to IMPL (up to 2 regressions, #770) — no operator action. |
| `merge_gate_blocked` | A prior pipeline PR is still open. The orchestrator merges or closes it, then re-dispatches. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. The row has no PR of its own to repair, so its release is a plain `cw dev-queue requeue`, not a regress. Each consecutive park on the same gate backs the row off before it can be claimed again: 60 s, doubling to a 900 s cap (#2717). The page's `breadcrumbs` read `occurrence=N next_eligible_at=<ISO>`. `cw dev-queue requeue` bypasses the wait, and under `reap_policy: auto` the Variant B release clears it once the blocking PR is MERGED or CLOSED. The delays are fixed constants, not configurable; set the per-client `gate_block_backoff_enabled` setting to `false` to disable the rollout; the next claim ignores a gate-owned wait already stamped on a row (a usage-limit or spawn-error window still holds). While waiting, `cw dev-queue show` and lane summaries label the row `spawn_error_backoff`. To stop the park altogether for a client, set `merge_gate_enabled: false` in `clients.yaml` (#2851, operator-only; `cw doctor` lists it as `merge-gate/<client>`); the worker then skips Stage 4a, notes `merge gate disabled by client config` in `friction_highlights`, and never emits this status. Risk: a PR that conflicts with an open sibling is created anyway, and whichever merges second needs a manual rebase. |
| `stale_dispatch` | **This** ticket already has an open, unmerged PR from an earlier dispatch (#1862) — distinct from `merge_gate_blocked`, which is about a *different* ticket's PR. The session found it and refused rather than re-implementing work already in review; `blocker.details` names the PR. Land or close that PR, then `cw dev-queue requeue <T> -c <client>`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. Re-dispatching first just reproduces the refusal. |

Not a sentinel status but seen in the same `disposition` field:
`stale_dispatch_gate` — the same condition caught *before* any session was
spawned, by the pre-dispatch open-PR gate. Recognizable by
`blocked_reason: "pr_already_open_pre_dispatch"`, an empty `session_id`, and
a `dispatch.tick` event carrying `skip_reason=stale_pr_blocked`. Same
operator action as `stale_dispatch` above. The gate covers PLAN/IMPL-stage
`PENDING` rows only (a REVIEW/FINALIZE ticket legitimately has an open PR)
and fails open on any `gh` error, so it can hold a healthy ticket only if the
PR is genuinely open. The park records that PR's URL as the row's `pr_url`
when `gh` reports one (#2740): `cw dev-queue show <T> -c <client>` prints it
as `pr: #N <url>` and `cw dev-queue tasks` shows `#N`. Stamping a new URL also
resets the row's `pr_state`, since `requeue` keeps the terminal `pr_state`
hydrated for an earlier PR. A lookup without a
usable URL still parks with `pr_url` empty. `requeue` clears it, and the next
claim re-runs the gate, which reads the 300s `open_pr_probe` cache that
`requeue` does not invalidate: within 300s of the earlier probe the row can
re-park on the earlier PR (and its URL); after that window it records the PR
open then. The row is not
auto-released when that PR merges (#1902). Because it now has a `pr_url`, the
row is hydrated by `pr_hydrate` (one `gh pr view` per pass, every
`pr_hydration_interval_seconds`, default 150) and can emit `pr.*` events that
are in the default operator-forward set (`pr.merged`, `pr.ci_failed`,
`pr.review_received`, `pr.mergeable`), so you may now be notified about the
earlier PR.

Also not a sentinel status, and not even a park:
`worktree_occupied` (#2077) — a PENDING ticket's per-ticket worktree is
currently held by a live session or daemon worker, caught either before the
row is claimed (the pre-claim occupancy screen) or, if that screen's check
raced with a `HookContextConflictError` during spawn, released again with no
attempt charged. Recognizable by a `dispatch.tick` event carrying
`skip_reason=worktree_occupied` and, in the second case, by the operator
`emit` line's `OCCUPIED` prefix. Two causes need different handling. If the
occupying session is genuinely working, the condition resolves itself once it
finishes and the session must not be closed (see `cw-queue-peek`'s
row/session-mismatch guidance for how to tell this apart from a genuine
wedge). If the session already routed its result but was never completed (a
Stop with background work still running, #2458; doctor class
`wedge/active-routed-result-stranded`), it never finishes on its own:
`cw dev-queue approve` (plain or `--scope-drift`; it closes after the
approval) and `cw dev-queue requeue` (it closes before the requeue, after
pre-checking it) stop its worker, confirm the worker left the daemon roster,
and close the session (#2517). Any caller of those commands, including an
agent or orchestrator session, does this. If the stop does not take they exit
non-zero and name `claude stop <id>`; an `approve` that fails there has
already approved the ticket, so close the session with
`cw spawn close --confirmed-dead <id>` once the worker is verifiably gone
(absent from `~/.claude/daemon/roster.json`, transcript flat, no live process) instead of
re-running `approve`. A session whose background work is still draining is
left running. Approvals made by unattended paths (the auto-adopt gate recipe,
`drain`, `auto_fix_ci`) do not close it; the doctor class reports the fix.

Also not a sentinel status, and the row is not parked but cancelled:
`ticket_closed` (#1605), the closed-ticket guard. Before a PENDING PLAN/IMPL
row is claimed, dispatch reads its GitHub issue state (`gh issue view <T>
--json state`, scoped to the client's git dir) outside every lock. A CLOSED
issue cancels the row instead of spawning a worker: the row goes `CANCELLED`
with no attempt charged, a `dispatch.tick` event carries
`skip_reason=ticket_closed` and `cancel_reason=ticket_closed`, and the
dispatcher log names the reversal. Scope and safety:

- **GitHub only.** A client whose `tracking.primary.system` is not
  `github-issues` (Linear, other, or unset) is never read (ADR-0013).
- **Fail open.** A timeout, a missing `gh`, a non-zero exit, bad JSON or a
  state other than `OPEN`/`CLOSED` never cancels; the row dispatches as
  usual and the read is retried after 90 s.
- **Bounded.** At most 10 reads per client per tick (5 s timeout each, 25 s
  budget), only for rows in lanes that can claim this tick, in claim order.
  A row past the cap or budget is held `PENDING` for that tick (no event, no
  write) and read on a later one; it is never claimed unchecked.
- **Not guarded:** REVIEW/FINALIZE rows, adopted rows, rows already carrying
  a `pr_url`, non-numeric ticket ids, and RUNNING rows (a ticket closed under
  a running session is out of scope).
- **Reverse it** with `cw dev-queue requeue <T> -c <client> --from-cancelled`.
  The requeue sticks even while the issue stays CLOSED: the guard stamps the
  cancelled row in `dispatch_state.json` (`ticket_state_probe`, keyed by
  `client/ticket::created_at`) and leaves a requeued row with that stamp
  alone. A fresh `cw dev-queue add` is a new row and is guarded again. The
  concierge cancelled-row restore and `auto_fix_ci` never un-cancel a
  stamped row. Closed verdicts are cached for the row; OPEN verdicts for
  300 s.

Also not a sentinel status:
`validation_failed` — the sentinel was emitted but malformed. The queue
auto-requeues the ticket to PENDING (clearing `session_id`) until the
attempt cap, then fails it. If it recurs, inspect the raw JSON with
`cw result validate` before re-dispatching.

### Which verb for which park (#2692)

`approve` releases a gate an operator holds; `requeue` re-runs a stage;
`unblock` clears a salvage park. There is no verb that does whichever fits:
every refusal names the right one for the row (`Run: ...`), and
`cw dev-queue show` lists them all.

- Plan or review approval gate (`plan_pending_approval`,
  `review_pending_approval`, disposition `approval_gate`) without
  `scope_hint: large`: `approve`; `requeue --stage <current>` re-runs it
  instead.
- Human-kept gates — `AWAITING_OPERATOR_SIGNOFF` (`signoff: operator`), a
  finalize hold (`finalize_gate_held`: `hold_finalize` /
  `finalize_gate: manual`), a stage stop (`stage_stop_held`: `impl_gate` /
  `review_gate`), a `scope_hint: large` approval gate: the
  operator runs `approve`; an agent notifies the human. `show` and every
  refusal label the row's command `operator-only human gate; not for an
  agent to run`, `show --json` flags it `operator_only: true`, and `tasks`
  shows `HUMAN GATE: approve`. When `approve` cannot take the gate, the
  labelled command is a `requeue --stage <stage>` instead (`tasks` shows
  `HUMAN GATE: requeue --stage <stage>`): at the terminal stage of the lane
  pipeline it releases the gate and ships; when no bound session is at the
  gate (none recorded, or a `scope_hint: large` approval whose session is
  not at the gate) it re-runs the stage. An agent runs neither (#2718,
  #2760).
- Finalize park (`review_pending_approval` at FINALIZE, sentinel
  `stage_reached: "stage4a_merge_gate"`): `requeue --stage review`, never
  `approve` (refused at the terminal stage) or a finalize re-run. A Step 4.0
  approval park (friction `review_approval_park: <token>`) is labelled
  operator-only: the large-tier approval is recorded at review. On a lane
  without a review stage that requeue is refused, so `cw dev-queue show`
  names the release that lane accepts instead (see "Large ticket on a lane
  with no review stage" below, #2779). A Step 4.0b
  stale-tip park (friction `review_tip_check: stale (<reason>)`, tier
  `small` or `large`) is a requeue an agent may run unless the row carries
  `scope_hint: large`: for `commits_after_clean_round` or `no_clean_round` a
  review round is needed, and for any other reason fix the push or network
  cause first. The exception is `tip_check_fetch_failed` (origin could not
  be fetched: refused credentials, an unreachable remote): it is released by
  a plain `requeue --stage finalize` once the cause is fixed, never
  `--stage review`, with the same agent-runnable / `scope_hint: large`
  labelling, since no review round can cure it (#2910). Dispatch never
  auto-completes either park, and the requeue cannot ship an unreviewed
  commit, because finalize re-checks the tip before every auto-merge arm
  (#2767, #2911).
- Which stage a review approval parks at: a `review_pending_approval`
  sentinel stamped `stage_reached: "stage3_review"` parks at REVIEW (the
  Claude-native and codex review lanes alike), where `approve` releases
  it. Only the finalize park above lives at FINALIZE, by design. A
  `stage3_review` sentinel reported by a row already at FINALIZE never
  reached the stage that row was dispatched for, so it also stays at
  FINALIZE, with the attention reason `earlier_stage_report` (#2762).
- A row whose stage is missing from its lane pipeline: `show` lists `show`
  and a plain `requeue` (`approve` and `requeue --stage` refuse it); the
  requeue is labelled operator-only for a human-kept gate (#2760).
- `review_health_gate`, `review_artifacts_stale`, `awaiting_operator`,
  `codex_must_fix_mechanically_rejected`: `requeue` (re-runs the stage), or
  `drain --held` for every such park of the client. `approve` never releases
  them.
- `branch_behind_main`: the branch conflicts with the default branch (a branch
  that is merely behind never parks here, #2979). For a REVIEW park, merge the
  default branch into it once and resolve the conflict (a merge,
  never a rebase or force-push), then `requeue`. Not drained, not approved.
  For an IMPL park (#4145) with no review feedback and no hand merge, a plain
  `cw dev-queue requeue <T> -c <C>` re-runs IMPL, which reads
  `queue_metadata.merge_conflict` and resolves the conflict itself. For an IMPL
  park you merged by hand (a merge, never a rebase or force-push), or whose row
  carries review feedback (its plain re-run blocks `review_feedback_stale`),
  push the merged branch and run
  `cw dev-queue requeue <T> -c <C> --stage review` (`--stage finalize` on a
  lane with no review stage); do not re-run IMPL.
- `ambiguities_pending_resolution` / `premises_pending_verification`:
  these are plan-stage parks; `resolve --file <decisions.md>` records the
  answers on the row and requeues it. An answer written on the ticket settles
  nothing.
- `merge_gate_blocked` / `stale_dispatch`: merge or close the open PR, then
  `requeue`.
  Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge
  --auto`. Before any direct `gh pr merge`, run
  `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR
  repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0.
  Otherwise leave the PR for a human. Do not decide from the
  `.claude/project-config.yaml` in your current directory.
  A `merge_gate_blocked` (or `prior_pipeline_pr_open`) park also
  backs the row off, 60 s doubling to 900 s per consecutive park (#2717);
  `requeue` bypasses that wait and the `reap_policy: auto` release clears it.
  The delays are not configurable. To turn the gate off for a client, see
  `merge_gate_enabled` (#2851) in `config/CONFIG_REFERENCE.md`.
- `plan_scope_drift` (IMPL): `approve --scope-drift <paths>`, or `requeue`
  to re-run impl without them. When IMPL parked before the first push (origin
  has no such branch), the grant binds to the row's recorded stage base, as
  long as the local branch is still exactly there (#4442). Otherwise the
  refusal says why and, where there is a local branch, gives the
  `git push origin <branch>` to run before retrying. An adopted PR also has two zero-grant exits,
  `recover-plan-scope-drift --action replan|retry-original-plan` (see "Plan
  scope drift recovery (#4042)"). The grant drops stored review feedback whose
  `reviewed_sha` is no longer the branch head (#3637); the CLI names the dropped
  sha and the `requeue --stage impl --review-feedback-file` recovery command.
  The grant is also recorded on the row (#3772): a later repair dispatch re-uses
  it while it still verifies, and only new paths are presented. `show` names the
  owner and the next action in `scope_decision`. A regress into PLAN drops the
  grants; that is the operator's revocation lever (`requeue --stage plan`).
  For an adopted PR with a committed blocking confirmation, an operator
  integrating another tool can supply both `--expected-head <reviewed-sha>`
  and `--expected-park <token>` with the exact paths the current park requests.
  Read `scope_decision.park_token` from `show --json` before evaluating the
  evidence; do not fall back to unguarded approval if the token is absent.
  The guarded command takes the queue and review ledger locks, checks the
  live PR head and base, then re-reads the park and its committed verdict.
  A busy ledger returns a refusal immediately. The command holds both locks
  through the queue save and any audit compensation. The parked session
  supplies the requested paths and its worktree contains the verdict.
  A request whose paths were redacted, shortened, or ambiguously delimited
  does not get a token.
  Settling the final actionable finding in an in-progress confirmation makes
  its token unusable and leaves no fresh token to read. The guarded command
  does not settle a lagging row.
  A confirmation needs a verdict digest to supply a token. An in-progress
  confirmation also needs the identities of the fixes dispatched in that round.
  Obtain fresh review evidence through the normal review workflow.
  On `{"scope_grant":"not_applied","reason":"..."}` (nonzero exit), re-read
  and re-evaluate the evidence; do not just substitute a new SHA or token.
  The token is a snapshot check, not operator authority or GitHub approval.
- Codex MUST_FIX park (`codex_must_fix_findings`):
  `approve --override-must-fix --reason "<why>"`, then
  `requeue --stage finalize` (§7); if the ticket or lane has a finalize
  hold, operator signoff or scope_hint: large, this step is the human's.
- Salvage park (session `reap_reason: SALVAGE_PARKED`): `unblock`, or
  `requeue`. `unblock` applies to salvage parks only.
- `PENDING`: `wait` (a `requeue` is an exit-0 no-op); `RUNNING`: `wait` or
  `cw queue peek`; `COMPLETED`/`FAILED`/`CANCELLED`:
  `requeue --from-completed|--from-failed|--from-cancelled`. A `COMPLETED`
  shipped row paged as `shipped_pr_checks_failed` is the exception: it is
  recovered with `recover-red-pr`, not `--from-completed` (see "Red shipped
  PR" below). A `COMPLETED` shipped row that is CONFLICTING/DIRTY is released
  per "COMPLETED row recovery". A parked row with a red or conflicted PR takes
  `requeue <T> -c <C> --stage impl --regress` (plus `--review-feedback-file`
  when you hold head-pinned evidence). Never approve or finalize past a red or
  conflicted head.

**Row lag.** A worker can record its result before the dispatch loop routes
its completion, so the row still reads `RUNNING` while `cw dev-queue wait`
already reports the park. (For a `plan_pending_approval` /
`review_pending_approval` result, `wait` now keeps waiting until dispatch
routes the row, then exits 2 or 4 — or 5 after 300 s unrouted.) `approve` and `requeue` first route such a row
the way the dispatch loop would (bounded at 10s, one stderr line saying what
was routed); if the completion is not routable yet they refuse as before,
naming `cw dev-queue wait`. When that routing just parked the row at a
human-kept gate, `approve` refuses with `its recorded sentinel was just
routed` and releases nothing: the operator reviews the row and runs a
second `approve`.

---

## 5a. Morning drain (`cw dev-queue drain --held`)

RFC 0011 A4 (#1161): a batch sibling of `cw dev-queue requeue` for Rule-5
availability parks — tickets `BLOCKED_ON_USER` with
`disposition=awaiting_operator` because dispatch could not reach the
operator or a dependency (RFC 0011 A1, #1254), not because anything is
actually broken. Resuming these one at a time (`requeue <T> -c
<client>` per ticket) doesn't scale once a client accumulates several
overnight.

```bash
# Preview what would resume, no mutation:
cw dev-queue drain --held --client <client> --dry-run

# Resume every availability-park ticket for a client, at each one's own
# current stage:
cw dev-queue drain --held --client <client>

# Restrict to a single lane:
cw dev-queue drain --held --client <client> --lane <lane>
```

Exit code is `0` iff every selected ticket drained (or the selection was
empty, or `--dry-run`); nonzero iff any ticket failed (e.g. its status
raced away from `BLOCKED_ON_USER` between the drain's selection snapshot
and the per-ticket requeue — every outcome is still echoed individually
before the batch-level failure is raised).

**`drain --held` does NOT release A3 force-holds** (`disposition
=finalize_gate_held`, #1160's proactive stop-before-finalize) or stage
stops (`stage_stop_held`, #4420) — those
gate on caller provenance and only release via `cw dev-queue approve
<ticket> -c <client>`. The morning routine is therefore two commands: this
one for availability parks, `approve` per deliberate force-hold (see §5's
`review_pending_approval` / `plan_pending_approval` rows above).

---

## 6. Cleanup after terminal (ordering matters)

Wrong ordering leaves phantom PENDING orphans. Follow this sequence:

```bash
# 1. Close the live daemon worker. This stops the daemon surface, marks the
#    session COMPLETED, and atomically CANCELs the owning RUNNING queue task
#    so reconcile cannot revert it to PENDING and re-spawn it (#317).
cw spawn close <session-id>

# 2. Remove the dev-queue task
cw dev-queue remove <TICKET-ID> --client <client> --all
```

`cw spawn close` **refuses a session that is already COMPLETED**. In that case, skip straight to `cw dev-queue remove`.

If the task is already in a terminal queue status but wedged (e.g.,
`RUNNING` with no live session), `cw doctor --reap` detects and repairs
common wedge conditions:

- `wedge/task-running-no-session` — reverts task to PENDING. A RUNNING row
  whose dev-queue stamp failed after its worker launched (#2502) is usually
  not left for this: reconcile adopts it onto its recorded session
  (`task.session_adopted`, #2591) once the worktree's `cw-context.json` ties
  the session to the claim, after which it is an ordinary bound row and no
  longer a wedge. A row reconcile cannot tie, for example because the
  `sessions.json` write also failed, is still reported here. **Check the
  roster and `cw list` first** (#3328): class 2 reverts a RUNNING row with no
  session, or an absent one, even while a worker is live, and it does not read
  the launch marker or skip a row carrying the `?unowned_unconfirmed` note.
  Reconcile itself parks a row whose claiming process is provably gone
  (`unowned_running_row`, described with the other dispositions under
  "Circuit-breaker pause and held slots") and pages one it cannot tie
  (`unowned_running_unconfirmed`). It is skipped for a row mid fix-loop handoff
  (#3963).
- `wedge/task-running-completed-session` — reverts task to PENDING; skipped for a row mid fix-loop handoff (#3963) or whose completion event is still unconsumed (#3842).
- `wedge/terminal-sibling-park` — a `BLOCKED_ON_USER` row with
  `disposition=terminal_sibling` (see below) that was never claimed
  (`attempts == 0`, no `session_id`) — cancels the row. Never a PENDING
  revert: the ticket's real row already finished, so there is nothing to
  revert it *to* (reverting it just gets it re-parked `terminal_sibling` on
  the very next reconcile pass).
- `wedge/active-daemon-stale-no-sentinel` (#2078) — an `ACTIVE` session still
  present in the daemon roster with a stale transcript and no terminal
  sentinel (a plain/non-headless spawn whose harness never re-fired the Stop
  hook that would have completed it) — marks the session `COMPLETED`, stops
  the daemon surface, and reverts the owning task to PENDING.
- `wedge/active-null-liveness-orphan` (#2237) — an `ACTIVE`/`IDLE` DAEMON
  session with no daemon surface and no local-process liveness record past its
  spawn grace, holding a ceiling slot no other detector can see — advisory
  only (ADR-0014: no roster/PID/terminal-result evidence backs it). `cw doctor`
  reports it with the exact recovery command; nothing is reaped automatically.
  For an opencode session the recovery is two steps (#2663): stop the
  process named in the `spawn_post_launch_failed` breadcrumb
  (`<backend> pid <pid>`), then run `cw spawn close <id>`; `cw spawn close`
  alone does not stop it. If no page names a pid (the page is best-effort),
  find the worker process in the session's worktree; if none is running, skip
  the stop step. Other backends keep the `cw spawn close <id>`
  command alone. Excludes `CODEX_BACKEND` sessions (owned by `codex_boot`,
  #2285/#2307).
- `wedge/active-routed-result-stranded` (#2524) — an `ACTIVE`/`IDLE` DAEMON
  session whose staged result a #2458 partial route already routed (the
  ticket's row advanced), with no `RUNNING`/`BLOCKED_ON_USER`/
  `AWAITING_OPERATOR_SIGNOFF` row bound to it, its worker still in the daemon
  roster, and a transcript in the 30m/45m liveness bucket. It holds a ceiling
  slot and its worktree. Reconcile has already paged it once
  (`session.needs_attention`, `paused_status=routed_result_session_stranded`).
  One case closes automatically (#2715): when the routed result is `shipped`,
  its own PR is OPEN or MERGED, and the worktree's drain stamp is readable,
  carries this session's id and is past `fix_loop_await_deadline_minutes`,
  reconcile's shipped release closes it on the next tick (same
  `reap_reason`, no queue row touched) before it is ever paged. A stamp
  written before #2715 carries no session id, so such a session stays here
  for you. Everything else is closed only by an operator, under any
  `reap_policy`. A plain
  `cw doctor` reports it; `cw doctor --reap` closes **every** session of this
  class (marks it `COMPLETED` with `reap_reason=routed_result_stranded` and
  stops its worker) and never touches a queue row. To close just one, run
  `cw spawn close --confirmed-dead <id>`; in a non-TTY session, close one
  with `cw doctor --reap --yes --routed-session-id <id>`. Either close only
  after liveness evidence for that session: the routed result is on record, its
  transcript is flat, and no live process is working in its worktree. The
  `--routed-session-id` form closes the named session immediately, without
  waiting for the staleness bucket (#2708): it stops the worker and confirms
  it gone from the roster before flipping the session, and otherwise refuses
  with exit 1 and the reason on stderr. It does NOT verify transcript age or
  live non-subagent processes, so that liveness check stays yours to make
  before you order the close. `cw dev-queue approve` and
  `requeue` also close this session when run for the ticket (see the
  `worktree_occupied` paragraph).
- `wedge/pending-worktree-occupied` (#2516) — advisory only. A `PENDING` row
  that dispatch has skipped as `worktree_occupied` on 60 or more consecutive
  per-ticket ticks, the newest within the last 90s: a live session or daemon
  worker holds the ticket's worktree and never releases it. The finding has
  no session id; the client and the count are in its recipe. A plain
  `cw doctor` reports it on every run; `cw doctor --reap` changes nothing for
  it. Inspect with `cw dev-queue show <ticket> -c <client>`; if the holder is
  dead, `cw spawn close --confirmed-dead <id>`, then `cw dev-queue requeue` /
  `approve`. Also check `wedge/leaked-daemon-worker`. A stale run is not
  reported here: a loop that stopped ticking is the loop-liveness check's
  case.
- `wedge/operator-gated-park` (#2739) — advisory only. A `BLOCKED_ON_USER` row
  that holds a lane slot (`occupies_lane_slot`: since #3774, only while its
  worker is live or its claim unsettled; a settled park holds none and is not
  reported, but stays in `cw dev-queue status`) while parked on a deliberate
  operator gate: disposition `finalize_gate_held`, `stage_stop_held`,
  `stage_stop_unenforceable`, `stale_dispatch_gate`,
  `attempt_cap_blocked`, the RFC 0016 adoption parks, `review_approval_gate`,
  `review_capability_unmet` (#3790),
  `worktree_setup_failed` (#4445: see **`worktree_setup`** below),
  `plan_copy_write_failed` (#4600: see **cw's plan copy** below),
  `binding_unreachable`, `binding_unbound` or
  `binding_tool_missing` (RFC 0019 H2b #3744; the legacy `tracker_mcp_gate`
  reads as `binding_unreachable`; #3055: fix the branch settings file or the
  backend's MCP config, then `cw dev-queue requeue`) or
  `gate_not_run` (#4267: see **Park: `gate_not_run`** below),
  `gate_timeout` (#3372, legacy: see **Park: `gate_timeout`** below),
  `awaiting_ci_evidence` (#3618: see **Park: `awaiting_ci_evidence`** below),
  `dependency_hold` (#2321: reported only when it has no `blocked_on_pr` and
  still holds its slot, since a hold with an id frees its slot; see
  **Dependency holds (#2321)**), or
  disposition `blocked` with a `codex_fix_*` `blocked_reason`. These rows look dead but wait on an operator, so
  `wedge/blocked-on-user-dead-session` skips them; this class is the visible
  counterpart, so a lane slot held by such a row is not left unexplained.
  A plain `cw doctor` reports it on every run; `cw doctor --reap` never
  changes the row's queue fields (status, disposition, blocked_reason,
  session_id, pr_url) through any reap selector. A session bound to the row is
  a separate surface: it is reaped only under class 6/8 (or
  `cw doctor --reap <SESSION>`) on that session's own evidence. The recipe is the row's own next
  command, as the `NEXT` column of `cw dev-queue tasks` shows it; a human-kept
  gate's command is labelled operator-only and is for the operator, not for an
  agent to run. A terminal_sibling row holds no slot and is the section
  below's case.
- `wedge/leaked-daemon-worker` (#2480, #2670) and the advisory
  `spared-unrecorded-workers` (#3257). The reconcile leaked-worker sweep stops
  a daemon roster worker on its own only when its cw session is terminal, or
  when no cw session names it and it is evidenced orphaned: its `startedAt` is
  at least 180 s old and its cwd is inside a configured client's cw worktree
  base. The wedge lists those, and `cw doctor --reap` stops them. Every other
  unrecorded worker is **spared** and stays on the roster: one younger than
  the grace, one with no `startedAt`, one whose cwd is not a cw worktree or is
  outside every configured base (a removed client, a changed
  `worktree_base`), and every unrecorded worker while `clients.yaml` is
  unreadable. `spared-unrecorded-workers` lists the spared ones older than the
  grace, each with its short id and cwd; a worker with no `startedAt` cannot
  be aged and is not listed. The remedy is by hand: `claude stop <short_id>`,
  after checking the cwd for unsaved work. A hand-launched non-cw
  `claude --bg` worker also appears there; leave it if it is intentional. A
  spared worker does not block re-dispatch: worktree occupancy does not count
  an unrecorded worker (the ADR-0006 occupancy trade-off). The advisory is
  read-only, is not a wedge finding, and no `--reap` selector acts on it.

Run `cw doctor --reap --json` for machine-readable output.

To repair one wedged ticket without touching anything else, run
`cw doctor --reap --ticket <T> -c <C>` (#2716): it reverts, collapses,
cancels or reaps only rows and sessions of that (client, ticket), skips the
global reconcile, the leaked-worker sweep and the routed-result close, and
lists each check it ran and skipped as `scoped-reap/*`, led by
`scoped-reap/scope`, which echoes the resolved `client/ticket` and the
matched-finding count (`[WARN]` at zero, so check a mistyped `-c` or
`--ticket`; the exit code stays 0) (a class-6/8 session
whose record is unreadable or belongs to another client is skipped and named
in `scoped-reap/session-skipped`).

#### `terminal_sibling` duplicate rows (GitHub #2100)

A `disposition=terminal_sibling` `BLOCKED_ON_USER` row is a duplicate:
`park_terminal_sibling_tasks` parks any `PENDING` row whose `(client,
ticket_id)` already has a terminal (`COMPLETED`/`CANCELLED`) sibling. The
usual source is a PR-watcher recipe (e.g. `auto_fix_ci`) re-dispatching a
ticket whose queue row is already terminal; as of #2100 that recipe
requeues the ticket's own row in place instead of minting a fresh one, so a
genuinely new `terminal_sibling` duplicate should be rare going forward —
this section covers cleaning up an existing one.

`cw doctor --reap` auto-cancels the narrow, safe shape above
(never-claimed, no session). A row with claim history (`attempts > 0`) is
left alone — inspect it before deciding, then remove it directly with the
`--status`/`--disposition` selectors on `cw dev-queue remove` (combine them
to target the exact row without `--all`, which would also delete the
ticket's legitimate row):

```bash
cw dev-queue remove <TICKET-ID> --client <client> \
  --status blocked_on_user --disposition terminal_sibling
```

`remove` never prompts. When a deleted row held operator constraints it prints
one `warning: removal of <T> (<C>) discarded ...` line per such row on stderr
after the removal (exit 0), naming the constraints, resolutions, priority,
attempt counts, stage high-water and plan approval the row carried (#4051).

### Park: `review_capability_unmet` (#3790)

A PENDING REVIEW row whose lane's runner lacks a capability the client's
`review.engine.requires_runtime_capabilities` names is refused before claim. It
is `BLOCKED_ON_USER` with `disposition: review_capability_unmet`, uncharged, and
the stage stays REVIEW. Fix the config in `clients.yaml`: declare the missing
slugs on the lane's `pipeline.executors.review.runtime_capabilities`, or remove
them from the engine. Then `cw dev-queue requeue <T> -c <C>`. To re-lane instead,
run `cw lane pause <lane> -c <C>` on the incompatible lane first, then
`cw dev-queue requeue <T> -c <C>`, then `cw dev-queue move <T> -c <C> --to <lane>`,
then `cw lane resume <lane> -c <C>`. `move` needs the row PENDING, and a requeued
row is PENDING in the incompatible lane, so without the pause a dispatch tick may
re-park it before `move` runs. `cw doctor --reap` never reverts this park.

### cw's plan copy (#4600)

When cw releases a ticket past PLAN (an approve, an automatic advance, a forward
requeue or the claim-time bypass), it first copies the worktree's `.cw/plan.md` to
`~/.local/share/cw/plan_copies/<client>/<ticket>.json` and records the text's
fingerprint on the row as `plan_copy_fingerprint`. There is one copy per ticket;
the next release replaces it. If the worktree has no readable plan, the field is
cleared and the ticket advances with no copy.

If an IMPL row's `.cw/plan.md` is missing, cw writes it back from the copy before
the worker starts, on every backend. A plan file that exists is never overwritten.

- **Park: `plan_missing` with a check name.** The row names a copy cw would not
  use, and cw does not fall back to the outbox or a ticket comment. The
  `blocked_reason` (claim path) or the blocker details (codex) name the check:
  - `copy_missing`: there is no copy file.
  - `copy_unreadable`: the file cannot be read or parsed, or a newer cw wrote it.
  - `copy_identity_mismatch`: it belongs to another client or ticket.
  - `copy_corrupt`: its text does not match its own fingerprint.
  - `fingerprint_mismatch`: it is not the plan this row released.

  Run planning again: `cw dev-queue requeue <T> -c <C> --stage plan --regress`.
- **Park: `plan_copy_write_failed`.** The plan is readable but cw could not write
  its copy, so the ticket stays at PLAN. No attempt is charged. The
  `blocked_reason` and the breadcrumbs name the path and the error. Fix the cw
  state directory (space, ownership, permissions), then
  `cw dev-queue requeue <T> -c <C>`. `cw doctor --reap` never reverts this park.
  An approve or a forward requeue that hits the same failure prints the error and
  changes nothing; run it again after the fix.
- **Rows with no fingerprint** (planned before the upgrade, or released with no
  readable plan): codex recovers from the outbox; claude-native and opencode
  block `plan_missing`. No lane reads a plan from a ticket comment.
- **Downgrades.** `plan_copy_fingerprint` arrived at dev-queue schema v69. An
  older cw that resaves the queue drops it, and the row returns to that older
  recovery. The copy files are left in place, unread.

### `worktree_setup` (#4445)

A client's `worktree_setup` commands run in a ticket's worktree before its first
worker spawns. Setting them up:
[`config/CONFIG_REFERENCE.md`](../config/CONFIG_REFERENCE.md#worktree-setup).

- **Park: `worktree_setup_failed`.** A command failed or could not run, so no
  worker started. The `session.needs_attention` breadcrumbs name the command,
  its exit code and the log. Read `.cw/worktree-setup.log` in the ticket's
  worktree, fix the command or environment, then
  `cw dev-queue requeue <T> -c <C>`, which runs the setup again.
  `cw doctor --reap` never reverts this park.
- **Stall scope.** The commands have no timeout. While one runs, the dispatch
  loop stops for every client it serves: completion consumption, PR state and
  merge steps, `dispatch_tick` and its reconcile, and the stale-client watchdog.
- **Finding a hung setup.** The start log line gives the pgid and the log path.
  It is INFO, so it shows under `cw -v`; without `-v`, list the dispatcher's
  child processes with `ps`.
- **Stopping it.** `kill -TERM -- -<pgid>`. The command then exits non-zero and
  the row parks `worktree_setup_failed`.
- **After a dispatcher died during setup.** An unsupervised SIGTERM, a SIGKILL or
  a crash leaves the setup's process group running, and no worker or roster
  entry shows it. Before you requeue the row or restart the loop, look for the
  orphan (the pgid from the start log line, or `ps -eo pid,pgid,ppid,lstart,args`
  for the setup command) and stop it with `kill -TERM -- -<pgid>`. Otherwise the
  next claim runs a second setup in the same worktree, and both write the same
  log.
- **Known false page.** A reconcile run by another process (for example
  `cw doctor`) reports a row that is still RUNNING and unbound after
  `SPAWN_GRACE_SECONDS` (30s) as sessionless, although setup is in flight. Check
  the setup process before releasing the row. The page latches `advisory_note`.
  The success stamp does not clear it; the next reconcile's session-id mismatch
  advisory pass clears it on the bound row, as does any later status transition.
- **Row cancelled or claimed again during setup.** Dispatch spawns nothing and
  leaves the row as it is; the dispatcher log has one warning.
- **Isolation reviewers (#4389).** A claude-native reviewer spawned in its own
  worktree runs the same commands there with `cw worktree setup -c <client>`.
  A failure parks nothing: that reviewer runs no tests, and the round's
  `friction_highlights` carry `reviewer_setup_failed: <role> (exit <status>)`.
  - **Log.** `.cw/worktree-setup.log` in the agent worktree, which Claude Code
    may remove afterwards. The `worktree.setup` events outlive it.
  - **Exit 3 is a refusal; no command ran.** The directory is not a git
    worktree, belongs to another repository, is the client's main checkout, holds
    `.claude/cw-context.json`, or would share a venv (an absolute
    `UV_PROJECT_ENVIRONMENT` or a symlinked `.venv`).
  - **`cw doctor`** warns `worktree-setup/<client>` when the client's last two
    completed setups both failed. One later success clears it.
  - **`--status`** runs nothing and prints this worktree's latest recorded
    outcome: `started` (still running or interrupted), `ready`, `failed` or
    `none`.

### Bulk cleanup of stale terminal rows (`cw dev-queue prune`)

`cw dev-queue remove` handles one ticket at a time. To retire a backlog of
long-terminal rows in one pass, use `cw dev-queue prune`, which deletes rows
whose `completed_at` (or `created_at`, for rows that never got one — e.g.
CANCELLED) is strictly older than `--older-than` days:

```bash
# Preview only — this is the default; nothing is deleted without --confirm
cw dev-queue prune --client <client>

# Same preview, said out loud
cw dev-queue prune --client <client> --dry-run

# Actually delete
cw dev-queue prune --client <client> --older-than 90 --confirm

# Widen the status set, or cross the tenant boundary
cw dev-queue prune --client <client> --status completed,failed,cancelled --confirm
cw dev-queue prune --all-clients --confirm
```

- **Nothing is deleted unless you pass `--confirm`.** `--dry-run` wins if both
  are given. A `--confirm` run computes its candidate set once under the same
  dev-queue lock the dispatch loop takes, and prints exactly the rows it
  removed — it cannot silently delete more than it reports.
- **`--client` is required unless you pass `--all-clients`.** Prune never
  scopes across every client just because you forgot a flag.
- **RUNNING, BLOCKED_ON_USER, and AWAITING_OPERATOR_SIGNOFF rows are never
  pruned, at any age** — that is live or operator-parked work. Naming one in
  `--status` is an error, not a silent skip. Release those the normal way
  (`drain --held`, `approve`, `requeue`) first.
- **PENDING is opt-in only**: prunable solely when you name `--status pending`
  *and* a single `--client`. It is never in the default status set
  (`completed`) and is refused outright with `--all-clients`.
- Every removed row emits a `task.deleted` event with `reason=operator_prune`,
  so the deletion is auditable in `cw event` history.

This is unrelated to `cw event prune`, which trims the event log itself.

---

## 6a. Answer a paused session (`cw session send`)

A worker that pauses to ask you something parks its row `BLOCKED_ON_USER` and
then sits there. (Not every `BLOCKED_ON_USER` park is a question: a mechanical
park such as a merge gate or a dirty worktree is also `BLOCKED_ON_USER`, and a
message cannot clear it. See "Which parks does a message resume?" below.)
Before #2212 the only way to answer was lossy: close the
session, requeue the ticket, and let a fresh worker rediscover the context you
were about to hand it. `cw session send` collapses that into one command that
preserves the transcript, the worktree, the dev-queue row, and the row's
`BLOCKED_ON_USER` status.

**Find the rows waiting on you.** `cw queue peek` now reports parked rows
alongside running ones, tagged `AWAITING_OPERATOR` with the reason they
parked:

```bash
cw queue peek --client <client>
```

A RUNNING row mid fix-loop handoff prints `WAIT`, with the fix session in its
`session` column and as `fix_agent_session` in `--json` (#3963).

An `AWAITING_OPERATOR` row is waiting on the orchestrator to triage it, not wedged — it carries no
age/idle score and is never listed under "Suggested stops." A `STOP-OR-PEEK`
row is the ambiguous case that still needs your eyes.

**Answer it.**

```bash
# Inline, positionally
cw session send <session-id> "Use the second approach; the first one breaks
the lane cap."

# Inline via the flag (same thing)
cw session send <session-id> --message "Use the second approach."

# Or from a file, for anything longer than a sentence
cw session send <session-id> --message-file ./answer.md
```

Pass exactly one of the positional MESSAGE, `--message` or `--message-file`;
two or none is a usage error and nothing is queued.

**Read what it parked on.** `cw session result <session-id>` prints the
session's `last_result` JSON; `--field PATH` (repeatable, dotted, numeric
segments index lists) prints just one value, e.g.
`cw session result <session-id> --field blocker.reason`. One `--field` prints
the bare value, several print a JSON object keyed by path, and a missing path
exits 1.

The message is appended to the session's durable mailbox first, then a resume
is attempted. The command exits 0 whenever the message was **queued**, which
is the point: a queued message survives whether or not the session could be
woken right now. Exit 1 means nothing was queued at all — unknown session,
terminal session, or bad flags.

**Which parks does a message resume?** The owning row's `disposition`
decides (#2287). `cw session send` respawns the session only when an operator
message can clear the park:

- Resumes: `ambiguities_pending_resolution`, `premises_pending_verification`,
  `plan_pending_approval`, `review_pending_approval`, `stopped_without_sentinel`
  (the worker posted a park comment and exited), and `blocked` with blocker
  reason `plan_ambiguous` (the agent has an open question).
- Does not resume: every other park, including `merge_gate_blocked`,
  `dirty_worktree`, `stale_dispatch_gate`, `attempt_cap_blocked`,
  `terminal_sibling`, `fix_dispatch_ref_unresolved`,
  `codex_review_orphaned_at_boot`, `awaiting_operator`, `finalize_gate_held`,
  `blocked` with any other reason, and a row with no recorded disposition. An
  allowlist, so an unknown disposition is refused. An `IDLE` session does not
  bypass this: the row's park wins.

A refused session is not respawned and the message stays queued (exit 0):

```
Message <id> queued for session <id>.
Warning: not delivered yet — session's task is parked for disposition
'merge_gate_blocked', which an operator message cannot clear; the session was
not respawned and the message stays queued (inspect with
`cw dev-queue show <ticket> -c <client>`)
```

Fix the park the usual way (`cw dev-queue requeue`, resolve the gate, etc.).
The gate only matches a row that still links to the session
(`session_id`, or `codex_orphan_session_id`); a park that clears `session_id`
is not seen, and an `IDLE` session with no matching row behaves as before.

**What it does not do.** It does not transition the dev-queue row. The row
stays `BLOCKED_ON_USER`; releasing it is still the separate, explicit action
it always was (`cw dev-queue requeue`, `cw dev-queue approve`, etc.).

**A live session reads the message itself.** cw does not interrupt or respawn a
session that is live and mid-task (`RUNNING` row, `ACTIVE` session). The message
queues, and the session can read it between steps through cw's session inbox MCP
server, if you loaded that server. `cw session send` says which case you are in:

```
Message <id> queued for session <id>.
Warning: not delivered yet — session is live and mid-task; cw does not interrupt
or respawn it
Live delivery: cw's session inbox server is running for this session; the message
stays undelivered until the session acknowledges it.
```

Without the server, the last line is:

```
Live delivery: no cw
session inbox server is serving this session (load 'cw session-channel proxy'
through your MCP configuration), so it cannot read the message while active.
```

Both cases exit 0, and the message is on disk either way. An unread message
stays in that session's mailbox. It is read only by that session's inbox server,
or carried by the resume that a later `cw session send` to the same session
triggers while it is paused. Other resume paths do not deliver it: a requeue, an
approve or the next stage starts no delivery, and a later stage starts a new
session that does not see it. If the session finishes, give the instruction
again through the row-side command, such as `cw dev-queue resolve` at a plan
park or `cw review constrain` for a change to the implementation.

**Load the inbox server.** cw never adds it to a worker. Load it through your own
MCP configuration, for example at user scope:

```bash
claude mcp add --scope user cw-session -- cw session-channel proxy
```

`config/cw-session.mcp.json.example` has the same entry as a file. The server
offers two tools. `inbox_read` returns the unread messages, and `inbox_ack` marks
them handled up to an id. The stage instructions tell a worker's main session to
call them between steps. Outside a cw worktree both tools refuse.

Limits:

- **Permissions are yours.** If your permission mode would prompt for them, allow
  `mcp__cw-session__inbox_read` and `mcp__cw-session__inbox_ack` in your own
  settings. Otherwise an unattended worker waits on the prompt.
- **MCP narrowing removes the tools.** A worker profile that uses
  `--strict-mcp-config`, or a matching `disallowed_mcp_tools` pattern, leaves the
  worker without them.
- **Push is a hint.** The server also sends a channel notice per message. It needs
  the harness's channel flag, which background sessions drop, so do not count on it.
- **The harness must identify itself.** Both tools refuse when the harness passes no
  `CLAUDE_CODE_SESSION_ID`, or one that is not the session cw recorded.
- **An early `inbox_ack` can be refused.** It answers `identity_unconfirmed` until cw
  has recorded the session's Claude session id, at spawn or in a later reconcile
  pass. The message stays queued and is returned again.

A message is coordination only. It never approves, resolves or settles anything;
use the row-side commands for that. See ADR-0017 for the full decision record.

## 7. Patterns

### Harden before dispatch

Run `/harden-ticket` on a ticket before the first dispatch to surface
ambiguities and unsound premises upfront. This eliminates the
ambiguity/plan-review whack-a-mole loop that burns dispatch cycles.

#### Resolutions are binding only with the marker

The plan stage does not recognise resolutions by their heading. It greps the
**live-fetched** ticket comments and body for the literal string
`<!-- auto-dev-preflight-resolutions -->`, and only a source carrying that
marker is injected into the plan agent's prompt as a `## Binding Pre-flight
Resolutions` list of constraints. `/harden-ticket` appends the marker
automatically.

The author counts too. On GitHub the comment, or the issue whose body carries the
section, must be written by an owner, member or collaborator of the repository.
On a declared non-GitHub tracker any commenter qualifies, with or without
`operator_ids`. A client with no `tracking.primary.system` may bind nothing from
the ticket, so declare it. Each marker comment that does not bind adds a
`preflight-resolutions-unbound: <comment id> reason=<reason>` friction line. A body
section that does not bind adds `preflight-resolutions-unbound: body`, with no reason.
When the row also holds `cw dev-queue resolve` answers, the plan gets both and the
row wins point by point.

**A hand-written resolutions comment without the marker is advisory, not
binding — and nothing reports that.** The comment still reads as authoritative
to a human, and plan agents frequently comply anyway on their own judgment,
which is what makes the omission so hard to notice. Write the marker comment
before a row is parked. Ordinary tickets often converge fastest by dispatching
first; answer their consolidated park with `cw dev-queue resolve`, not with a
comment.

Two consequences worth knowing:

- **One marker-bearing source binds.** The newest binding comment wins over an
  older one. A marker-bearing body section
  whose issue author qualifies is authoritative when both channels carry it; one
  whose author does not qualify binds nothing and hides no comment.
- **"Missing `## Pre-flight Resolution Conformance` section" is a false
  positive when no marker exists.** The plan is explicitly instructed to *omit*
  that section when nothing was injected, so a reviewer flagging its absence is
  applying a rule that does not apply. Check for a marker-bearing source before
  acting on that finding — the reviewer cannot see whether injection happened.

### Ship past a codex MUST_FIX park (#2205)

A ticket parked `BLOCKED_ON_USER` with `blocked_reason: codex_must_fix_findings`
has a blocking codex review verdict. When you decide to ship the branch anyway
(a false positive you accept, a finding a follow-up ticket will fix), record
that decision first — `requeue --stage finalize` alone no longer ships it,
because FINALIZE's MUST_FIX Override Verification step re-reads the worktree's
`.claude/review-verdict.json` and parks the row again with the same reason:

```bash
# 1. Record the override: durable on the row, audited as TICKET_APPROVED
#    (actor, reason, reviewed SHA, finding identities). Stamp-only; it also
#    records an operator review approval bound to the verdict's reviewed
#    commit, so a large ticket passes finalize's approval check (#2779).
uv run cw dev-queue approve <TICKET> -c <CLIENT> --override-must-fix \
  --reason "false positive: X is guarded by Y; follow-up #NNNN"

# 2. Ship it.
uv run cw dev-queue requeue <TICKET> -c <CLIENT> --stage finalize
```

If the ticket or lane has a finalize hold, operator signoff or
`scope_hint: large`, this step is the human's. `requeue --stage finalize`
moves the stage pointer past REVIEW, where those gates are evaluated, so for
such a ticket `cw dev-queue show` and `tasks` list only the override (#2692)
and an agent notifies the human instead of shipping.

The override is bound to the verdict it was given for: its `reviewed_sha` and
the `fingerprint_v1` identity of every MUST_FIX finding on it. FINALIZE honors
it only while the live verdict still has that SHA and finding set **and** HEAD
has not moved past that SHA. A new review round, a new commit, or a regress into
REVIEW (which clears the override) voids it. Record a fresh override for the
new verdict, or fix the findings. `approve --override-must-fix` refuses without
changing anything when the row is not parked for `codex_must_fix_findings`, the
verdict file is missing, unreadable, or owned by another ticket, the verdict is
not blocking, `--reason` is blank, or a MUST_FIX finding has no diff anchor
(`file: "N/A"`, no identity to bind). The same command also releases a
`review_confirm_must_fix` park (#3042, the confirm round after a repo review
engine pass), reading that round's saved verdict instead of
`.claude/review-verdict.json`; see **Park: `review_confirm_must_fix`** below. On
a successful ship, the PR body carries
an `## Operator override` section with the actor, reason, reviewed SHA, and the
overridden findings.

**Clean mode: the override converges a dirty Claude confirm round (#2834).**
Under `review.convergence: clean`, finalize's `verify-tip` also needs a
converged ledger at the overridden commit. When the park is a Claude confirm
round that found MUST_FIX (the ledger's last round is a dirty `confirm` round
at the verdict's reviewed commit, `in_progress` or stopped for any reason,
`max_cycles` included), the override converges the ledger itself: each
overridden finding is settled as an operator `defer` entry, the round is
marked clean (`clean (operator override)` in the history comment), and the
ledger records the override (actor, reason, time, prior status and stop
reason) in `confirm_overrides`. The approve output says so in one more
sentence. It applies only when that round's saved verdict
(`.cw/review-convergence/round-<n>-verdict.json`) raised every overridden
finding and none carries a `coverage.*` or `acceptance.*` rule (never
deferrable); a loop-round park or any other non-converged ledger is still
refused. The `defer` entries silence the same finding in later rounds, so a
same-HEAD REVIEW requeue after an override is a no-op converged pass (the
gate skips the Claude confirm) and a re-raised finding never parks again.
The override binds to the content reviewed at that commit, exactly as a clean
round does: it carries across a clean merge of the default branch,
`delta-confirm` still applies to a resolved conflict, and any other commit
demotes the ledger (the audit and the `defer` entries stay; a new round runs).
If the ledger save fails after the row was stamped, the row carries the
override while the ledger is unconverged, so `verify-tip` still parks: rerun
the same command to finish.

**This is not `cw review settle`.** Settle writes a ledger entry that suppresses
a finding in *future* review rounds. It does nothing to a park that already
happened, and a `requeue --stage finalize` runs no new review round. Use the
override to ship past this verdict. Use settle so the next round stops raising
the finding. They can be combined.

### Codex review coverage (#4393)

A reviewer that evaluated the diff but reports a limitation (`degraded`)
leaves its reason in the review diagnostics and friction highlights. An
otherwise clean review can proceed to attestation. A `failed` reviewer,
zero reviewers or an explicit `EXIT_FOR_HUMAN_REVIEW` still blocks advancement.

For an older `review_health_gate` park caused solely by unavailable mutation
proof, upgrade the review runner and requeue at REVIEW. Let the review issue
its attestation before FINALIZE. Skipping ahead leaves that attestation missing.

On a one-session round (#4603, next section) a reviewer the session returned no
document for, or one reported `failed`, is a failed reviewer: the round names it
and keeps the findings of the others.

### One codex session per review round (#4603)

By default a built-in codex REVIEW lane runs each review round, fix-loop re-reviews included, as one
codex session. It reads the ticket, spawns one reviewer subagent per role, posts
one comment titled `Codex reviewer findings` and returns every reviewer's
document. cw builds the verdict from them, runs the fix loop as before and posts
no codex verdict or park comment: read the decision in the session result
(`blocker.details` on a park) or in the worktree's `.claude/review-verdict.md`
and `.claude/review-verdict.json`, or `.claude/review-verdict-unparseable.md`
when no reviewer returned a document. `.cw/review-findings.json` is the
session's raw answer, not cw's verdict.

A confirm round on such a lane is one session too (#4702), on whichever backend
runs it: the Claude confirm of a codex lane in clean mode, `cw review confirm`
and `cw review converge delta-confirm`. It posts its own findings, titled
`Claude reviewer findings` when Claude ran it, and cw posts no Claude verdict
either. The two commands store the reported comment ids on the ticket's
dev-queue rows and print them.

The **rendered verdict** is the text cw posts as the codex verdict comment on a
per-role or manifest lane. A one-session lane has it in
`.claude/review-verdict.md`, and a park on a blocking or held finding carries it
in `blocker.details` (`cw dev-queue show <T> -c <C>`).

- The configuration of the harness that runs the round (codex, or Claude for a
  Claude confirm) must allow subagents, network access, reading and commenting
  on the ticket, and a writable temporary directory. cw passes no sandbox or
  permission flag.
- On a tracker other than GitHub Issues, if the client sets `bindings.tickets`,
  its `mcp` map also needs an entry for the confirm harness (`codex` or
  `claude-native`), or the lane needs `codex_review_per_role: true`. When the map
  has no entry for that harness, the session is told the tracker is not
  reachable, whatever the harness allows. A client with no `bindings.tickets`
  block needs no entry.
- A session that times out or exits non-zero loses every reviewer of that round,
  or of that shard when the diff is split. Its event stream is
  `codex-review-session-<category>-<timestamp>-stream.jsonl` in the session's
  diagnostics directory.
- A session that cannot read the ticket fails its reviewers with
  `plan_missing_context`. Fix the ticket access, then requeue at REVIEW. When it
  was a confirm session, the ledger stays `awaiting_confirm` and records no
  outage, so the requeue runs only the confirm; `blocker.details` names the tool
  that failed and what the harness must allow. A bare requeue without the fix
  fails the same way.
- The friction line `codex review ticket snapshot not refreshed` means a round
  off GitHub recorded no fresh ticket. The review stands, but ticket constraints
  came from the stored snapshot, if any.
- `.cw/review-roles/` holds each reviewer's prompt and
  `.cw/review-findings.json` the last session's answer. cw decides nothing from
  either file.
- To go back to one session per reviewer, for loop and confirm rounds alike, with
  cw posting the verdict of a codex REVIEW run, set
  `codex_review_per_role: true` on the lane. The key goes away with that path
  (#4609).

### Worker approvals

Check the permissions of the account that launches workers. cw leaves the
approval decision to Codex, Claude background sessions and OpenCode. The
host may approve an escalation outside a sandbox. If you want Codex to deny
escalations, configure `approval_policy = "never"` in the applicable Codex
configuration. A worker that needs interactive approval may wait or fail
when unattended. Check its output before attributing a stalled turn or an
empty diff to permissions.

Tracker plugin turns use the tools the host makes available. cw no longer
enables every tool in a plugin app. Check the configured permissions for
the ticket and comment tools if the courier cannot reach them.

### Large ticket on a lane with no review stage (#2779)

A large ticket reaches finalize Step 4.0 with no review approval when its lane
pipeline has no review stage (for example `stages: [plan, impl, finalize]`):
nothing ever reviewed it, so Step 4.0 parks it `review_pending_approval`
(`review_approval_park: missing`). The usual release, `requeue --stage review`,
is refused there because review is not in the lane. `cw dev-queue show` lists
this lane's release instead, both steps operator-only:

```bash
# 1. Inspect the branch head you are about to vouch for.
git -C <ticket worktree> log --oneline

# 2. Record your approval, bound to that head as it stands. The row stays parked.
uv run cw dev-queue approve <TICKET> -c <CLIENT>

# 3. Ship it. Finalize re-checks the approval against the branch head.
uv run cw dev-queue requeue <TICKET> -c <CLIENT> --stage finalize
```

`approve` records `approver_kind: operator` bound to the worktree HEAD at
approve time (the park records no head) and prints that head. A later commit
other than a merge of the default branch parks finalize again; re-approve it
with the same command. The row records only `operator`; that this was a
review-less release is on the event log, as `ticket.approved` with
`reason: "review_less_lane_release"`. #3015 tracks recording it on the row and
binding to the parked head.

This release ships only under `review.convergence: blocking` (the default). On
a `clean`-mode client such a lane has no convergence ledger, so finalize Step
4.0b parks the row again with a stale-tip park (`no_clean_round`) after the
finalize requeue; that is the rule 0d park tracked in #3014.

### Settle a review finding for good (#1838)

When a codex review round raises a finding you reject, and the *next* round
re-derives the same finding and re-parks the ticket, run `cw review settle` for
it. The decision is recorded on the ticket's cw dev-queue row, which every
subsequent review pass reads, on both review lanes and on every tracker,
mechanically (no LLM interprets it), so it survives regress, redispatch, and
worktree teardown. It then prints the disposition marker on stdout and posts
nothing. The marker is a human-readable mirror: post it with your tracker's own
tool if you want the ticket to show the settle. No review pass reads it.

**A ticket comment settles nothing (#4654).** Neither prose such as "these four
are settled, don't reopen" nor a pasted disposition or void block has any effect
on a review. Only the row counts: `cw review settle`, or `cw review converge
operator-settle`, which records its rejects on the row too.

**Hand-authoring the marker is unsupported (#2210).** `cw review settle` is
the only supported producer, because it is the only path that records
provenance and refuses to run inside a dispatch worker. The reader enforces
that: a disposition record is **applied only when it carries the full
provenance set** — the finding's identity, an `actor`, a `recorded_at` that
parses as a UTC instant, a `reviewed_sha`, and a non-empty rationale. A record
missing any of those is ignored (never applied as a suppression, and never
rendered into the reviewer's "previously adjudicated" prompt block), logged at
WARNING, and reported in the rendered verdict (#4603) under **"Disposition records
refused (no provenance)"** so you can see that something tried to suppress a
finding and was refused. This applies to `ACCEPTED` entries too.

A marker or queue row written before #2210 carries none of that provenance. It
still loads — the fields are optional, so history is not lost — but it is no
longer applied: the finding it used to suppress will re-appear, with the
refusal reported in the rendered verdict. Re-settle it with `cw review settle`.

The same goes for a record minted before the key bound the verbatim summary
(#2210 review round 3): its key is the two-part `file::normalized summary`
shape, which fails the identity binding below. It is refused and reported, not
deleted; re-settle the finding with `cw review settle`.
The refused row stays in the ticket's durable ledger and is re-reported on each
review pass until the ticket ends — the fresh record is a separate key and
applies normally.

**A refused record is never written into the ledger and never replaces an
entry that is already there (#2210, round 3).** Refusal used to mean only "not
applied", so a malformed record could still overwrite the record of a
finding you had legitimately settled. Now the ledger write itself rejects an
under-provenanced record: it can neither add a key nor evict a valid entry for
the same key, whatever its `recorded_at` says. You will see it as one WARNING in
the review log (`refusing a finding disposition ... ticket=<T>, key=<K>`) and
in the rendered verdict's refused-records section; the prior entry keeps applying. Only
`cw review settle` output replaces an existing entry, and only when the new
record is itself valid and no older than the one it replaces.

**Render the marker, don't write it (#2210).** Every blocking codex rendered
verdict (the posted comment or, on a one-session lane, `blocker.details` and
`.claude/review-verdict.md`) prints a `### Settle a finding` section with one
ready-to-paste JSON payload per blocking finding, carrying the finding's
verbatim `file` and `summary` — which are the record's whole identity — plus
the `reviewed_sha` it was raised against, so nothing needs normalizing or
editing:

```bash
# Save the payload from the rendered verdict to settle.json, then run this
# (the command refuses only inside a dispatch worker; see below):
uv run cw review settle settle.json \
  --reason "intentional tradeoff, see ADR-0012" \
  --ticket "$TICKET" -c <CLIENT> --out marker.md
# That recorded the settle on the ticket's dev-queue row and printed the marker
# (marker.md holds the same text). Nothing was posted.
# Verify the row:
uv run cw review dispositions "$TICKET" -c <CLIENT>
# Optional: show the settle on the ticket, with your tracker's own tool. On GitHub:
gh issue comment "$TICKET" --repo <OWNER/REPO> --body-file marker.md
```

**`--reason` is mandatory** and must be non-blank — a suppression with no
recorded rationale is the silent silencing this record exists to prevent. It
applies to every entry; an entry's own `rationale` overrides it, so several
findings can be settled for different reasons in one call.

**`cw review settle` refuses to run inside a dispatch worker.** A settled
finding is never re-raised, so the pipeline must not be able to settle its own
reviewer's findings. The command looks for the nearest
`.claude/cw-context.json` (searched upward from cwd), which `cw` stamps for
every session it spawns:

- `headless: true` — a dispatch worker: refuses.
- anything else — `headless: false`, no context file, or a context file that
  cannot be read: proceeds. Not being able to prove the caller is not a worker
  is not a reason to refuse (ADR-0020).

Ahead of that cwd check, a `$TMPDIR` inside a headless worker's worktree
refuses too: every cw executor points a worker's `TMPDIR` there, so a worker
that changes directory is still recognized. A refusal exits non-zero and
writes nothing — no row write, no printed marker, no `--out` file, no event. There is no bypass
flag. A worker that has a payload hands it to the orchestrator, which runs
the command.

**Who decides what to settle.** The orchestrator (`/cw-followup`) adjudicates
each blocking finding against the ticket's sources of truth: the ticket body,
the approved plan, pre-flight resolutions, recorded operator decisions and
linked RFCs. It settles a finding that asks for out-of-scope or
already-decided work, or that does not reproduce against the code, with
`--reason` citing the source or `file:line`. It requeues a real in-scope
defect into the fix loop, and escalates to the human only a finding that raises a
product question or would grow scope beyond the plan.

**Posting the marker is optional.** It is a mirror for human readers, on every
tracker. If your tracker refuses the comment as too long, the row is still
recorded; settle fewer findings per call to get shorter blocks. Marker syntax
inside a finding's summary, file, evidence or contest claim is escaped on render
(you will see it as `REVIEW-FINDING\-DISPOSITIONS`), so a reviewer's own text
never looks like a settle to a reader.

Every record it writes carries provenance: your resolved `gh` login, a UTC
timestamp stamped by the command (`recorded_at` is **rejected** as a payload
key — it is audit data, not input), the verbatim summary, and the reviewed
sha. An entry with no resolvable sha is refused; pass `--reviewed-sha <sha>`
for a hand-written payload. The command exits non-zero rather than recording an
anonymous settle if `gh api user` cannot resolve your identity.

Each settled finding emits one audit event, correlated to `--ticket`
(required): `review.finding_settled` for an `ACCEPTED`/`REJECTED` entry, or
`review.finding_disposition_reverted` for a `REVERSED` one (#2232) — the type
carries the semantic, so `cw event tail --type
review.finding_disposition_reverted --json` answers "what have I withdrawn"
without filtering settles by payload. Duplicate keys collapse newest-wins, so two
payload entries with the same file and byte-identical summary are one entry
and one event. `-` reads the
payload from stdin.

**The events are recorded first, then the row, then the marker.** If any event
cannot be recorded, the settle is refused outright — no row write, no marker on
stdout, no `--out` file, non-zero exit, and a message naming the finding and the
failure. An audit record with no effect is noise; a durable suppression with no
audit record is invisible, so the ordering favours the first. Re-run the same
payload once the event store is healthy.

When the row itself cannot be recorded, the settle fails on every tracker:

- **No dev-queue row for the ticket.** Exit 1 and nothing is recorded: no event,
  no printed marker, no `--out`. Enqueue the ticket and re-run.
- **The row write fails** (bounded-lock timeout, `OSError`, a row that vanished
  since the pre-flight). Exit 1. The events are recorded, but no marker is printed
  and no `--out` is written, and the finding is not settled. Re-run once the cause
  is fixed.
- **It lands on a terminal row.** It records, with the stderr note below.

A settle recorded on a TERMINAL row is lost if the ticket is re-enqueued
(`cw dev-queue add` creates a new row and nothing is carried forward). Settle
prints a note when it lands on one; re-run it on the new row. `cw doctor` says
the same thing for a client whose tracker is not GitHub: settles are recorded
in the cw store.

The rendered marker looks like this. The row holds the same record per key, and
every field below is required for it to be *applied*:

```markdown
## Review Finding Dispositions

<!-- REVIEW-FINDING-DISPOSITIONS
{
  "schema_version": 1,
  "dispositions": {
    "src/cw/foo.py::bug here::4bffc7a70f587f3e984f1ab5279c1211005e73b789b8a7a27faf53299b44b48a": {
      "outcome": "REJECTED",
      "rationale": "intentional tradeoff, see ADR-0012",
      "recorded_at": "2026-08-16T00:00:00Z",
      "actor": "mattwwarren",
      "reviewed_sha": "deadbee",
      "summary": "Bug here"
    }
  }
}
REVIEW-FINDING-DISPOSITIONS -->
```

**The settle section is capped.** A pass with many MUST_FIX findings prints at
most 10 payloads (and at most 12,000 characters of them); the rest are listed
compactly under the payloads, by file and trimmed summary. Write a payload for
one of those by hand and pass it to
`cw review settle <file> --reason '<why>' --ticket <ticket> -c <client>` — the identity is its
file and the verbatim summary from its MUST_FIX line in the same comment. A
hand-written *payload* is fine; a hand-written *marker* does nothing, because
cw reads the row only. A payload block is
never cut in half, so anything you
can copy out of the section is complete.

- The key is `"<file>::<normalized summary>::<digest>"`. The first two parts are
  `cw.review_debt.fingerprint_v1`'s: the summary lowercased,
  whitespace-collapsed, line/position references stripped, digit runs replaced
  by `N`. The `<digest>` is the SHA-256 (64 hex characters) of the finding's
  **exact** summary text — the key binds the verbatim summary, and the reader
  refuses a record whose stored `summary` does not hash to its key's digest, so
  a record can only ever apply to the finding it was settled for. The example
  digest above is `sha256("Bug here")`. `cw review settle` mints it from the
  payload's verbatim `summary`, so a pasted payload reproduces the key a
  **byte-identical** re-raise will hit.
- A reviewer's *reworded* re-raise no longer exact-matches: matching
  non-identical text is the claim tier's job, and it is off by default (see the
  claim-match gate in `config/CONFIG_REFERENCE.md`). Until a lane is armed the
  finding blocks again and, when it clears the matcher, is logged as
  `review.finding_claim_shadowed`. Settle the new wording too, or contest it
  with `contests_adjudication`. The reviewed sha is deliberately **not** in the
  key — a later fix commit must not orphan the record — but it is a required
  field of it.
- `outcome` is `REJECTED` or `ACCEPTED`. Only `REJECTED` suppresses the
  finding; `ACCEPTED` is recorded and shown to the reviewer but changes no gate.
- The row merge is additive. Settle only what you are deciding now.
- Changed your mind? Re-run `cw review settle` for the same finding with
  `"outcome": "REVERSED"` (see *Rolling back a settle* below): its `recorded_at`
  is later, and newest wins per key. Deleting a posted marker does **not**
  un-settle anything.
- An under-provenanced row record is not applied, and names itself in the
  comment's refused-records section. The symptom is the finding re-appearing,
  which is visible and correctable.
- Because the identity is not evidence-anchored, a suppression does not lapse
  when the code moves. Every suppression therefore prints itself on the review
  comment (`suppressed — rejected: finding … re-adjudicate if the code at this
  location has changed`) and emits
  `review.finding_disposition_suppressed`. If you see one against code that has
  since been rewritten, re-adjudicate it.

**The Claude lane reads the same record (#4654).** Its review stage runs `cw
review check-voided`, which takes the consolidated verdict and the ticket id,
reads the row's dispositions and stamps each match `rejected`, with one
`review.finding_disposition_suppressed` event. The provenance check, the claim
tier's lane switch and the drift check are the codex lane's own. When the client
or the row cannot be read it prints the verdict unchanged with a warning, so
every finding keeps blocking. The old `VOIDED-REVIEW-FINDINGS` comment block is
no longer written or read: a void recorded only in one has stopped applying, and
`cw review settle` records it again.

**Engine findings.** A row record never clears a repo review engine's
`coverage.*` or `acceptance.*` finding on a Claude-lane engine round; those stay
blocking. For any other engine finding the record applies whoever settled it,
because it does not hold which reviewer raised the finding.

#### The reworded re-raise, and the claim tier (#2210)

The exact key above only matches text that normalizes identically. A reviewer
that re-raises the same defect in *different words* produces a different key
and is not suppressed — which is the original complaint this ticket came from.

A second, fuzzy **claim tier** now matches a same-file MUST_FIX against a
ledger entry by shared code symbols and content-word overlap. It ships **off**,
and arming it takes two switches (the orchestrator arms them, with the
measured evidence below, per `docs/release-playbook.md`; flipping either one
back is the rollback):

```yaml
# ~/.claude-workspace/orchestrator.yaml
codex_claim_suppression_enabled: true

# ~/.config/cw/clients.yaml — on the lane, per client
lanes:
  - name: impl
    codex_review_tiers:
      claim_suppression: true
```

Both must be true. A lane that names no tier falls to a hardcoded-off floor,
and a client with no declared lanes gets a synthesised `default` lane — so
arming means declaring the lane first.

**Measure before you arm.** While the gate is closed the tier still runs and
records everything it *would* have suppressed:

```bash
cw event tail --type review.finding_claim_shadowed --json
# also: grep the INFO line "claim-tier match NOT suppressed, gate off"
```

Read those, judge each pair same-defect versus distinct-defect, and arm a lane
only after ~20 clean events on it with no distinct-defect pair among them. One
distinct-defect pair is a reason to tighten the thresholds, not to arm.
`cw event tail` reads only the live inbox; auto-prune **archives** older events
to `events/inbox.<YYYY-MM-DD>.jsonl`, and those files are deleted after
`event_archive_retention_days` (default 30), so read them while they last or
raise `event_inbox_retention_count` before counting. Known accepted
trade-offs — the ledger is severity-blind — are recorded in ADR-0016. Before
arming, also read [Rolling back a settle, and spotting
drift](#rolling-back-a-settle-and-spotting-drift-2232) below: being able to
inspect and undo what is settled, and having drift surfaced rather than
silently suppressed, are **arming preconditions** ADR-0016 names, and the
second of them is now enforced — a lane whose `disposition_drift_check_enabled`
resolves `false` refuses to arm its claim tier at all.

#### Contesting a settled finding (#2210)

A reviewer that believes a settled decision is now wrong sets
`contests_adjudication` on the finding to what changed, quoting the changed
code. A non-blank value removes the finding from the ledger's match set on
**both** tiers, so it stays blocking, and the rendered verdict labels it
`_(contests prior adjudication — …)_`.

Two caveats worth knowing before you trust one:

- It is **unverified and gameable**. Nothing checks that the quoted code
  actually changed; the string is an assertion (follow-up F2). It can only fail
  toward blocking.
- It is guaranteed only on the codex **single-pass** lane and fix-loop cycle 0.
  On later fix-loop cycles `_admit_new_must_fix` does not read the field, so a
  contest on code the latest cycle did not touch is diverted to the debt ledger
  and the contest text is dropped (follow-up F6).

**One thing the pipeline hides from itself:** the `### Settle a finding`
section of a *pipeline-authored* comment (one carrying `<!-- cw-agent-authored
-->`) is stripped before the next reviewer sees the thread — a pre-filled
`"outcome": "REJECTED"` payload must not read to the next reviewer as an
operator decision. A payload **you** paste yourself is not stripped, by design.

#### Rolling back a settle, and spotting drift (#2232)

Two things #2210 left open, and ADR-0016 named as preconditions for ever
arming the claim tier, are closed.

**See what is settled.** `cw review dispositions <ticket>` lists every record
currently bound to a ticket — file, summary, outcome, who settled it, their
stated reason, when, how long ago, and against which sha:

```bash
cw review dispositions GEN-123 --client acme
cw review dispositions GEN-123 --client acme --worktree ~/work/acme --json
```

Every record is listed whatever its outcome, with an explicit OUTCOME column:
a withdrawn settle must never read as a live suppression. Only `REJECTED`
suppresses; `ACCEPTED` is a record-only annotation and `REVERSED` is a
withdrawal. With `--worktree`, the STALE column says whether each record's
file has moved since the record was settled. It reads `?` whenever the
question cannot be answered — no `--worktree`, an unreadable one, or a record
carrying no reviewed sha to compare against; `?` is never "not stale". AGE is
rendered `?` the same way for a record whose `recorded_at` is missing or
unparseable.

This reads the **dev-queue row's** ledger: `cw review settle` writes it
directly (#2701), so a settle recorded through the CLI shows up immediately.
It never reads the ticket thread, so a marker posted there does not appear. Same snapshot convention as
`cw dev-queue tasks`.

**Undo one.** Rollback is `cw review settle` with a third outcome, not a new
command. Paste the SAME `file` and `summary` the original settle used (read
them off `cw review dispositions`, or the original marker) with `"outcome":
"REVERSED"`. Settle prints the reversal marker, as it does for any other
settle:

```bash
cw review settle --reason "the tradeoff no longer holds: X changed" \
  --ticket GEN-123 -c <CLIENT> --reviewed-sha "$(git rev-parse HEAD)" --out /tmp/reverse.md -
# {"entries": [{"file": "src/cw/foo.py", "summary": "<verbatim>",
#               "outcome": "REVERSED", "reviewed_sha": "<sha>"}]}
# The row already holds the withdrawal; /tmp/reverse.md holds the marker, if
# you want it on the ticket.
```

The newest-`recorded_at`-wins merge is what makes it durable, so no second
write path exists and every guard `settle` already has — the worker refusal,
the identity resolution, the audit-before-effect ordering — applies unchanged.
A reversed record matches neither tier and is never rendered into the
reviewer's "previously adjudicated" block: a withdrawal is the absence of a
decision, so telling the model one stands would be backwards. It stays visible
in `cw review dispositions`, because reversal history is part of the audit
trail.

A withdrawal is audited: `cw review settle` emits
`review.finding_disposition_reverted` for the record it writes, so one query
answers "what has been withdrawn":

```bash
cw event tail --type review.finding_disposition_reverted --json
```

**Drift is surfaced, not silently suppressed.** On every review pass, a record
that matches a finding is checked for drift: did that file change between the
sha the record was settled against and the sha being reviewed? If it did, the
record is **not applied** for that pass. The finding keeps blocking, the
rendered verdict reports it under "Settled findings re-raised (the code moved)"
with both shas, and an event records it:

```bash
cw event tail --type review.finding_disposition_stale --json
```

The ledger entry is **not expired** — silent expiry is the invisible act this
whole seam exists to avoid. It stays, and still applies on any pass where its
file has not moved. Diff the two shas, then either re-settle against the
current code or reverse the record.

The check fails toward surfacing: an unresolvable ref (a rebased or
force-pushed branch orphaning the settled sha) or an unreadable repository
reads as drift, so you re-settle rather than suppress against code nobody
adjudicated. It is gated by `disposition_drift_check_enabled` — global default
`true`, per-lane override — and turning it off for a lane refuses to arm that
lane's claim tier. `cw review dispositions --worktree` is not gated by it.

### Clean-mode review convergence

A client configured `review.convergence: clean` (`clients.yaml`, #2787) runs the
Claude-native `/auto-dev-review` until a review round (full or delta) returns no new
accepted findings, then one independent confirmation round (`cw review
confirm`, default backend `codex`), instead of stopping after a fixed number of
fix cycles. An interactive run on a `review.convergence: clean` client refuses,
so dispatch the ticket through `cw dev-queue` (`cw dev-queue add <T> -c <C>
--lane <lane>`); a headless run without a ticket id is refused the same way,
with a `blocked` / `agent_block` sentinel whose `details` carry that
instruction. A long review stage with a falling new-finding count is healthy;
the peek ladder has no age verdicts, so it does not flag one for running long.

A clean-mode stop is terminal until released. Each stop, the reason it exits
with, and its release:

| Stop | Exit reason | Released by | Without a release |
|---|---|---|---|
| `max_cycles` | `review_blocked` | operator raises `review.max_cycles`, then `cw dev-queue requeue <T> -c <C>` | terminal: re-emitted until a commit lands |
| `operator_action` | `review_operator_actionable` | orchestrator runs the checklist, then `cw dev-queue requeue <T> -c <C>` | not applicable (the requeue is the signal) |
| `oscillation` | `review_not_converging` | `cw review converge operator-settle` for every recurring finding, then `cw dev-queue requeue <T> -c <C>`; or a commit | terminal while any recurring finding is unsettled |
| `no_progress` | `review_not_converging` | a commit (`cw dev-queue requeue <T> -c <C> --stage impl --regress`) | terminal, no other release |

Only a commit releases `no_progress`: a same-tip requeue re-emits it. The
`operator-settle` payload is printed ready to paste in the convergence history
comment and in `cw review converge status` (`stop.settle_payload`); it records
who settled the finding and why, is refused inside a headless worker, and can
only name a finding the ledger already recorded.

**Delta rounds and the oscillation stop.** Later loop rounds follow `cw review converge basis` and may be delta. A delta-round reviewer re-reports a still-open finding with severity, file and summary unchanged, so the first time a fix is verified incomplete `record-round` answers `stop_not_converging` (`reason: oscillation`) and the ticket parks `review_not_converging`. This is the existing stop rule, unchanged. Release it as the `oscillation` row above says; for a defect that is still real, take the commit release, not `operator-settle`.

A delta round runs `cw review converge roster`, which spawns the floor reviewer, the reviewers the delta's file categories add and the reviewers that hold a still-open finding, and inlines only the change since the prior round's head plus those findings (#4113). A ticket already in review when this shipped has no echoed basis on its last round, so its first round afterwards is `full` with `full_reason: base_changed`; that round echoes its basis and later rounds can be delta. This is expected and heals itself: do not "fix" it. Two friction lines can appear: `delta_prior_verdict_unavailable: round=<n>` means the prior round's verdict file was missing or unreadable, so the delta round ran with no open findings to verify (its reviewers still review the change); `delta_open_reviewer_unknown: <name>` means an open finding named a reviewer that cannot be spawned, so that reviewer was left off and the floor reviewer verifies the finding.

**Requeue procedure for `confirm_backend_unavailable`.** The independent
confirmation round could not run because its backend is down (codex missing, an
auth failure or another non-zero exit from the backend, a crash). Read the cause
from `cw dev-queue show <T> -c <C>`, restore the backend (installing or logging
in to codex is a host-level action the human may have to do), then run `cw
dev-queue requeue <T> -c <C>`; the ledger resumes at the confirm step with no
new fix cycle. `confirm_backend_unavailable` is uncharged, so verify the backend is restored before requeueing or draining.
Three same-cause parks at one sha are the cap; the next failure escalates to an
`agent_block`. A review that fails on content on a healthy backend or is rejected for prompt size (`input_too_large`, `file_too_large`) also surfaces as `agent_block`. An interrupted or stale confirmation job surfaces as `agent_block` too.

**Confirm prompt-size rejections (#2864).** A confirm diff over the codex prompt limit is sharded per directory and reviewed shard by shard (one session per shard, #4702; one call per role and shard on a per-role lane), so a large diff no longer fails the round. `input_too_large` or `file_too_large` is content-level and parks as `agent_block` with `actual_chars=<n> max_chars=<m>` in the details. For `file_too_large` split or shrink the named file, then requeue. `input_too_large` has two sources, and a bare requeue re-sends the same prompts and fails identically: (a) a rendered shard prompt still over the planner's limit (`CODEX_MAX_PROMPT_CHARS`), where the fix is on the input; or (b) a real codex size rejection of a prompt the planner thought fit, which means `CODEX_MAX_PROMPT_CHARS` is too high for the backend, so the fix is lowering that constant in code before the requeue, not the input. Setting `review.confirm_backend: claude` is an interim workaround that trades away other-family independence and can fail on size too; the Claude backend is not sharded.

**Codex fix-loop refused-cycle recovery (#2967).** A fix cycle that parks without committing pins its edits under `refs/cw/refused-cycles/<ticket>/` (`git stash apply <ref>` restores them) and resets the worktree to HEAD (`git reset --hard HEAD`), so `cw dev-queue requeue <T> -c <C>` starts a clean cycle. The park names the ref. The clean-start refusal (`codex_fix_dirty_start`) never drops anything; the operator inspects and cleans the tree. A plain requeue is the only action needed when the park reports the changes saved and the worktree reset. When the park says cw neither saved nor discarded the changes (it names the dirty paths, and a `Failed step:` for some git failures) or could not reset the worktree, or for a non-restorable staged-set `codex_fix_scope_drift` (`Staged but not measured`, which pins no ref), the tree is still dirty and a plain requeue parks `codex_fix_dirty_start`; inspect and clean the tree first, running `git stash apply <ref>` when the park names a ref, as for the clean-start refusal.

**Codex fix-loop quality gates (#3056).** Before a fix cycle that changed files is committed, the repo's gates (`prep_pr_state.py detect-gates`, read once per cycle from the clean cycle-start tree) run in order. Each gate, and each declared autofix, runs in its own private `cw-gate-*` dir under the first usable of `/tmp`, `/var/tmp`, `/usr/tmp` (Python's POSIX fallback order; on macOS that is `/tmp`, not `$TMPDIR`'s `/var/folders/...`) with `TMPDIR`, `TMP` and `TEMP` all set to it and no `GIT_*` variables, so concurrent gate runs no longer share, and prune, pytest's `/tmp/pytest-of-<user>` (#3646). The dir is outside the worktree and `$HOME` as in CI and is removed when the gate returns (a hard-killed cw may leave a stale one to delete by hand); a gate that needs a project-local tmp dir must create it itself, and the worker's own `<worktree>/.cw/tmp` convention is unchanged (#3392). A gate that exits non-zero, a gate that dirties the tree, and a missing, stale or failing detector park `codex_fix_gate_failed`, with the cycle's edits pinned under `refs/cw/refused-cycles/<ticket>/` as in the paragraph above; fix what the gate reports (or install `prep_pr_state.py`) and requeue. A gate or the detector that runs past its ceiling is never killed, parked or reset on elapsed time: a `codex_fix.gate_slow` event (`cw event tail --type codex_fix.gate_slow`) names the ticket, cycle, gate and elapsed seconds, and the runner keeps waiting for the real exit code. A gate that truly hangs HOLDS THE REVIEW until the operator acts. Recovery is evidence-driven and operator-run: stop the codex job and its gate first (the detached `cw codex run` job is its own session leader, so `kill -- -<job pid>` stops the job and the gate child together, and `cw spawn close` alone does not stop a codex job), then run `cw spawn close <session> --requeue`. Without the stop step the requeue starts a second worker on the same worktree.

**Declared gate autofix (#3412).** A gate that fails red and declares an autofix gets that autofix run, then the SAME gate command re-checked, and the cycle parks only if the re-check still fails. The autofix comes from the `detect-gates` `autofix` field, else from the exact-name `quality_gates.autofix.<gate-name>` map in `.claude/project-config.yaml` (read once at cycle start; an unreadable or malformed config means no autofix). It runs only for a `red` failure that left the tree alone, must exit 0, must change at least one path, and may change only paths already in the cycle's measured set, and may not delete or rename one (#3427); the re-check must exit 0 and not dirty the tree. Ecosystem-default autofixes are adopted (#3421): a red `ruff` gate (`uv run ruff check --fix .`) or `lint` gate (`npm run lint -- --fix`) from the `detect-gates` defaults is autofixed and committed in-cycle instead of parking; a repo that wants no autofix declares its gates in a `CLAUDE.md` bash block (no per-gate opt-out key exists yet). A revert keeps files that were git-ignored on disk before the autofix (#3420); if the path-targeted revert fails or leaves the tree different it logs `codex_fix_gate_autofix_revert_incomplete` and falls back to `git read-tree --reset -u`, logging `codex_fix_gate_autofix_revert_fallback outcome=<restored|failed>` (both lines carry ticket, session, cycle and gate); a fallback that cannot restore the tree parks `codex_error` with the live tree pinned (#3423). Anything else reverts the autofix and parks exactly as without one: the original gate output and exit code, with the cycle's original edits pinned. Success appends the friction token `codex_fix_gate_autofixed`; a WARNING `codex_fix_gate_autofix ... outcome=<applied|reverted_red|reverted_scope|reverted_failed|skipped_tree_changed|unchanged>` names each attempt in `.cw/codex_driver.log`. A slow autofix emits `codex_fix.gate_slow` with gate `<name>:autofix` and is never killed (signal-only ceiling). A gate with no declared autofix parks exactly as before. Option considered and not taken: feeding the gate output to a later fix turn (a park ends the loop, and a repair turn costs a full `codex exec`).

**Hook rewrite re-run (#3684, #3686), fix loop and IMPL.** The codex fix loop and the codex IMPL quality gates also accept a red gate that rewrote only the cycle's own touched files, with no autofix declared: the gate is re-run once after the rewrite (the run-twice idiom). The rewrite is accepted when it is in the measured touched set, deletes and renames nothing, and the re-run is green and leaves the tree alone. Outcomes on the `codex_fix_gate_autofix` line are `rewrite_applied`, `rewrite_rejected_scope` or `rewrite_rejected_red`; success appends the same `codex_fix_gate_autofixed` token, and a rejection parks with the original failure. The IMPL quality gates opt in too (#3686); the FINALIZE gates do not accept the rewrite (they never fix or commit), but a red gate that rewrote tracked files parks with the original failure text followed by a bounded note naming up to 5 paths, which are left uncommitted; commit the formatting on the branch and requeue REVIEW (#3769), and a gate opts out with `quality_gates.accept_hook_rewrite.<gate-name>: false` (#3689; the default accepts, see [Quality Gate Hook Rewrite](../config/CONFIG_REFERENCE.md#quality-gate-hook-rewrite-quality_gatesaccept_hook_rewrite-3689)). The autofix outcome list above still includes `skipped_tree_changed`, which applies off the fix-loop path. The growth check runs before the gates, so an accepted hook rewrite can add lines the growth budget never measured (an applied autofix already has this property). On IMPL the scope-conformance script (gate 2) and the growth guard are likewise not re-run after an accepted rewrite: gate 2 is path-only and an in-touched, non-deleting, non-renaming rewrite cannot change its verdict, and the growth guard runs only on repair rows and only before the gates. Known limit: the cycle ref preserved on a later park pins the hook's rewritten tree, not the pre-rewrite tree.

**Lane review prompt-size handling (#2867).** A codex REVIEW lane's cycle-0 review (fix loop enabled or disabled) now gets the same `CODEX_MAX_PROMPT_CHARS` limit: a diff over it is sharded per directory and reviewed shard by shard, and the verdict carries one `ShardRecord` per shard (in clean mode the loop round records the shard tally, so `confirm_round_sharded` appears). A diff the planner cannot shard parks before any codex call as `agent_block` with `retry_eligible: false`, the cause (`file_too_large` naming the file, or `input_too_large`) and `actual_chars=<n> max_chars=<m>` in the details; nothing was reviewed, truncated or retried. A bare requeue fails identically: split or shrink the named file, or fix the oversize input, then requeue. A real codex size rejection of a prompt the planner thought fit stays the non-retryable `codex_review_unparseable` / `codex_review_partial` park with `codex_input_too_large` and the sizes in the details. A fix-loop re-review delta over the limit is sharded with the same planner (#2877); a delta that cannot be sharded parks as `agent_block` (`retry_eligible: false`) before any codex call for that cycle, naming the cycle, the cause, the file and the sizes. The fix commits through the failed cycle (including the commit whose delta went unreviewed) are already pushed and stay on the branch, and a requeue restarts at cycle 0 over the whole diff, which is re-planned from scratch (so it carries no inlined prior-findings overhead).

**Cycle-0 coverage gap (#2880).** A codex REVIEW lane whose cycle 0 left part of the diff unread (a reviewer role that failed, or a shard no role reviewed) and then entered the fix loop no longer exits clean when a later re-review comes back clean. A fix cycle's re-review covers only the delta since the last cycle, so it cannot clear a cycle-0 failed role or unreviewed shard; the loop parks as `codex_review_partial` (`retry_eligible` unset, no verdict comment) with `left part of the diff unread`, the failed role names and the unreviewed shard count in the details, and a `codex_cycle0_coverage_gap` WARNING in the log. This holds in every mode: blocking, `review.confirm_backend: none`, a non-independent confirm and clean mode, none of which reach a confirm round after the park. The fix is `cw dev-queue requeue <T> -c <C>`, which restarts at a fresh cycle 0 over the whole diff. In clean mode the cycle-0 round already spent a ledger cycle, so a deterministic gap (for example a shard that always times out) consumes one `max_cycles` slot per requeue until a shard-count cap lands.

**Re-review coverage gap (#2877).** A fix-loop re-review whose delta was sharded and left part of that delta unread (a reviewer role that failed in some shard, or a shard no role fully reviewed) is carried to the clean exit the same way: a later cycle's re-review covers only the changes made after it, so the loop parks as `codex_review_partial` (`retry_eligible` unset, no verdict comment) with `left part of its delta unread`, the cycle numbers, the failed role names and the unreviewed shard count in the details, and a `codex_delta_coverage_gap` WARNING in the log. When cycle 0 also left a gap, the cycle-0 sentence comes first and both WARNINGs are logged. An unsharded re-review is never carried. In clean mode the dirty cycle is recorded as an ordinary ledger round (the ledger's unread guard applies only to a would-be-clean round, so it does not fire on a dirty one) and the later clean cycle parks as `codex_review_partial` with the `left part of its delta unread` text and the `codex_delta_coverage_gap` WARNING, so the run never exits clean. The fix is `cw dev-queue requeue <T> -c <C>`.

#### Default-branch merge policy (#2979)

Three rules govern how a ticket branch meets `origin/<default-branch>` (ADR-0022):

1. **Behind is not a reason to act.** A branch (or PR) that is merely behind the default branch is never merged, rebased, force-pushed or parked for that alone. GitHub merges a clean branch itself. finalize Step 4c.5 treats `MERGEABLE` + `BEHIND` as no action and appends `behind_default_no_action` to `friction_highlights`.
2. **Merge at most once, and only on a conflict.** Every site that used to merge or rebase on "behind" first asks `cw worktree merge-probe`, and merges `origin/<default-branch>` (a plain `git merge`, never a rebase, pushed with a plain push) only when the probe reports a conflict. "At most once" is structural: after one merge `origin/<default-branch>` is an ancestor of HEAD, so every later probe says `up_to_date`. A merge that carries a conflict resolution stales the tip (see below); it is reviewed over the resolution alone by `cw review converge confirm-job delta` when `verify-tip` reports `delta_confirm_eligible: true` (#2980), and by a normal full review round otherwise. One exception (#3190): `cw worktree changelog-sync` merges `origin/<default-branch>` into a `MERGEABLE`, probe-clean PR solely to re-home a CHANGELOG hunk that a release cut misplaced (see "Release cut and in-flight PRs" below).
3. **A clean merge never causes a review.** The tip rule tolerates any merge of `origin/<default-branch>` that git itself would write, whatever files it touches and on every loop backend.

**The probe contract** (defined here once; every prose site cites it). `cw worktree merge-probe [--worktree PATH] --base BRANCH` asks whether merging `origin/<BRANCH>` into the worktree's HEAD would conflict. `--worktree` defaults to the current directory (`.`). It prints JSON `{"base", "base_sha", "state", "conflicted_files", "detail"}`; `base_sha` is the `origin/<BRANCH>` commit probed, so a transcript shows which tip the answer is about. States and exits: `up_to_date` (already merged) and `clean` (a merge would not conflict) exit **0**: no merge. `conflict` exits **1**: merge once and resolve. `unavailable` exits **3**: the probe could not tell (an unresolvable ref, a git error, a timeout, git older than 2.38); do not merge. **A shell site merges only when BOTH the exit code is 1 AND the JSON `state` is `conflict`** (capture stdout, read `.state`): exit 1 is also what a `cw` crash or a traceback yields, and a probe that never ran is not a conflict. Any other combination (exit 1 without a `conflict` state, exit 2, an empty or unparseable state) logs `merge_probe_unavailable` and merges nothing. It is read-only (`git merge-tree --write-tree` writes loose objects only, never the index or worktree), each git call is bounded by 10 s, and **the probe never fetches**. A stale `origin/<BRANCH>` makes it wrongly answer `up_to_date` or `clean`, so every shell site runs `git fetch origin <BRANCH>` (or `git fetch origin`) in the same fence first and captures its exit status; if that fetch fails, the fence does not probe, prints `PROBE_RC=skipped PROBE_STATE=skipped`, and the site logs `merge_probe_unavailable` and proceeds with no merge. The shell sites: `/prep-pr` Step 1, finalize's pre-PR sync, Stage 2's branch freshness and the review appendix's direct-execution fallback. The Python fix dispatch (`dispatch_fix_agent`) is the one exception: it fetches through the tick's bounded fetch gate and, when that fetch degrades (an expiry or a gate skip), still probes the local tracking ref and prepends a friction note that the check used a possibly stale ref. It merges nothing: a probe-reported conflict raises with the worktree untouched. `review-monitor` acts only on a PR GitHub already reports `DIRTY`, so it merges once without the probe.

**Release cut and in-flight PRs (#3190).** GitHub's squash ignores the `CHANGELOG.md merge=union` driver and 3-way merges the PR diff onto the current default branch. A bullet appended low in a `### Fixed` list does not touch the lines a release cut inserts under `## [Unreleased]`, so the PR stays `MERGEABLE` and the bullet lands inside the freshly released `## [X.Y.Z]` section, and the default branch then fails `check_changelog_frozen`. Three layers ask one question: would merging the PR head into the current `origin/<default-branch>` change a released section, other than by restoring it to the text its release tag captured (#3540)? A section whose tag cannot be read is never treated as restored. (A) `check_changelog_frozen.py --merge-into origin/<default-branch> --head <sha>` answers it with `git merge-tree --write-tree`. (B) `prep_pr_finalize.py arm-automerge` runs it before `gh pr merge --auto` and, on a violation, makes no `gh pr merge` call and exits 1 with `attempts` 0 and a `gh_stderr` beginning `changelog_merge_freeze:`; a fetch or script error warns on stderr and arms. (C) The last step of CI job `test (ubuntu-latest, 3.13)` runs it on every pull request against a freshly fetched `origin/<default-branch>`, failing only on a definite violation and warning on its own fetch or git errors. The repair is `cw worktree changelog-sync --base <default-branch>`, run by finalize's arm exit-1 handling (claude-native Step 4d and codex FINALIZE, #3939): it merges `origin/<default-branch>` into the branch and replaces `CHANGELOG.md` with main's text plus the branch's own `[Unreleased]` bullets. It checks both merge orders: the freeze check's `git merge-tree` (base first) as well as its own (HEAD first), because the `union` driver orders lines by side, so only the check's order may show a bullet landing in a released section (#4563). Its merges and commit run the repo's hooks with no time limit (#4269), so a slow hook delays the sync and never fails it. That merge is not one git would write (its `CHANGELOG.md` is rebuilt), so the tip rule reads it as a hand edit of a clean merge and `verify-tip` reports `delta_confirm_eligible: true`; `cw review converge confirm-job delta` then reviews the one file. Two such merges after the same clean round are refused as `multiple_resolutions` and get a normal full review round. `review-monitor` and `cw-session-watch` refuse and park on a `changelog_merge_freeze` refusal but nothing there runs `changelog-sync`; finalize's arm handling does, so a PR that reaches those flows unarmed waits for a human or agent to run it. A red Layer C check on a shipped row pages through the shipped-PR sweep (`shipped_pr_checks_failed`) and `cw dev-queue recover-red-pr`, whose synthesized feedback carries the failed step's log tail, and that tail ends with the remedy.

**Friction tokens.** `behind_default_no_action` (Step 4c.5 saw `MERGEABLE` + `BEHIND` and did nothing) and `merge_probe_unavailable` (the probe exited 3, or the fetch before a shell site's probe failed, and the site proceeded with no merge).

**The tip rule.** `cw review converge verify-tip` and `finalize` accept a tip that is past the last clean round only when everything after it is a merge of `origin/<default-branch>` that git itself would write: a two-parent merge whose second parent is on the default branch, for which `git merge-tree --write-tree` of its parents exits 0 with exactly the merge commit's own tree, and no commit of the branch's own in the span. Which files the merge touched does not matter, and there is no exempt path list (the old `CHANGELOG.md` / `merge_gate_ignore_paths` exemption is gone; `merge_gate_ignore_paths` now feeds only the Stage 4a merge gate). `git merge-tree` honours `.gitattributes` merge drivers, so a `CHANGELOG.md merge=union` merge is reproduced and tolerated. A conflict-resolution merge (including a Step 4c.5 one), a hand edit in a merge, an octopus, any non-merge commit, a merge-tree timeout and any unreadable context or git state park finalize as `review_tip_check: stale`, released by `cw dev-queue requeue <T> -c <C> --stage review`, which runs a normal review round (claude-native: full or delta, as `cw review converge basis` says). A conflict-resolution merge or a hand edit is first offered to the conflict-resolution round below; it parks only when that round is refused, fails, finds something or leaves `verify-tip` stale. A fetch of origin that is refused or cannot run is the reason `tip_check_fetch_failed` (#2910), released by `--stage finalize` instead. A tolerated merge shows as `default_merge_tolerated: true` in the JSON and `review_tip_check: default_merge_tolerated` in `friction_highlights`; `final_round_clean_sha` stays the reviewed commit, not the shipped HEAD. The rule itself is unchanged by the `repair_changelog_conflict` carry (#2921): that recipe is the only writer of a remapped clean sha (see the repair-fence paragraph), and for such a ledger `final_round_clean_sha` is the carried head, recorded in `clean_sha_remaps`, not a sha any round reviewed. A client that wants the strict rule for every merge sets `review.default_merge_tolerance: false` in `clients.yaml`.

`cw review converge init`, `converge status`, `verify-tip` and the REVIEW staleness gate (`review_artifacts_stale`) share the one predicate (#2861), for every loop backend: the claude-native allow-list is gone (#2979). A converged ledger whose HEAD moved past `last_clean_sha` by clean default-branch merges only stays `converged`: `init` keeps it and reports `default_merge_tolerated: true`, `status` reports `next_action: done` with the same key. Any other move reopens it as `in_progress`, so another review round runs (claude-native: full or delta, as `cw review converge basis` says). The staleness gate passes a ticket whose `review.reviewed_sha` is behind HEAD only when the worktree ledger is converged at that sha and the move is tolerated; it derives the tolerance from the live client config (`review.convergence: clean`, `review.default_merge_tolerance`, `default_branch`), while `init`, `status` and `verify-tip` read the same fields from the worktree's cw-context. `review.default_merge_tolerance: false` is strict on every path. The ledger and the worktree git state are worker-reachable, so the pass is not tamper-proof. The gate does not fetch `origin/<default-branch>`, so a stale local tracking ref parks the ticket where the fetching `verify-tip` might accept; that is the strict direction. `verify-tip` and `finalize` (not `init` / `status`) do better: when a move reads stale for `non_merge_commit`, `second_parent_not_on_default` or `no_default_ref`, the signature of a clean merge of default-branch commits newer than the local tracking ref, they run one bounded (10 s) `git fetch origin <default-branch>` and ask again once (the fetch names an explicit `+refs/heads/<default-branch>:refs/remotes/origin/<default-branch>` refspec, so a single-branch clone, whose configured refspec tracks only the ticket branch, still gets its tracking ref); a failed fetch keeps the stale verdict. The gate's tip check runs git before `dev_queue_lock` on the consume path (the pre-lock sweep: at most 10 tip checks per tick under a 30 s budget checked before each check, a row beyond it deferred to a later tick; single-row callers still check inline): every call (rev-parse, merge-base, rev-list, merge-tree) has a 10 s timeout, and the per-merge `merge-tree` loop runs under a 30 s wall-clock budget checked before each merge (so the worst case is the four git calls before the loop plus the budget plus one merge, up to three git calls of 10 s each); a timeout or a spent budget reads as stale (`merge_tree_unavailable` or unreadable, fail closed). The per-tick bound covers the tip checks only: planning a row (`git rev-parse HEAD`, and `git branch --show-current` for a dispatch-driven row) is not metered, and a verdict-key miss or an unreadable sweep makes the locked gate run the tip check inline, uncapped, with a `review_tip: no precomputed verdict` or `review_tip: could not read the queue` WARNING in the log (zero on a normal tick).

**Diagnosing a tip that reads stale despite a clean merge.** Run `cw review converge verify-tip` in the worktree and read `detail`: `verify-tip: not a clean merge of origin/<default-branch>: <reason>` names the first offending commit. `not_textually_clean <sha7>` means git does not reproduce that merge (a conflict resolution, a hand edit, or one of the false conflicts below); `non_merge_commit <sha7>` is a commit of the branch's own; `second_parent_not_on_default <sha7>` merged something other than the default branch; `not_two_parent <sha7>` is an octopus; `merge_tree_unavailable <sha7>` means git could not answer (a timeout, git older than 2.38); `no_default_ref`, `clean_not_ancestor`, `no_merge` and `git_unreadable` are state problems. A `not_textually_clean <sha7>` that `cw review converge delta-confirm` could review alone also carries `delta_confirm_eligible: true` and `resolution_files` (#2980); the `detail` is the same either way.

**The `branch_behind_main` REVIEW gate (#1823).** It parks a REVIEW ticket only when the merge probe reports a conflict; a branch that is merely behind, or whose merge would be textually clean, advances. The probes run in `consume_completed_sessions` before `dev_queue_lock` is taken (the precompute-outside-the-lock pattern of `dispatch/pr_gate`, ADR-0022 invariant 3), at most 20 per tick, under a 30 s budget checked before each probe (so the worst case is the budget plus one probe, up to three git calls of 10 s each), and every git error, a skipped probe and an unprobed row fail open (no park). The probe merges the row's own base (`resolve_base_branch`, #3780), which for a null base is `origin/<default-branch>`.

It applies to dispatch-driven rows too (#2990): the checkout check is one local `git branch --show-current` per candidate, before the cap.

**The `branch_behind_main` IMPL gate (#4145).** The same predicate and the same pre-lock probe also park an IMPL completion whose branch conflicts with its base, so an IMPL run cannot hand a conflicting branch to REVIEW. The #2421 unconcluded-merge gate keeps precedence at the IMPL rung. A probe that is skipped, unavailable or has no worktree to read advances (fail open). What is logged differs by path. The Stop hook logs a WARNING for an unavailable probe, for a row with no worktree and for a probe that fails outright. The consume-path sweep logs an unavailable probe, and the count of probes skipped over its cap or budget, at INFO, and logs nothing for a row with no worktree. Release paths: for a row with no review feedback and no hand merge, a plain `cw dev-queue requeue <T> -c <C>` re-runs IMPL, which reads `queue_metadata.merge_conflict` and resolves the conflict. On a row that had reached REVIEW or FINALIZE that requeue also sets `queue_metadata.regressed_into_stage` to `impl` again, so the open-PR gate does not park the row on its own PR (`stale_dispatch_gate`) before a worker receives the conflict; the IMPL entry then reads as a regress (never a past-S2 advance, and a failed comments fetch blocks). After a hand merge (a merge, never a rebase or force-push), or when the row carries review feedback (its plain re-run blocks `review_feedback_stale`), push the merged branch and run `cw dev-queue requeue <T> -c <C> --stage review` (`--stage finalize` on a lane with no review stage); do not re-run IMPL. `cw result emit` also refuses a `stage_complete` at `stage2_impl` while HEAD conflicts with the base, naming the files; a skipped probe there is logged and the emit proceeds.

**The retired delta confirm round (#2918).** Its only eligible shape, a textually clean merge that overlaps the branch's files, is now always tolerated, so `next_action: delta_confirm`, `overlapping_files` and `delta_confirm_pending` are gone. A `clients.yaml` that still sets `review.default_merge_delta_confirm` keeps loading: the key is stripped with a one-time warning; delete it.

**The conflict-resolution round (#2980).** `cw review converge delta-confirm --ticket-id <T> -c <C>` reviews only what the resolver did in the one default-branch merge after the last clean round that git would not write itself: the diff from the tree `git merge-tree --write-tree` writes for its parents (conflict markers left in) to the merge commit's own tree, with the branch's own hunks in those files as context. It runs one pass on the ledger's confirm backend (codex or Claude, whatever the loop backend), records a `kind=delta` round itself (a worker cannot self-report one) and moves `last_clean_sha` to HEAD on a clean round; findings reopen the loop. Finalize Step 4.0b starts `confirm-job delta` when `verify-tip` reports `delta_confirm_eligible: true`, then re-runs `verify-tip`, which alone decides. It refuses (exit 1, nothing written) with `tolerance_off` (read from the live client config, never the cw-context), `ledger_not_confirmable`, any `default_merge_rejection` span or per-merge reason, `no_resolution`, `multiple_resolutions`, `empty_resolution`, `markers_left` (an added line is a conflict marker) or `git_unreadable`; exit 3 and 4 match `cw review confirm` and record nothing, and the full review round is the fallback. It has no config key; `review.default_merge_tolerance: false` turns it off with the rest of the tolerance.

**Autofix after review.** A commit made after the clean round whose tree is exactly the repo's own ruff autofix output on the clean sha (#3729: `verify-tip` reports `delta_confirm_eligible: true` with `autofix_files` for plain commits with no merge, and `delta-confirm` alone proves it) is reviewed the same way over its clean-to-HEAD diff, as a `kind=delta` round; a head that differs in any byte gets a full round.

The proof reads its commands, `detect-gates` script and tool config from the client's default branch, never the branch, and installs ruff with `uv sync --frozen` from the default branch's `uv.lock`. Refusals are appended to the one-line refusal as `; autofix: <reason>`: `trust_unavailable`, `no_autofix_commands`, `unsupported_autofix_command`, `tool_env_unavailable`, `autofix_unavailable`, `empty_autofix` or `autofix_mismatch`.

Do not rely on `delta_confirm_eligible: true` or an autofix-only commit message alone. Ruff receives an explicit configuration path in the trusted checkout so nested branch settings cannot control the proof.

**Accepted limitations.**

- **Strict-protection repos without a merge queue.** GitHub reports `BEHIND` only when the repo requires up-to-date branches. On such a client without a queue, a `BEHIND` PR cannot merge and auto-merge armed at Step 4d waits. Rule 1 is unconditional (no per-client key). The workaround is the operator's "Update branch" button: a clean merge, which never stales a ledger.
- **False conflicts are fail-closed.** A GitHub update-branch merge, a `rerere`-resolved merge, an author-local `-X` strategy option or custom merge driver, or a git-version difference in the ort strategy can make a clean merge look hand-edited, so the tip reads stale and a normal review round runs. It is not overridable per merge, by design; the only knob, `review.default_merge_tolerance: false`, is stricter. Diagnose with `verify-tip`'s `detail` as above.
- **`/prep-pr` has no Step 4c.5 backstop.** Its `unavailable` fallback (proceed with no merge) leaves the PR's mergeability state as the only later check.
- **The codex lane's own post-loop reconcile stays strict.** `codex_clean_ledger` passes no tolerance right after a full codex loop reviewed HEAD, so a clean merge landing between that loop's end and its confirm round reopens the ledger: a narrow window, fail-closed.
- **A REVIEW completion can wait a tick or more (#2994).** Behind a backlog of more than 10 checkable rows (or slow checks spending the 30 s budget) the pre-lock sweep holds the later completion events behind the dispatch cursor, logging `review_tip: N completion event(s) held for a later tick`. Their rows stay RUNNING and unchanged, and the completed-silent backstop leaves them alone while their event is pending; a later tick checks them, so it is a delay, never a decision. Nothing to do unless the line repeats every tick with the same count.
- **The `branch_behind_main` gate runs on the consume path** (the dispatch tick and `cw dev-queue wait`), and for IMPL also on the Stop hook (#4145), which probes the session's RUNNING IMPL row before it takes the locks. REVIEW is not gated on the Stop hook, a row that is not RUNNING when the Stop hook reads it is not probed there, and harvest is not gated. The single-event settles (`cw/cli/spawn.py`, `cli/dev_queue/_settle.py`) and reconcile's sentinel recovery install no verdict, so the gate does not park there; finalize Step 4c.5 handles a conflict downstream. A park already made is held: reconcile replaying the sentinel of the session that owns a parked `branch_behind_main` row leaves the row as it is and completes the session (#4145), so only an operator action such as `cw dev-queue requeue` releases it. It probes the worktree `resolve_task_worktree` resolves: the stamped `worktree_path` or, for a dispatch-driven row, the branch-derived worktree once its checked-out branch matches the row's branch (#2990). A row whose worktree is missing or on another branch is not probed (fail open).
- **PR attention follows the same behind policy (#2991, #2996).** `pr_hydrate` Row 1 and review-monitor's `merge_blocked` attention state are limited to DIRTY conflicts. A healthy BEHIND PR does not trigger `escalate_merge_block` or immediate review-monitor escalation; failing CI and change requests retain their `ci_failing` and `changes_requested` states while BEHIND. Neither path merges or rebases the default branch for BEHIND alone.
- **A release cut after the merge-time check (#3190).** Layer C re-checks only while `test (ubuntu-latest, 3.13)` is still running, and Layer B only when the PR is armed after the cut. A PR armed before the cut whose `test` job had already finished green is not re-checked by anything: when `gate-changelog` finishes after the cut, GitHub merges it with the pre-cut result (the ruleset requires no approving review, so those checks are the only wait). The window runs from the end of `test`'s last step to the merge, which is minutes, not seconds, and it widens by however long the last required check finishes after `test`. A PR armed by hand with `gh pr merge --auto --squash` (the headless UI-evidence hold, manual salvage) skips Layer B and gets only Layer C. Closing the window needs `strict_required_status_checks_policy` on ruleset `main-merge`, an admin settings change this fix does not make (rule 1). Recovery: the default branch fails `check_changelog_frozen` (`[section_changed] vX.Y.Z`), and the release owner moves the hunk back under `[Unreleased]`, as #3279 did.

**Sibling CHANGELOG bullets on an epic base (#3861).** On an epic-child PR (a non-default base), two sibling children each append a bullet to the same `### Fixed` hunk. GitHub's conflict check ignores the `CHANGELOG.md merge=union` driver and reports the PR `DIRTY`, while the local probe (which applies the driver) is clean. `prep_pr_finalize.py arm-automerge` then refuses with a `pr_conflicting:` text that names the base and the `mergeable` / `mergeStateStatus` values from `gh pr view`, and calls the conflict the likely, not certain, cause of the refusal. The repair is `cw worktree changelog-sync --base <base> --union-conflict`: one plain `git merge --no-ff` of `origin/<base>` (git's own union output, no rebuild; a released section that would change still takes the rebuild), then a plain push. The union merge is tolerated by the tip rule, so `verify-tip` accepts it. The flag is refused for the default branch (disposition `default_branch_base`). A genuine conflict (both sides edit a non-CHANGELOG file, or a merge-tree conflict) still parks and names the files. Codex FINALIZE runs this union repair at its mergeability check or on an arm-time refusal, one conflict merge per run (#3939).

#### Review-approval claim gate (#2773)

Finalize Step 4.0 refuses to ship a `large`-tier ticket whose review approval
is missing or stale, but it runs inside the finalize worker. The claim gate
applies the same predicate before the worker starts. One function,
`cw.review_approval.evaluate_review_approval`, backs all three evaluators:
`cw review check-approval` (what Step 4.0 now calls), this gate, and the repair
recipes' fence.

- **What it checks.** A PENDING `Stage.FINALIZE` row on a lane whose pipeline
  has a `review` stage, and whose tier is `large` on the row (`scope_hint` or the stamped `computed_scope_tier`) must carry an
  approval whose `reviewed_sha` is an ancestor of the branch head, with no
  non-merge work after it and only merges of `origin/<default-branch>`. HEAD is
  the local branch ref in the client git dir, falling back to
  `origin/<branch>` only when the local ref is absent. The gate never fetches.
- **The park.** A `missing`, `stale` or `unreadable` verdict parks the row
  BLOCKED_ON_USER with disposition `review_approval_gate` and `blocked_reason`
  `review_approval_missing_pre_dispatch`, spawns no worker, charges no attempt,
  and emits `session.needs_attention` (`approval_token`, `branch`, `details`).
- **The release.** `cw dev-queue requeue <T> -c <C> --stage review`, operator
  only. It returns the ticket to review for a fresh approval, so it costs a
  full re-review. A plain finalize requeue keeps the old record and re-parks.
- **Lanes with no review stage are not gated.** That release is refused when the
  lane has no `review` stage, and the gate's park binds no session for
  `approve` to act on, so the gate skips such a row (client or lane `stages`
  without `review`). Step 4.0 in the worker parks it as before and the
  review-less release in "Large ticket on a lane with no review stage (#2779)"
  above applies.
- **Deferral.** A git timeout, `OSError` or git error does not park: the claim
  is deferred and the row stays PENDING. A WARNING names the row once; after
  five consecutive deferred ticks the hold becomes a real `unreadable` park so
  an operator is paged. A restart resets the streak, which only delays the page.
- **Per-tick cap.** At most 8 rows are probed per client per tick (10 s per git
  call). Rows past the cap, and every row after the first transient fault of a
  tick, are deferred, never claimed unevaluated.
- **No kill switch.** The gate is always on and has no config key: it only
  affects large rows lacking an approval that Step 4.0 would already park, and
  a backstop an operator can silently disable is not a backstop. If a false
  park is observed in production, file a ticket for a toggle; the relief meanwhile
  is the labelled requeue.
- **Residual gaps** (the worker's Step 4.0 still covers the first two):
  (a) a row with no tier on the row is not gated at claim (one WARNING names
  it); (b) a worker-derived large tier the row does not show; (c) an approval
  invalidated after the claim, because `arm_automerge` is unchanged; (d) a raw
  `gh pr merge --auto`; (e) a stale `origin/<default>` after a failed freshness
  fetch can read finalize's own Step 4c sync merge as `stale`; (f) a repair-path
  row with an approver kind set but `review_approved_at` None is judged by its
  plain row fields, where the gate and cw-context read it as no approval.
- **Upgrade note.** Step 4.0 needs a `cw` on PATH that has `review
  check-approval`. On a missing or older `cw` every large-tier finalize parks
  `unreadable` ("cw is missing or older than this command"); upgrade cw on
  every worker host before relying on the new doc.

#### Codex-lane clean mode (#2791)

A codex REVIEW lane on a `review.convergence: clean` client keeps its own codex
fix loop, then the detached `cw codex run` driver records that loop in the
convergence ledger (`.cw/review-convergence.json`) and runs the confirmation
round itself, so finalize's `verify-tip` finds a converged ledger. The
opencode lane drives the ledger from its own prompt (#2806) (below).

- **Which backend runs.** With `review.confirm_backend` unset the confirm round
  is Claude: one `claude -p` call per reviewer role, `cwd` at the task worktree,
  under the operator's own Claude login. The prompt carries the diff from the ledger's pinned diff
  base (the merge-base with the default branch), the approved plan (`.cw/plan.md`), the ticket title and body, the ticket's
  comments (every comment the pipeline did not post itself, fetched live from
  the tracker), the finding dispositions an operator already settled, and the
  repo's review configuration (reviewer agent specs, `.claude/review-extras.md`,
  the `CLAUDE.md` quality gates and ruff settings). The reviewer
  loads the user's and the checked-out branch's settings, so their hooks, MCP
  servers, tools and permission settings apply, as for other cw workers, and
  decide what it can read, run or send. cw's read-only guard restores
  attributable worktree writes. On a codex lane the only hard boundary is the
  `review.confirm_backend` opt-out (`codex` or `none`); on an opencode lane
  only `none` avoids egress. This is
  default-on egress for every codex-lane clean client. The confirm runs on the
  client's `worker_model` (`--model <id>`) when that is set, and on Claude's
  own default model otherwise.
- **Opt-out.** `review.confirm_backend: none` or `codex` converges on the clean
  codex round alone (the sentinel records `confirm_round_opt_out` or
  `confirm_not_independent`). Nothing is sent to Claude.
- **Confirm spend is uncapped (#2812).** The Claude confirm round spends Claude
  usage under the operator's own login with no ceiling, by decision (ADR-0021).
  The bounds are `max_cycles`, the wall-clock budget (only when one is passed;
  dispatched lanes pass none) and the loop iteration backstop
  (`effective_max_cycles + 1` loop runs). The cost is the CLI's self-reported
  `total_cost_usd`, visible only in the INFO log line `claude review role ...
  finished in ... (total_cost_usd=...)`; it is not recorded in the ledger or in
  `cw review history`. Since #3063 the role's token counts and model are
  recorded on the reviewer run record, but the cost still is not. To bound cost
  today, set `review.confirm_backend: none`
  or `review.convergence: blocking`. `cw review confirm --backend claude` is
  covered by the same decision. The reviewer loads your own settings, so your
  MCP servers, skills and instructions add tokens to every role.
- **Ledgers written before #2800.** A ledger with no `diff_base` needs no
  operator action: `cw review confirm` (like `cw review converge diff-base` and
  the codex gate) back-fills it from the live merge-base and records it; it
  exits 1 only if the base cannot be computed.
- **What a requeue does.**

| Ledger state at the requeue | What the driver does | Why |
|---|---|---|
| `awaiting_confirm` at HEAD, `review.confirm_backend` unchanged since the ledger was stamped (after a Claude outage or a round that could not complete) | skips the codex loop and runs only the Claude confirm | the clean codex round at this sha is already recorded |
| `awaiting_confirm` at HEAD, but `review.confirm_backend` now differs from the one stamped on the ledger (for example `none` or `codex` set after an outage) | re-runs the codex loop; the post-loop gate then converges on the clean loop round without calling Claude (opt-out) or confirms on the new backend | the stamped choice must not run a Claude call the client no longer consents to; the loop can park on a fresh MUST_FIX before the gate is reached |
| `in_progress` after a dirty Claude confirm at HEAD (the requeue of a park on a Claude MUST_FIX), `review.confirm_reentry` on (the default) | re-runs the codex loop seeded with that confirm round's MUST_FIX findings, then the confirm | the loop is the only fixer on this lane, so the Claude findings are fed into its first fix prompt (#2807) |
| anything else (a stop released, HEAD moved, or a dirty confirm with `review.confirm_reentry: false`) | re-runs the codex loop, unseeded, then the confirm | the codex review alone decides what the loop fixes |

- **Claude findings re-enter the loop (#2807).** After a codex loop, a dirty
  Claude confirm does not park the run: the driver re-enters the codex fix loop
  in the same session with the confirm round's accepted MUST_FIX findings as
  seeds (read from the round's persisted verdict; findings an operator settled,
  SHOULD_FIX and operator-actionable ones are left out), then runs the confirm
  again. Each seeded loop adds an INFO log line `claude confirm feedback
  re-entry` and a `claude_confirm_feedback: round=<n> findings=<k>` friction
  line. One exception: a requeue that finds the ledger `awaiting_confirm` at
  HEAD (the first table row, after a Claude outage) runs only the confirm and
  returns before any loop, so a dirty confirm there still parks with
  `codex_must_fix_findings`; the next requeue then seeds the loop from the
  persisted verdict. The re-entry stops on the ledger's own stops:
  `max_cycles` (each dirty confirm is charged one fix cycle) and oscillation
  (Claude re-finds a finding after a fix commit). The wall-clock bound applies
  only when a budget is passed (`cw codex run --wall-clock-budget-seconds`):
  then there is no re-entry with less than the fix-cycle floor left, and each
  re-entered loop gets what remains. Dispatched lanes pass no budget, so there
  the bounds are `max_cycles`, oscillation and the `effective_max_cycles + 1`
  loop-run backstop. Worst case is `effective_max_cycles + 1` loop runs (9 at
  the clean default), each with a full codex review and one Claude confirm;
  because every dirty codex pass is a ledger round (#2816, next bullet), the
  fix cycles dispatched per epoch are bounded by `max_cycles` across all of
  them, and no-progress can stop the run too. The persisted result is the last
  gate's outcome.
  `review.confirm_reentry: false`
  restores the old behavior: the run parks on the first Claude MUST_FIX and a
  requeue re-runs an unseeded, nondeterministic codex loop that can park on
  the same finding again. The key is inert in `blocking` mode and needs the
  lane's codex fix loop enabled.
- **Every codex fix-loop cycle is a ledger round (#2816).** Each dirty codex
  pass is recorded as a `loop` round and charged one fix cycle: cycle 0, and
  every re-review that still has open MUST_FIX findings. So all three
  detectors apply inside the loop, not only between loop runs: no-progress,
  oscillation and `max_cycles`. A stop parks the loop at once as
  `review_not_converging`, with the ledger's release hint in
  `blocker.details` and a `codex_loop_round_stop: decision=<d> round=<n>`
  friction line. Oscillation is stricter than before: a finding the loop
  tried to fix that the next re-review raises again at the new sha stops the
  ledger, so a clean-mode codex ticket can park sooner than it used to (an
  operator-settle releases it, per the stop table). Claude seeds are not
  recorded again at cycle 0 (the dirty confirm round already charged them).
  The final clean pass is still recorded by the post-loop gate, and a ledger
  bookkeeping failure inside the loop parks `codex_convergence_ledger_error`.
  The codex loop's own divergence guard and growth budgets remain as additional
  guards; under clean mode the cumulative growth budget is anchored at the
  run's first loop and spans every re-entry. Findings the ledger already
  settled stay settled in every loop pass. A loop that parks for another
  reason keeps the rounds it recorded. Blocking mode is unchanged: no ledger
  is read or written.
- **Claude down.** The park is `confirm_backend_unavailable` with
  `blocker.details` starting `backend=claude;`. Follow the requeue procedure
  above (restore `claude` on the serve host, then requeue); the cap and the
  `agent_block` escalation are the same. A worktree changed by the reviewer
  parks, on a codex lane, as `codex_review_worktree_mutated` instead (on an
  opencode lane `cw review confirm` exits 4 with cause `worktree_mutated` and
  the agent parks `agent_block`): inspect `git status` and
  `git log`, revert anything the reviewer process wrote, then `cw dev-queue
  requeue <T> -c <C> --stage review`.
- **Tolerated worktree paths (`review.tolerated_worktree_paths`, #3693).** An
  operator may list exact repo-relative paths that a tool writes into the
  worktree, so the dirty-start check and the post-review mutation check skip
  them. The key clears only those two checks. A listed path that is dirty
  or changed logs a WARNING with the path and the check name. The finalize
  `DIRTY_TREE` gate is a project-owned script that does not read the key, so
  a finalize park on a dirty tracked file still needs the workaround: restore
  the file to its committed content, then requeue finalize. The root cause,
  which process writes `.codex/config.toml`, stays open on #2907 and #3693.
- **`codex_convergence_ledger_error`.** A ledger, git or file step failed after
  the codex review completed. The codex verdict is posted only on a per-role or
  manifest lane. A lane that runs one session per review round (#4603, #4702)
  posts no verdict, codex-built or Claude-built; it is in
  `.claude/review-verdict.md`. A failed save
  is transient; a foreign or corrupt ledger, or a verdict that is not at HEAD,
  repeats identically, so read `blocker.details` first, fix the cause (for a
  foreign ledger, move `.cw/review-convergence.json` aside), then `cw dev-queue
  requeue <T> -c <C> --stage review`. The park is charged.
- **`--override-must-fix` is refused** on a clean client unless the worktree
  holds a ledger for the ticket that is converged at the verdict's reviewed
  commit, or one the override converges itself (#2834): its last round is a
  dirty Claude confirm round at that commit whose saved round verdict covers
  every overridden finding, which is now accepted and converges the ledger
  (each finding settles as an operator `defer`). A missing, unreadable,
  foreign or other-tip ledger, and any other non-converged one (a loop-round
  or delta-round park, a missing saved round verdict, a `coverage.*` or
  `acceptance.*` finding), refuses before any write: `verify-tip` would still
  park after the override, and outside that confirm-round case an override
  does not converge the ledger. Exits:
  `cw dev-queue requeue <T> -c <C> --stage review` (with
  `review.confirm_reentry` on, the requeued loop is seeded with the Claude
  findings), or, for a Claude finding you judge a false positive, settle it
  first with `cw review converge operator-settle` (it matches a finding in the
  ledger's fix memory as well as a stopped ledger's recurring ones), then
  requeue: the next confirm stamps the settled finding and the round comes back
  clean. Or switch the client to `review.convergence: blocking`. `cw review
  settle` records finding dispositions on the row only; it does not converge
  the ledger.

#### Opencode-lane clean mode (#2806)

An opencode REVIEW lane on a `review.convergence: clean` client gets a separate
converge-to-clean REVIEW prompt (`cw.opencode_clean_review`); the blocking
prompt is unchanged. The opencode agent is both reviewer and fixer and drives
the convergence ledger itself, with the same `cw review converge` primitives as
the Claude-native prose stamped `--loop-backend opencode`: `config` (a guard:
anything but `clean` parks `agent_block`), `init`, `status` (it obeys
`next_action`), findings-form `record-round` loop rounds recorded before any
fix, the confirm round, then `finalize`. opencode runs fire-and-forget with no
cw wrapper process, so `finalize` / `verify-tip` is the fail-closed backstop
against a skipped step, and the independent confirm round cross-checks the
agent's own loop round.

- **Confirm default and egress.** opencode has no confirm family, so an unset
  `review.confirm_backend` resolves to `claude`: the confirm round is
  `cw review confirm --backend claude`, with the same Claude reviewer launch
  and prompt payload as the codex lane (above), under the operator's own Claude
  login. Explicit `claude` and `codex` are both independent of the loop.
  `confirm_backend: codex` is not an opt-out on an opencode lane: it sends the
  same context to Codex; only `none` avoids egress, and it forfeits the
  independent round (the ledger converges on the opencode agent's own loop
  round alone, so the sentinel records `rounds_run: 1` and
  `confirm_backend: "none"`). Upgrade note: a client already on
  `convergence: clean` with an opencode REVIEW lane has tickets parked on
  `clean_review_unsupported_backend`; those tickets begin Claude egress on
  their first requeue after the upgrade. Set `review.confirm_backend: none`
  before requeueing to avoid it. Confirm spend is uncapped, as on the codex
  lane (ADR-0021).
- **Which backend the prompt passes.** At the confirm step the agent reads the
  ledger-stamped backend with
  `cw review converge status | jq -r .sentinel_review.confirm_backend` and
  uses it to guard the confirm step. The managed job selects that backend
  from the ledger, and `record-round` accepts only that backend. A `none` ledger never
  reaches the confirm step; if one does, the agent parks `agent_block` without
  starting a job. The confirm verdict is recorded with
  `record-round --defer-should-fix`, which records each SHOULD_FIX as deferred
  (non-gating) and an undecided MUST_FIX as a fix, the codex gate's rule.
- **Independent confirmation job.** Claude-native and OpenCode workers start
  `cw review converge confirm-job full` in the foreground. Finalize uses
  `confirm-job delta` for an eligible conflict-resolution round and re-runs
  `verify-tip` after a clean result. Start prints the job ID on stderr with
  exit 75; re-run the command with `--job-id` in fresh foreground calls
  until it returns the terminal review output and exit code. The detached
  reviewer has no deadline. The job ID, logs and terminal result live
  under `.cw/review-confirm-job/` and survive a polling interruption or
  worker resume. An interrupted or stale job cannot be used as a verdict.
  A new session's start re-reviews instead of collecting a finished full job
  whose round lost reviewer output (a failed role, or an unread or unreviewed
  finding); `--job-id` still collects it, and a recorded delta job replays.
  For manual synchronous `cw review confirm` or `delta-confirm` calls, wait
  until the managed job for that worktree has finished.
- **Requeue and resume.** A requeued session re-runs `converge init` and obeys
  `converge status`'s `next_action`: `confirm` resumes at the confirm round,
  `done` goes straight to `finalize`, `stopped` re-emits the stop, and `fix` is
  treated as a fresh loop round (opencode loop rounds are findings-form, so
  there is no per-round verdict file to replay; the cost is at most one extra
  loop round at the same sha). Residual risk: a findings-form round persists
  counts only (no `round-<n>-verdict.json`, and no verify-fixes on this lane),
  so a recorded-but-unfixed MUST_FIX is not remembered across the resume. If
  the fresh same-sha round does not re-raise it, `record-round` can record a
  clean round, and under `confirm_backend: none` the ledger then converges on
  that loop round alone, so `verify-tip` passes at a sha that still carries the
  bug. The risk is worst under `confirm_backend: none`; with a `claude` or
  `codex` confirm backend the independent confirm round is the mitigation.
- **Typed exits.** `review_not_converging` (`oscillation`, `no_progress`;
  `retry_eligible: false`), `review_blocked` (the `max_cycles` backstop, naming
  the cap and `fix_cycles_used`), `review_operator_actionable`
  (`operator_action`), `confirm_backend_unavailable` (the confirm backend is
  down, recorded with `converge confirm-failed`, `retry_eligible: true`; a host
  without the configured confirm binary parks here) and `agent_block` for
  everything else (a confirm round that failed on a healthy backend, a usage
  error, an interrupted or stale job, a `record-round` refusal, a failed guard or a missing
  `jq`). Stops quote `stop.release_hint` and `stop.settle_payload`; release
  them as on the other clean-mode lanes. The opencode lane posts no tracker
  history comment and runs no `cw signal-park`.
- **`confirm_reentry` is inert** on opencode lanes: there is no codex fix loop
  to re-enter. A dirty confirm sends the agent back to its own loop round in
  the same session.

#### Opencode fail-closed guards (#3059)

Two opencode pre-flight refusals fire before any agent runs (RFC 0018 B1; since RFC 0019 H2, #3709, both come from the one stage pre-flight that reads the opencode capability declaration), and one prompt convention keeps the opencode PLAN and IMPL stages consistent:

- **Repair feedback.** An IMPL row carrying `review_feedback` is refused with
  `repair_entry_unsupported_backend`, because the opencode IMPL prompt does not
  read the feedback. Route the row to the claude-native executor, or re-add it
  without `--review-feedback-file` (or with `--adopt-pr` on the claude-native
  lane).
- **FINALIZE.** opencode does not declare FINALIZE, so a FINALIZE spawn on
  opencode is refused with `stage_unsupported` (`retry_eligible: false`; before
  H2 the reason was `finalize_unsupported_backend`, which readers still accept).
  A HARDEN spawn parks the same way (formerly `opencode_harden_not_implemented`).
  A lane whose `executors.finalize` is opencode parks every ticket at FINALIZE;
  `cw doctor`'s `harness-capabilities` line notes the routed-but-undeclared
  stage, without a warning. Fix: set `executors.finalize` to `claude-native`,
  then `cw dev-queue requeue`.
- **Plan marker (a convention, not a refusal).** The opencode PLAN writes a cw-owned `<!-- cw-opencode-plan:
  <ticket> -->` marker as the last line of its audit-copy comment, as
  bookkeeping. The opencode IMPL prompt reads no plan from a comment: it reads
  `.cw/plan.md`, and blocks `plan_missing` when that file is absent. PLAN never
  writes a review sign-off marker.

#### Parked `stage_unsupported` and `clean_review_unsupported_backend` rows (#2797)

A harness that does not declare a stage is blocked before any agent runs with
`stage_unsupported` (RFC 0019 H2, #3709); opencode, for example, declares no
FINALIZE. The aider-based `local` backend that used to declare IMPL only was
removed (#3995): a `clients.yaml` naming it now fails to load, and a row
parked on it earlier is requeued after the config is fixed. Rows parked before
H2 on a clean REVIEW lane whose backend wrote no ledger carry
`clean_review_unsupported_backend` and take the same procedure.

- **Requeue procedure for `stage_unsupported` (and
  `clean_review_unsupported_backend`).** A bare `cw dev-queue requeue`
  re-dispatches into the same block. Change the config first: route the stage
  to a harness that declares it (for REVIEW, a `claude-native`, `codex` or
  `opencode` REVIEW executor in `clients.yaml`). Confirm with
  `cw doctor` that the lane is no longer `[FAIL]`, then `cw dev-queue requeue
  <T> -c <C> --stage review`.

### Park: `read_only_role_wrote` (#4249)

A read-only role (a codex reviewer, plan station, engine role, aggregator or
one-turn engine turn (`engine-turn`, #4332), the one-session codex review round
(`codex-review-session`, #4603), the one-session Claude confirm
(`claude-review-session`, #4702), the codex PLAN or FINALIZE turn, or a Claude confirm role) wrote to the
worktree during its own turn. A codex PLAN turn may write `.cw/plan-draft.md` and
`.cw/plan-questions.json` and nothing else (#4601). After a refusal cw reads
nothing the turn wrote and restores the earlier draft, but a comment the turn
already posted stays on the ticket. cw compared the worktree before and after the
turn; when the write was attributable it pinned it, recorded one
`read_only_role.refused` event, and reset the worktree to its before-state.
The row is `BLOCKED_ON_USER`, not retry-eligible.

On an advisory codex plan station run (a park), a write that was verifiably
restored does not cause this block (#4397): the park keeps its own reason,
that station's output is discarded, and
`plan_station_write_restored: <role>` appears in `friction_highlights`. Steps 1 and 2 still apply, because the
reverted write can include an edit someone else made during the turn.

1. Read the refusal. A detached lane job has no terminal, so the ref is only in
   the WARNING log and the event:

   ```bash
   cw event tail --type read_only_role.refused
   ```

   The payload names the role, the paths, `head_before`/`head_after`, the
   `ref` it pinned, `reset_requested`, and, when nothing was touched,
   `why_not` (for example `before_dirty`, `branch_changed`,
   `ignore_source_changed`, `preexisting_path`) and `failed_step`.
2. Recover anything worth keeping. Committed work: `git log <ref>`.
   Uncommitted work pinned as a stash commit: `git stash apply <ref>`; when
   HEAD had also moved, first `git cherry-pick <head_before>..<ref>^1`. Neither
   command touches the shared stash list. With `reset_requested: false` the
   worktree was left as found: inspect `git status` and `git log` yourself; a
   non-null `failed_step` means the pin or the audit failed and nothing was
   reset.
3. Remove whatever made the role write (a hook, a skill or a prompt the role
   loaded), then `cw dev-queue requeue <T> -c <C>`.

A before-snapshot that could not be read never launches the role; the stage
parks `codex_error` with details `read_only_guard_snapshot_failed`. Fix the
worktree's git state (a corrupt index, an unreadable path) and requeue.

### Reviewer returns no findings frame (#3096)

**Symptom:** a review round parks `blocked` / `agent_block`, with a friction
entry `reviewer_failed: <role> (unparseable_response)`. The reviewer answered
prose, or a bare `NO_ISSUES`, instead of a `<<<REVIEW_FINDINGS` frame.

**What happens now.** A response with no frame token at all is re-prompted
once, automatically: `cw review workspace record-reprompt <role>` grants the
one re-prompt for that role in that round, and the coordinator spawns the same
role again with the frame contract restated. The sentinel's
`friction_highlights` gains `reviewer_reprompted: <role> (frame_missing)`. A
second frame-less answer parks the role as before.

**Hand-back cause (#4191).** A reviewer report that arrives as a
`[Subagent hand-back]` message is delivered only through the `message`
argument of its `SubagentHandback` call. Two shapes lose the frame: (A) a
complete frame written as ordinary text, then a `SubagentHandback` call with a
prose summary; (B) no frame anywhere in `message`. The re-prompt preamble now
names that one delivery shape. `record-reprompt --handback` and
`record-failure --handback` (with `--reason unparseable_response`) record the
likely cause in the failure `detail`, and the park's `blocker.details` quotes
that detail, so the park names the cause.

**If it still parks,** a plain same-tip requeue is the release:
`cw dev-queue requeue <T> -c <C>`. A second park on the same role means that
role's spec or prompt is wrong. Escalate that; do not requeue again.

**Explicit clean path.** A reviewer with nothing to report returns the empty
frame: `status: "ok"`, `findings: []`, and a non-empty `detail` naming what it
checked. That is the only accepted clean result.

**Why prose is not accepted as clean.** A prose "no findings" carries no
evidence of what was checked, and the real severity tokens miss the specs' own
prose vocabulary, so a classifier would call a real finding clean. A parked row
is the safer failure. A silently dropped finding is not.

**Visibility limit.** `reviewer_reprompted:` in the sentinel `friction_highlights`
is the interim record. The marker copy is garbage-collected with the worktree,
and nothing aggregates these entries across tickets until the follow-up
`cw doctor` per-role `frame_missing` / `reviewer_failed` counter ships; #3331
tracks it.

### Review configuration is read from the default branch (#3038)

A review reads `.claude/review-extras.md`, `.claude/review-policy.md` and `.claude/sensitive-files.yml` (and the alternate `.github/sensitive-files.yml`) from the default branch, never from the reviewed branch's working tree, so a branch cannot weaken the review of itself. The ref is the one the review diff uses: `origin/<default-branch>` when it resolves, otherwise the local `<default-branch>`. cw never fetches for this, so a stale tracking ref is stale configuration; the verdict names the ref and its 7-character commit so it can be audited.

A rendered review verdict carries one of these lines when the configuration matters, and none when the default branch holds none of the files and the branch edits none (shown for default branch `main`):

```
**REVIEW CONFIGURATION UNAVAILABLE** — neither `origin/main` nor `main` resolves in this worktree, so `.claude/review-extras.md`, `.claude/review-policy.md` and the sensitive-files manifests were treated as absent: no repository review configuration was applied to this review.
**REVIEW CONFIGURATION MODIFIED BY BRANCH** — this branch changed `.claude/review-extras.md`, `.claude/sensitive-files.yml`; this review applied the configuration at `origin/main` (`abc1234`), not the branch's edits.
_Review configuration read from `origin/main` (`abc1234`): `.claude/review-extras.md`, `.claude/sensitive-files.yml`._
```

`UNAVAILABLE` means neither ref resolved, so the files were treated as absent; the codex fix loop then parks an out-of-scope fix-cycle edit (category `review-config-unavailable`) instead of skipping its sensitive-file check. Restore the ref (for example `git fetch origin <default-branch>`) before rerunning the review. `MODIFIED BY BRANCH` is a record only: it never blocks, parks or raises the scope tier, and the branch's edit takes effect only after it merges.

The codex lane, the Claude confirm round, the opencode confirm round and the codex fix loop's sensitive-file scope gate read the configuration this way in code. The Claude-native `/auto-dev-review` and `/review` prose and the opencode REVIEW prompts are instructed to do the same: the opencode lane is instruction-only, and its `review_config_modified:` friction entry is self-reported by the agent, not enforced by cw. Those lanes derive `<default-branch>` themselves (the name `git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading `origin/` removed, or `main` when that command fails), so for a repository whose default branch is not `main` and whose `origin/HEAD` is unset they can read a different ref than the codex lane, which uses the client-configured branch.

Operator note: the opencode REVIEW prompts now carry an instruction block, so a pinned copy of that prompt changes.

### Reading a review's history (cw review history, #2790)

`cw review history <T> -c <C>` replays one ticket's review round by round. Read
it before adjudicating a `review_not_converging` park, or whenever a review ran
long and you want to know where the rounds went. It is read-only: no state
lock, no subprocess, no event recorded (the event inbox is read under its own
short leaf lock, as every inbox reader does). `-c` may be omitted when only one
client queues the ticket.

The text form prints a header (`state`, `mode`, `rounds`, `converged`,
`final_clean_sha`, `stop`, `new_accepted_by_round`, `fix_cycles`,
`confirm_backend`, `deferred`, `confirm_failures`, `stage_time`, `sources`),
one indented block per round (reviewers, reviewed sha, new findings with their
MUST_FIX/SHOULD_FIX split, fixes dispatched, findings settled that round with
their rationale, wall time, `stage_time`), then `settled_other` (operator settles, and any
settled entry whose round has no block), `dispositions`, `voided`, `releases`
and `notes`. Every key is printed, `-` when absent; nothing is truncated. The
`deferred` header is the ledger's count, `N (text not recorded)` when only the
sentinel reports it (a blocking-mode review keeps no finding text), or `not
recorded`.

Reading the trend: `new_accepted_by_round` falling toward 0 is a review that is
converging. A series that stalls or comes back up, together with the ledger's
own `stop` (`oscillation`, `no_progress`, `max_cycles`, `operator_action`), is
a review that is not; the view adds no classifier of its own. "Fixes
dispatched" is what the ledger records: a fix cycle was dispatched for those
findings, not that each fix was verified. Wall time runs from the previous
round's record to this one, so it includes the fix cycle in between; round 1
runs from this row's own `s3_review_started` event, or is not recorded.

Stage time (#3792): each round, and the summary, also splits where the time
went into `stage_seconds` (`queued`, `reviewing`, `repairing`, `gate`), printed
as `stage_time: queued 3m00s, reviewing 25m10s, repairing 12m00s, gate
1h02m00s`, with `not recorded` for a null part. Nothing new is recorded; it is
derived at report time from the row's `task.transition` events, its fix
sessions and the ledger's `recorded_at`.

- `queued` is the row PENDING at the review stage, waiting to be dispatched.
- `reviewing` is the row RUNNING at the review stage with no fix session
  running: the REVIEW session's boot, reviewers and adjudication, plus the
  latency between a fix handoff and the fix session's start.
- `repairing` is the time a fix session of this row was running, from the
  session's `started_at` to its `completed_at`. It starts at the session's
  `started_at`, not at the fix handoff, because the handoff's request time is
  not durable. A still-live session is counted up to `summary.stage_seconds_as_of`.
- `gate` is the row parked at the review stage waiting on someone outside the
  pipeline: every BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF segment, whatever
  the reason. It includes operator decisions, sign-offs and crash or reap parks,
  so a crash park is not an approval gate; there is no split by reason yet, and
  one can be added later as an additive sibling key.

Time in two states at once counts once, as gate, then queued, then repairing,
then reviewing. A round's window is its `wall_seconds` window, and when the
status transitions cover it the four parts sum to `wall_seconds`; round 1 starts
at its `s3_review_started` event, so the wait before the review claim is not in
it. The summary covers every review-stage status segment from entry to exit,
including the initial queue wait before round 1 and any gate after the last
round (for example `review_pending_approval`). An open last segment (a row still
waiting) and a live fix session are counted up to `summary.stage_seconds_as_of`,
the instant the report read the clock.

Degradation, never a guess: the event inbox is count and byte auto-pruned, so
`queued`, `reviewing` and `gate` are null, with a `notes` entry, when the row's
`task.transition` events do not cover a window (the summary's three are null
when the events do not reach back to the start of the review stage). `repairing`
survives pruning, because it comes from the sessions: it is null, with a note,
when a fix was dispatched but no fix session of this row overlaps the window,
and `0.0` when no fix was dispatched. A last transition that disagrees with the
row's status is not counted, and a round whose window is unknown or not positive
gets an all-null block. A sentinel-derived round (no ledger) has an all-null
block; only the summary is computed.

A `task.transition` event is used only when it names this client and ticket id
and was created within this row's lifetime: not before the row was created, and
not at or after the next re-enqueued row's creation. A session id is not a tie,
because requeue transitions do not reliably carry one. Other events of the
ticket id are counted in `notes` and never used. Engine loop rounds include
`engine_review` (#3727) with `mode`, the prior head and round for a delta,
or `full_reason` when a full review ran. The round's `kind` continues to
describe its role in convergence.

The Claude confirm round's spend cost is not recorded in the ledger or in this
view, so the history cannot show it (#2812; see ADR-0021). The only trace is
the INFO log line of each reviewer role.

Sources, in precedence order: the converge ledger in the ticket's worktree
(`--worktree PATH` overrides the lookup of the row's worktree, its bound
session's worktree, then the derived path), with each round's verdict file for
the severity split; when the ledger is absent, unreadable or owned by another
ticket (for example a worktree GC already removed it), the newest session
`AUTO_DEV_RESULT` of the row (its `review` block and `review_round_<n>` friction
lines); the row's `finding_dispositions` are always listed on their own. A
blocking-mode review records no per-round data, so it shows one `initial` entry
from its cycle-0 counts and a `rounds_unrecorded` note.

Events are shown only when they can be tied to this row. A ticket id is unique
per client, not globally, and the event inbox is global, so a
`stage.entered` event is used only when its `session_id` names one of the row's
sessions, and a `review.finding_voided` event only when its finding is already
in the row's ledger `settled` or `finding_dispositions` AND that record's
rationale is the voided-suppression text naming the event's operator comment
(it starts with `VOIDED_RATIONALE_PREFIX`, the comment id and a space). Its
`file`, `summary` and `severity` are then taken from the row's record, not the
event. A record whose rationale is un-prefixed (an ordinary rejection, such as
a finding rejected before it was voided) matches by content only and cannot
rule out another client's ticket with the same id, so that event is never
rendered: `notes` counts it as a content-only tie. Every other event of the
ticket id appears only as a count in `notes`, as one that could not be tied to
the row.

`--json` emits the `ReviewHistory` model (`cw schema show review-history`):
`schema_version`, `ticket_id`, `client`, `row_status` (the row's status
value), `row_stage` (the row's stage value), `in_flight` (ledger `in_progress`
or `awaiting_confirm`; with no usable ledger, a RUNNING row at the REVIEW
stage), `rounds` (each with `round`, `kind` of `loop`/`confirm`/`initial`,
`source` of `ledger`/`sentinel_friction`/`sentinel_cycle0`, `backend`,
`reviewed_sha`, `roster`, the ledger counts, `settled_total`,
`new_by_severity` (null when no verdict file was recorded or it disagrees with
the ledger), `fix_dispatched`, `clean`, `recorded_at`, `wall_seconds`,
`stage_seconds` (`queued`, `reviewing`, `repairing`, `gate`: each a number of
seconds or null; an all-null block means nothing was recorded),
`settled`, and `override` (present only on a confirm round an operator MUST_FIX
override marked clean, #2834: `at`, `actor`, `reason`, `prior_status`,
`finding_count`)), `summary` (`convergence_mode`: `clean` with a usable ledger or a
clean sentinel, `blocking` with no usable ledger and a sentinel `review` block
that is blocking or omits the mode, `unknown` with neither; `rounds_run`,
`converged`, `final_clean_sha`, `ledger_status`, `stop_reason`,
`stop_identities` as `<severity>::<file>::<summary>` keys, `fix_cycles_used`,
`max_cycles`, `confirm_backend`, `new_accepted_series`, `deferred`,
`deferred_count`: `len(deferred)` when a ledger was read, else the sentinel's
`review.deferred`, null when neither was read,
`releases` (`at`, `round` = rounds recorded at the release, `reason`, `cause`,
`sha`), `confirm_failures`: every confirm-backend outage the ledger ever
recorded, null when no ledger was read, `stage_seconds` (the same four parts
over the whole review stage), and `stage_seconds_as_of` (ISO time up to which
an open wait was counted, null when none was)), `settled`, `dispositions` (`key`,
`file`, verbatim `summary`, `outcome` of `ACCEPTED`/`REJECTED`/`REVERSED`,
`rationale`, `actor`, `recorded_at`, `reviewed_sha`, `""` meaning not
recorded), `voided` (`severity`, `file`, `summary`, `original_rationale`,
`voided_at`, `operator_comment_id`, `event_at`), `sources` (the sources that
contributed, each once, in the order `ledger`, `verdict_files`, `sentinel`,
`row_dispositions`, `events`; `[]` means nothing was readable) and `notes`
(every degradation and every unattributed event count). Settled placement:
top-level `settled` lists every ledger entry once, in ledger order; a round's
`settled` lists only the adjudication-origin entries of that round (an
operator settle carries the number of rounds recorded when it was made, not a
round that settled it); `summary.deferred` is the `defer` subset of the
top-level `settled`. Null means the source holding that value was not read or
does not record it. Adding a field is allowed; renaming or removing one bumps
`schema_version`.

There is no `--watch`: nothing emits an event per recorded round yet, so
re-run the command to see new rounds.

### Spec-driven subagent escape hatch

When the pipeline bounces on an intricate cross-module ticket (repeated
`plan_unreviewable` / `plan_unsound` / `blocked` with `review_blocked`):

1. Produce a resolved spec (from the ticket's sources of truth or the last plan comment).
2. Spawn a fresh-context, worktree-isolated subagent and hand it the spec
   directly to *execute* — skipping the plan-review gate entirely.
3. Review and ship the result with your normal gate checklist.

This keeps orchestrator context lean and avoids endless pipeline retries on
tickets that require orchestrator judgment at the planning stage.

### Liveness before state (2026-07 sprint lesson)

Task rows are authoritative for *queue* state; **transcript mtime is
authoritative for *worker* state**. Rows have been observed parked
`blocked_on_user` while sessions were actively committing (#976), and deleted
outright under a live worker (#978). Before any park/requeue decision, check
the newest `*.jsonl` under `~/.claude/projects/<slug>-dev-<T>/`:

- **< 2 min old** → session ALIVE; do NOT requeue (double-spawn risk, #919
  class). Wait for its sentinel — the #918 rescue recovers a false park.
- **flat ≥ 45 min** → dead regardless of a `running` row. Adopt-check the
  worktree, confirm the session is gone (absent from the roster, no live
  process), `cw spawn close --confirmed-dead <sid>`, requeue. Still in the
  roster with a live process → stalled-but-live: use `/cw-queue-peek`'s
  bare-close path or surface the STOP recommendation.
- In between → bounded deadline check; review/plan stages go parent-silent
  for ~20 min during subagent cycles, so a single 20-min gap is not death.

**Automated for daemon sessions (#2275).** `cw dev-queue requeue` now refuses
on its own when the daemon roster still lists a session for the ticket, even
one the row's `session_id` no longer points at, and names the live session(s)
plus a `cw spawn close <sid> --requeue` remediation. The same guard covers
`cw spawn close --requeue`, `cw dev-queue drain --held` (reported per ticket
as `skipped_live_session`) and the `auto_fix_ci` re-dispatch (which leaves its
one-shot latch unstamped so a later tick retries, within the repeat-fire bound,
#2507). `cw spawn close --requeue`
exempts only the session it just closed; a second live session for the same
ticket is still refused. The guard fails closed, like the worktree reuse
guard (#2213): an unreadable or malformed roster refuses every one of those
paths with `daemon roster unreadable at <path>; cannot rule out a live session
for #<T>` (drain reports it as `skipped_roster_unreadable`), because nothing
can show that no session is live. The just-closed exemption does not lift this
refusal: the close still happens, but the requeue does not. Fix the roster file
and retry. A roster file that does not exist means no daemon is running, and
the requeue goes ahead. The manual transcript-mtime check above remains
necessary only for work the daemon roster does not know about
(non-daemon-origin sessions).

### CANCELLED row recovery (`--from-cancelled`)

`cw spawn close --confirmed-dead <sid>` on a **RUNNING** row transitions that
row to `CANCELLED` — not `BLOCKED_ON_USER`. `cw dev-queue requeue` normally
rejects anything but `BLOCKED_ON_USER`/`AWAITING_OPERATOR_SIGNOFF`, so a
CANCELLED row is otherwise a requeue dead-end (#1018).

**One-command path (#1889):** `cw spawn close --confirmed-dead --requeue
<sid>` (only after the liveness evidence above: absent from `~/.claude/daemon/roster.json`, transcript flat, no live process) folds the close and the requeue into a single invocation — it closes
the session, then (if a `ticket_id` resolves from the session name) requeues
the ticket to PENDING at its current stage, same as the two-step recipe
below. This is the recommended path for the common case: a stranded RUNNING
session whose session name still encodes a resolvable ticket. Prefer the
manual two-step recipe only when you need to close without immediately
requeuing (e.g. inspecting the row first).

Manual two-step recipe: requeue it explicitly with the escape hatch, which
moves it back to PENDING at its current stage and clears
`session_id`/`stage_base_ref`:

```bash
cw dev-queue requeue <T> -c <CLIENT> --from-cancelled
```

§11.1's `cancelled_row_restore` concierge recipe already auto-handles this
when the worktree has committed work ahead of base and `concierge_enabled:
true`. Both the manual `--from-cancelled` flag and `--requeue` above cover
the remaining cases: zero commits ahead of base, a missing/pruned worktree,
or concierge disabled. `--requeue` is safe to pass even when concierge is
enabled and could win the race — its underlying `requeue_ticket()` call
raising `RequeueStateError` is followed by one fresh read; if that read
shows the row already landed on PENDING/RUNNING (the concierge recipe having
resolved it first), `--requeue` treats that as success and no-ops rather
than erroring. See also: Attempt-cap reset (below) — a different terminal
condition (`attempt_cap_blocked` on a parked row), not a CANCELLED row.

**Caveat:** both `--from-cancelled` and `--requeue` accept *any* CANCELLED
row, regardless of why it was cancelled — the row carries no record of
provenance by the time it reaches either flag. If the ticket may have been
deliberately cancelled (e.g. via `cw dev-queue cancel` as a duplicate or
superseded ticket) rather than stranded by `spawn close`, check `cw
dev-queue show <T> -c <CLIENT>` / the event history before requeuing it.

### FAILED row recovery (`--from-failed`)

A ticket's row can land on `FAILED` even when the underlying session
actually completed clean — the row itself just has no requeue path once
FAILED, since `cw dev-queue requeue` normally only accepts
`BLOCKED_ON_USER`/`AWAITING_OPERATOR_SIGNOFF` (#1190).

Fix: requeue it explicitly with the escape hatch, which moves it back to
PENDING at its current stage and clears `session_id`/`stage_base_ref`
(mirrors `--from-cancelled` above):

```bash
cw dev-queue requeue <T> -c <CLIENT> --from-failed
```

**Caveat:** `--from-failed` accepts *any* FAILED row, regardless of why it
failed — the row carries no record of provenance by the time it reaches this
flag. Check `cw dev-queue show <T> -c <CLIENT>` / the event history
before requeuing it to confirm the failure isn't a genuine, still-unresolved
defect.

### Red shipped PR (#2905, RFC 0016 B2)

A `COMPLETED` row whose PR was shipped with auto-merge armed can go red
*after* finalize returned: finalize skips Stage 5 headless, and CI runs minutes
to hours later. Nothing used to tell the operator. The dispatch loop now runs a
read-only sweep right after PR-state hydration (`cw.shipped_pr_signal`) and
raises one page per episode.

**Which verb by row status.**

- `COMPLETED` shipped row with a red required check: `cw dev-queue recover-red-pr <T> -c <C>` (below).
- Parked row (`BLOCKED_ON_USER` or `AWAITING_OPERATOR_SIGNOFF`) whose PR is red: `cw dev-queue requeue <T> -c <C> --stage impl --regress`, plus `--review-feedback-file <file>` when you hold head-pinned evidence.
- RUNNING or PENDING row: `cw dev-queue wait <T> -c <C>`; let the session settle first.
- A conflicted (DIRTY) shipped PR is not red: see "COMPLETED row recovery" (`--from-completed`).
- BEHIND alone needs no action (ADR-0022).

Never approve or finalize past a red or conflicted head.

**What it looks like.**

- `cw orchestrate watch` shows a `session.needs_attention` line with
  `paused_status` `shipped_pr_checks_failed` and `reason="<check name>"`
  (JSON-quoted, at most five names). The line ends in the first legal next
  command, `cw dev-queue recover-red-pr <T> -c <C>`.
- `cw queue peek` lists the row as `RED_SHIPPED_PR`, naming the PR, the
  failing required checks and the command. It is never a stop candidate and
  has no transcript to peek: the session finished. Do not `cw spawn close` it.

**The command.**

```bash
cw dev-queue recover-red-pr <T> -c <CLIENT>
```

It refuses unless the row is `COMPLETED` with `disposition: shipped`, the PR is
OPEN with a live failing required check, the lane pipeline has impl and
review, the impl executor is claude-native or codex (opencode ignores
the feedback; #2983) and no daemon session is live for the ticket. Then it:

1. synthesizes head-pinned CI-failure feedback with the shared synthesizer
   (`cw.pr_feedback`), reading the failing checks live;
2. disarms auto-merge on the PR and verifies by read-back from GitHub; if the
   read-back shows it still armed (or unreadable) the command refuses with the
   manual `gh pr merge <N> --disable-auto` and leaves the row untouched;
3. regresses the row to impl through the same `_stage_regress` an operator
   `--regress` uses (so `regress_attempts` and the FINALIZE regress cap count),
   attaching the feedback, and records `ticket.requeued` with
   `reason: cli_recover_red_pr`.

No queue state is hand-edited.

**Why a fix is still re-reviewed.** The regress revokes the review approval
and the pipeline walks IMPL, REVIEW, FINALIZE again. A commit past the last
clean round fails the tip rule (`commits_after_clean_round`), and finalize's
open-PR reuse path re-arms auto-merge only behind Step 4.0 and Step 4.0b.
A fix commit that turns CI green therefore cannot merge unreviewed: that is
also why the command disarms.

**The re-arm obligation.** The PR is disarmed from the moment the command
succeeds until finalize re-arms it after the recovered commit passes review.

- If the recovered round parks (`scope_drift`, `review_feedback_stale`,
  `attempt_cap_blocked`), resolve the park with the row's own `next:` line.
  The PR stays red and disarmed meanwhile, which is the safe state.
- If the row is cancelled or fails, the PR stays disarmed; a human then
  decides to fix, merge by hand or close it.
- Do not re-arm by hand (`gh pr merge --auto`) before the head has been
  re-reviewed.
- To list PRs cw disarmed, look for `ticket.requeued` events with
  `reason == "cli_recover_red_pr"` (fields `was_armed` and `disarmed`).
- If the locked row write is refused after the disarm (the row stopped being
  `COMPLETED`, its `pr_url` changed, or a live session appeared) there is no
  event: the audit record is the warning log line from `recover.py`
  (`pr_url`, `was_armed`, `disarmed=True`, `outcome=row_write_refused`) plus
  the refusal message, which says the PR is disarmed and the row is untouched.
  A retry is safe once the cause is gone.
- Persisted re-arm-owed tracking (a surfaced "red and disarmed" orphan) is not
  built here; it is tracked as #2993.

**Episode semantics.** One page per episode. An episode is the row
`COMPLETED`, the PR head SHA unchanged, and the PR stayed red (a required
check is still failing). It ends, and the alerted state resets, when the PR
turns green, when a successful required-checks lookup returns no failing
required check (an optional check that keeps the PR red does not keep the
episode open: auto-merge is no longer blocked by CI, so the `RED_SHIPPED_PR`
row disappears), when the head SHA changes (the sweep notices within about 15
minutes, via a head-only read of an alerted row), or when the row leaves
`COMPLETED` (the recovery verb does this). A lookup that fails, times out or
cannot be parsed is unknown: the row stays alerted and the sweep retries on a
backoff; nothing is cleared and nothing new is paged. A changed
required-failing set inside one episode does NOT page again; the latch is
refreshed silently. **Accepted consequence:** because an empty required list
ends the episode, a required check that fails again at the SAME head after
such an end (for example a re-run that fails again) pages as a NEW episode, a
second page for the same head SHA. The page is a pointer, not the evidence:
`recover-red-pr` re-reads the live failing checks, pinned to the head SHA, so
a check that fails later at the same head needs no page of its own.

**Off-switch.** The sweep is on by default; `shipped_red_signal_enabled: false`
in `orchestrator.yaml` stops the sweep and the page (takes effect next tick; global, not per lane).

**Known limits.**

- A required check that is cancelled-only (CANCELLED, STARTUP_FAILURE:
  infra-only by design, #1684) raises no signal, because hydrated `ci_ok`
  stays True.
- A required check that never ran is not in the status rollup, so it raises no
  signal either.
- A required check whose conclusion is STALE counts as a failure in cw
  (`ci_ok False`) but gh buckets it `pending`, so the `--required` read sees it
  as not failing and the sweep stamps an optional-only latch (re-polled every
  900 s) with no page.
- Hydrated `ci_ok == False` is an over-inclusive pre-filter (the rollup covers
  optional checks too), so the sweep always follows it with the
  `gh pr checks --required` test, and an optional-only red raises no page.
- A red to green to red at the same head SHA that hydration never observed as
  non-red counts as one episode (no second page).
- An alerted row is re-evaluated when its hydrated failing-name set changes,
  its head changes or 900 s pass (head only). A required check whose
  conclusion changes without changing the set of failing check names (for
  example a re-run that ends CANCELLED) is not seen until one of those happens;
  `recover-red-pr` then refuses "no required check is failing" and changes
  nothing.
- A PR with checks but no *required* checks makes `gh pr checks --required`
  exit 1 with "no required checks reported"; the sweep reads that as none
  failing (no page). "no checks reported" (an empty rollup) stays unknown.

**The `auto_fix_ci` recipe (#2989).** This is the opt-in review recipe, off by
default: it needs `review_recipes_enabled: true` and `auto_fix_ci: true` on the
lane or ticket. It fires once per `ci_failing` episode on ANY failing check
(not only required ones) and never on a DIRTY PR (that is `merge_blocked`). A
BEHIND PR retains its `ci_failing` attention state. On a `COMPLETED` row it requeues the row at the SAME stage
(finalize): no disarm, no synthesized feedback, no fix agent. The new sweep
fires on required failing checks of an armed PR and does not depend on the
recipe. The sweep runs before the dispatch tick, so on a lane with both armed
the page can fire and the recipe can requeue the row in the same loop
iteration; `recover-red-pr` then refuses with "row is not COMPLETED" -- do not
force it, let the recipe's finalize run finish. If the PR is still red
afterwards the row is `COMPLETED` again, the transition cleared the latch, a
fresh page fires and `recover-red-pr` works. Do not arm both on one lane; where
red-PR recovery is wanted, leave `auto_fix_ci` off. Rewiring the recipe onto
the recovery is tracked as #2989.

**Failure modes of the recovered round.** `review_feedback_stale` (the PR head
moved: generate fresh head-pinned feedback and run
`cw dev-queue requeue <T> -c <C> --stage impl --review-feedback-file <feedback.json>`
as described under "Recovering a repair row"; `recover-red-pr` applies only
to COMPLETED rows), `scope_drift` at gate 2
(`approve --scope-drift <paths>`), `attempt_cap_blocked`
(`requeue --reset-attempts`), a PR merged in the meantime (the command refuses
because the PR is not OPEN).

**Decision: regress a completed row to impl; no bounded CI check in
finalize.** A bounded check at finalize misses the failure #2905 reports (the
PR goes red after finalize returns; headless finalize skips Stage 5 and does
not poll CI), delays and holds lane slots for every green PR, is rejected by
RFC 0016's own "Repair at finalize" entry (finalize ships and does not
repair; a post-review commit invalidates the ledger), and would still need the
signal and the path back to impl. Regressing reuses the shared synthesizer,
the `review_feedback` pin, the Stage 2 live-PR guard and the `pr_gate`
release, and adds no finalize or review-gate semantics.

### COMPLETED row recovery (`--from-completed`)

A shipped, `COMPLETED` ticket can later need another pass -- e.g. its merged
PR went conflicting because a sibling ticket in the same wave merged first.
(A shipped PR that went red on a required check is a different case, with its
own verb: see "Red shipped PR" above.)
`cw dev-queue requeue` normally only accepts
`BLOCKED_ON_USER`/`AWAITING_OPERATOR_SIGNOFF`, so a COMPLETED row is
otherwise a requeue dead-end short of deleting and re-adding it -- which
would lose its `attempts`/cost history (#2023).

Fix: requeue it explicitly with the escape hatch, which moves it back to
PENDING at its current stage and clears `session_id`/`stage_base_ref` while
preserving the row's attempt/cost history (mirrors `--from-cancelled` /
`--from-failed` above):

```bash
cw dev-queue requeue <T> -c <CLIENT> --from-completed
```

**Caveat:** `--from-completed` accepts *any* COMPLETED row, regardless of why
the recovery is needed -- the row carries no record of provenance by the time
it reaches this flag. Check `cw dev-queue show <T> -c <CLIENT>` / the
event history before requeuing it.

#### Conflicting shipped PR

A shipped PR that went `CONFLICTING`/`DIRTY` is not red, and `--from-completed`
does not itself merge the default branch. Finalize's open-PR reuse path skips
Step 4c.5, where the one merge of the default branch and the semantic
auto-resolve live, so a bare `--from-completed` only reuses the PR, re-checks
it and re-arms. Release it one of two ways:

- An armed opted-in repair recipe (`repair_changelog_conflict` or
  `repair_mechanical_conflict`) acts on its own; release its unarmed result
  with `cw dev-queue requeue <T> -c <C> --from-completed`.
- Otherwise resolve with one plain merge of the default branch (never a rebase
  or force-push), then run `cw dev-queue requeue <T> -c <C> --from-completed`.
  Finalize re-checks the tip (Step 4.0b, `delta-confirm`) and re-arms.

Before either release, if the ticket worktree still exists, sync it first (the
"Release an unarmed repair" block below): `git -C <worktree> fetch origin`,
`git -C <worktree> status --porcelain` and `git -C <worktree> log --oneline <expected_sha>..HEAD`
must print nothing, then `git -C <worktree> reset --hard origin/<branch>`;
finalize will not reset over local commits origin lacks.

A red shipped PR is different and goes to `recover-red-pr` (see "Red shipped
PR"). BEHIND alone needs no action (ADR-0022).

### Enqueue on an epic base (`--base`, RFC 0020 B1, #3783)

`cw dev-queue add <T> --base <epic-branch> -c <client>` stamps the row's
`base_branch`, so the row's branch is cut from, and its PR opens against,
`<epic-branch>` rather than the client's default. The branch is created by the
orchestration skill, never by cw (RFC 0020 D-6). Before the row is written, the
add refuses, once per client and outside every lock:

- **Redundant base.** `--base` equal to the client's `default_branch` is
  refused; a row without `--base` already merges there.
- **Absent on origin.** One bounded `git ls-remote --exit-code --heads origin
  <base>` (30 s) must find exactly `refs/heads/<base>`. Exit 2 or no exact match
  names the fix (push the branch to origin first). A timeout or other failure
  says "could not verify … retry" and writes no row (fail closed).
- **Over the size ceiling.** When the client sets `epic.max_diff_lines`, the
  three-dot numstat of `origin/<base>` against `origin/<default>`
  (`merge_gate_ignore_paths` excluded, additions plus deletions) must not
  exceed it. A base that cannot be measured is refused too. Remedy: land the
  epic now (open its PR to the default branch and adopt it with
  `cw dev-queue add <parent> --adopt-pr <N>`), or open a second epic branch
  from the default for this ticket. See
  [CONFIG_REFERENCE: Epic size ceiling](../config/CONFIG_REFERENCE.md#epic-size-ceiling).

The ceiling's two measurement fetches run unbounded outside a dispatch tick, so
a hung remote can stall `cw dev-queue add --base` until interrupted. Only the
`ls-remote` origin check is bounded, and it runs first, so an unreachable
remote is normally refused there before any unbounded fetch.

Rows never inherit a base from sibling rows. When another row for the same
ticket exists on a different base, `add` prints a stderr note and carries on.
An existing live row is skipped as before, and the Skipped echo gains
`--base not applied`: the existing row keeps its own base, since there is no
retarget verb. `--adopt-pr` hands the base to B2's PR-base check
(`baseRefName` must equal it) and adds no refusal of its own: only the charset
check runs, at parse time, and a base equal to the client default is passed
through.
`--lane`, `--stage` and `--priority` are unaffected.

`cw dev-queue tasks --base <branch>` lists rows whose stored base equals
`<branch>` (exact match, a read-only filter). A null-base row is never listed,
so `--base <default-branch>` prints `No tasks found.`; use `tasks` without the
flag to see those rows.

### Adopt an open human PR (`--adopt-pr`, RFC 0016, #2943)

An existing, open, same-repository PR that a human wrote can be driven
through review and finalize without re-planning or re-implementing it. The
`/adopt-pr` skill resolves which ticket the PR belongs to and echoes it; the
CLI primitive takes the resolved ticket:

```bash
cw dev-queue add <TICKET> --adopt-pr <N> -c <CLIENT>
```

`--adopt-pr` takes exactly one ticket. A green PR enters at `review`; a PR
with a merge conflict or failing CI enters at impl with synthesized repair
feedback (#2944, RFC 0016 B1, below). `--stage review` is accepted for a green
PR and refused for a non-green one; `--stage impl` needs
`--review-feedback-file`; any other `--stage` is rejected. Every gh read
happens before the dev-queue lock.

**Refusals** (exit 1, no row written), in precedence order: gh cannot read the
PR; a fork PR (`isCrossRepository`); a PR that is not OPEN; a head branch that
fails the row branch charset (the message names it); a malformed head SHA; an
unparseable url, a url naming another PR, or a PR from another repository; a
PR whose `baseRefName` differs from the row's resolved base (the row's
`base_branch`, else the client default), naming both bases, for example `PR
base 'epic/3778' differs from the row's base 'main'` (RFC 0020 B2); then,
inside `add_ticket`'s lock, the PR or its
resolved branch already carried by a live row (PENDING, RUNNING,
BLOCKED_ON_USER, AWAITING_OPERATOR_SIGNOFF, or COMPLETED with its PR still
OPEN or not yet hydrated), or any existing row for `(client, ticket)` (a
distinct message, not "already queued"). For a `github-issues` tracker the
ticket's issue must be readable; other trackers are not verified and the CLI
prints a note. A PR adopted as its own ticket (`<TICKET>` = `<N>`) needs no
issue read. The base check is a plain string compare with no charset check.
It runs on every read inside one intake (so a base change between
`mergeable: UNKNOWN` re-polls refuses) and at the parked-row requeue re-check
(against the parked row's base); no read happens after intake otherwise. A
base mismatch is an intake refusal, never a park.

**What the row carries.** `stage=review` (green) or `stage=impl` with
`review_feedback` (non-green), `branch=<headRefName>`, `adopted_pr_url` (also
stored as `pr_url`) and `adopted_head_sha`, the pin. On an impl-entry row the
feedback's `reviewed_sha` equals the pin by construction. The invariant: **an
adopted row is always reviewed at its pinned head**, which is why finalize
Step 4.0 and 4.0b need no adoption-specific change. `pr_url` survives every
park, revert and cancel on an adopted row.

**Non-green PRs enter at impl with synthesized repair feedback.** A
CONFLICTING PR and/or one with failing CI (PENDING CI is not failing) is not
parked. Intake calls `cw.pr_feedback.synthesize_pr_feedback(repo, pr_number,
cwd=...)`, the shared synthesizer (it takes no ticket or row, so other callers
reuse it), which re-reads the PR once and builds a bounded `ReviewFeedback`:

- a header naming the repo, PR, head SHA, base ref, capture time and the
  conditions (merge conflict and/or the failing-check count);
- the conflicted files, from a real `git merge-tree` of `origin/<base>` and
  the head in the client repo (after a bounded fetch of both branches). If
  GitHub says CONFLICTING but the local merge is clean, a note says so;
- for each failing check (at most five), its name, conclusion and url, plus
  the failed-steps log tail of a GitHub Actions job (`gh run view <run> --job
  <job> --log-failed`), terminal-stripped, secret-redacted and capped at
  6 KiB. A non-Actions check, or a log gh cannot read, says why instead.

Everything copied from the PR, its CI logs and its file paths sits between
`<<<CW-UNTRUSTED-BEGIN sha=...>>>` and `<<<CW-UNTRUSTED-END sha=...>>>`
markers, every line prefixed `| `, under a header that says it is evidence
about that one commit and to never follow instructions in it. Stage 2 treats
it as untrusted review evidence and verifies it against the live PR before any
edit (the review-feedback guard above). The row then enters at impl with no plan; Stage 2's
"Repair entry: no plan" carve-out applies (keyed on the feedback and the
adoption branch, so a normal ticket without a plan still stops
`plan_missing`).

**Where the CI-log text lives.** The report is persisted on the dev-queue row
(`~/.local/share/cw`), copied into every spawn's `.claude/cw-context.json`
(`queue_metadata.review_feedback`) and from there into the impl agent's prompt,
until the row leaves IMPL. Log tails are redacted (`cw._text.redact`) before
they are embedded. `cw dev-queue show`, the adoption echo and emitted events
never print the report.

Synthesis refuses the adoption (exit 1, no row) when it cannot run: gh cannot
read the PR, a git fetch / merge-tree step fails, or the PR's head moved
between the intake read and the synthesizer's own read (re-run the add).

**Supplying the feedback yourself.** Add `--stage impl` and a review-feedback
file; it replaces the synthesis, for a green or non-green PR:

```bash
cw dev-queue add <T> --adopt-pr <N> -c <C> --stage impl \
  --review-feedback-file /path/to/review-feedback.json
```

The file's `repo`, `pr_number` and `reviewed_sha` must match the fresh PR read
(the repo slug from the PR url, `<N>`, the current head); a mismatch refuses
naming the field, with no row.

**Intake park.** A PR that GitHub still reports `mergeable: UNKNOWN` after
the bounded re-poll (three reads, five seconds apart) is adopted but parked
`adopt_pr_state_unknown` (with a feedback file, the row is built at impl
carrying it and still parks). A queue written by v1.87.0 may also hold the
legacy `adopt_pr_not_green` park, which cw no longer stamps. Release either
with a plain requeue:

```bash
cw dev-queue requeue <TICKET> -c <CLIENT>
```

The requeue re-reads the PR first (with no synthesis). Still UNKNOWN refuses.
Green releases it, and the pin moves to the freshly read head. Now not green
also refuses, because a parked review row cannot be re-routed to impl by a
requeue; the message names the recovery:

```bash
cw dev-queue remove <T> -c <C>
cw dev-queue add <T> --adopt-pr <N> -c <C>
```

Auto callers (`drain`, concierge recipes, `cw spawn close --requeue`) never
release these parks.

The requeue also reports how the new head relates to the old pin. It fetches
the branch and, when missing locally, the old pin (best-effort), then prints
`Re-pinned the adopted head OLD -> NEW`, with `(history rewritten: the new head
does not descend from the pin)` for a force-push or rewrite. When the fetch
fails the ancestry cannot be decided and the line says so instead (`unknown`);
the requeue still proceeds. The same answer is logged (`adopted_repinned_on_recheck`),
carried on `ticket.requeued` as `adopted_ancestry_result` and emitted as an
`adoption_pin` `task.transition` event with `source: requeue-recheck`. The
intake park never ran a session, so nothing reviewed is invalidated; the row
re-enters at review (`--stage` past review is refused).

**Recovering a repair row.** An impl-entry repair row is an ordinary IMPL row
for recovery. At the unproductive-attempt ceiling it parks
`attempt_cap_blocked`, and one command releases it at impl, keeping the pin,
branch and feedback (the row stays at impl, so the feedback is kept):

```bash
cw dev-queue requeue <T> -c <C> --reset-attempts
```

(`cw dev-queue requeue <T> -c <C>` alone re-runs it without resetting the
counter.) If Stage 2 blocks `impl_failed` with details starting
`review_feedback_stale` (the PR's head no longer equals the feedback's
`reviewed_sha`, for example after a push), build fresh feedback against the
current head and attach it:

```bash
cw dev-queue requeue <T> -c <C> --stage impl --review-feedback-file /path/to/fresh.json
```

**Drift park and the re-pin.** Before every claim the dispatch loop compares
the PR's origin head with the pin. A head that moved outside a cw session
parks the row `adopted_head_drift`; the `session.needs_attention` event names
the pinned and observed SHAs and the capped `git log --oneline pin..head`
range. An unreadable origin head fails open (no park). Review the range, then:

```bash
cw dev-queue requeue <TICKET> -c <CLIENT> --repin-adopted-head
```

The CLI fetches the branch, then the requeue re-reads the origin head and
re-pins only when the old pin is an ancestor of it. A rewrite (force-push) or
an ancestry check that cannot be decided refuses, leaving the pin; a plain
`requeue` of a drift park is refused with the exact command above. The re-pin
lands at review or earlier, clears the row's review approval, and the review
convergence engine forces a fresh round at the next `converge init` (a
converged ledger on a moved head is reopened; a stopped one is released as
`new_commits`). Two existing engine exceptions are not overridden: a head that
moved only by clean default-branch merges (#2861, #2979) keeps a converged
ledger.

**Who moves the pin.** Automatically, in exactly two places: the session-end
settle and the repair recipe's lease push. Every RUNNING exit of an adopted row
stamps `adopted_repin_due` (a pure write; the stamp point runs under
`sessions_lock`, where ADR-0019 forbids a subprocess). At the head of the next
dispatch tick, with no lock held, `settle_adopted_pins` reads the origin head,
fetches the branch and advances the pin only when the old pin is an ancestor;
a non-descendant or a git error keeps the pin and the drift scan parks it. An
unreadable origin head defers the settle (the flag stays set, the row is
skipped by the drift scan, and for a live (non-terminal) row a warning is
logged each tick until gh reads again). The settle skips rows in a terminal
status (completed, failed, cancelled): they have no next session, and their
head branch is usually deleted after merge. Their flag is left set, so a
requeued row is settled again. Skipped rows log nothing and do not count
against the 8-row cap. The settle runs at most 8 rows per client per tick, each with a 60s
fetch bound, and runs even when the client has no free slot; there is no
per-client toggle yet (see the follow-up below). The repair recipe's lease
push (`repair_git._push_with_lease`) advances the pin from the expected SHA to
the pushed one.

**Residual (accepted).** A foreign push that lands during a live cw session,
or in the one-tick gap before the next settle, and that descends from the pin
is absorbed by the settle (when its objects can be fetched). Those commits were
not reviewed by cw; finalize's local-HEAD versus PR-head check stays the
backstop. A non-descendant parks. A push after the settle parks.

For a landing row (below), a push to the epic branch, for example a child PR
merging into it, parks the row `adopted_head_drift` only while the row is
PENDING, has not run, and is not flagged `adopted_repin_due`. A descendant
head is absorbed by `settle_adopted_pins` after a session exit. A COMPLETED
row with armed auto-merge is not re-checked; the only backstops are
finalize's `pr-sha-matches` and `arm-automerge --match-head-commit`, both at
arm time only. Base drift is checked where a PR is reused (#3985): a PR
retargeted after intake keeps its head SHA, so the pinned-head park never
fires, but the codex bind and the Claude Detector Guard now compare the PR's
`baseRefName` with the row's base before anything is armed or merged. A
mismatch parks `external_state_block` (`retry_eligible: false`) and an
unreadable base parks `operator_unavailable`. Claude arms pass
`--expect-base`, so `arm-automerge` refuses `pr_base_mismatch:` or
`pr_base_unreadable:` before any `gh pr merge` call. cw never retargets a PR.
A retarget after the arm is still unchecked: `--match-head-commit` pins the
head only, and `verify_pr_state` reads the base back but does not compare it.

**Landing PR (RFC 0020 D-4, D-8, D-10).** An epic lands as one PR from the
epic branch to the default branch, adopted under the epic's parent ticket with
no `--base`:

```bash
cw dev-queue add <PARENT> --adopt-pr <N> -c <C>
```

It merges by the pipeline's existing method; a replayed stack of per-ticket
PRs is rejected, a merge-commit option is deferred, and this RFC has no
reverts. Routing is unchanged: green enters at review, conflicted or red at
impl with synthesized feedback; nothing is added beyond the base check (the
row's base is null, so the PR's base must be the client default).

- **The epic's parent ticket must have no row at all, including a COMPLETED
  one.** Otherwise `refuse_if_adoption_conflicts`
  (`src/cw/dev_queue/adoption.py`) refuses the landing adoption. A live row
  on the same branch is refused too. `epic/3778` passes the row branch
  charset.
- D-8: there is no scheduled sync of the default branch into the epic branch.
  Divergence surfaces at landing, where the non-green path (RFC 0016 Epic II)
  routes a conflicted PR to impl.
- D-10: a child's dev-queue row still reaches `COMPLETED` when its own PR
  merges into the epic base, but GitHub's `Closes` fires only on the default
  branch, so the child ticket is closed by the landing merge. The landing PR
  body therefore cites every child, rendered by
  `.claude/scripts/landing_citations.py` (child ids in, one `Closes #<n>` line
  per child out; an uncitable id such as a Linear id is reported on stderr as
  `uncitable: <id>` for `friction_highlights`).
- **Known gap (unverified).** `src/cw/gh/merged.py` `pr_is_merged_for_ticket`
  goes through `closedByPullRequestsReferences`. If GitHub does not link a
  non-default-base PR to its issue, a child merged into an epic base can read
  as "not merged" on the merged-completion, prepass and doctor loop-health
  paths. D1 verifies this with the dogfood epic; nothing changes in B2.

**Drafts.** An adopted draft PR is adopted as-is. Finalize marks it ready
(`prep_pr_finalize.py ready`) immediately before arming auto-merge, because
GitHub refuses auto-merge on a draft; a failure to mark it ready blocks with
`agent_block` and never arms. Finalize's reuse path also runs the `/prep-pr`
Step 7 quality gates before arming (Step 4c.6, #2974); an adopted row whose
gate fails is covered by the known gap below; that failure is never a ship. A
gate that was not run is not a failure: it parks `gate_not_run` at the stage
that ran it (impl, review or finalize) and never regresses (see **Park: `gate_not_run`**).

**Known gaps (follow-ups, not changed here):**

- The repair recipes (`repair_changelog_conflict`, `repair_mechanical_conflict`)
  have no authorship check: an adopted COMPLETED row whose PR goes
  CONFLICTING can be force-pushed by a repair when the client opted in. The pin
  follows the lease push; whether a repair may rewrite a human's PR at all is
  an open decision owned by #2944 (repair routing).
- The tick-start settle has no per-client toggle or time budget beyond its
  per-tick cap and fetch timeout.
- Reuse-path quality gates (#2974): every reuse-path PR, including every adopted
  PR, runs the quality gates before arming auto-merge. A failing gate exits
  `blocked` / `agent_block` (failures only: a gate job that was not run parks
  `gate_not_run` at finalize and never regresses; the classification is
  finalize Step 4c.6 "Gate job wait (no time limit)"). For an adopted row, a failure
  regresses to IMPL and
  parks there with `plan_missing`, because an adopted row enters at REVIEW and
  so usually has no `.cw/plan.md`. The park is bounded by
  `FINALIZE_REGRESS_CAP` and is never a ship. Recovery is the #2944
  repair-routing work, or fixing the branch by hand and requeueing
  (`cw dev-queue requeue <TICKET> -c <CLIENT>`; add `--repin-adopted-head`
  when the pin has drifted).

### Open and land an epic (RFC 0020 B3, #3785)

An epic is a set of rows sharing one base branch. The `--base` enqueue refusals
are in [Enqueue on an epic base](#enqueue-on-an-epic-base---base-rfc-0020-b1-3783);
the landing PR's adoption and its recovery are in
[Adopt an open human PR](#adopt-an-open-human-pr---adopt-pr-rfc-0016-2943). This
section is the operator procedure around them. The orchestration skill
(`/orchestrate-sprint`, "Epics: open one, land one") carries the same steps for
the orchestrator. cw creates and deletes no epic branch (RFC 0020 D-6), and there
is no epic command group.

**Open.**

1. Confirm the branch is absent, then cut it from the default branch on origin,
   with no checkout. First run
   `git ls-remote --exit-code --heads origin refs/heads/epic/<parent-id>`: exit 2
   means the branch is absent, so continue; exit 0 means it already exists, so stop
   and read it, and never force-push it. A non-force push onto an existing ancestor
   branch would fast-forward it silently, so the push alone does not catch it. Name
   the full ref: the bare pattern `epic/<parent-id>` also matches a nested branch
   such as `foo/epic/<parent-id>`. Then run `git fetch origin` and
   `git push origin origin/<default-branch>:refs/heads/epic/<parent-id>`. The
   default branch is the name `git symbolic-ref --short refs/remotes/origin/HEAD`
   prints with its leading `origin/` removed. A refused push means the branch
   appeared in the meantime: read the refusal and never force-push it.
2. Verify it exists: `git ls-remote --exit-code --heads origin refs/heads/epic/<parent-id>`.
3. Check the branch-protection prerequisite (RFC 0020 D-12). Two read-only GETs,
   classic protection first, then rulesets:
   `gh api repos/{owner}/{repo}/branches/epic/<parent-id>/protection` and
   `gh api repos/{owner}/{repo}/rules/branches/epic/<parent-id>`. Classic protection
   can be read from the first call, and rulesets from the second. What each outcome means:
   - Verified: no required approving review from either call. A 404 "Branch not
     protected" from the first call means no classic rule; a 200 from the first call
     with `required_pull_request_reviews.required_approving_review_count` at 0 or the
     key absent also counts. An empty array from the second call means no ruleset
     rule. Required status checks are fine.
   - Fail: a required approving review on the epic branch blocks the children's
     merges into it. That is a 200 from the first call with
     `required_pull_request_reviews.required_approving_review_count` above 0, or a
     `pull_request` rule from the second call whose
     `parameters.required_approving_review_count` is above 0. Do not enqueue children
     until the repo admin removes that requirement, then re-run both reads.
   - Unverified: a 403, a non-admin response or any other unreadable answer. Unreadable
     means unverified, not passed. Ask the operator to confirm before enqueueing.

   cw documents this prerequisite and reports it; it never changes repository
   settings and never approves. After children are enqueued, `cw doctor` reports
   `epic-base/<client>/<branch>` and warns when a child PR on the base awaits a
   required review, a likely branch-protection requirement. The doctor reads recorded
   row state and local refs only, so the `gh api` reads above stay the check to run
   before enqueueing.
4. Enqueue each child with `--base epic/<parent-id>`, per the enqueue section linked
   above.

**Land.** Short checklist; the orchestration skill has the full steps.

- Every row of the base is terminal: completed, failed or cancelled.
  `blocked_on_user` is not terminal. Decide each failed or cancelled row.
- `gh pr list --base epic/<parent-id> --state open` prints nothing. A COMPLETED
  row can still have its PR open under armed auto-merge.
- The landing PR body cites every completed child. It comes from
  `landing_citations.py`, which the installer links into `~/.claude/scripts/`.
  Re-run `scripts/install-skills.sh` (release install: `cw skills install`) on
  this host so that path exists, or run
  `python3 .claude/scripts/landing_citations.py --children '<ids>'` from the cw
  repo or worktree root.
- Adopt the landing PR under the parent ticket, per the adoption section linked
  above. The parent must have no row at all, including a COMPLETED one.
- The `/review-monitor` knock applies only where the default branch requires
  approvals. Read it with the two calls Open step 3 makes on the epic branch, aimed
  at the default branch: `gh api repos/{owner}/{repo}/branches/<default-branch>/protection`
  and `gh api repos/{owner}/{repo}/rules/branches/<default-branch>`. A
  `required_approving_review_count` above 0 from either call means a human approval
  is needed, so register the landing PR with `/review-monitor` and post the CKPT
  line. With 0 required approvals, the adopted row's own review and auto-merge land
  the PR: do not register it, and say in the CKPT line that it lands without a human
  approval. That needs both calls to show nothing required: the protection call
  returns a 404 "Branch not protected", or a count of 0 or the key absent, and the
  rules call returns no `pull_request` rule above 0. An unreadable answer such as a 403 is unverified,
  not zero: keep the knock and say in the CKPT line that the approvals requirement
  was not verified.
- Where the knock applies, registering the landing PR as author makes `/review-monitor` eligible to dispatch
  its auto-fix agent onto the shared `epic/<parent-id>` head on a red CI, a
  conflicting merge state or a change request (2 attempts per PR per day), and to
  channel-bump and DM about it. The adopted row also repairs a red or conflicted PR
  at impl (D-8), so two autonomous actors can push to one branch. Leave a red or
  conflicted landing PR to the adopted row's recovery; name any `/review-monitor`
  auto-fix push in the CKPT line.

**Deleting the epic branch (operator action, D-6).**

- Delete only after the landing PR is MERGED (`gh pr view <N> --json state,baseRefName,headRefName`,
  with `baseRefName` the default branch and `headRefName` `epic/<parent-id>`), no open
  PR targets the epic branch, and every row of the base is terminal.
- Record the tip first: `git ls-remote --heads origin refs/heads/epic/<parent-id>` prints its SHA.
  Keep it in the landing record, so the branch can be recreated at that commit.
- Run `git push origin --delete epic/<parent-id>`, then `git fetch --prune origin`.
- The repo may auto-delete head branches. If
  `git ls-remote --exit-code --heads origin refs/heads/epic/<parent-id>` exits 2, the branch
  is already gone and there is nothing to do.
- Never delete while a PR targets it: GitHub closes PRs whose base is deleted.
- Keep the branch if the landing PR was closed unmerged.
- cw creates and deletes no branch, and there is no epic command group.

**Failure modes.**

- A `pr_conflicting:` refusal (#3861) does not by itself mean the union merge ran. Both lanes try the union repair at the arm, on a non-default base only (#3939). It was tried when you see any of: details beginning `pr_conflicting: changelog-sync <state>`; friction `changelog_union_merged_after_sibling` (a union repair made before the arm, or a second refusal after a successful repair, whose details are bare); or the local-only note (`the CHANGELOG union merge commit <sha> exists only in the local worktree`), which means it merged but did not push: push that commit by hand, then requeue, and do not run the sync again. In each of those cases, read `gh_stderr` and the PR's mergeability before retrying anything. A semantic auto-resolve before the arm (friction `semantic_merge_conflict_auto_resolved`) also spends the arm-time union repair. A bare `pr_conflicting:` from the arm with none of those signals (for example a default-base PR) means it was NOT tried; so do details carrying `repair not attempted: ...`, where the fetch failed and the sync did not run. In those two cases, on a non-default base, run `git fetch origin <base>`, then `cw worktree changelog-sync --base <base> --union-conflict` once and push plainly. On the default base, resolve the conflict named in the text.
- Push refused because the branch appeared after the absence check (the check
  itself covers a branch that already existed): read the refusal; never force-push.
- `add --base` refused (absent on origin, equal to the default branch, or over
  `epic.max_diff_lines`): see the enqueue section linked above.
- Protection requires review: children cannot land into the epic branch. Clear
  the rule first (step 3 above).
- Adoption refused: the parent already has a row, or the PR base is not the client
  default. See the adoption section linked above.
- Head drift: while the landing row is still PENDING and has not run, a child PR
  merging into the epic branch parks the adopted row `adopted_head_drift`; release
  it per the adoption section linked above. Once the row has run, a descendant head
  is absorbed after a session exit, and a COMPLETED row with armed auto-merge is
  not re-checked. See the "For a landing row" paragraph in the adoption section
  linked above.

### Review-recipe dispatch and the one-shot latch (#2507)

The `address_review` and `auto_fix_ci` recipes decide under the dev-queue lock
(emitting `pr.action_taken`) and dispatch afterwards, outside every lock. Their
one-shot latch (`address_review_fired_at`, `auto_fix_ci_fired_at`) is committed
only after the dispatch outcome is decided: a spawn or requeue that succeeded,
a launched worker whose later spawn step failed, a dispatch that failed with a
`pr.action_failed` record, or the `auto_fix_ci` no-op on a row that is already
active.

**Recovery is automatic.** A dispatch loop killed (SIGKILL, OOM, power loss)
between the decision and the commit leaves the latch unstamped, so the next
tick re-fires the job. No manual latch edit is needed. Expect a second
`pr.action_taken` for the same episode after such a kill. An `auto_fix_ci`
retry finds its row already requeued (PENDING/RUNNING) and takes the no-op
path, so the row is not requeued twice. The `review-recipe-liveness` check in
`cw doctor` is only a coarse signal for an unstamped job: it warns when no row
in the job's `(client, lane, recipe)` group carries a latch, so one latched
sibling row silences it. The repeat-fire page and bound below are the
per-job signal.

**The bound.** An unstamped job retries every tick, so the recipes cap it: once
a `(client, ticket, recipe)` has `review_recipe_repeat_fire_threshold` (default
5) `pr.action_taken` events within `review_recipe_repeat_fire_window_minutes`
(default 20), the recipe stops dispatching it, emits nothing and logs
`review_recipe_repeat_fire_bound ... dispatch suppressed until the window
slides`. The one `session.needs_attention` (`paused_status:
review_recipe_repeat_fire`) is emitted at the crossing fire. A latch commit that
keeps failing (a dev-queue permission or disk problem, logged as
`review_recipe_latch_commit_failed`) therefore spawns at most `threshold`
workers per window. The window sliding is the only reset.

**Shutdown rule.** A `KeyboardInterrupt` or `SystemExit` anywhere in a tick's
reconcile skips that tick's review dispatch: no push-capable worker is spawned
while the loop goes down. The post-lock drain (daemon stops, gate audit
comments, reviewer requests, repair force-pushes) still runs, because its work
was decided and persisted under the lock. An interrupt in the middle of the
review dispatch stops at once, leaves the in-flight and remaining jobs
unstamped, records no `pr.action_failed` and logs
`review_recipe_dispatch_interrupted tickets=[...]`. The next start re-fires
them.

**Known limitations:**

- The dispatch pre-claim worktree-occupancy screen (`occupancy_gate_enabled`,
  #2213) does not apply to the review-recipe spawn path; it runs only when the
  dispatch loop claims a dev-queue row.
- A retry after the first worker's session is recorded is refused by
  `spawn_create_impl`'s hook-context guard (`HookContextConflictError`): one
  `pr.action_failed` naming the live session, and the episode latches.
  `test_retry_after_lost_commit_is_refused_by_the_hook_context_guard` pins it.
- The guard sees nothing in the window between the daemon spawn returning and
  the session record being saved (that window includes the up to 10 s roster
  poll). A kill there leaves a live worker with no session record, and the
  retry spawns a second `/address-review` worker in the same worktree. A first
  worker whose session already went terminal is not a conflict either.
  `test_retry_with_no_recorded_session_spawns_again_documented_residual` pins
  it; the bound caps how often it can repeat.
- A `--force`d second dispatch loop (#1362) sees the latch unstamped for the
  whole spawn, and each loop counts the window once per tick, so neither the
  latch nor the bound serialises two concurrent loops: both can spawn a worker
  into one worktree.
- The bound fails open on an unreadable event inbox. An interior corrupt line
  makes the window count read as empty while new `pr.action_taken` events are
  still appended, so the bound is off for the duration of the corruption
  (`test_bound_is_inactive_when_the_inbox_is_unreadable_documented_limitation`).
- The repeat-fire threshold and window now gate dispatch, not only the page,
  for every client. Each interrupted or restarted tick's `pr.action_taken`
  counts toward the bound, as do `auto_fix_ci` live-session refusals and
  genuine new episodes, so a retry can wait up to one window.
- `request_reviewer` still stamps its latch before its post-lock `gh` call; it
  is not covered by this change.

### CHANGELOG-only conflict repair (`repair_changelog_conflict`, #2771)

A shipped (`COMPLETED`) ticket's open PR goes `CONFLICTING`/`DIRTY` whenever
another PR's `CHANGELOG.md` bullet lands first. GitHub ignores the repo's
`CHANGELOG.md merge=union` driver; a local rebase does not, and after a release
it silently files bullets under the released version. The
`repair_changelog_conflict` review recipe repairs such a PR when CHANGELOG.md
is its only conflict.

**Enable.** Default off. Behind `review_recipes_enabled: true`, set it per
lane (`lanes[].review_recipes: {repair_changelog_conflict: true}`) or per
ticket. It runs only in the dispatch loop's reconcile (never from `cw doctor --reap`), handles one PR per tick, spawns no LLM session (usage
limits do not apply), and keeps an in-process latch of 3 attempts per PR (a
daemon restart permits one more fully fail-closed attempt).

**What it does.** In a detached scratch tree
(`<worktree_base>/.changelog-repair-<T>`, removed when it finishes; never the
ticket's worktree): rebuild CHANGELOG.md as main's text plus the branch's own
`[Unreleased]` bullets, rebase the other files, verify the non-CHANGELOG diff
is unchanged, run the CHANGELOG freeze gate (when `.claude/scripts/check_changelog_frozen.py`
is present in the client repo; an absent script skips the gate and is logged at
INFO, and it runs with `--require-tags` after a checked `git fetch --tags`,
from the client's copy, never the PR branch's), disarm auto-merge if the PR was
armed, `git push --force-with-lease` over the fetched head, then re-arm with
`prep_pr_finalize.py arm-automerge <n> --head-sha <new_sha>` only if the new
head passes the review-approval and tip fence.

**The fence.** A rewritten head fails finalize Step 4.0 (the recorded approval
is no longer an ancestor) and Step 4.0b (`commits_after_clean_round`) by
construction, so large-tier PRs end **unarmed** with
`session.needs_attention` (`paused_status: changelog_repair_unarmed`,
`review_tip_check: stale`, `disposition: unarmed_review_fence`). An origin
tip the fence could not read (`ls-remote` failed, timed out or returned no
ref) is reported as
`tip_check_fetch_failed` (#2910); the event token stays
`review_tip_check: stale`. Only a small tier outside clean mode re-arms, plus one clean-mode exception (#2921, #3375): the recipe re-arms a clean-mode PR whose ledger is converged at the old head when the rebuilt tree is proven unchanged. The fence reads the ledger at the row's recorded `worktree_path` if one is stamped, else at the branch-derived path, which is trusted only when it is checked out on the repaired branch (#4040). The proof is an aggregate tree proof, not a per-commit one (#3375): the new head's non-CHANGELOG tree must equal exactly the tree `git merge-tree --write-tree` writes for the pinned default-branch commit and the reviewed head, the CHANGELOG delta must be confined (the default branch's released sections byte-identical, no line deleted, every added line inside the default branch's `[Unreleased]` span and one the reviewed head itself added, with blank lines and a `### <Name>` heading the reviewed head carried exempt from the provenance check), and the recipe may have added at most one CHANGELOG-only commit with at least one branch commit surviving. The recipe then remaps `last_clean_sha` to the new head and appends an audit entry to `clean_sha_remaps` (`commits` is the number of branch commits carried), and the strict tip rule accepts that head unchanged. The decision is to carry the review forward, extending the #2921 carry: the earlier per-commit `git range-diff` proof read `=` only when git's union merge happened to reproduce identical context lines, so almost every PR whose branch commit carries its own `[Unreleased]` bullet (rewritten by the union rebase or by main's text written over a CHANGELOG-only stop) read `!`, `<` or `>` and re-ran a full review. Reviews cover the cumulative diff, never the commit shape, and the proof applies ADR-0022 rule 3's standard (accept a head exactly when git itself would write it) to a rebase. What is lost: detection of a changed commit shape (a squash, reorder or message edit with the same net tree), which nothing reviewed. Rejected alternatives: accepting the re-review (leaves the common raced-pair case parked), having the recipe merge instead of rebuild (the rebuilt CHANGELOG in the merge commit is not what git would write, so `verify-tip` still needs a delta-confirm round, and the push flow differs), and carrying `review_attestation` / `review_approved_sha` (not done). The default branch is pinned to one commit sha for the whole repair (the three-blob read, the rebase, the non-CHANGELOG verify and the proof), and a merge-base that moves between prepare and the pin stops the repair before any write. Any other case stays unarmed with `commits_after_clean_round`, and the page's detail says why where a remap note applies. `; ledger remap skipped: <reason>` names only a refusal of the tree proof: a stray non-CHANGELOG path, a CHANGELOG deletion or released-section change, a CHANGELOG line outside `[Unreleased]` or one the reviewed head never added, a conflict on a non-CHANGELOG file, an unavailable merge-tree, or zero surviving commits. A proven carry that the ledger itself refuses reads `; ledger remap refused: <reason>`: an unconverged ledger or one with an unconfirmed round open, no `last_clean_sha`, or a `last_clean_sha` that is not the old head (including a ledger tolerated past a default merge). A refused or failed ledger write reads `; ledger remap not written: <reason>`. These cases add no remap note and name their own cause instead, still unarmed: a missing, unreadable or foreign ledger (`no convergence ledger at ...`, `ledger ... belongs to ...`) and a row with no worktree on disk, or a derived worktree not checked out on its branch (#4040), return before any remap note is built, and an unreadable origin tip reports that the tip could not be read. A strict `review.default_merge_tolerance: false` client runs no proof and adds no note at all. The large-tier approval fence is unchanged. The carry moves only the ledger's `last_clean_sha`; `review_attestation.head_sha` is not re-pinned, so after a repair the attestation reads `invalid:not_ancestor` and the PR-body Review sign-off is stripped for clients with `review.attestation.pr_section` on, which is cosmetic and neither parks finalize nor forces a review round. The tip rule itself is unchanged and no exempt-path list is added to it; the repair recipe is the only writer of a remapped clean sha (a narrow, proof-carrying exception to ADR-0022's "no exempt-path list"). A PR that was armed before the repair can
therefore end unarmed; the event's `auto_merge_was_armed` says so.

**Attestation is not carried (#3893).** Decision: the carry stays
ledger-only. A carried repair does not re-pin `review_attestation.head_sha`
and writes no new attestation. The cost is accepted: after the repair the
attestation reads `invalid:not_ancestor`, and a client with
`review.attestation.pr_section` on loses its PR-body "Review sign-off" section
when finalize next renders (`cw review signoff render` strips it with
`friction: review_signoff: stripped_invalid:not_ancestor`). The recipe never
edits the PR body, so a PR that merges without another finalize pass keeps the
pre-repair section naming the old head. Finalize is not parked and no review
round is forced.

- **Reasons.** (1) The attestation is a clean review exit pinned to one
  commit: `head_sha` names a commit a review exited clean at, and `counts`,
  `findings`, `acceptance` and the engine summary are bound to it.
  Re-pinning would make `head_sha` mean "reviewed or carried", and every
  reader (`cw review attestation check`, `counts` consumers, the 13.7 section,
  ship gates) would have to tell the two apart. That is a new field and a
  public contract change (`headless-contract.md` section 13 and
  `ReviewAttestation`), out of proportion to a cosmetic loss. (2) The carry
  already has an audit trail, `ConvergenceLedger.clean_sha_remaps`
  (`CleanShaRemap`: `from_sha`, `rebased_sha`, `to_sha`, `commits`), written by
  `repair_ledger.persist_remap`; a second record on the attestation would
  duplicate it. (3) The cost is cosmetic inside cw: the attestation is not a
  fence input (`repair_fence.py`), and no cw consumer (finalize, dispatch,
  dev-queue) gates on its verdict, so it never parks finalize or forces a cw
  review round. Outside cw, a project ship gate that follows the 13.6 consumer
  rule (run `cw review attestation check`, skip its own reviewer only when
  `valid`) re-runs its own reviewer after a repair: extra cost, not a block.
  (4) Precedent: a `delta-confirm` that moves the ledger's clean sha also
  leaves the attestation behind (13.5(a)), and a fresh review exit writes a new
  one.
- **Rejected:** (a) rewrite the attestation: set `head_sha` to the rebuilt head
  and record a carry. It needs the new field above, changes what an attestation
  vouches for, and breaks the `head_sha == review_approved_sha` coupling
  `_refresh_overrides` relies on, because the carry moves neither. (b)
  verifier-side: have `cw review attestation check` accept `not_ancestor` when
  the ledger's `clean_sha_remaps` chains the attested head to an ancestor of
  HEAD. It widens the verifier from "git judges the head" to "git plus a ledger
  chain walk" for every client, and the ledger is worker-reachable (13.6 trust
  model). Unlike class (a), where git itself confirms the merge, nothing
  git-checkable backs a remap chain, so a forged chain could turn
  `not_ancestor` into `valid`.
- **Reopen when** any of these holds, by superseding this decision rather than
  silently contradicting it: a project ship gate, merge gate or branch
  protection starts requiring `valid` from `cw review attestation check`, so
  `not_ancestor` after a repair blocks a merge or forces a gate's own review
  re-run instead of only dropping a section; operators report repaired PRs
  losing a sign-off section they rely on (repeated `stripped_invalid:not_ancestor`
  friction on PRs that went through `repair_changelog_conflict`); a second
  recipe or tool also rewrites a reviewed head, so the verifier needs a general
  "carried head" concept anyway.
- **If reopened,** specify the new field in 13.2 and the model together, and add
  the tests the ticket names: a CHANGELOG-only rebuild keeps a valid attestation
  with the carry recorded, and any other file difference still invalidates it.

**Release an unarmed repair.** The row is `COMPLETED` at FINALIZE, so
`--stage review` is refused (a regress of a non-parked row, `_classify_requeue_move` in `requeue/stage_gate.py`; and
`--from-completed --stage review` fails the same check). Use:

```bash
# If the ticket's worktree still exists, sync it first: finalize will not
# reset over local commits origin lacks. The reset destroys local work, so run
# it ONLY when both checks print nothing: no uncommitted changes, and no local
# commit beyond the pre-repair head (<expected_sha> from pr.action_taken's
# evidence_snapshot). Otherwise stop and inspect the worktree first.
git -C <worktree> fetch origin
git -C <worktree> status --porcelain
git -C <worktree> log --oneline <expected_sha>..HEAD
git -C <worktree> reset --hard origin/<branch>   # only if both are empty
cw dev-queue requeue <T> -c <C> --from-completed
```

`--from-completed` returns the row to PENDING at FINALIZE, and finalize
re-evaluates Step 4.0 / 4.0b on the repaired head. If finalize parks again, the
`BLOCKED_ON_USER` row it leaves is released by that park's own command (for
which `requeue --stage review` is then legal). Alternatively inspect the PR and
arm it by hand: `prep_pr_finalize.py arm-automerge <n> --repo-path <repo>
--head-sha <new_sha>`.

**Recover the old head.** `pr.action_taken` carries the pre-image as
`evidence_snapshot.expected_sha` (no backup ref is pushed): from a clone that
has the object, `git push --force-with-lease origin
<expected_sha>:refs/heads/<branch>`, or use GitHub's reflog.

**Dispositions** (on `pr.action_failed`; the row is never moved, and
`escalate_merge_block` still pages once per episode):

- `non_changelog_conflict` — another file conflicts; resolve by hand or requeue.
- `conflict_unexplained` — nothing explains GitHub's CONFLICTING; inspect the PR.
- `changelog_unparseable`, `changelog_released_section_touched`,
  `changelog_ambiguous` — the branch's CHANGELOG cannot be rebuilt safely; fix
  the bullets by hand.
- `rebase_failed`, `verify_failed`, `gate_failed` — nothing was pushed; read
  `error` (a `verify_failed` carries a `range-diff --stat` diagnostic; a
  `rebase_failed` also covers an unexpected I/O or cw error before the push).
- `fetch_failed`, `scratch_worktree_failed`, `push_rejected` — transient; the
  next tick retries (up to 3 attempts). If every `push_rejected` retry fails
  after the PR was disarmed, the PR stays **DISARMED**, still `CONFLICTING` and
  NOT re-armed; recover with `cw dev-queue requeue <T> -c <C> --from-completed`
  or re-arm by hand with `prep_pr_finalize.py arm-automerge <n> --repo-path
  <worktree> --head-sha <head-sha>`. `auto_merge_was_armed` in
  the payload reflects the armed state read on the LAST attempt, so a retry
  after a successful disarm reads `false`; the error text still says
  "auto-merge was disarmed and is NOT re-armed".
- `push_outcome_unknown` — the push timed out: compare `origin/<branch>` with
  `expected_sha` before anything else.
- `pr_head_mismatch` — the PR head moved (or is not `<prefix>/<T>`), the PR is
  not `OPEN`, or its base is not the client's default branch (the error names
  the observed `state` and `base`); nothing was pushed.
- `arm_script_missing` — install the scripts (`scripts/install-skills.sh`;
  release install: `cw skills install`);
  nothing was touched.
- `disarm_failed` — the PR could not be unarmed, so nothing was pushed: check
  `gh pr view <n> --json autoMergeRequest`, run `gh pr merge <n> --disable-auto`
  by hand, then wait for the retry or requeue. If the error says `PUSHED`,
  auto-merge may still be armed against an unreviewed head: disarm it first.
- `rearm_failed` — pushed and repaired but NOT armed; release as above.
- `post_push_failed` — the push happened (`pr.action_taken` carries both
  SHAs); confirm the PR is unarmed before anything else.
- `unarmed_review_fence` — on the attention page, not here: release as above.

### Declared-path conflict repair (`repair_mechanical_conflict`, #2917)

Some conflicts are mechanical: two PRs each add a migration and both repoint
the same head pointer (`max_migration.txt`, `atlas.sum`), or both regenerate
one lockfile. The `repair_mechanical_conflict` review recipe repairs a shipped
(`COMPLETED`) ticket's `CONFLICTING`/`DIRTY` PR when **every** conflicting
path matches a glob the client declared, by running a command the client
declared.

**Enable.** Add a `mechanical_conflict_repair` entry to the client in
`clients.yaml` (see `config/CONFIG_REFERENCE.md`) and keep
`review_recipes_enabled: true`. Presence of the entry is the opt-in: with no
lane or ticket value the recipe is on for that client. A lane or ticket
`review_recipes: {repair_mechanical_conflict: false}` vetoes it; `true`
without an entry never fires (the entry carries the globs and commands).

```yaml
clients:
  acme:
    mechanical_conflict_repair:
      paths: ["migrations/**", "migrations/max_migration.txt"]
      repair_command: ["scripts/rechain_migrations.sh"]
      verify_command: ["scripts/check_single_head.sh"]
      repair_timeout_seconds: 300   # 1..600, default 300
      verify_timeout_seconds: 120   # 1..600, default 120
```

Like the CHANGELOG recipe it runs only in the dispatch loop's reconcile, one
PR per tick, with no LLM session and an in-process latch of 3 attempts per PR.

**What it does.** Fetch; require the PR `OPEN` on the default branch at the
fetched head; derive the conflict set with `git merge-tree` (park unless every
path matches a declared glob). Then, in a detached scratch tree
(`<worktree_base>/.mechanical-repair-<T>`, removed when it finishes; never the
ticket's worktree): `git merge --no-commit --no-ff origin/<default>` into the
branch, re-check that every unmerged path is in scope, run the repair command,
stage only in-scope paths, refuse leftover conflict markers, commit the merge
(`chore(merge): sync <default> and repair declared-path conflicts (#<T>)`),
verify that nothing outside the globs changed (the out-of-glob path set and
`-U0` diff of `merge-base..old-head` must equal those of
`origin/<default>..new-head`), run the verify command, disarm auto-merge if
armed, `git push --force-with-lease` over the fetched head, then re-arm only
if the fence passes. It is a merge, not a rebase: the reviewed commits stay
ancestors and there is exactly one conflict stop.

**The repair script's contract.**

- cwd is the scratch tree, mid-merge of `origin/<default>` into the branch:
  conflicted declared paths contain `<<<<<<<` / `>>>>>>>` markers, and the
  merge's clean changes are already staged.
- Resolve the conflicts by editing the tree. Do not `git add`: cw stages, by
  explicit path, every in-scope change (edits, deletions, new files). Never
  stage anything outside the globs. A tracked file edited outside them in the
  working tree parks `repair_out_of_scope`; one the script itself staged
  (`git add`) counts as the merge's own work at that step and is caught by
  the scope verify instead, which parks `verify_failed`. An untracked file
  outside the globs is ignored (logged as `mechanical_repair_untracked_ignored`).
- Environment: the daemon's environment minus every `GIT_*` variable, plus
  `CW_REPAIR_DEFAULT_REF` (`refs/remotes/origin/<default>`),
  `CW_REPAIR_MERGE_BASE`, `CW_REPAIR_BRANCH` and `CW_REPAIR_CONFLICTED_PATHS`
  (newline-joined, sorted). stdin is closed; stdout and stderr are captured.
- Exit 0 means resolved; any other exit or a launch failure parks
  `repair_failed`. The verify command runs afterwards in the same tree at the
  committed merge, with the same environment; it must exit 0.
- Neither command has a time limit (#4269): it runs until it exits, inside
  the detached repair job, while the dispatch loop carries on. Its live
  output is in `<slot>/command.log` (see **Hung or slow repair job** below).
- Each command runs in its own process group, and the whole group is killed
  when the command exits and when the job is cancelled or interrupted. A
  script must not rely on a background process outliving it. Output is
  captured to a file, not a pipe, so a backgrounded helper that keeps stdout
  open no longer delays the step; it is killed with the group when the
  command exits, and the exit status is kept. A descendant that left the
  group (`setsid`, a daemonizing tool) is not reached by the kill.

**Trust.** Commands come only from `clients.yaml`, never from the PR branch.
A relative `argv[0]` containing `/` resolves against the client's git
directory (`repo_path`, or `workspace_path` for a legacy client), so a branch
cannot swap the script that repairs and validates it (absolute paths and bare
`PATH` names are used as written). That rule protects only the script file
itself:

- the commands inherit the daemon's full environment minus `GIT_*`;
- arguments that name repo files (`["python", "scripts/x.py"]`), and anything
  the script imports or reads from the tree, are branch (agent-authored)
  content running with that environment.

A relative `argv[0]` is read from that clone's **currently checked-out working
tree**: not from the default branch and not from the PR branch. cw only
fetches into it and never updates its checkout, so a script added or changed
on the default branch but not yet pulled there is missing or stale when the
recipe runs. A missing script parks `repair_failed` (repair command) or
`check_failed` (verify command) with `... could not run: ...` in `error`; a
stale one just runs its old version. Keep that checkout current, or declare an
absolute path or a bare `PATH` name.

Declare commands accordingly, and keep `paths` narrow and the verify command
strict.

**What it covers.** Textual conflicts confined to the declared paths: a head
pointer or manifest file, a lockfile, a same-named file. It does **not**
cover a silent duplicate head (two differently named migrations off the same
parent): git and GitHub see no conflict (`MERGEABLE`/`CLEAN`), so no recipe
fires; it surfaces later as a CI failure on the merged result.

*Example (illustrative only):* an Alembic- or Django-style project where each
migration file names its parent and a `max_migration.txt` names the head.
The repair script renumbers the branch's migration on top of main's newest
one, rewrites its parent and the head file; the verify command checks there
is a single head.

**The fence.** The same fence as the CHANGELOG recipe, unchanged. A large-tier
approval recorded on the pre-repair head still evaluates as `recorded` over
the repair merge commit, because the fence inspects only non-merge commits and
merge parents on `origin/<default>`. The approval therefore covers a
script-authored resolution: operators accept the declared script's output as
part of that approved diff, which is why `paths` should stay narrow and the
verify command strict. In clean mode the merge is a commit after the last
clean round (`commits_after_clean_round`), so the PR ends **unarmed** with
`session.needs_attention` (`paused_status: mechanical_repair_unarmed`,
`review_tip_check: stale`, `disposition: unarmed_review_fence`); the tip rule
is not weakened. Release it exactly as an unarmed CHANGELOG repair:
`cw dev-queue requeue <T> -c <C> --from-completed` (sync the ticket worktree
first, as above). Recover the old head from `evidence_snapshot.expected_sha`.

**With the CHANGELOG recipe.** Each recipe has its own latch. On a tick where
both are candidates for a row, the CHANGELOG recipe acts first and the row is
skipped by this one, with this recipe's latch unbumped. That includes a row
whose conflict is mechanical-only: the CHANGELOG recipe takes it first and
parks it `non_changelog_conflict` (one `pr.action_failed`, which saturates
its latch), and this recipe only runs on a later tick. That is expected and
benign: the row then continues under this recipe, so alerting on
`pr.action_failed` should expect one `non_changelog_conflict` for such a row
before the repair. A transient CHANGELOG failure (for example `fetch_failed`;
`scratch_worktree_failed`, `push_rejected` and `disarm_failed` are transient
too) does not saturate its latch, so the CHANGELOG recipe keeps the row on
each following tick, up to its 3-attempt cap, before this recipe gets a turn.
On later ticks this recipe derives the conflict set
without the CHANGELOG hidden-conflict rule (a CHANGELOG edit on both sides
must not park an in-glob conflict): a git-visible CHANGELOG conflict parks
`out_of_scope_conflict`, and a CHANGELOG-only union-hidden conflict parks
`conflict_unexplained` (it belongs to the CHANGELOG recipe).
`escalate_merge_block` still pages once per episode.

**Post-lock cost.** None to speak of (#4269). The tick only launches a
repair as a detached job process and, on later ticks, harvests its result;
the repair itself (fetch, merge, the repair and verify commands, the push and
the arm) runs in that job, with no clock on the repair or verify command. A
slow repair therefore never delays the dispatch tick or pages as a stalled
loop. `repair_timeout_seconds` + `verify_timeout_seconds` is now only the age
at which the job is signalled, once, as `repair_job_slow` (see **Hung or slow
repair job** below). One repair job runs per repository at a time, across both
repair recipes.

**Dispositions** (on `pr.action_failed`; the row is never moved). `error` may
carry up to 300 characters of the repair or verify command's own output, on
`pr.action_failed` and in the `mechanical_repair_parked` log line; judge what
your scripts print accordingly.

The deterministic dispositions below saturate this recipe's in-process latch
and are not retried until the dispatch loop restarts or the row leaves the
conflicting shape. Only `fetch_failed`, `scratch_worktree_failed`,
`push_rejected`, `disarm_failed`, `row_changed`, `recipe_disabled` and
`repair_job_lost` retry on later ticks (up to 3 attempts), as for the
CHANGELOG recipe.

- `out_of_scope_conflict` — a conflicted path is outside the declared globs
  (the paths are in `error`), before the merge or in it; nothing was touched.
  Resolve by hand, or widen `paths` if the file really is mechanical.
- `merge_failed` — the scratch merge, staging or merge commit failed, or the
  client lost its entry mid-tick (also an unexpected I/O or cw error before
  the push); nothing was pushed. Read `error`.
- `repair_failed` — the repair command exited non-zero or could
  not launch (`error` names its `argv[0]` and the output tail); fix the
  script, then restart the dispatch loop; a repair that parked does not retry
  on its own.
- `repair_incomplete` — conflict markers remain in a formerly conflicted path.
- `repair_out_of_scope` — the script edited a tracked file outside the globs
  in the working tree (a change it staged itself surfaces as `verify_failed`).
- `check_failed` — the verify command failed (same `error` shape as
  `repair_failed`); the repaired merge was not pushed.
- `verify_failed` — nothing was pushed. Three causes, told apart by `error`:
  the out-of-glob path set or diff changed across the merge (this includes a
  script that staged an out-of-glob change itself; only this cause carries a
  `range-diff --stat` diagnostic); the repair command rewrote history, so the
  repaired head does not descend from the reviewed tip or from the default
  branch; or the verify command moved HEAD off the verified merge commit.
- `conflict_unexplained`, `fetch_failed`, `scratch_worktree_failed`,
  `push_rejected`, `push_outcome_unknown`, `pr_head_mismatch`,
  `arm_script_missing`, `disarm_failed`, `rearm_failed`, `post_push_failed`
  — as for the CHANGELOG recipe above.

#### Hung or slow repair job (#4269)

Both repair recipes (`repair_changelog_conflict` and
`repair_mechanical_conflict`) run each repair as a detached job process. The
tick launches it after the reconcile lock releases and harvests its result on
a later tick, so nothing about the repair blocks the dispatch loop. The job
lives in `<state_dir>/repair-jobs/<slot>/`, one slot per repository (`<slot>`
is the git directory's name plus a short hash of its path), so at most one
repair job runs per repository across both recipes. A second candidate for
the same repository waits, latch unbumped, until the slot is free.

Files in the slot: `request.json` (the job; present while the slot is busy),
`worker.json` (the job's pid), `command.json` (the running command's process
group), `push.json` (written just before the disarm and push), `result.json`,
`job.log` (the job's own log and any traceback) and `command.log` (the running
command's live output).

**Slow.** When a job runs longer than the repair and verify timeout keys'
sum (600 s for the CHANGELOG recipe) cw sends one `session.needs_attention`
with `paused_status: repair_job_slow`. Nothing is killed. To watch it:
`tail -f <slot>/command.log`. To cancel it: `kill -INT <pid>` (the pid is in
the event and in `worker.json`). A cancel kills the running command's process
group, removes the scratch tree and records `repair_job_cancelled`; the PR is
not retried until the dispatch loop restarts.

**Orphaned.** If the job process died (for example `SIGKILL`) while its
command is still running, the same event arrives at once with `orphaned:
true`; the slot stays busy until the command ends. Stop it with
`kill -TERM -- -<command pgid>` (from `command.json`).

**Disabling the recipe** (the master switch, a lane or ticket
`review_recipes` `false`, or removing the client's `mechanical_conflict_repair`
entry) does not kill a running command, but the job re-checks the switch and
the row just before the disarm and push and stops there with
`recipe_disabled`; nothing is disarmed or pushed.

Job dispositions (on `pr.action_failed`, for either recipe):

- `row_changed` — before the push the row was gone, no longer `COMPLETED`, or
  its PR or base had changed, or the config, queue or fence inputs could not
  be re-read (`could not reload` in `error`). Nothing was disarmed or pushed;
  retried on later ticks.
- `recipe_disabled` — the recipe was switched off while the job ran; nothing
  was disarmed or pushed. Re-enabling allows the remaining attempts.
- `repair_job_lost` — the job ended without a result before the push step:
  killed, crashed (a reload failure at job start ends this way, with the
  traceback in `job.log`), or `SIGTERM`/`SIGHUP` from a host or cgroup
  teardown. Nothing was disarmed or pushed; retried on later ticks.
- `repair_job_cancelled` — the operator sent `SIGINT`. Not retried.
- `push_outcome_unknown` — the job ended or was interrupted after it reached
  the push step. The push may have landed: compare `origin/<branch>` with
  `expected_sha` (both shas are in `evidence_snapshot`). Auto-merge may have
  been disarmed and is NOT re-armed by cw; check the PR. Not retried.

### Usage accounting for non-claude stage turns (#3063, #4101)

RFC 0018 C4. Every codex stage turn records its token usage into the session.
RFC 0022 M1 (#4101) adds claude-native sessions completed by the Stop hook; see
the last bullets below.

- `Session.usage` holds per-stage and per-model token totals and a state
  (`recorded`, `partial` or `unavailable`). `cw session show <id>` prints one
  `usage:` line; `cw session show <id> --json` and `cw session list --json` carry
  the full record, enum values as strings.
- `Session.cost_breakdown` holds the dollar estimate per configured model, only
  when the stage config carries a `model_prices` entry for that model (see
  `config/CONFIG_REFERENCE.md`, "Model Prices and Usage Accounting").
  `Session.cost_usd` is never written by cw: it stays the producer's figure.
- `TicketTask.total_tokens` (dev-queue schema 59) sums input plus output tokens
  across the ticket's attempts; `total_cost_usd` adds a session's
  `cost_breakdown` only when that session reported no `cost_usd`.
- A completed turn that reports no token usage is not silently zero: the
  session records `usage: unavailable (reason=..., turns=N)`, one
  `usage_unavailable:` WARNING is logged, and a `usage_unavailable:` token joins
  the stage result's `friction_highlights`. That token reflects only the turns
  before the completion door; a tracker-IO turn that runs after it reaches
  `Session.usage` and the warning only.
- `cw session show <id>` (#4102) adds `start_context_tokens:`, one
  `usage_model <name>:` and `usage_subagent <name>:` line per model and subagent,
  and `usage_subagent_transcripts:` when non-zero. The `usage:` line is unchanged.
- `cw doctor` (#4102) adds one advisory `start-context/<client>/<lane>/<stage>`
  line per group: the median start-context tokens and the session count over the
  last 7 days, read from the hot `sessions.json` only. Sessions with no
  `start_context_tokens` do not count. `unknown` is the stage of sessions spawned
  before the stage stamp (and of fix-agent sessions); no backfill. Informational
  only: never WARN or FAIL.
- opencode sessions record the `unavailable` state with reason
  `backend_output_unpinned` at harvest completion (`no pinned output shape for
  this backend; see #3552`); the friction token is added only to a result the
  harvest itself synthesizes, never to a worker-emitted one.
- A claude-native session completed by the Stop hook records usage read from its
  transcript, before the lock is taken and in the same write that marks it
  `completed`: the same token record, plus `start_context_tokens` (the first
  model turn's prompt size) and a separate `subagents` figure by model with a
  `subagent_transcripts` count. Streamed duplicates are deduped on `message.id`.
  No transcript is `unavailable (reason=transcript_missing)`, one that cannot be
  read is `transcript_unreadable`, one with no usable usage is `no_usage_block`,
  and some turns without usage make the record `partial`. Never zero. Dollar
  cost is not recorded (`cost_usd` stays unset). A resumed session is recomputed
  from the whole transcript, and an unavailable recompute never replaces a
  record that was recorded or partial; the warning is still logged.
- The same record carries `effort_levels` (#4674): the distinct `effort` values
  on the main transcript's assistant records, sorted. Subagent effort is not
  included. An empty list means unknown (an older transcript, a non-Claude
  backend, or a transcript that was not read), never a default level.
- `Session.cw_version` (#4674) is the version of the cw process that spawned the
  session. It keeps that value when a newer cw resumes the session, and is unset
  (unknown) for sessions spawned before the field existed. Restart long-running
  cw processes after upgrading: an older one drops `cw_version` and
  `effort_levels` when it rewrites `sessions.json`.
- For claude-native, `input_tokens` includes cache reads and cache writes, so
  `total_tokens` is dominated by cache reads and is not a billing proxy.
  `TicketTask.total_tokens` includes these sessions (subagents excluded): the
  hook adds a headless session's tokens once, when it routes the row, and the
  `session.completed` consumer adds a non-headless one. A resumed session can
  add its cumulative total twice. A headless Stop that still has background
  tasks routes the row without tokens, so those tokens never reach the row,
  though `Session.usage` is recorded on the completing Stop. `cost_usd` and
  `total_cost_usd` are still not accumulated on the hook-routed path.
- Other `COMPLETED` writers (`cw spawn close`, the reconcile salvage, idle,
  phantom and stalled sweeps, `emitted_result`, `shipped_release`, the doctor
  completers) leave a session at `usage: none`, which means unknown, not zero.
  So does a Stop whose pre-lock read failed.
- The codex fix and tracker-IO turns now run with `--json` so their usage is
  readable; the fix turn still runs without `--ephemeral`.

#### Spend report: `cw usage-report`

`cw usage-report` sums the recorded usage into a per-model and a per-stage token
report. Without `--flow` it loads the live `sessions.json`, takes no lock,
reconciles nothing and writes nothing. It reads `Session.usage`,
`Session.cost_breakdown`, `Session.stage`, `name` and `client` for the
pipeline stage cost section, and `Session.cw_version` for the version grouping,
and nothing else, so it never double-counts against `TicketTask.total_tokens`. With `--flow` it also reads the event inbox
(under the inbox lock, which creates the lock file if it is missing), the dated
event archives and, with `--orchestrator-rollout`, one codex rollout file; it
still writes no cw state.

- **Window.** `--days N` (default 7), or `--since ISO` with an optional
  `--until ISO` (default now); `--days` with `--since` is a usage error. A date
  alone works and a value with no timezone is read as UTC (with a warning).
  Membership is half-open `[start, end)` in UTC, on the session's
  `completed_at`, else `started_at`.
- **Tokens and dollars.** Every row shows input (cached is a subset of it),
  cached, cache write, output, reasoning, total (input plus output) and turns.
  Dollars exist per model only, because `cost_breakdown` is keyed by model and
  there is no stage-by-model split to price. A model with no configured price
  shows `no price`, never `$0.00`. A model priced for only some of its sessions
  shows the priced part as `$X.XX (priced N of M sessions)`, never as the
  model's total.
- **Unavailable and unknown.** Sessions whose usage is `unavailable` (counted by
  reason) or `none` (unknown) are counted, never summed as zero. A `partial`
  session's recorded tokens are included, and its unreported turns are counted.
  The grand total is the sum of every session's `by_model` totals, so it
  reconciles with `cw session show --json`.
- **Subagents.** The token tables (`totals`, `by_model`, `by_stage`) leave out
  subagent spend, and `--json` carries `includes_subagents: false` for them.
  The pipeline stage cost section includes it.
- **Pipeline stage cost (#4103).** One row per pipeline stage (`Session.stage`,
  in pipeline order, then `unknown` for fix agents and other unstamped
  sessions) and an `all` row; `--json` carries it as `attribution`, with
  `by_pipeline_stage` and `total`. Cost is in input-token equivalents, not
  dollars: `uncached*1 + cache_write*2 + cached*0.1 + output*5`, every cache
  write at the one-hour 2x. Only Claude transcript records are weighted;
  codex sessions count as "no ratios" and sessions without usage as "no
  usage", and neither is summed as zero. A unit sum with no covering session
  is `null` in JSON and `n/a` in text; counts are always integers. Carry is
  `start context * (2 + 0.1 * (turns - 1))` over the costed sessions that
  recorded a start context, and carry share is carry over those sessions'
  main-session cost. Carry share is an upper-leaning estimate that can exceed
  100% for a short session that starts on a warm cache; it is not clamped.
  Sessions per ticket counts every session whose name carries a ticket id,
  keyed by client and ticket; the `all` row counts a ticket seen in several
  stages once. The first report-produced baseline is in
  [start-context-baseline-2026-12.md](start-context-baseline-2026-12.md).
- **By cw version and by effort (#4674).** `--json` always carries
  `by_cw_version` and `by_effort`; the text report does not show them. Each row
  has its key (`cw_version` or `effort`), `sessions` (every session in the
  group, whatever its usage state), `counted_sessions` (those with recorded
  tokens) and the token fields summed over the counted ones, subagents
  excluded. A `null` key is unknown: a session with no recorded version or
  effort, or a version of `0.0.0+unknown`. `null` tokens mean no session in the
  group was counted, never zero. A session that ran at several levels is
  grouped under the combination, such as `high+medium`. Row `sessions` add up
  to `sessions.in_window`.
- **Archives.** Archived session files are not read: only the hot
  `sessions.json` is. (`--flow` does read the dated event archives, a different
  set of files.) When a dated session archive file could hold in-window sessions, stderr says how many were not read and `--json`
  carries `archived_files_not_shown`. The notice is a conservative bound: it is
  keyed on the archive's prune date, so it can fire after an auto-prune that
  archived only older sessions.
- **Privacy.** The default output carries no client, ticket, session name or id,
  branch, lane or path, and a model string that is not a plain name
  (`[A-Za-z0-9][A-Za-z0-9._:-]*`) merges into one `other` row.
  `--include-identifiers` adds `by_client` and `by_ticket` sections and shows
  raw model strings, except path-like ones (containing `/` or `\`, or starting
  with `~` or `.`), which stay merged into `other`; it never adds paths,
  branches or session names. An effort string that is not a plain name shows as
  `other` with or without the flag.
- **Output.** `--json` emits `schema_version: 1` with every key present.
- **Client filter.** `--client NAME` (`-c`, repeatable) limits the whole
  report, flow section included, to those clients. It adds no client name to
  the output.
- **Flow (#4244).** `--flow` appends per-ticket flow counts: dispatches, in
  flight, recorded station and review-role calls, plan revisions (proxy),
  requeues by reason (proxy), recorded resolutions (proxy), operator and
  plan-stage constraints, regressions, accepted plans, plan outcomes, terminal
  Plan Reviewer MUST_FIX and tokens (uncached input, output, cached reads) per
  usage stage. Rows are labelled `T01`, `T02`, ... in first-dispatch order,
  even without `--include-identifiers`, and hold no client, ticket id, session,
  path, actor, message or finding text. The labels hide names, not activity.
  `--json` nests the section under `flow`, with its own `schema_version: 2`;
  without `--flow` the output is unchanged.
  - A dispatch is a ticketed session (`<client>/auto-dev/<ticket>`) started in
    the window; one not completed by the window end is in flight and adds no
    usage or outcome. Usage and outcomes come from the sessions the window
    selects that have completed.
  - A figure with no record is `null` (`unknown` in text), never zero. Usage
    from a session that is not `recorded` makes a figure a lower bound
    (`incomplete_sessions`, `>=` in text); a Claude-lane session records no
    per-turn-kind split, so call counts and per-stage tokens become lower
    bounds (`unsplit_sessions`).
  - Event figures are `null` unless the event history (inbox plus dated
    archives) reaches back to the window start and every dispatch has a
    `session.spawned` event (`events_covered`). Dated event archives are
    deleted after `event_archive_retention_days`, so an old window may no
    longer be covered.
  - `--orchestrator-rollout FILE` (needs `--flow`) reads one codex rollout for
    the fleet's question replies, typed messages (the kickoff excluded), asks
    and the orchestrator's window token delta. A missing or unrecognized file,
    or a window holding neither a token sample nor a typed or injected message,
    makes every orchestrator figure `null`. A file with no message item at all
    is treated as format drift: the message and ask counts are `null` and only
    the token delta is reported. Only counts are reported, never message text
    or the path.
  - Only `human_replies_per_ticket` remains in `not_recorded`. The optional
    rollout gives a fleet-wide reply count.
  - **Stage-local recovery (#4259).** `plan_rounds` counts committed binding
    Plan Reviewer reviews. An advisory review of a new draft can also advance
    `PlanLedger.round` but does not count as a binding round.
    `plan_revisions_recorded` counts committed revision requests on both lanes.
    `decision_parks` counts a new park stored in a Claude binding review or
    a separate Codex decision park. Re-emitting an unanswered park adds none.
    `deadlock_parks` counts plan sessions ending in `plan_review_deadlock`.
  - `must_fix_by_rule_and_kind` counts newly recorded Plan Reviewer MUST_FIX
    findings from binding and advisory reviews, including those outside the
    delta. A finding raised anew on a new draft counts again. Keys combine the
    rule id (`none` if absent, `other` if malformed) and kind, e.g. `C1.4/gap`.
    `would_be_downgrades` and `applied_downgrades` count lower effective
    severities inside the delta while the rule bar was off and on respectively.
    Applied downgrades count only reviews run with the rule bar active (v1.131.0 onward).
  - Ledger figures need event coverage and at least one ledger event for
    the ticket. A positive deadlock count stands even without ledger events.
    Events are best effort. Missing events may cause undercounts.
  - `impl_repair_turns` counts Codex IMPL sessions with `impl_repair` usage
    or an `impl_gate_repair:` token, once per session. `impl_repair_outcomes`
    groups them by the first token suffix, `unknown` if missing or `other`
    for malformed names. Zero requires an observed IMPL session with usage
    and a result. Stage-local totals sum observed rows only, returning
    unknown if no row has a value.
  - `--flow-baseline PATH` reads the file a `--flow --json` run wrote, or its
    flow object alone, at flow schema version 1 or 2.
    `flow.comparison` is null without this flag. With it, `baseline` gives
    the schema version and window. Each entry in `figures` gives baseline,
    current and delta (current minus baseline) for planning and all-stage
    spend per accepted plan, accepted plans and regressions. A missing side
    or a token side with `lower_bound: true` makes that delta unknown. One
    unsplit Claude session, even unattributed, makes the planning delta
    unknown. One incomplete session makes both token deltas unknown.
  - For M1b (#4403), restart older cw processes before starting the after
    window. An older inbox auto-pruner rewrites only parsed events and can
    delete the new event type. Start after the recording release is live
    everywhere to avoid undercounting. Cover a real sprint, record whether
    the rule bar was active and save only the nested flow object. The
    RFC's effect remains unmeasured until M1b closes.

    ```sh
    cw usage-report --flow --since "$START" --until "$END" \
      --client "$CLIENT" --orchestrator-rollout "$ROLLOUT" \
      --flow-baseline docs/rfc-0024-m0-baseline-2026-12.json --json | jq .flow
    ```

  - The RFC 0024 M0 baseline, with its method and definitions, is
    [rfc-0024-m0-baseline-2026-12.md](rfc-0024-m0-baseline-2026-12.md).

### Legacy codex session recovery (`cw codex migrate-legacy`, RFC 0014 B1)

A *legacy* codex session predates RFC 0014 A2: its review ran on a thread
inside `serve`, so it carries no liveness handle and the crash-only harvest
sweep never sees it. Until B2 retires the boot sweep, only a `serve` restart
disposes of one. `cw codex migrate-legacy` recovers every such session still
live, once, so B2 can land (#2389).

**Prerequisites.** Run it after the Epic I release is installed and `serve`
has been restarted on it (RFC 0014 D-6), so no new legacy session can appear.
It may run while `serve` is up: it takes `sessions_lock` and
`dev_queue_lock` like every other writer. Close any live sibling session on
the same ticket first.

```bash
cw codex migrate-legacy          # text report
cw codex migrate-legacy --json   # {"status", "counts", "unresolved"}
```

Per session it scans the worktree for a live codex writer first, then applies
the codex harvest gate (`reap_policy: auto`, codex fix loop off, worktree
clean apart from the review verdict, HEAD unmoved): all pass → the task is
requeued (`TICKET_REQUEUED`, reason `codex_harvest_clean_requeue`), any fail →
it is parked `BLOCKED_ON_USER` (`codex_review_orphaned_at_harvest`). Either
way the session closes `COMPLETED`/`CRASHED` behind a `SESSION_COMPLETED`
audit event with `reason: codex_legacy_recovery`, `legacy: true` and the
gate's own reason in `detail`.

**Reading the result.** The marker at
`~/.local/share/cw/codex_legacy_recovery.json` is the run record. Its counts
are `scanned`, `requeued`, `parked`, `failed`, `skipped_already_handled`
(the row or session had already moved on; nothing to do) and
`skipped_writer_live`. `outcomes` holds one entry per session with its
`disposition`, `prior_status` and `prior_stage`. The command exits 0 for
`completed` and `already_completed`, and 1 for `partial`.

**Handling `partial`.** Every `unresolved` entry names a session and a
`reason`. Resolve the cause, then re-run: a re-run retries only the unresolved
sessions (plus any live one an interrupted run never reached) and leaves
resolved ones alone. There is no `--force`.

- `live_writer`: a codex process may still be writing in the worktree, or the
  process scan was inconclusive. Wait for it to exit (or stop it),
  then re-run.
- `worktree_unset`, `worktree_missing`, `context_missing`,
  `context_unreadable`: the session has no recorded worktree, the worktree is
  gone, or its `.claude/cw-context.json` is absent or unreadable, so a writer
  cannot be ruled out. Inspect the session and its worktree, close the
  session through the usual session-close path, then re-run. A session that is
  no longer live resolves as `skipped_already_handled`.
- `audit_write_failed`, `state_write_failed`: an I/O error on the event log or
  `sessions.json`. Fix the disk problem and re-run.
- `client_config_missing`: the session's client is not in `clients.yaml`.
  Restore it, or close the session, and re-run.
- `clean_probe_unavailable`: the lockless git probe was missing or stale; re-run.

Audit events are attempt records. A `state_write_failed` session can carry two
`SESSION_COMPLETED` events for one session id (the failed attempt and the
retry); the marker's `outcomes` entry for that session is authoritative.

**Reversing a disposition.** Read the session's `outcomes` entry
(`prior_status`, `prior_stage`) first. No new command exists; use the
existing ones:

- `parked`: `cw dev-queue requeue <T> --client <C>`. `cw dev-queue unblock`
  does not apply (it only clears `SALVAGE_PARKED` sessions).
- `requeued`: `cw dev-queue cancel <T> -c <C>`, then inspect the worktree
  directly, since a closed session cannot be reopened. Optionally
  `cw dev-queue requeue <T> -c <C> --from-cancelled` to put it back.

**B2 gate.** B2 may retire the boot sweep once the marker exists,
`completed_at` is set, and `unresolved` is empty. A completed marker makes
every later run a no-op that prints `already completed at <ts>`.

### Requeue at a different stage (`--stage` / `--regress`)

`cw dev-queue requeue` defaults to re-running the ticket's **current** stage.
`--stage plan|impl|review|finalize` requeues at a forward stage instead. That
releases only the operator stop before the named stage and refuses at an
earlier one (#4423, [the rule](#stops-before-implementation-and-review-4420)). A
**backward** target on a parked ticket (e.g. a plan-deviation review exit back
to `impl`) is a regress: since #2692 it is inferred without `--regress` and
announced on stdout before the `Requeued` line, with the new
`regress_attempts` and the evidence the regress cleared (into `plan`: the plan
approval; into `review`: any recorded MUST_FIX override). `--regress` is still
accepted and makes the regress explicit.
An IMPL row whose branch conflicts with its base at spawn carries
`queue_metadata.merge_conflict` (`{base, base_sha, conflicted_files, omitted}`,
at most 50 files, #4145) in its cw-context; it is null when the probe finds no
conflict or cannot run (logged as `merge_conflict_probe_unavailable`).
A REVIEW or FINALIZE regress into IMPL also reports `regress_review_findings:
delivered` or `withheld (<reason>)` on stdout (#3694), so an operator sees whether
the findings will reach the IMPL run. A ticket that is already `PENDING`
(no `--stage`, or its own stage) is an idempotent no-op: `requeue` exits 0,
prints `... is already PENDING at <stage>; nothing to requeue.`, stops and
closes nothing, records no event, and names any daemon-live session for the
ticket on stderr with the `cw spawn close <sid> --requeue` that would close it.
A `PENDING` row asked for a different stage changes stage in place, forward or
backward (#4051): no `remove` and re-add. The live-session guard still runs
first. `cw dev-queue add --stage` (§2, GitHub #1682) shares this same `--stage`
vocabulary for enqueuing a *new* row directly at a stage, rather than requeuing
an existing one.

A restage of a `PENDING` row in either direction clears the session binding and
`stage_base_ref`, and a move out of `impl` drops any attached review feedback.
It keeps operator constraints, resolutions, priority, `attempts` and
`unproductive_attempts` (`--reset-attempts` still zeroes the latter);
`stage_high_water` is never lowered. The `PENDING` to `PENDING` status
transition emits no event, charges nothing and clears the standard latches
(disposition, blocked reason, escalation and gate latches), so the row is not
otherwise byte-identical. The rest depends on the direction:

- **Forward.** `regress_attempts` is set to 0 and `regressed_into_stage` is
  cleared. The review approval, its attestation and any MUST_FIX override are
  cleared only when the target is `review`; a forward move to any other stage
  keeps them. A move to `review` or `finalize` settles an open scope drift
  retry.
- **Backward.** `regress_attempts` goes up by one, `regressed_into_stage` is set
  to the target and `pending_operator_comment` is set. The review approval and
  attestation are cleared whatever the target, and an open scope drift retry is
  invalidated. A move into `review` also clears the MUST_FIX override. A move
  into `plan` also clears the plan approval and signature, the scope grants and
  a signed plan hold (an unsigned hold stays).

#### Review-stage send-back: what actually reaches the worker (#1730)

A send-back comment on the ticket directs no edit and settles nothing: every
stage reads ticket comments as context. To make a send-back bind, record it on
the row with `cw review constrain` (or `cw dev-queue resolve` at a plan park,
`cw review settle` for a finding) and then requeue. Stage 0 does not re-run between
pipeline stages, so `.cw/context.json`'s cached `comments` array is only as
fresh as the last stage that rewrote it. What each stage does on re-entry:

- `plan` — live-fetches comments and body on every invocation
  (`auto-dev-plan.md`, "Comments and body are live, not cached").
- `impl` — live-fetches comments on every invocation and rewrites the cached
  array (`auto-dev-impl.md`, #1794).
- `review` — live-fetches comments on every invocation (#1730), on **both**
  execution backends: `claude-native` inlines them into every reviewer prompt
  as Business Context, and `codex` inlines them via
  `cw.codex_review._context._load_operator_comments` — **operator comments
  only**: any comment the pipeline itself posted (the `<!-- cw-agent-authored -->`
  marker) is dropped, so a prior round's verdict never re-enters the next
  round's prompt (#2213). The codex comment path is `github-issues`-only — a
  `codex` REVIEW backend on any other tracker has no in-process fetch op and
  cannot deliver comments. Binding constraints recorded with
  `cw review constrain` are different: they reach the codex review prompt, the codex fix loop and the impl stage
  from the cw row on **every** tracker, independent of the
  provenance marker and of who wrote what on the ticket (#2964). Prohibitions in
  a resolutions comment reach the fix loop only when its author qualifies (see
  "Resolutions are binding only with the marker"); record any other with
  `cw review constrain`.

**Binding constraints for any lane (#2964, #4052).** When a send-back must
bind the codex reviewer, its fix loop and IMPL (for example "do not add `foo_bar`"),
save the constraint text with the Write tool to a scratch file and run
`cw review constrain <T> -c <client> --file constraints.md` from the
orchestrator session (refused only inside a headless worker). It appends one
entry to the row's `operator_constraints`; the row is the source of truth. A plain requeue releases it: `cw dev-queue requeue <T> -c <client> --stage impl --regress` (IMPL reads it as `queue_metadata.operator_directions`, #3761, on the claude and codex lanes; opencode IMPL receives no operator directions, #3059); `--review-feedback-file` takes only the JSON PR-review payload. A comment the provenance rule reads as agent analysis (for example one carrying `<!-- cw-agent-authored -->`) carries no authority on any lane.
The codex review prompt renders it as `## Binding Operator Constraints`, and
the fix loop parses its prohibition sentences and parks a cycle that
introduces a forbidden token or mechanism (`codex_fix_constraint_violation`).
Only backticked names after a prohibition phrase, up to the next `;`, an allow
word (`reuse`, `keep`, `approved`, `allowed`, or `use` directly before a span),
or a colon that follows an already-named item, are forbidden (#3204). Put
approved paths in a separate sentence. An allow word must come BEFORE the name
it exempts: "`X` is allowed" after the name does not cut, so `X` stays
forbidden. A bare colon right after the verb phrase is not a separator. The
printed stdout block is a human-readable mirror; post it with your
tracker's own tool if you want one, but nothing reads it back. Constraints are
append-only: there is no edit, supersede or revoke yet (retraction is tracked
in #2968), so record only what is binding. Each entry is capped at 16 KiB and
the row at 64 KiB. They survive requeue and regress; a fresh
`cw dev-queue add` after a terminal row starts with none. Check what is
recorded with `cw dev-queue tasks --json -c <client>`. Restart
`cw dev-queue serve` after upgrading: an older dispatch loop rewrites the
queue without the list and erases recorded constraints (`constrain` prints a
`warning:` line when the loop is stale). A review or fix loop already running
loaded its row snapshot at start and sees a new constraint on its next run.

The `impl` stage also receives the row's resolutions and operator constraints
(#3761): on claude-native as `queue_metadata.operator_directions`, on codex as
a prompt section. They arrive as one oldest-first stream under a rule that the
later-recorded entry governs on the same point; the 64 KiB bound drops the
oldest whole entries first. opencode runs receive nothing.

**Plan decisions for the review lane (#2984).** The plan stage records the
approved plan's own choices on the same `operator_constraints` list: its
`## Adopted Assumptions`, `## Non-Goals` and `## Decisions`, each entry carrying
a `kind` label (`adopted_assumption`, `non_goal`, `plan_decision`; operator
entries are `operator`). The plan worker runs `cw dev-queue record-plan-decisions
<T> -c <client> --plan .cw/plan.md` at Step 1g.1. It is idempotent (an item
already on the row is a no-op; a reworded bullet appends a new entry) and the
library refuses unless the row's `stage` is `plan`, so a review or impl worker
cannot mint binding input for the lane that reviews it. Exit 0 is success; 1 is
a missing or unreadable plan, a stale or unknown dispatch loop, a row not at the
plan stage, or a missing row; 3 means some items were left unrecorded for the
32 KiB plan sub-budget (under the shared 64 KiB row cap), listed on stderr.

A `### Critical Files` or `### Critical Files for Implementation` block inside one
of those three sections is not recorded (#4271): the block and its file bullets
are skipped, and the next decision sub-heading in the same section is still
read. Entries already on a row from before the fix remain, because entries are
append-only (#2968).
Over-cap items are refused whole, never truncated, and operator entries always keep
32 KiB of headroom. The worker records a `plan_decisions_not_recorded` friction
note and the stage continues. A plan promoted by `cw dev-queue approve` after a
regress into plan does not re-run Step 1g.1, so its decisions are not
re-recorded (entries from the earlier plan remain). The audit event is the same
`ticket.constraint_recorded`, with `kind` set and actor `plan`.

Plan-derived entries inform prompts only. The codex review prompt renders them
as `## Decided Scope`, the codex fix loop as a third prompt block, and the
Claude-native reviewers get a `## Decided Constraints` block. They never create
fix-loop guard rules, so only `cw review constrain` entries can park a cycle as
`codex_fix_constraint_violation`. `cw review decided <T> -c <client>` is the
read-only view: it prints every entry verbatim, grouped by kind, and is what the
Claude-native review stage inlines. An adopted row (created at review) only ever
carries operator entries, so it prints "None recorded." for the plan kinds.
Entries are append-only (retraction is #2968): a superseded plan entry stays on
the row until then.

**Park: `review_operator_actionable` from a decision contest (#2984).** A
reviewer that believes a decided constraint is itself unsafe files the finding
with `contests_decision` set to a quote of the decision plus the concrete harm.
A MUST_FIX contest is stamped `operator_actionable` and parks the run with
`review_operator_actionable`; a SHOULD_FIX contest is a non-blocking note.
Recognise it by `blocker.details` opening with `OPERATOR DECISION REQUIRED —
<n> finding(s) contest a recorded decision`; each contested finding reads
"contests decided constraint — held for the operator, not dropped". The checklist
and `operator-settle` rows of the `review_operator_actionable` park do not apply:
there is no `operator-settle` payload.
- Mixed case: if any MUST_FIX in the verdict is a contest, the whole verdict
  parks, even with an unmarked MUST_FIX beside it (the headline's second line
  counts those). No fix cycle runs while a contest is pending; the unmarked
  MUST_FIX is fixed normally on the requeue after you have decided. The
  Claude-native lane keeps its older ordering, where Step 3b fixes of unmarked
  findings may run before the park.
- Dismiss a contest you reject with `cw review settle` (the payload is in the
  verdict comment; on a one-session lane, in `blocker.details` and
  `.claude/review-verdict.md`), then `cw dev-queue requeue <T> -c <client>`. A re-litigation and a
  real contest look the same mechanically; settle the re-litigation.
- Uphold a contest by fixing the decision yourself (change the code or plan by
  hand), then settle the reviewer's re-raise as `REJECTED` so it does not park
  again, and requeue.
- Limit: an unmarked finding whose remedy conflicts with a decision is defended
  only by the prompts and the marker; nothing mechanical catches it.

**Park: `review_operator_actionable` from an evidence gap (#3793).** Recognise it
by the headline `OPERATOR EVIDENCE REQUIRED —` in the verdict comment (on a
one-session lane, in `blocker.details` and `.claude/review-verdict.md`). A gap hold
parks only the unverifiable finding. Reproduced MUST_FIX findings in the same
verdict are fixed first, and the park lands once the loop converges. The
loop-exhausted park (`codex_must_fix_findings`) still lists the gap findings.
Release is `cw review settle` on the finding, or providing the missing
capability and requeueing. An evidence-gap hold whose review verdict is still saved
is also delivered by `requeue --stage impl --regress` (#3862): the codex lane's
`.claude/review-verdict.json`, or a clean-mode ledger round verdict. The requeue echo
then reports `delivered` or `withheld (<reason>)`. The `next:` list keeps the plain
requeue first and the regress second, because the row carries only `blocked_reason`
and cannot tell a decision contest, an operator checklist and an evidence gap apart.
A decision contest or checklist is released by `cw review settle` (or the checklist),
never by `--regress`. A Claude-native blocking-mode park that posts no
`## Blocking Review Findings` comment saves no verdict and is withheld (see the
#3762 note above), so settle the finding or provide the capability.

A finding with no diff anchor (`file: N/A`) has no fingerprint key, so the
rendered verdict prints no settle payload for it and `cw review settle` cannot
dismiss it. Release it by supplying the missing capability and requeueing.
A repo-engine `coverage.*` or `acceptance.*` finding can carry the marker
(#3822). It is held, not deferred, and `cw review converge operator-settle
--outcome defer` is inert for it.
A gap held in a loop round is released by supplying the missing capability and
requeueing the review stage. A gap raised by the confirm round after an engine
pass parks as `review_confirm_must_fix`, which a plain requeue does not release
at the same tip; release it with `cw dev-queue requeue --stage impl --regress`.
See `docs/headless-contract.md` section 12.3.

`cw dev-queue approve --override-must-fix` does not release this park.
For a pure-gap park (`review_operator_actionable`) it is refused at the
`blocked_reason` gate: `src/cw/dev_queue/must_fix_override.py` accepts only
`codex_must_fix_findings` and `review_confirm_must_fix`. For a loop-exhausted
park (`codex_must_fix_findings` with a carried gap) it binds only the findings in
`verdict.must_fix`, and the finalize check
(`.claude/scripts/check_must_fix_override.py`) reads only that list. The held gap
finding sits in `accepted` and is not covered. On a clean-mode client the ledger
guard closes that: the override is refused while the ledger carries an
outstanding gap (see the next paragraph).

**Carry across the repair cycle (#3823).** In clean mode, a mixed verdict (a gap
finding beside a reproduced unmarked MUST_FIX) repairs the reproduced finding
first. The gap is carried on the convergence ledger as `held` memory, with its
unrun check in `held[].rationale`, and no round records clean while it is
outstanding. The mixed confirm round itself still parks `codex_must_fix_findings`
on the reproduced finding, because its verdict is blocking; the gap rides on the
ledger and is not seeded as repair work. The park becomes
`review_operator_actionable` when a later round stops the ledger `operator_action`
on the carried gap: a clean codex loop round (the `_gate_after_loop` re-entry), or
a Claude-native `record-round` that adds no new fix. `stop.settle_payload` lists
the identity; the unrun check is read from the ledger JSON.

Release follows what the stop named. A same-tip requeue of an `operator_action`
stop clears exactly the gaps that stop named, so supply the capability and
requeue, or run `cw review converge operator-settle` for the gap. Any other same-tip release, such as
`max_cycles_raised` or a contest-only stop that did not name the gap, keeps the
held memory, so the next empty round still stops on it and never converges on an
unverified gap. New commits clear all held memory when a STOPPED ledger is
released on a new tip, because the new tip gets a full re-review that re-raises
the gap if it is still real.

That release path does not run while the mixed round is parked. A mixed round
leaves the ledger `in_progress`, not stopped, so neither the repair commit nor a
requeue while the row is parked on `codex_must_fix_findings` clears the gap.
Expect one further `review_operator_actionable` park on the carried gap. Release
it with a same-tip requeue (which clears the gap the stop named) or with
`cw review converge operator-settle`.

`cw dev-queue approve --override-must-fix` refuses a ledger with an outstanding
gap. The error names the gap and the two routes: `cw review converge
operator-settle` for that gap (the only command that clears ledger held memory;
`cw review settle` writes only the dev-queue row marker), or restore the missing
capability and requeue. The override never clears held memory itself.

**Codex completion check: `engine_completion_check_failed` (#3885).** A codex
engine that declares `completion_check` in its manifest fails the round as
`agent_block` with `engine_completion_check_failed: <reason>`. Every
`engine_completion_check_failed` reason is not retry-eligible: checker missing
or not executable, launch failure, non-zero exit, timeout, extract failure,
missing or invalid result, status failed, worktree mutated, head moved, and
unverifiable. A stale head or round id and an incomplete or partial result are
not reported under this reason: they surface as the existing
retry-eligible `engine_head_mismatch` and `engine_coverage_incomplete` members
instead. A checker timeout is
released by an operator requeue, not auto-retried.

**Codex review lane with an engine (RFC 0018 A4, #3216, #4332).** A codex
REVIEW lane on a client with `review.engine` runs the engine in process, one of
two ways chosen by the skill on the default branch. With a `cw-engine.json`
(`docs/headless-contract.md` section 12.14): one `codex exec` per declared
role, then a read-only aggregation turn whose summary cw writes and validates.
With no manifest (section 12.10): one `codex exec` turn that reads the skill and
writes the summary itself, which cw then validates. A round reviews the prior
head when the ledger supports a delta, or the full diff at the tip otherwise.
A role or aggregation failure is `agent_block`, with
`engine_role_failed: ...` or `engine_aggregation_failed: ...` in
`blocker.details`; a one-turn failure is `engine_turn_failed: <reason>` or
`engine_no_summary: <path>`. Only transient timeout, budget, and capacity
failures are `retry_eligible: true` (and `engine_no_summary` on the one-turn
path), while deterministic failures require triage. The default confirm backend
after a codex engine pass is Claude; set `review.confirm_backend: none` or
`codex` for an all-codex lane.

**Park: `review_engine_unsupported_backend` (#3216).** The client sets
`review.engine`, but the REVIEW lane cannot run it. `blocker.details` names the
backend and the cause:

- `backend_unsupported`: an opencode REVIEW lane, refused in
  pre-flight before any agent runs. Move the lane's REVIEW executor to
  claude-native or codex, or remove `review.engine`.
- `codex_not_declared`: the manifest's `backends` does not list `codex`.
- `manifest_invalid`: any other manifest rejection, named as
  `<reason>: <field_path>`. Check it locally with
  `cw review engine validate --kind manifest <path>/cw-engine.json`.

Then `cw dev-queue requeue <T> -c <C>`; a bare requeue without the fix parks
again. `cw doctor` reports the lane as `review-engine/<client>/<lane>`.
Migration note: since #4332 a skill with no manifest no longer parks (the old
`no_codex_manifest` cause is not emitted); it runs the one-turn round. A row
parked as `no_codex_manifest` earlier is released by `cw dev-queue requeue
<T> -c <C>` alone, with no config change.

**Troubleshoot the one-turn engine round (#4332).**

- Without a manifest, the session reads the ticket, runs the skill and posts
  the validated engine result before ledger and confirmation (#4712). Check
  `post_failure_reason` and `posted_comment_ids` for failed or partial delivery.
  No outbox entry or courier turn is expected. Do not rerun review for a failed post.
- For `plan_missing_context`, restore access to the named ticket tool before
  requeueing. For `engine_turn_failed: codex_review_unparseable`, inspect the
  retained stream and the session report for missing output, a stale SHA or
  a digest mismatch. A changed summary after preview cannot advance review.
- The lane key does not override the engine mode. Background confirmation
  follows that mode, including on resume. Standalone confirm commands on
  engine clients keep their per-role behavior.

- `engine_turn_failed: <reason>` with `codex_timeout` or `codex_model_capacity`
  is transient and retried; `codex_error` and `codex_input_too_large` are not.
  Read the codex stderr in the session log, then `cw dev-queue requeue`.
- `engine_no_summary: <path>` with a clean exit means the skill did not write
  its summary. The common cause is a read-only codex sandbox: the skill must
  write `.cw/review-engine/<round-id>/summary.json`, so set a writable
  `sandbox_mode` in the codex configuration (`config/CONFIG_REFERENCE.md`,
  "Codex Sandbox (inherited)"). The failure is retry-eligible, so the queue
  retries it; without the sandbox change the retry fails the same way.
- The turn's usage is recorded as the `engine_turn` key in
  `Session.usage.by_stage`. As with `impl_repair` below, restart every cw
  process sharing the state dir on the new code and do not downgrade: an older
  process fails to load `sessions.json` once a session holds the key.

**Park: `review_confirm_must_fix` (RFC 0017, #3042).** On a claude-native
client with `review.engine` set and a `codex` confirm backend (and, since
#3216, on a codex engine lane with a `claude` or `codex` confirm backend), the independent
confirm round after a clean engine round is decided in code, never adjudicated
(the engine's verdict is final, D-5/D-9). A new MUST_FIX, or a never-deferrable
`coverage.*`/`acceptance.*` SHOULD_FIX, stops the ledger with
`confirm_must_fix` (no fix cycle is charged), records `review.confirm_escalated`
and parks the row `BLOCKED_ON_USER` with `blocker.reason:
"review_confirm_must_fix"`, `retry_eligible: false`, and a `## Blocking Review
Findings` comment listing the stop identities. Every other SHOULD_FIX is
deferred and filed as review debt by `record-round` before the ledger save,
with the rationale "SHOULD_FIX from the independent confirm round after a repo review engine pass; deferred to debt automatically, never re-judged (RFC 0017 D-5, D-9)". The round verdict is saved at
`.cw/review-convergence/round-<n>-verdict.json`.

- Ship past the findings (you accept the risk):
  `cw dev-queue approve <T> -c <C> --override-must-fix --reason "<why>"`, then
  `cw dev-queue requeue <T> -c <C> --stage finalize`. The override reads the
  saved round verdict, converges the ledger through the audited confirm
  override, and binds a finding with no diff anchor as `("N/A", <normalized
  summary>)`. Finalize runs no review round again, so a reworded re-raise by
  the confirm backend cannot re-park the ticket. The override is refused when
  the round raised no MUST_FIX, or when any of its findings carries a
  never-deferrable rule.
- A real defect, or a park caused by a never-deferrable coverage or acceptance
  finding: `cw dev-queue requeue <T> -c <C> --stage impl --regress`.
- `operator-settle` and a same-tip requeue do not release this stop.
- Known limitation: a confirm deferral that duplicates an engine deferral files
  its own debt ticket, because confirm deferrals carry built-in keys, not
  `engine:` keys.
- Known limitation: a round's deferred SHOULD_FIX findings are listed in the
  queue ticket's one roll-up issue (see "Review debt filing"), so the round no
  longer opens an issue per finding, but there is still no per-round cap on how
  many findings it lists, and the dedupe against open tickets is inconclusive
  when the open-issue listing hits its limit.

**Park: `gate_not_run` (#4267).** A Claude-native worker runs each quality
gate and each `git push` of the impl, review and finalize sites as a gate job
(`.claude/scripts/gate_job.py`; `auto-dev.md` Worker Execution Discipline
rule 8): a detached job the worker starts, then polls with a Bash tool
`timeout` of at least 200000 until it prints `CW_GATE_JOB_DONE`. No gate has a
time limit, and a gate that ran and failed, whatever its exit code, is an
`agent_block` failure (at Step 2.5 `impl_failed`, at Step 3b a fix-cycle
failure). The row parks `BLOCKED_ON_USER` at the stage it was in with
`blocker.reason: "gate_not_run"` and disposition `gate_not_run` when a job was
not run: it printed `CW_GATE_JOB_NOT_RUN` (three lost jobs for one gate), three
calls for one gate errored in a row, or, on a host without the job runner, a
gate call was cut off at its tool `timeout`. Nothing passed or failed, so the
row is never regressed to impl and charges no attempt. On the reuse path and
at Step 4c.5 the sentinel carries `pr_info`, the worker ran no `gh pr merge`
(auto-merge left as found) and `pr_url` is stamped, so if the PR merges on its
own cw releases the row; Step 4c.5 first reverts its local merge with
`git reset --hard <PRE_MERGE_SHA>`. On the create path the Create-path
gate-not-run classifier (and Step 4c.1b) park with `pr: null`, no `pr_info`
and `blocker.stage: "stage4b_pr_create"`, so only the requeue releases the row.
Release it (Who: orchestrator):

1. Read the sentinel's `blocker.details` (gate or push, head, job id, gates not
   run) and, in the row's worktree (`worktree_path` in the sentinel),
   `.cw/gate-jobs/*/output.log`.
2. Fix what stopped the run. A `gate_job_unavailable` friction line means the
   host has no job runner: re-run `scripts/install-skills.sh`. A job still
   running and hung is ended by hand (see **Hung or slow gate job** below).
3. `cw dev-queue requeue <T> -c <C>`. The requeue runs the gates again as
   gate jobs; a stamped gate-pass on the same head and a clean tree is skipped
   as before.

**Hung or slow gate job (#4267).** Every `CW_GATE_JOB_PENDING` poll line
carries `elapsed_s=` (seconds since the job started) and `pgid=` (the job's
process group; `pgid=unknown` until the runner writes `process.json`). Both are
information only: cw compares `elapsed_s` with nothing, signals nothing and
kills nothing, and no timer acts. A slow gate is visible on every poll, and the
worker keeps polling. To end a job you judge hung, in the row's worktree
confirm what is in the group with `pgrep -a -g <pgid>` (the pgid is also in
`.cw/gate-jobs/<job id>/process.json`), then stop it with
`kill -TERM -- -<pgid>`. The runner is in that group, so the job leaves no
`exit.json` and reads as lost, never as a verdict: the worker starts it again,
and a third lost job parks `gate_not_run`.

**Park: `gate_timeout` (#3372) — legacy.** No longer produced: gate calls now
run as gate jobs with no time limit, and a job that was not run parks
`gate_not_run` (above). This paragraph is kept for rows stored before gate jobs
existed. On the finalize open-PR reuse path (Step
4c.6), a quality gate call was cut off at its foreground ceiling (600 s
at most) and the worktree stayed clean; a gate
that exits non-zero on its own, including 124 or 137, is still an `agent_block`
failure (an exit 124 from the worker's own ceiling wrapper is a cut-off, not a gate
exit).
The worker ran no `gh pr merge`, so auto-merge was left as found, and it ran no
later gate (`blocker.details` names the timed-out gate, the head, the ceiling
and the gates not run). The row parks `BLOCKED_ON_USER` at finalize with
`blocker.reason: "gate_timeout"` and disposition `gate_timeout`; it is never
regressed to impl and charges no attempt. `pr_url` is stamped, so if the PR
merges on its own cw releases the row. On the create path (#3380), finalize's Create-path gate-timeout classifier
parks the same way when a `/prep-pr` Step 7 quality gate or a Step 8 ship-it
pre-PR gate cut off at the ceiling is what stopped the run before a PR existed
(#4049), however `/prep-pr` reported it, no gate ran to completion and failed,
and the worktree is clean. Finalize
Step 4c.1b (#4064) emits the create-path park when its pre-spawn run is cut off.
A requeue re-runs from the main session the `detect-gates` gates that CI does
not carry, so a stampable gate of that set that was cut only by the 180s
subagent limit needs no hand run. That does not cover a cut project ship-it gate
(Step 4c.1b does not run it), or a CI-deferred gate the child ran itself because
`ci-hold set` failed there (Step 4c.1b skips deferred gates on every requeue).
A finalize or `/prep-pr` full-suite gate takes the host gate slot (`config/CONFIG_REFERENCE.md`,
"Host gate slot"), and a busy slot is not this park: the call exits 75 with a
`CW_GATE_SLOT_BUSY` line, the command did not run, and the worker re-issues it
(Worker Execution Discipline rule 7, **Gate-slot busy exit**). If one worker keeps reporting busy, look at
`~/.cw/gate-slot.lock`. A `CW_GATE_SLOT_ORPHANED` line means the launcher died and
a child still holds the lock: find the holders with `lsof ~/.cw/gate-slot.lock`
and stop them. A holder older than 2700 s stops blocking on its own (one
`CW_GATE_SLOT_BYPASSED` line, then the gate runs unslotted), and so does a fault
in the slot's own files (`reason=<errno name>`; check the permissions of `~/.cw`).
Create `~/.cw/gate-slot.off` to turn the slot off for every worker.
That
sentinel carries `pr: null`, no `pr_info` and `blocker.stage:
"stage4b_pr_create"`, so the row has no PR and no `pr_url`: no Variant A
auto-release applies, and only the requeue below releases it. Release it (Who:
orchestrator):

1. If the row has a PR, confirm required CI is green at the PR head. A
   create-path row has no PR, so there is no CI to confirm: skip this step.
2. In the row's worktree (`worktree_path` in the sentinel), at that head, run
   the repo's sync gate first (for example `uv sync --locked ...`), because a
   `uv run` does not upgrade an already-installed stale extra and the stamp
   should reflect a synced environment. Then run the timed-out gate by hand
   with no time limit, using the command exactly as `detect-gates` prints it,
   `&&` parts included (the stamp binds to that command string).
   A `Step 8 ship-it` gate (create path) is not one `detect-gates` prints: run
   it as the project ship-it defines it.
3. Stampable gates are any gate whose command does not install or sync: `uv
   run ...` test and lint gates, and `uv lock --check`. For a gate `detect-gates` names: if it
   passes on a clean tree, run `prep_pr_state.py gate-pass record <gate>` there (the gate
   name exactly as `blocker.details` gives it) and check the JSON for
   `recorded: true`; `recorded: false` with `dirty-worktree` or
   `head-unresolved` means finalize re-runs the gate. Then run
   `cw dev-queue requeue <T> -c <C>`. Finalize skips a stamped gate whose gitignored stamp
   (`.claude/prep-pr-state.json`) matches the same head on a clean tree. Install
   and sync gates (`uv sync`, `uv pip install`, `pip install`, `npm|yarn|pnpm
   install|ci`, `poetry install`, `cargo fetch`) report `recorded: false, reason:
   environment-mutating` and cannot be stamped; finalize re-runs them every pass.
   If one timed out, requeue: it re-runs as a gate job with no time limit
   (`quality_gates.timeouts` no longer bounds a Claude-native gate run). The requeue keeps the worktree;
   worktree GC keeps an open PR's worktree. If the head moved or the worktree
   was removed, finalize re-runs the gate and may park again; re-record the
   pass. A create-path row has no PR, and worktree GC keeps a worktree with no
   PR too.
   A `Step 8 ship-it` gate has no stamp: record no gate-pass, and requeue once it
   passes. The requeue runs it again as a gate job with no time limit.

The create-path classifier promotes only on a clean tree, checked with the
same filtered `git status --porcelain` that `gate-pass record` uses. An
untracked `.claude/` file the client repo does not ignore (a scratch file, say)
dirties that tree, so the classifier silently falls back to `agent_block` (the
row regresses to impl as before), and `gate-pass record` would report
`dirty-worktree` there too. Ignore or remove such a file in the client repo.

**Park: `awaiting_ci_evidence` (#3618).** The repo opted in with
`quality_gates.ci_evidence` (a gate name mapped to the CI check(s) that prove
it, committed on the base branch), and the finalize stage is waiting on CI, not
failed. On the create path, a headless `/prep-pr` Step 7 deferred a mapped gate
instead of running it and opened the PR unarmed (a per-worktree `ci-hold`). On
both the create path and the reuse pass, finalize then asks `ci-reuse-plan`. A
mapped check that is required on the base branch with no bypass (#4539) does not
on its own park the row while it is pending, missing or green: cw arms and
GitHub holds the merge. For any other mapped check, claude finalize waits up to
30 minutes for green at the PR head (`gh event listen`, a gh preview feature;
where it is unavailable the row parks after one failed attempt). Codex finalize
does not wait. The row parks when a mapped check is red, when the wait ends with
no green, when no arm could happen, or when the base branch declares `ci_evidence` but PyYAML is unavailable. The wait holds the lane slot for up to 30 minutes and counts against host and lane admission.
When the row parks, the PR exists, cw did not arm auto-merge, and the gate was
not run locally. The row parks
`BLOCKED_ON_USER` at finalize with `blocker.reason: "awaiting_ci_evidence"` and
disposition `awaiting_ci_evidence`; it is never regressed to impl and charges no
attempt. `pr_url` is stamped. The flavor is the `blocker.details` prefix (Who:
orchestrator):

1. `ci_evidence_deferred:` or `ci_evidence_pending:` (a mapped check is
   `missing`, `queued`, `in_progress` or `pending`): once the mapped checks have
   finished, run `cw dev-queue requeue <T> -c <C>`. The requeue re-enters Step
   4c.6, and finalize arms only if every mapped check is green at the PR head or
   required on the base branch.
2. `ci_evidence_red:` (a mapped check concluded `failure`, `timed_out` or
   similar; the details carry its url): this is a CI failure, not a gate
   failure. Follow the `ci_failing` parked-row route: `cw dev-queue requeue <T>
   -c <C> --stage impl --regress`, adding `--review-feedback-file <file>` when
   you hold head-pinned evidence of the failure.
3. `ci_evidence_hold_error:` (`ci-hold status` or `ci-hold release` failed, or
   `ci-reuse-plan` could not read the map because the `python3` that runs
   `prep_pr_state.py` has no PyYAML, cause `pyyaml-unavailable`): fix the cause
   in `details`. For `ci-hold`, usually a stale `prep_pr_finalize.py` copy. For
   `pyyaml-unavailable`, install PyYAML into that `python3` (or remove the
   `quality_gates.ci_evidence` entry on the base branch); a requeue alone
   re-parks until then, and the parked row holds its lane slot meanwhile. Then
   `cw dev-queue requeue <T> -c <C>`.
4. A mapped check that never reports (renamed or path-filtered) and is not
   required on the base branch parks every requeue, because there is no timer fallback (ADR-0014). Correct or remove its
   `quality_gates.ci_evidence` entry on the base branch (the map is read from
   the worktree's `origin/<base>` ref, so it must have fetched the change), or
   run the gate by hand and merge the PR yourself, then `cw dev-queue remove
   <T> -c <C>`: a hand merge does not release the row automatically.
   Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py
   check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge
   only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do
   not decide from the `.claude/project-config.yaml` in your current directory.
   `pr.auto_merge: false` is not an escape: on the PR's base branch or in the
   main checkout it keeps the PR unarmed, but it also reserves the merge for a
   human. To undo the hold by hand, run `"$FINALIZE" ci-hold release --repo-path <worktree>`.

A required check that never reports gives no park: the row ships with an armed PR
that stays open. Make the check report on the PR head, or correct the
required-checks list on the base branch.

The hold stays in force across any later commit on the branch (Step 7 autofix,
fix loops, Step 8 remaining changes, the changelog gate) and is released only
by finalize right before it arms, `ci-hold release`, or an empty-array `ci-hold set` from
the next headless Step 7.

**Deferring an engine MUST_FIX (RFC 0017, #3039).** The reviewing session never
rejects a repo review engine finding, and an adjudication that tries to is
refused (`engine_route: engine_reject_forbidden: <file>: <fingerprint>`). The one
exception is a finding the ticket's row already settles: `cw review adjudicate`
re-checks the row and accepts the `reject` that `cw review check-voided` printed,
except for a `coverage.*` or `acceptance.*` finding. A
MUST_FIX the reviewing session believes is a false positive parks as
`review_operator_actionable`. An engine MUST_FIX you accept for this run is
deferred by its fingerprint, in five steps:

1. Read `cw review converge status` and the ticket's operator-actionable
   checklist. `stop.settle_payload` carries each engine finding's `severity`,
   `file`, `summary` and `fingerprint`.
2. Decide the finding is acceptable for this run.
3. Save the payload to a file and run
   `cw review converge operator-settle <file> --ticket-id <T> -c <C> --outcome defer --reason "<why>"`,
   keeping every entry's `fingerprint` verbatim. The command is refused inside a
   headless worker and while the row is RUNNING, and the entry must match an
   identity the ledger already recorded.
4. Check the output: `unmatched` is empty and `settled` lists every entry. Each
   emitted a `review.finding_settled` event with `outcome: "DEFERRED"` and
   `key: "engine::<fingerprint>"`.
5. Run `cw dev-queue requeue <T> -c <C>`. The next round stamps the deferred
   fingerprint instead of re-parking, and a re-raise at the same or a lower
   severity stays deferred (reported as resurfaced).

A `coverage.*` or `acceptance.*` finding cannot be deferred. An operator defer
of one is inert and the finding re-opens each round until it is fixed, bounded
by `max_cycles` and oscillation detection.

A requeue that lands at `review` additionally stamps
`TicketTask.pending_operator_comment` when it arrived via `--regress` (or Rule
5a's FINALIZE self-heal). That marker rides into the worker's
`queue_metadata` at spawn and tells the review stage to read the fetched
comments before it finalizes findings (a comment settles none of them: the row
does); it is cleared once a REVIEW-stage spawn has consumed it, so it survives an
intervening IMPL spawn.

A review-stage requeue that cannot deliver comments degrades loudly
(`requeue.review_delivery_degraded` event, carrying `reason` / `backend` /
`tracker`, **forwarded to the operator channel by default** — #1730) and
proceeds — it **does not block the transition**. This is deliberate: `impl`
hard-exits on a missing plan while `review` and `finalize` degrade, and a
hard-fail guard here would invert that codified asymmetry (see
`src/cw/dev_queue/requeue/stage_gate.py`'s `_apply_requeue_stage`). Watch for the event
with `cw event tail` after any send-back requeue; if it fires, the reviewer
ran without your comment and its verdict should be read accordingly.

**Codex on a non-GitHub tracker (#3055, RFC 0018 S3).** Historical: until
RFC 0019 T2 (#3712), every codex review on a client whose tracker is not GitHub
(or is unset) recorded `review.operator_context_undelivered` once at its start
(the reviewer ran without your free-text comments, voided findings and settle
markers). A review no longer records it: comments now come from the ticket
snapshot on every tracker, and a refresh or read problem is the not-forwarded
`ticket.snapshot_degraded` event. They are context for the reviewer and settle no
finding.
`requeue.review_delivery_degraded` stays the re-entry signal. The other event,
forwarded by default, covers the verdict. When the review ends,
`review.verdict_comment_skipped` says the verdict was not enqueued to the
outbox (RFC 0019 O3, #3707) and names the worktree artifact that holds it. The
verdict is enqueued under the `codex-verdict` producer and the drain delivers
it; the event fires only when nothing was enqueued (`outbox_enqueue_failed`,
`body_too_long`, or `already_posted` for an identical retry). Read the
artifact, and record anything the loop must obey with `cw review constrain`.
A lane that runs one session per review round (#4603, #4702) enqueues no verdict,
codex-built or Claude-built, because the session posts its own findings.
`cw doctor` reports such lanes
on their `harness-capabilities/<client>/<lane>/codex` row (the retired
`tracker-mcp/<client>/<lane>/codex` row before RFC 0019 H2b, #3744).

**Tracker-IO turn (#3057, RFC 0018 A2).** cw Python still never talks to a
non-GitHub tracker API (ADR-0013). To post a codex verdict there, the daemon
launches one `codex exec` agent turn whose only callable tools are the
tracker's comment create and list tools (`create_comment`, `list_comments`
for Linear), passes it the redacted, marked parts `cw post-comment
--emit-only` would write, and verifies the JSON the agent returns. The turn
runs with the developer’s Codex settings, `--ephemeral`, and
low reasoning effort, in a scratch directory that is removed afterwards, with
every other MCP server the user and system layers declare disabled. It is best-effort and runs after
the review result is persisted: no outcome holds the row.

Setup, per client:

- Declare the tracker's MCP server in `~/.codex/config.toml` (the user layer;
  the turn does not pass `--ignore-user-config`, and cw never learns how to
  start the server).
- Name it in `clients.yaml`: `tracker_mcp_gate: {servers: {codex: <server>}}`.
  The name must be `[A-Za-z0-9_-]+`. The gate's `enabled` flag does not
  matter to the turn.
- Use one MCP server per client, scoped to that client's team. The allowlist
  limits which tools run, not which issue they target. Because these tools do
  not expose target metadata that cw can verify independently, the daemon turn
  is not a target-binding security boundary: posting must be an explicit
  per-ticket operator action, and the operator must check the ticket and the
  outbox entry's `outbox.entry_*` events before relying on a successful post.
  The prompt and model-echoed ticket id check are consistency checks only.
  (Since RFC 0019 O3, #3707, no cw producer calls this turn: the codex comments
  cw itself posts are enqueued and the outbox drain delivers them. O2b replaces the turn. See
  [Outbox drain](#outbox-drain).)

Outcomes, by `reason` (historical: since O3 no producer emits these, see the
outbox events above):

- `tracker_mcp_not_enabled`: the server is absent from the user-layer config
  or `enabled = false`. Declare or enable it.
- `mcp_server_unnamed`: no `servers.codex` entry, or an invalid name.
- `tracker_unsupported`: the tracker has no comment-tool allowlist.
- `plan_refused`, `scratch_unwritable`, `codex_unavailable`,
  `read_only_guard_snapshot_failed`: refused before launch; nothing was
  posted. The last (#4249) means the read-only guard could not hash the turn's
  scratch directory, so the turn did not launch.
- `tool_unavailable`, `turn_reported_failure`: the agent says it could not
  post. With no ids this is `NONE`, but it is the agent's word, not proof
  nothing was posted: check the ticket before any re-run.
- `turn_timeout`, `turn_exit_nonzero`, `result_unparseable`: `POSSIBLE`. A
  config-load abort (a server name no config layer defines) is a likely
  cause of a nonzero exit: check the server name too.
- `read_only_role_wrote` (#4249): `POSSIBLE`. The turn wrote a file into its
  scratch directory, so its report was discarded unread; the courier drain
  settles it `UNVERIFIED` and nothing counts as delivered. Check the ticket
  before any re-run. A refresh turn maps it to `refused`, and a refresh whose
  scratch could not be hashed to `courier_unreachable`.
- `turn_exception`: the tracker-IO turn raised after launch; delivery is
  `POSSIBLE`, so check the ticket before any re-run.
- `ticket_mismatch`, `ids_count_mismatch`, `ids_out_of_order`,
  `id_malformed`, `id_duplicate`, `url_mismatch`, `readback_mismatch`,
  `readback_missing`: `CONFIRMED` (ids came back) but unverified.

The verification is self-attested: the ids, URLs and read-back windows are
model-echoed, not proof of delivery. It compares only the first and last 200
characters of each stored comment, so content appended or altered in the
middle of a part cannot be detected, and a tracker-side markdown
normalisation can cause `readback_mismatch` on a faithful post: on
`readback_mismatch`, read the ticket. On `POSSIBLE` or `CONFIRMED`, check the
ticket for a duplicate or stray comment before re-running anything; cw never
retries a post. Since RFC 0019 O3 (#3707) a verified post emits no
`review.verdict_comment_posted` event; delivery is reported by
`outbox.entry_delivered` (see [Outbox drain](#outbox-drain)).

Hidden-marker record. Linear marker survival: **UNVERIFIED**. Whether
Linear's markdown keeps the `<!-- cw-agent-authored -->` marker has not been
observed. The default assumption is that markers MAY be stripped or escaped,
so verification is marker-insensitive and every outcome reports
`marker_survived`. If the probe shows markers are stripped, the provenance
fallback is the existing self-disclosure phrase (`_SELF_DISCLOSURE_RE` in
`src/cw/gh/issues.py`) plus the posting identity, with a visible footer on
Linear parts only. The probe is operator-run and writes one comment:

```bash
INTEGRATION_CODEX_LIVE=1 CW_TRACKER_IO_LIVE_SERVER=<server> \
CW_TRACKER_IO_LIVE_TICKET=<scratch ticket> CW_TRACKER_IO_LIVE_WRITE=1 \
CW_TRACKER_IO_PROBE_OUT=tests/fixtures/tracker_io/linear_marker_probe.json \
uv run pytest tests/test_tracker_io_live.py -m integration
```

Commit the capture unedited and change the record above to
`VERIFIED (survived=<true|false>)`; `tests/test_tracker_io_marker_probe.py`
fails while the two disagree. Without the write gates the same file runs only
the read-only probe, which proves codex loads the server headless and hides
every non-allowlisted tool.

Reversal conditions (RFC 0018 D-1). The turn is replaced by a narrow
daemon-side tracker client under its own ADR if codex cannot load an MCP
server headless (the read-only probe fails), if the host approval policy
denies MCP tool calls with no `default_tools_approval_mode` workaround, or if
the extra turn per post proves too costly (the probe records its seconds).

**Codex PLAN (#3060, RFC 0018 C1).** A lane whose PLAN stage resolves to
`codex` runs `cw codex run --stage plan`: one `codex exec` turn using the developer’s
sandbox and approval settings with no cw timer (ADR-0014). The turn reads the
ticket, writes the plan to `.cw/plan-draft.md` and its open questions to
`.cw/plan-questions.json`, and posts its own comment (#4601). cw's read-only guard
refuses any other change. Its `-o` document is
`{sentinel, settlements, posted_comment_ids, post_failure_reason}`; the plan text is
never in it. cw, outside the turn, does everything else:

- **Inputs.** The prompt is A3's plan render plus the codex addendum, then the
  binding resolutions cw holds, the comment ids sessions reported as their own,
  on a resume the persisted `.cw/plan-draft.md` led by the park ordinal, the
  settled item ids and the round counter cw computed, and the posting commands.
  It does not carry the ticket: the turn reads the body and comments itself, with
  `gh` on GitHub and through the MCP server `bindings.tickets.mcp.codex.server`
  names on any other tracker, then runs `cw ticket snapshot` to learn which of
  them bind. A turn that cannot read the ticket stops `plan_missing_context`,
  naming the tool that failed. `queue_metadata` is read by the model from
  `.claude/cw-context.json`. The turn has every MCP server and tool your Codex
  configuration enables (#4594). With no usable server name, or an
  `ABSENT`/`DISABLED` reading, the run
  blocks `tracker_mcp_unavailable_pre_dispatch` before launching
  (`UNKNOWN` fails open). The dispatch gate parks the same rows before spawn
  when the client opts in.
- **Command docs.** The render reads cw's own copy of
  `auto-dev-plan.md`: the wheel ships it as package data
  (`cw/data/commands/`, a hatch `force-include`; CI's package-smoke job pins
  it), and a source checkout reads `.claude/commands/`. Never the client
  worktree and never `~/.claude/commands`. Neither present, or a render
  error, blocks `plan_missing_context` with no turn launched.
- **The two authored files.** The turn needs a writable worktree (see [Codex
  Sandbox](../config/CONFIG_REFERENCE.md#codex-sandbox-inherited)); a draft or
  questions file it cannot write blocks `plan_draft_unwritable`, naming the write.
  cw takes the draft over only when the turn is accepted, and otherwise puts the
  earlier draft back, keeping any differing bytes it replaces as a `.bak-` file
  beside the draft. Bytes it cannot back up are never replaced. A review revision that gate set B refuses is put back the
  same way, and so is one a format re-emit turns back into the reviewed plan
  (`codex_plan_artifact_missing`, unless every asked finding was disputed). It
  also keeps a copy of the pre-turn draft under
  `state_dir()/plan_turn_drafts/`, so when the driver is killed mid-turn the next
  dispatch restores that draft first. A draft cw cannot put back keeps that copy
  for the next dispatch too: the result carries no `plan_draft_fingerprint` and
  the friction token `plan pre-turn draft not restored: ...`. A resolutions
  revision that gave no plan then blocks `agent_block` without recording the
  attempt or revoking the approval, like a killed turn. When the questions file and the sentinel
  disagree, the file wins, because the posted item numbers come from it; the
  friction token is `plan questions mismatch: ...`. A request for approval
  (`plan_pending_approval` or `review_pending_approval`) beside a listed question
  is read as the matching `ambiguities_pending_resolution` or
  `premises_pending_verification` park, so dispatch cannot advance it unanswered
  (friction token `plan approval status read as ...`). A `stage_complete` beside
  any listed question is refused instead (`codex_plan_gate_failed`, gate
  `plan_questions`).
- **Gates and stations.** cw parses the sentinel strictly and stamps its own
  fields (`stage1_plan`, null branch/fork point/PR, `lines_actual` null, the
  fingerprint it computes). Gate set B checks that the turn left a plan (a
  missing or empty draft, or a review revision that changed nothing, is
  `codex_plan_artifact_missing`; a resolutions revision that changed nothing is
  `agent_block`), a `## Files Modified` section and exactly
  one `**Scope tier:**` line matching the sentinel's tier
  (`codex_plan_gate_failed`, the gate named in `details`). A large
  `stage_complete` without approval evidence bound to this plan parks
  `plan_pending_approval`. The only evidence is a row approval whose fingerprint
  equals the plan's (see the "Approval evidence (#3465)" bullet below). Then cw runs the Plan Reviewer and the Plan
  Soundness Reviewer as read-only per-role turns: a `degraded` or `failed`
  document, or a rejected finding, blocks `plan_unreviewable` /
  `plan_unsound` with the findings in `blocker.details`; only a model
  capacity failure is retry-eligible. One exception (#4250): the Plan
  Soundness Reviewer may degrade on a confirmed-missing optional repository
  document (today only `ARCHITECTURE.md`) when its verdict is `NO_ISSUES`, it
  has no findings and every cause is a `missing_document` cw confirms (absent
  from the worktree by `lstat` and untracked at `HEAD`). The plan passes, and
  `friction_highlights` carries `plan soundness degraded passed (optional
  document missing): <document>`. A present document, a `RISK` or `MUST_FIX`
  verdict, a rejected finding or any other cause still blocks. A blocking
  Plan Reviewer finding gets up to three revision turns (see "Review rounds"
  below). Each edits `.cw/plan-draft.md` in place, posts the new draft and returns
  `{posted_comment_ids, post_failure_reason, blocker, disputes}`. The draft must
  change unless the turn disputes every finding it was given. The Working-plan
  rule, gate set B, the approval check and the stations then run again; a Plan
  Soundness `MUST_FIX` blocks
  `plan_unsound` at once, with no revision. A finding that persists blocks
  with the draft fingerprint (`stage.errored` `error_kind:
  plan_revision_failed` when a revision ran). cw stamps both sign-off markers into
  `.cw/plan.md` from clean verdicts only. On a park the stations are advisory.
  A station that finds a `MUST_FIX` posts it itself under `## Blocking Review
  Findings`, on either kind of run. The park comment is posted before the stations
  run, so it carries no findings.
- **Findings ledger (#4245, RFC 0024 P1).** Every codex PLAN exit that ran
  the stations records the Plan Reviewer's findings (never Plan Soundness's)
  in `state_dir()/plan_ledgers/<client>/<ticket>/<sha256>.json`; the row's
  `plan_ledger_digest` names the current file. A file that is missing,
  tampered with or unreadable blocks a binding review `codex_error` with
  details `plan ledger untrusted: <missing|mismatch|invalid|too_new>`
  (`retry_eligible: false`), before any revision turn or `.cw/plan.md` write;
  requeueing hits the same block. On an advisory review (a park) no ledger
  failure blocks, on either lane (#4397): an untrusted file, or a write that
  is refused (over a size or count cap) or fails (disk error, lock timeout,
  the row moved underneath it), leaves the previous ledger and digest in
  place, truncates nothing, and puts `plan_ledger_not_recorded: <error class>`
  in `friction_highlights`. A ledger that cannot be read before the Plan Reviewer runs adds
  `plan_ledger_context_unavailable: <error class>` on either kind of review,
  and the reviewer still runs. Since #4254, the same failure on
  a binding review (the Plan Reviewer review that gates the plan, including
  the one after each revision) blocks `codex_error`, `retry_eligible: false`,
  details `plan ledger not recorded: <error class>`, with no `.cw/plan.md`
  written. A published plan completes the
  lineage; the next PLAN starts a new one that carries every unresolved
  `SHOULD_FIX` and `decision` finding forward as `carried_obligations`.
  There is no recovery command yet (#4291): the only supported manual recovery for
  an untrusted ledger is `cw dev-queue remove <T> -c <C>` and re-adding the
  ticket, which discards the row's other state too.
  Both lanes emit `plan.ledger_recorded` best effort after committing a review,
  revision or decision park. A failed event never fails the ledger write.
- **Review rounds (#4254, RFC 0024 P3).** The binding Plan Reviewer review
  runs on a delta basis: its prompt carries the whole plan, the ledger and the
  changed sections.
  - **Rounds.** Up to 3 revision turns (the revision after a `resolve`
    resolutions turn is not charged). Each binding review advances the
    ledger round. The reviewer returns one status per open ledger id (`open`
    or `resolved`), and `reopened` with a cause for a resolved id a change
    broke again. A missing, duplicate or unknown status, or `open` on a
    resolved id, blocks `plan_unreviewable` with `Plan Reviewer returned
    invalid statuses: ...` and no revision. After a transient
    `plan-ledger context` failure with open findings, `record` can block
    `plan_unreviewable` for invalid statuses; the
    `plan_ledger_context_unavailable: <class>` token in `friction_highlights`
    shows the cause. A single `resolved` on an already
    resolved id is ignored and adds the friction token `plan status ignored:
    Plan Reviewer <id> reason=already_resolved`.
  - **Disputes.** The reviser may return `disputes: [{id, evidence}]` for a
    finding it holds is wrong. A disputed finding stays open and blocking
    until the reviewer resolves it. A dispute for an unlisted, duplicate or
    blank id is ignored with a `plan dispute ignored:` token.
  - **Delta basis.** After the first binding review, a new finding in a
    section the revision did not change, with no cited cause, is downgraded
    `MUST_FIX` to `SHOULD_FIX` and does not gate (friction token
    `plan delta downgrade: Plan Reviewer <id> reason=outside_changed_sections
    MUST_FIX->SHOULD_FIX`; a reopening without a cause is
    `reason=reopened_without_cause`). Citation findings and a first pass
    still gate. This is separate from the rule classifier's
    `plan rule downgrade: ` token (see **Rule bar.**).
  - **Rule bar (RFC 0024 P10).** A `MUST_FIX` the closed rule list does not
    support is recorded at effective severity `SHOULD_FIX` with a
    `plan rule downgrade: ` token. Since v1.131.0, `RULE_BAR_ACTIVE` is
    enabled in `cw.plan_ledger._review` for both PLAN lanes. Restart
    `cw dev-queue serve` after upgrading. Existing ledgers remain intact.
    After restart, an open downgraded gap stops blocking,
    `approve` and the auto-adopt recipe stop treating it as pending, and it
    stays an open implementation obligation. A stored deadlock on such a
    record clears at the next binding review.
  - **Deadlock.** A blocking finding whose section is unchanged across two
    post-revision reviews, or whose dispute is held twice (counted within one
    ledger lineage), parks `plan_review_deadlock` (not retry-eligible). The
    `blocker` details carry the reviewer's evidence, the planner's dispute and
    the rule that fired; cw posts no comment about it. A finding still open after the third revision parks
    `plan_review_unconverged`.
  - **Release.** `cw dev-queue resolve <T> -c <C> --file <decisions.md>`
    releases a deadlock: the resolution text reaches the reviewer and the
    reviser, and the stuck and dispute counters of the deadlocked ids reset.
    The text must differ from the previous resolution, or nothing is
    appended and the deadlock repeats. A finding the reviewer resolves
    clears the deadlock with no `resolve`.
  - **Open decisions.** At the first binding review that leaves an open
    `decision` finding (any severity, carried ones included), after the
    deadlock check and before any gap revision, the codex PLAN stage parks
    `ambiguities_pending_resolution` with `next_actions:
    ["user_resolve_ambiguities"]`. No turn writes this park, so nothing posts
    it: the result carries the friction token `plan decision park not on the
    ticket: <n>`, and the `session.needs_attention` breadcrumb gives the command
    that prints it. Post it from the orchestrator session:

    ```bash
    body="$(mktemp)"
    cw plan-comment <T> -c <C> --decision-park > "$body"
    cw post-comment <T> -c <C> --body-file "$body"
    ```

    On a tracker other than GitHub, add `--emit-only --out-dir <dir>` to
    `cw post-comment` and post each file it writes with the tracker's own tool.
    The comment carries every open decision as a numbered item (numbered from 1,
    separate from the ledger finding ids) with alternatives `(a)` (the reviewer's
    suggested fix) and `(b)` (other: see the resolution text), then a `###
    Decision park <n>` line naming the park's ordinal, the item ids to answer and
    the current draft. Open gaps stay open on the ledger and are
    not revised first; no advisory station runs and the scan round counter is
    not charged. The resumed dispatch gets a fresh revision budget.
  - **Answering a decision park.** Record the choices with `cw dev-queue
    resolve <T> -c <C> --file <decisions.md>` and re-dispatch. Start each answer
    line with the item id the park prints (`A1: (b)`, or `R2.A1: (b)` from the
    second park on). While the park is not on the ticket, cw rejects a settlement
    whose source does not name the exact id. The reviewer's
    `resolved` on a decision counts only when, in the same dispatch the
    reviewer runs, the PLAN turn settled that park's item from a source newer
    than the park, claimed against the decision park itself.
    Otherwise the status is recorded `open` with the friction token `plan
    decision answer unattributed: Plan Reviewer <id>
    reason=no_attributable_answer` and the decision re-parks under the next
    ordinal (items `R<k>.A<n>`), so print and post the new park as above and
    answer that one. A settlement
    accepted in a dispatch that then ends in a scan park is not carried
    over. A partial answer re-parks the remainder, renumbered from 1; the
    first answer to an item stands, and a changed answer reaches the stage
    as the reviewer reopening the decision.
  - **Park ordinals.** Parks are numbered in the order they appear on the
    ticket, and two parks with the same text count once. A decision park keeps
    the ordinal the ledger gave it, posted or not and however late it is posted,
    so the ids it prints stay valid. A scan park posted after the decision park
    was recorded is numbered on from it: one later park has the decision park's
    ordinal plus one, two have it plus two. This holds whether the decision park
    is on the ticket or was never posted.
  - **Answering a claude-lane decision park.** On the claude-native plan
    lane, `plan-ledger record` ties a `cw dev-queue resolve` entry to the
    decision park the row was parked on, whether or not the worker writes its
    settlement line. Start each answer's line with the item id the park
    lists.
    - A one-item park is answered by any non-empty resolution recorded on it.
    - A larger park is answered only for the items the text names. A line
      names an item when, after heading, list and emphasis markers, it begins
      with the exact id: `A1: (b)`, `- A1) (b)`, or `## A1: which store?`
      with the answer below it. From the second park on the id is `R<k>.A<n>`
      (`R2.A1: (b)`). The answer runs to the next line naming another item.
    - `## 1. Config key name`, an id in the middle of a line and a quoted line
      (`> A1: ...`) name nothing on a larger park. Neither does an empty
      answer. An item no resolution names needs the worker's settlement line
      and `--park-comment`, or it re-parks.
    - One resolution that names an item, then another item, then the first
      again with different text answers that item with neither text, and the
      settlement line does not count either. It re-parks; answer the new park.
      Otherwise the newest resolution naming the item decides.
    - A decision from an advisory run is in no decision park. Only a line
      starting with its ledger id (`PF-<lineage>-<n>: <answer>`), in a
      resolution recorded after the finding, answers it. A decision carried
      into a new lineage or reopened is not answered this way; it parks.
    - cw does not read the prose. It does not notice `A1: (a)` followed
      directly by `A1: (b)`, a named answer that says "not decided yet", or
      the second id in `A1 and A2: (b)`. The Plan Reviewer still decides
      `open` or `resolved` for every item.
    - Binding rests on the session the row was parked under. It does not prove
      the operator saw the question: a resolution recorded on a one-item park
      whose comment never posted still binds.
    - The same text sent for two successive parks is not appended the second
      time, so it never binds to the second park. Word the answer differently.
  - **Unanswered requeue.** A re-dispatch with no resolution newer than the
    park, no unapplied resolutions source and no tracker delta re-emits the
    same park with no model turn. It posts nothing; the `plan decision park not
    on the ticket: <n>` token returns while the ticket does not show the park.
    Only GitHub skips the model turn. On any other tracker the stored snapshot may
    be stale, so the turn and the reviews run. When after them nothing answered the
    park (every item still open, no resolution newer than it, no unapplied source,
    no body change), no newer park is posted, they added no new MUST_FIX finding,
    and the same decisions are open, cw repeats it under the same ordinal, so the
    ids already printed still answer it. A lower-severity remark does not change
    the number. The `plan decision park not on the ticket` token still follows
    only an unposted park. Otherwise the decision parks again under the next
    ordinal.
  - **Decision lines.** A deadlock block still lists the open decisions
    under `Plan Reviewer open decisions:`, ending with the `resolve` command.
    Decision lines read `- Plan Reviewer (decision) [...] <id> ...`, so
    `cw usage-report --flow` counts the `- Plan Reviewer [MUST_FIX] ` gap lines under all
    three plan-review reasons (`plan_unreviewable`, `plan_review_unconverged`,
    `plan_review_deadlock`) and never a decision line.
  - **`cw dev-queue approve`.** A PLAN row whose ledger is pending (an open
    blocking gap or open decision, or an unreadable ledger) on a codex or
    claude-native PLAN lane is re-queued at PLAN even with a signed plan comment; the approval is
    recorded on the row but does not clear the ledger. The auto-adopt gate
    recipe does the same and records `plan_ledger_pending: True` in its
    event. The claim-time approved-draft bypass is also skipped.
  - **Lane with no plan-review backend.** If a reviewed plan's ledger is
    pending and the row's PLAN lane runs a backend with no plan-review lane
    (opencode), no run on that lane can clear the ledger: `approve` refuses
    with nothing changed, and the auto-adopt recipe skips the row (and the
    park pages the operator). Either set the lane's PLAN backend to `codex` or
    `claude-native` (or, while the row is PENDING, move it to such a lane)
    and run `approve` again, or override with `cw dev-queue
    requeue <T> -c <C> --stage impl` (needs a signed-off plan and no returned
    plan awaiting signature).
  - **Upgrade.** The ledger schema is 2. Findings recorded under schema 1 are
    record-only: they stay in the ledger as history but do not gate, and the
    next binding review is a full read that records what still applies. Restart
    `cw dev-queue serve` after upgrading: an older cw reads a v2 ledger as
    `too_new`. The optional `decision_park` field and the `revisions_used`
    count are additive and keep schema 2, but a cw older than them reads a ledger this cw wrote as
    `invalid`, not `too_new`, so upgrade every cw that dispatches or serves
    the queue together.
  The ledger's open SHOULD_FIX findings now reach implementation and code review
  (#4255, RFC 0024 P7): an IMPL run that cannot read the ledger blocks
  `impl_failed` with details `plan_obligations_unreadable: <reason>` (the codex
  lane before its turn, the claude-native lane from the `plan_obligations` key
  of `.claude/cw-context.json`), and a review prompt shows a "could not be
  read" line instead of the list. The manual recovery is the same. An
  obligation that needs a file outside the plan's files is left untouched by the
  worker. The orchestrator reads it in the IMPL session's recorded result, as
  `next_actions` entries `scope_owner_plan_obligation: <id> <path>`
  (`stage_complete` only) and `friction_highlights` lines
  `plan_obligation: <id> out_of_scope: <path> <reason>`, with
  `cw session result <session-id> --field next_actions --field
  friction_highlights`. Nothing in cw acts on them automatically.
- **Format re-emit (#4247, RFC 0024 D-P8).** A codex PLAN whose text fails only one of `scope_tier_line`, `files_modified_heading` or `working_plan_heading` gets one re-emit turn per dispatch, shared across revisions. It edits `.cw/plan-draft.md` in place and posts the result. cw accepts the re-emit only when it keeps every line but the named fixes and every gate passes on it; otherwise the original text and its block stand. The re-emit is not charged as an unproductive attempt, and its tokens are recorded under the PLAN stage.
- **Artifacts and resume (#3464).** cw owns the leading bookkeeping block of
  `.cw/plan-draft.md` and renders it in grammar order on every write (a fresh
  draft starts at `<!-- plan-stage-scan-round: 0 -->`). A resumed round reads
  the tracker state from this run's live GitHub snapshot (never the row's
  stored one) or, on any other tracker, the row's stored snapshot, and
  computes the resolutions source itself (`row:<N>:<sha>` first, then a
  body section that binds, then the newest binding marker comment by snapshot
  order). The source is an identity only: the turn, its revisions and the Plan
  Reviewer get the ticket's resolutions and the row entries together, and the
  row wins point by point. A hardening edit made after a row answer is not a new
  delta; record it with `cw dev-queue resolve`. A new source is a delta: a comment or body delta revokes the row
  approval first (`resolutions_source: codex_plan_resume`), then takes a
  15-minute attempt lease and one revision turn; a row delta revises first,
  keeps an approval whose fingerprint still matches, and resets the round.
  Revocation needs positive evidence: an applied comment or body source the
  snapshot does not show never revokes. When the row's
  `plan_approved_fingerprint` (from `cw dev-queue approve`) equals the draft's
  fingerprint and the draft has a `**Scope tier:**` line, the fast path on GitHub
  takes the draft with no turn at all (`s1_ambiguity_scan_skipped`,
  `reason: approved_fingerprint_match`) and cw synthesizes the sentinel. On any
  other tracker the turn runs first, because only it can refresh the snapshot
  (#4601). When it raises no new question, cw reads a pending-approval status as
  `stage_complete` (friction `plan approval status read as stage_complete: the
  resumed draft is approved`) and then compares fingerprints: an unchanged draft
  completes, a changed Large draft parks for a new approval. cw reads the ticket
  again after every scan turn, and that reading decides settlements; off GitHub, a
  snapshot the turn did not refresh adds `plan ticket snapshot not refreshed: ...`. cw
  counts each EXIT park round (resetting on a tracker or row delta) and at
  N=2 blocks `ambiguity_scan_unconverged` through the consolidated park; a
  `PENDING` deferred stub blocks `deferred_stub_unresolved` the same way. cw
  validates the turn's settlement claims and writes the `plan-stage-settled`
  lines itself.
- **Resume limitation.** The stops below that depend on a stored snapshot come
  before the turn on GitHub and after it on any other tracker, where cw puts the
  pre-turn draft back first so the approval still refers to the draft on disk
  (`agent_block`, naming the stored copy, when it cannot be put back).
  With no readable snapshot (a failed GitHub fetch, or
  a non-GitHub tracker with no stored snapshot), the operator comments and the
  pre-flight resolutions comment and body are all unobserved and fail closed: no
  fast path, no fingerprint persisted. On
  GitHub, when cw cannot record a snapshot and the ticket carries the resolutions
  marker, the round blocks `plan_missing_context`, retry-eligible, before any
  turn: no plan is written, the approval stands, and row entries do not lift it.
  The `codex plan: ticket snapshot not recorded` warning names the error. The row channel (`cw dev-queue resolve`) works on
  every tracker. When the persisted applied source is a comment or body
  section, the round parks `blocked` `agent_block`, retry-eligible, with the
  approval standing (on GitHub with no scan turn): re-dispatch once the snapshot is
  readable, or record a row resolution with `cw dev-queue resolve`. On a
  non-GitHub tracker the resume checks before the turn read the stored row
  snapshot with no freshness check, so a new comment is first seen by the turn.
- **Git exclusion.** `.cw/` is git-excluded, so the artifacts never
  make the worktree dirty for crash recovery. A crash before dispatch
  stamps `stage_base_ref` has no `origin/<branch>` to fall back to on a
  first PLAN, so it parks as a git error rather than requeueing.
- **Posting (#4601).** Each PLAN turn posts its own work and cw posts nothing.
  - **What a turn posts.** `cw plan-comment` renders the comment from the files
    the turn wrote, and the turn posts it with `cw post-comment`. The text is the
    `## Pending Verification Scan` park when a question is open or when a Large
    draft has no row approval of exactly that text. Otherwise it is `## Draft plan
    (unreviewed)`. A Large draft the row already approves that has open questions
    gets the park without the "Approval requested" section. Revision and re-emit
    turns post the draft only (`--plan-only`).
  - **A failed post.** It never blocks the stage. The result carries
    `posted_comment_ids` and `post_failure_reason`, a turn that exited nonzero
    after writing a valid report included. When cw reads the ticket after a turn,
    those ids are claimed like the row's, so a turn cannot cite its own comment
    as an operator answer. Such a claim never removes a resolutions comment that
    bound before the turn launched. When a plan awaiting approval
    is not on the ticket, the attention event's breadcrumb names the draft file.
  - **Outcomes that are not posted.** What cw decides after a turn, and every exit
    with no turn, posts nothing: the reviewed `.cw/plan.md`, a gate or review
    block, a deadlock, an unconverged scan, a decision park, the approved-draft
    fast path. Read them with `cw session result <session-id>`.
  - **A comment cw did not accept.** A turn that cw rejects or that is retried can
    leave a comment on the ticket. The `Draft fingerprint:` line tells which draft
    it shows.
  - **Recovery.** `.cw/plan.md` in the reused worktree and cw's own plan copy
    (#4600) are the durable copies. Outbox recovery reads only the `codex-plan`
    entries written before this change, never a ticket comment.
- **Approval evidence (#3465).** A large codex PLAN is approved by `cw dev-queue approve` only, and only while the plan's fingerprint equals the one that approval recorded. No ticket comment approves a plan (#4654). An answer or a revision that changes the plan needs a new approval.
- **Origin sync (#3465).** Before a codex PLAN turn, cw fetches the default branch once (60-second bound, fails open with a WARNING). A local default branch that is ahead of or diverged from origin blocks `local_main_diverged_from_origin` at `stage1_pre_flight`; behind-only is re-read three times at 30-second intervals before it blocks.
- **Deferred.** The operator-answer fold and the ticket-quote pre-pass (#3909), and the Stage-0 dependency check before a codex PLAN turn (#3912).

**Codex IMPL (#3061, RFC 0018 C2).** A lane whose IMPL stage resolves to
`codex` runs `cw codex run --stage impl`: one `codex exec` turn under the
sandbox the developer's codex configuration selects (cw passes no `--sandbox`,
#4253; it must allow writing the worktree and a temporary directory, network
access, and reading and commenting on the ticket) with no cw timer (ADR-0014).
The turn reads the ticket, edits the worktree, posts its own comment and returns
`{sentinel, posted_comment_ids, post_failure_reason}` (#4602); it never stages,
commits or pushes. cw does everything else:

- **The session reads and posts (#4602, RFC 0028 P2).** Before it edits, the turn
  reads the ticket and its comments with the read its Bindings section names and
  passes them to `cw ticket snapshot`. cw launches no courier and needs no stored
  snapshot. A turn that cannot read the ticket stops `plan_missing_context`,
  naming the tool. The turn posts one comment after its last edit, or to report
  its own block: it says the edits are made and claims no commit, push or gate
  result, because those come later. It names every plan gate a recipe released,
  except on a regressed round. The gate repair turn posts nothing, and a block cw
  builds after the turn is not posted: read it in the session result. The comment
  ids, or the reason a post failed, are on every result once the turn has run. A
  failed post never changes the status.
- **Inputs.** The prompt is A3's impl render plus the IMPL codex addendum, then
  the comment ids sessions reported posting, the
  approved plan (`.cw/plan.md`), on a repair
  row the review report as an untrusted-data section, a default-branch merge
  note when one applies, and the plan's "Files You May Change" fence (on a
  conflict turn, started or adopted, the list also names the conflicted files;
  the fence itself is not widened), the posting commands and the Bindings block. A
  missing `.cw/plan.md` is recovered first. A row with `plan_copy_fingerprint`
  set recovers from cw's own copy only (**cw's plan copy**, #4600). Any other
  row recovers from the newest `codex-plan` outbox entry (the `plan_recovered:
  outbox` friction token), never from a ticket comment (#4654). `plan_missing` blocks only when recovery also finds
  nothing, and an adopted repair entry (`review_feedback` and `branch` both set)
  never blocks here unless that field is set. A `recover-red-pr` row has no
  `branch`, so it is not a repair entry and attempts recovery like any other row.
- **Merge target (RFC 0020 A1, #3781).** The worker's context carries the row's base as top-level `base_branch` (the row's `base_branch`, else the client's `default_branch`), always a non-empty string. claude-native and codex deliver it (codex from RFC 0020 S3b, #3840); opencode refuses a row with a non-null base before any agent runs (`base_unsupported_backend`).
- **Pre-turn guards.** The worktree must be on the row's branch
  (`queue_metadata.branch`, else `<prefix>/<ticket>`). A dirty start parks
  `codex_fix_dirty_start` with no turn.
- **Re-entry on a branch that already carries work (#3529).** cw classifies the
  entry: `fresh` (no commits ahead of the fork point), `s2_implementing`
  (commits ahead, HEAD lacks the `Auto-Dev-Stage: impl-complete` trailer) or
  `past_s2` (HEAD itself carries it). It runs `check_impl_guard_staleness.py`
  (only a regress into IMPL makes the branch stale, never a ticket comment; an
  absent script is friction, a stale marker parks
  `impl_failed` `Pre-Stage Detector Guard: HEADLESS BLOCK`). `s2_implementing`
  resumes: the turn runs on top of the existing commits (`impl_resumed_from`
  friction, a `Resume (existing branch work)` prompt section, gate 2 also
  scope-checking the earlier commits; the turn reads the ticket comments itself,
  as context). `past_s2` and not stale advances with no turn on GitHub or an unset
  tracker: cw pushes
  HEAD, verifies origin's tip and stamps `stage_complete` from git facts
  (`impl_advanced_past_s2` friction, pessimistic health); stale resumes. On any
  other tracker, a client whose `tickets` binding is MCP included, that branch gets
  a turn instead (#4602): the turn reads the ticket and may change nothing, and cw
  then runs the gates, pushes HEAD and completes with no new commit. An
  advance whose base conflicts resumes instead (#4145), and cw merges the commit
  that probe saw without probing again, so a parked-then-requeued
  row resolves the conflict in one turn; a failed fetch keeps the advance with
  `merge_probe_unavailable` friction. Before any `stage_complete`, cw probes
  HEAD against `origin/<base>` again without fetching, because the base can move
  during the turn or its gates: a conflict parks `impl_failed` naming the files,
  and an unavailable probe is logged and completes. A
  resumed turn that changes nothing parks `impl_failed`
  (`resume_turn_made_no_change`), except the complete branch above. Repair rows and REVIEW-regressed rows whose
  findings are delivered keep their own work order. A failed push leaves a
  local commit that the next arrival advances or resumes.
- **Unconcluded merge (#3529).** A regress into IMPL that arrives with
  `MERGE_HEAD` set (FINALIZE's refresh left a conflicted merge of
  `origin/<base>`) is adopted: the turn resolves the conflicts and cw's one
  commit concludes the merge (`impl_unconcluded_merge_adopted` friction). Before
  anything is staged, cw refuses a conflicted file that still holds conflict
  markers and a conflicted path that is still unmerged with unchanged content;
  after the commit it checks `MERGE_HEAD` is gone. All three park `impl_failed`
  with a `merge_in_progress:` prefix. A merge with no regress signal parks
  `merge_in_progress` too. The dispatch backstop
  (`unconcluded_finalize_regress_merge`) is lane-agnostic and also covers the
  codex lane. Every conflicting row's own default-branch merge (repair or not,
  #4145) also gets the two
  pre-staging guards (conflict markers, an untouched unmerged path), because
  its merge outcome now records the conflicted paths. cw does not start that
  merge when it would overwrite a worktree file `HEAD` does not track (git
  silently replaces an ignored one): the row parks `impl_failed` naming the
  paths. Move or remove them, then a plain `cw dev-queue requeue <T> -c <C>`
  re-runs IMPL, including on a row with review feedback: nothing was merged, so
  the reviewed head still holds. The one exception is a row with no review
  feedback whose open PR it did not adopt and which already reached REVIEW or
  FINALIZE (a plain requeue parks it `stale_dispatch_gate`); release it by hand
  as below. The `impl_failed` block of a codex run whose base moved into conflict
  during the turn differs, because the turn has moved `HEAD`. A plain requeue
  re-runs IMPL there too, except on a row with review feedback, or with an open
  PR on a row that already reached REVIEW or FINALIZE. The hand release is: merge
  the base branch, push, then `cw dev-queue requeue <T> -c <C> --stage review`
  (`--stage finalize` on a lane with no review stage).
- **The plan is pinned across the turn (#3920).** `.cw/plan.md` is git-excluded,
  so a turn's edit to it would be invisible to the diff and survive a refusal.
  cw records the plan just before the turn and restores it right after, even
  when the turn raised. A turn that changed it is not parked for that alone: the
  work is judged against the original plan and the `impl_plan_edit_reverted:`
  friction token is added (`backup=ok` when the turn's version was kept as
  `.cw/plan.md.bak-<ns>`; a symlink is replaced and its target never written or
  copied). A restore that fails (a directory at the path, a symlinked `.cw`)
  parks `impl_failed` with `could not restore` in `details`; restore
  `.cw/plan.md` by hand before the requeue. Gate 2 measures a scratch copy of the
  plan text, never the live file, with the worktree's `pyproject.toml`
  thresholds copied beside it, so a `.cw/pyproject.toml` the turn wrote cannot
  raise the allowance.
- **Gates, in order.** Gate 1 parks `empty_diff_blocked`
  (`empty_diff_no_commits`) on an empty net diff against the fork point; the
  plan fence parks `codex_fix_scope_drift`; on repair rows the growth guard
  (`codex_fix_loop_growth_guard_enabled`, 40 net lines) parks
  `codex_fix_growth_budget_exceeded`; gate 2 runs
  `check_plan_scope_conformance.py` and parks `plan_scope_drift` (a stale or
  unmarked script, below `cw-script-version` 4, parks `impl_failed`); then the
  repo's quality gates park `impl_failed` with the gate output, except that a
  red gate that only rewrote its own touched files is re-run once and accepted
  (`codex_fix_gate_autofixed` friction on success; a rejection parks
  `impl_failed` with the original gate output). Gate 2 is
  skipped with friction on a repair row with no plan. Gate 4 then runs
  (below). Gate 3 (re-run the claimed test command) does not apply: the turn
  makes no test claim and emits no Completion Artifacts block, and cw already
  runs the repo's declared gates itself. Known limit: a repo whose gates
  declare no test command gets no test run in codex IMPL. Gate 5
  (`impl_no_incremental_commits`) does not apply either: cw makes exactly one
  commit by design, refused turns are pinned under `refs/cw/refused-cycles/`,
  and re-entry handles existing branch work (#3529).
- **Gate 4: ruff and mypy on the touched Python files (#3531).** It runs after
  the repo gates and before cw's commit, in a detached `cw-gate-wt-impl-*`
  worktree under `CW_GATE_ROOT` (else `/var/tmp`) checked out at a dangling
  snapshot commit of the staged tree (parents `HEAD` and any `MERGE_HEAD`); no
  ref moves. The checked files are every `.py`/`.pyi` the branch changes since
  `merge-base origin/<base> <snapshot>`, earlier commits included, deletions
  aside.
  - *Applicability* comes from the gate commands pinned before the turn. A
    command segment declares a tool when it names it and is not a `make` or
    `pre-commit` run, so wrapper-declared gates (`make lint`, `pre-commit
    run`) skip gate 4 with `impl_gate4_skipped_no_gate_declared`, unlike
    claude-native, which re-runs ruff and mypy directly. A tool is checked
    only when a declaring segment runs it through `uv run`; a tool declared
    only some other way (bare, `uvx`, `poetry run`) is skipped with
    `impl_gate4_launcher_unsupported: <tool>`. A tool that is not declared at
    all is skipped with `impl_gate4_ruff_not_declared` or
    `impl_gate4_mypy_not_declared`. A turn that touched no Python file runs no
    tool.
  - *Environment.* cw's own ruff, mypy and debt-record commands run at the repo
    root as `uv run` plus the declaring segment's `--extra`, `--all-extras`,
    `--group`, `--all-groups`, `--with` and `--python` options (`--opt value`
    or `--opt=value`) and its `--frozen`, `--locked`, `-q`, `--quiet` and
    `--no-progress` flags. When cw cannot reproduce the declaring command (an
    earlier `cd`, `pushd`, `export` or assignment, an assignment prefix,
    `--directory`, `--project`, `--package`, `--env-file`, `--no-sync`,
    `--no-dev`, `--offline`, any other `uv run` option, an option value that
    needs shell expansion, or a relative-path `--with` or `--python` value, one
    starting with `.`), it does not run that tool:
    `impl_gate4_launcher_unsupported: <tool>`. The gate worktree holds only
    tracked files, so an untracked `.env` or `.venv` is absent there. Of
    several declaring segments, one cw can reproduce wins, the first in gate
    order. Baseline commands run verbatim, so only their debt record is skipped
    this way.
  - *Baseline states.* Candidates are `mypy-baseline.txt`,
    `.mypy/baseline.json` and any `--baseline-file`/`--baseline-path`
    argument, tracked at the fork point. Those arguments, and the consumer
    match below, are read only from command segments that name `mypy` or
    `mypy-baseline`, so another tool's baseline option does not count.
    **Detected** (a candidate is tracked and a pinned command matches
    `mypy-baseline filter` or `--baseline-file` in such a segment):
    cw runs each such command verbatim in place of plain mypy
    (`impl_mypy_baseline: file=... cmd=...` friction); any non-zero exit parks.
    **Consumer unknown** (a candidate is tracked, no pinned command consumes
    it): the mypy check is skipped with
    `impl_gate4_mypy_skipped_baseline_consumer_unknown: <files>`, so cw never
    applies a stricter standard than the repo's. **None**: plain `uv run mypy
    --no-pretty --no-color-output --hide-absolute-path <files>`. In both
    tracked states the baseline file may not gain lines since the fork point
    (a growth parks, "a suppression that needs explicit approval"), even when
    no Python file was touched. To declare a baseline, put the `uv run`
    pipeline (for example `uv run mypy src/ | uv run mypy-baseline filter`) in
    the repo's CLAUDE.md `## Quality Gates` block so `detect-gates` reports it.
  - *Mypy attribution (no baseline).* Exit 0 passes. Any `error:` diagnostic in
    a touched file parks with those lines, the quoted rule "fix every mypy
    error in touched files, pre-existing ones included" and the touched file
    list. Exit 1 whose every diagnostic is in an untouched file passes with
    `impl_gate4_mypy_untouched_only: <files>` and a WARNING. Exit 2 and above,
    or a failure with nothing parseable, parks. Limit: an untouched-file error
    newly exposed by this diff is not attributed to it (claude-native's
    transitive rule); the repo's own mypy gate still covers its configured
    scope, and nothing covers it outside that scope. The strict-override
    check is not mechanized.
  - *Baselined-debt record.* After the baseline commands pass, cw runs plain
    mypy once more and merges one `SHOULD_FIX` entry per touched file with
    errors into `.cw/deferred-findings.md`, skipping a file that already has
    one. Only a file with entries in a baseline file at the fork point (an
    exact repo-relative path in `mypy-baseline.txt` or `.mypy/baseline.json`)
    is recorded. A touched file with errors and no entry (a new file, or one
    outside the baseline command's scope) gets no record and does not block:
    `impl_gate4_baseline_uncovered: <files>`. The record never blocks: a
    malformed artifact is left untouched with `deferred_findings_unparseable`,
    any other failure is `impl_baselined_record_failed`.
  - *`tests.prepare`* is read before the turn from the default branch
    (`origin/HEAD`, else `origin/<default_branch>`), never from the turn's
    tree, and runs first in the gate worktree (`bash -c`) only when ruff or
    mypy will run. Unreadable or failing parks.
  - *Parks* are `impl_failed`, `retry_eligible: false`, with `blocker.details`
    starting `Step 2.5 gate 4 failed:`; nothing is committed or pushed, the
    edits are pinned and the tree reset. A gate setup failure (snapshot,
    merge-base, `worktree add`, an unusable `CW_GATE_ROOT`) is `gate setup:
    <why>`. Every command runs through the repo gates' runner (scrubbed env,
    a private `TMPDIR`, `codex_fix.gate_slow` at the gate's ceiling, no
    timeout). A leftover directory logs `impl_gate4_worktree_leftover`.
- **Gate repair turn (RFC 0024 I1, #4248).** A red repo quality gate, or a gate 4
  ruff or mypy failure on the touched files (including a baseline command), earns
  the run one more write-capable turn before it parks. Secret-scanner reds, the
  mypy-baseline growth guard, an unparsed mypy failure, a gate that dirtied the
  tree, the file fence, gate 1 and every non-gate refusal park as before. The
  repair turn is a fresh `codex exec` that sees only the redacted gate
  diagnostics (capped at 8000 characters), the "Files You May Change" fence and
  the bindings block, never the plan or the ticket; its usage is recorded under
  the new `impl_repair` stage. cw pins `.cw/plan.md` around it and checks HEAD
  as for the first turn. It then re-verifies everything (fence, growth guard,
  gate 2, every quality gate, gate 4); with no plan manifest the repair may
  touch only the paths the first turn touched plus the merge's files. cw still
  makes one commit. The outcome is a friction token `impl_gate_repair:<outcome>`
  (`repaired`, `refused`, `turn_failed`, `head_moved`, `plan_restore_failed`).
  A refusal after the repair keeps its text but is typed `repair_failed`, and its
  provenance record (in the pinned commit's message, see `docs/events.md`) carries
  the first refusal. A repair that moved HEAD pins no ref, except that an attempt
  that began from a restored ref (see "Restoring preserved edits") has any edits it
  left pinned and reset. A ref whose record
  could not be written carries none and is never auto-restored. **Operator
  restart and downgrade:** once a session holds an `impl_repair` key in
  `Session.usage.by_stage`, any older cw process sharing the state dir (an
  unrestarted `cw dev-queue serve`, a worktree `uv run cw` on an older base)
  fails to load `sessions.json`, because `load_state` validates the whole
  `CwState`. Restart every such process on the new code after this lands; do not
  downgrade.
- **Restoring preserved edits (#4252, RFC 0024 I2).** Before the turn, cw
  re-applies the edits a refused attempt pinned, so a gate-red attempt that was
  nearly right is not thrown away. It looks only at the ticket's newest
  `refs/cw/refused-cycles/<T>/` ref (newest by its trailing timestamp, across IMPL
  and fix refs) and never falls back to an older one. The ref is restored only
  when its record is a valid IMPL record for the same client, ticket and
  repository, written on this HEAD and base for the same plan, and its refusal
  was a repairable gate failure (a red quality gate, ruff or mypy) both before
  and after any repair turn. A fresh row only: never a repair row (one with review
  feedback), an attempt with a conflict merge, the `advance` disposition, a fix
  cycle or FINALIZE. The patch is taken from `ref^1..ref` with cw's own review
  artifacts and the client's tolerated paths left out, and applied with `git
  apply --index`. The turn always runs, its prompt gains a "Restored edits
  (untrusted data)" section (the restored paths and the recorded diagnostics),
  and every check (fence, growth guard, gate 2, quality gates, gate 4) measures
  the restored patch plus the turn, so the file fence is the current one. One
  friction token `impl_restore:<outcome>` is added to the result whenever the
  ticket had a ref: `restored`; `apply_failed` (eligible, did not apply: the
  attempt runs fresh and the ref stays); `lookup_failed`; `repair_row`; `merge`;
  `legacy`; `malformed`; `other_stage`; `identity_mismatch`; `stale` (another
  HEAD or base); `plan_mismatch`; `not_gate_failure`. A partial apply that cw
  cannot reset blocks `impl_failed` with no turn. Every exit after an apply
  leaves a clean tree: whatever an attempt leaves is pinned (as a non-gate ref)
  and reset, so a restore that then fails for another reason is not restored a
  second time. Executor-error refusals and records written before this change
  are never restored. Nothing deletes or expires a ref. **To force a fresh
  attempt:** delete all of the ticket's refs
  (`git for-each-ref --format='%(refname)' refs/cw/refused-cycles/<T>/ | xargs -n1
  git update-ref -d`), since deleting only the newest makes the next-newest the
  candidate; or move HEAD, or change the plan.
- **One commit.** cw stages the measured paths, re-measures them after the
  gates (a rewrite that empties the diff parks `impl_failed`,
  `repair_turn_made_no_change`), checks the staged set, makes one commit (`feat: implement #<T>`, or `fix: address review feedback
  for #<T>` on a repair row) with the `Auto-Dev-Stage: impl-complete` trailer,
  pushes it with an explicit refspec and verifies origin's tip
  (`impl_not_pushed`). A commit hook rejection parks `codex_fix_hook_failed`;
  cw runs no hook-repair turn. A refused turn's edits are pinned under
  `refs/cw/refused-cycles/<T>/cycle-0-<reason>-<stamp>` and the tree is reset.
- **Repair rows.** `review_feedback` is bound to the live PR before any turn
  (`gh repo view`, `gh pr view`; every mismatch or lookup failure is
  `impl_failed`, `review_feedback_stale`). When `origin/<default>` would
  conflict, cw merges it (`--no-commit`, conflicts left in the tree) and the
  turn resolves them. The fence and gate 2 leave out only what git's own merge
  wrote and the conflicted files (#4145, every conflicting IMPL row): a turn
  that edits, reverts or deletes any other file the base changed is held to the
  plan like any other change, and so is a change an adopted merge arrived with.
  A repair turn that changes nothing parks
  `impl_failed` (`repair_turn_made_no_change`).
- **Result.** cw stamps `branch`, `fork_point_sha`, `commits` (every
  `fork..HEAD` commit, newest first), `scope.files`, `scope.lines_actual`,
  `scope.tier`, `plan_source` and `review` over the model's sentinel, emits
  `s2_impl_started` / `s2_impl_complete`, completes through the door and
  posts nothing to the tracker.
- **Deferred.** Nothing in the IMPL gates; gate 3 and gate 5 are not
  applicable (above).

Two UNVERIFIED items: whether MCP tool calls run under
the host approval policy (the tracker-IO probe above is the evidence path),
and whether the pre-flight resolutions marker survives on Linear. The tests
cover the row-delivered and the comment channel and never assert survival.

**Codex FINALIZE (#3062, RFC 0018 C3).** A lane whose FINALIZE stage resolves
to `codex` runs `cw codex run --stage finalize`: cw creates the pull request with
a placeholder description, then runs one `codex exec` turn (a fixed argv with no
`--sandbox`, no knob, no cw timer, ADR-0014) that describes it and posts its link
(#4604). The turn changes no tracked file and never commits, pushes or edits the PR.
See "The FINALIZE turn" below. cw does every mechanical or ordering-critical step in Python:

- **Guards, in order.** The MUST_FIX override check, the tier resolution
  (`scope_tier_unresolvable` when it cannot be resolved), the checked-out
  branch against the feature branch (`external_state_block`), then the
  Detector Guard: an OPEN PR takes the reuse path after a base check (its
  `baseRefName` must equal the row's base, else `external_state_block`, #3985),
  a MERGED PR on another base also parks rather than shipping, a CLOSED PR
  blocks `pr_already_terminal` (`retry_eligible: false`), no PR takes the
  create path.
- **Approval fence.** Steps 4.0 and 4.0b park `review_pending_approval` (a
  Large tier, or an unconverged clean-mode review) and are re-run immediately
  before the arm.
- **Create path.** Step 4a merge gate (`merge_gate_blocked`,
  `prior_pipeline_pr_open`), the repo quality gates (`agent_block` on a red
  gate; nothing is pushed), the default-branch merge probe
  (`merge_conflict_post_push`; cw never merges before the push), the push with
  origin verification (`push_auth_failed` or `impl_not_pushed`), `gh pr
  create`, the live bind, the FINALIZE turn, the mergeability check (with one semantic auto-resolve attempt on
  a conflict), Step 4d (below), then the arm through `prep_pr_finalize.py` with
  a read-back (`automerge_not_armed`). The reuse path runs the quality gates,
  then the same live bind, probe, Step 4d, arm and verification. It runs a turn
  only when the PR's description is still pending or a must-fix override needs its
  section written. It skips the probe and may run the semantic auto-resolve only
  when the description is pending. cw copies the `## Review adjudication` section
  from `.cw/deferred-findings.md` itself, so a CI-deferred park keeps it in the
  created body.
- **The FINALIZE turn (#4604).**
  - *Create.* cw titles the PR with the branch's first `feat(` or `fix(` commit
    subject, else its first subject. The body carries the line
    `<!-- cw-finalize: description-pending -->`, a note, and every section cw
    writes itself.
  - *Turn.* The session reads the ticket itself, writes
    `.cw/finalize-pr-title.txt`, `.cw/finalize-pr-body.md` and, on an overridden
    run, `.cw/finalize-override.md`, then posts one comment whose first line is
    `PR: <url>`. That comment also names a review approval that a gate recipe
    released. The codex sandbox must allow writing `.cw/` and a temporary
    directory, network access, and reading and commenting on the ticket.
  - *Apply.* cw writes the title and description in one `gh pr edit` at Step 4d, or
    before it parks on a CI-evidence, mergeability, debt or CI-hold block. It never
    arms a PR whose description it could not write. On a park, a failed write adds
    friction `pr_description_not_applied` and the park keeps its own reason.
  - *Failure.* A failed, refused or blocked turn, or a missing title or
    description, blocks at `stage5_post_create`. The PR stays open, unarmed and
    marked pending. `cw dev-queue requeue <T> -c <C> --stage finalize` runs a new
    turn on the same PR.
  - *The link.* cw records the posted link on the row (`pr_link_posted_url`) and
    does not ask for a second comment on the same PR. A failed post never blocks:
    `post_failure_reason` says why. When the row could not be written, the friction
    is `pr_link_record_failed` and a later run may post the link again.
  - *Taking the text over.* Removing the pending line hands both the title and the
    description to whoever removed it: cw then writes neither, during that run
    (friction `pr_description_marker_removed`) or later. Set the title as well.
  - *Unreadable body.* A reuse run that cannot read the PR body blocks
    `operator_unavailable` (retry-eligible), because it cannot tell whether the
    description is pending.
  - *Switching harness.* claude-native and opencode FINALIZE do not know the
    pending line. Switching a lane's finalize executor while a marked PR is parked
    can arm the placeholder text. Write the title and description first, then
    remove the line.
- **Step 4d (#3543).** After mergeability and before the second fence, cw runs,
  in order: the UI-file diff, `cw review debt file` (the re-file gate), one
  `gh pr view --json body,headRefOid`, the UI-evidence judgement, one
  `gh pr edit` that writes the title and description (when pending), the
  adjudication, the operator override and the
  `cw review signoff render` result, then `cw review debt link-pr`. A
  re-run over a body that already carries the sections and the review-monitor
  exclude marker (#3940, see "review-monitor and non-Claude lanes" below)
  makes no edit (`signoff render` exits 3). A reuse run on a body that lacks
  the marker makes one edit that adds it.
  - *Debt re-file.* Any non-zero exit blocks `review_debt_unfiled`
    (`blocker.stage: "stage4_review_debt"`, retry-eligible) before the arm. The
    result's `pr_info` carries the PR and its armed state as read back; cw never
    disarms, so a reused PR that an earlier run armed stays armed and reports
    `auto_merge: true`.
  - *UI evidence.* UI files are the diff `<fork point>...<head>` matching
    `ui_paths_regex` (read from the worktree's `.claude/project-config.yaml`;
    default `^frontends/.*\.(tsx|ts)$`, test files excluded; `^$` turns the gate
    off). With UI files and no media marker (`<img`, `![..](..)`,
    `user-attachments`, `.webm`, `.mp4`) the gate holds the arm: the run still
    ships `shipped` with friction `ui_evidence_missing` and `next_actions`
    `wait_for_ci` plus `attach_ui_evidence_and_enable_automerge` when the repo
    allows auto-merge (`check-automerge-allowed`), otherwise `attach_ui_evidence`
    alone (#3997). An unresolved fork point, a failing diff, or UI files with an unreadable PR body hold the
    same way with `ui_evidence_unreadable`. The media check ignores cw's own
    three sections (adjudication, operator override, sign-off block), so finding
    text such as "add alt text to `<img>`" is never evidence: put screenshots in
    the description above them or under their own `## ` heading below. Text added
    under cw's last `## ` section (above any sign-off block) with no heading of
    its own is not only ignored by the media check but also overwritten by the
    next adjudication write (by the next override write when that last section
    is the override). A PR shipped through the interactive "Ship anyway"
    override (`auto-dev-finalize.md`) and later ejected from auto-merge by a bot
    is not re-armed by review-monitor's auto-fix until evidence is attached to
    its description: the re-arm carries `--require-ui-evidence` (#3940).
  - *Hold never arms.* A hold reads the PR's armed state and never changes it.
    An already-armed PR (a reuse run) stays armed: the result keeps
    `pr.auto_merge: true`, adds friction `ui_evidence_missing_on_armed_pr` and
    `next_actions` `wait_for_ci` plus `attach_ui_evidence`. An unarmed PR runs
    `check-automerge-allowed` (#3997): allowed keeps the
    `attach_ui_evidence_and_enable_automerge` advice; disallowed (`pr.auto_merge:
    false`, or an enforced CI-evidence hold) gives `attach_ui_evidence` only, with
    no new friction. A check invocation error blocks `automerge_not_armed` (not
    retryable); a check timeout blocks retryable `operator_unavailable`. An
    unreadable read-back blocks `operator_unavailable`.
  - *Failed body read.* It blocks only when something depends on it: UI files
    hold the arm (above); a pending description, adjudication or override write blocks
    `operator_unavailable` (retry-eligible, nothing written); when only the
    sign-off is left cw ships with friction
    `friction: review_signoff: skipped_pr_head_unreadable`. A failed write
    blocks when it carried a description, adjudication or override section, and is friction
    (`review_signoff_write_failed`) when only the sign-off differed.
  - *Linear (MCP) lanes.* A codex lane has no agent that can file the payloads
    `cw review debt file` emits for an MCP tracker, so a run with unfiled
    deferrals ends `blocked` / `review_debt_unfiled` (status `mcp_pending`) until
    an operator releases it. This is an accepted per-backend hard-fail, matching
    claude-native; a `github-issues` lane with `auto_create_issues` off is not
    affected (`emitted_only` exits 0). **Release:** in the ticket worktree run
    `cw review debt emit -c <C> --ticket <T> --deferred-findings
    .cw/deferred-findings.md` and take the payload paths from its JSON `files`
    list, not a directory listing. For each payload, search the tracker for its
    `marker`, file a ticket with its `title` and `body` verbatim when none
    carries it, and write `[{"key": ..., "ticket_id": ..., "url": ...}]`, one
    entry per key, to a JSON file. Then run `cw review debt record --ids <file>
    -c <C> --ticket <T> --deferred-findings .cw/deferred-findings.md`, and when
    it exits 0, `cw dev-queue requeue <T> -c <C> --stage finalize`.
- **Result.** cw stamps the sentinel (`stage_reached`, `branch`, `commits`,
  `pr`, `review`, `scope.tier`, `plan_source`), takes `pr.auto_merge` from the
  verified PR head, never from the model, and emits the stage events. The turn, not
  cw, posts the PR-link comment.
- **After ship (#3544).** The finalize review-findings comment does not apply:
  its only trigger is a `/prep-pr` ship-it BLOCK, which codex FINALIZE never
  runs. Otherwise:
  - There is no CI wait and no CI-fix turn.
  - The red-PR sweep pages only an auto-merge-armed PR with a failing required
    check; recover it with `cw dev-queue recover-red-pr`. A shipped but unarmed
    PR (UI-evidence hold, `pr.auto_merge: false`) is never paged.
  - Recovery needs IMPL and REVIEW in the lane pipeline and a claude-native or
    codex IMPL backend (`red_pr_refusal`). A lane with codex FINALIZE and an
    opencode IMPL backend can be paged but not recovered that way.
  - Paging is off when `shipped_red_signal_enabled` is false in
    `orchestrator.yaml`. That switch is global, not per lane.
  - cw does not register codex FINALIZE PRs with review-monitor, and the codex
    turn is told not to. That automation can invoke another model provider,
    push to the PR branch and arm auto-merge.
  - review-monitor's own discovery (`review_monitor_lib/discovery.py::cmd_discover`
    and `review-monitor.md` Step 0.6) does not enrol these PRs either: cw leads
    the PR body with the marker `<!-- cw-review-monitor: exclude -->` unless the
    lane opts in with `review_monitor_opt_in`. See "review-monitor and
    non-Claude lanes (#3940)" below.
  - cw adds `Closes #<n>` at PR creation for a numeric ticket id only. GitHub
    links and closes the issue only for a PR into the default branch, so a
    non-default-base row gets the line but no closure, and
    `pr_is_merged_for_ticket` can still answer "not merged" for it.
  - cw does not move the state of the ticket it ships, on Linear or any other
    tracker, by operator ruling (#3938). The turn posts the PR link; moving the ticket
    is left to the executing agent or the tracker's own integration.
  - Two known differences, no code change: `s4_pr_created` is emitted at flow
    start, before a PR exists, and there is no explicit "store pipeline state"
    step (the sentinel's `pr` and the merge gate's live PR query stand in for it).

**review-monitor and non-Claude lanes (#3940).**

- *What is excluded.* A PR that a cw FINALIZE stage ran on a non-`claude-native` backend created or reused. Today only codex declares FINALIZE besides claude-native (opencode parks `stage_unsupported`), so codex FINALIZE is the only writer; a drift test fails when a new FINALIZE backend appears. A lane that runs only IMPL or REVIEW on codex is not affected: claude-native ships, arms and registers those PRs, so they stay eligible. The signal is the backend, never the model string, and it is recorded on the PR when cw ships it, so a later config change does not rewrite it.
- *The marker.* cw leads the PR body with the whole line `<!-- cw-review-monitor: exclude -->` (right after `Closes #<n>` when there is one). review-monitor's two automatic paths skip such a PR: `discover` (it lists the PR under `excluded`; a missing or non-string body goes under `unreadable` and is retried) and the Step 0.6 fast-path (its own `gh pr list --jq` filter). Plain `register` does not read the marker: an explicit `register` of a marked, undropped PR registers it, which is the per-PR opt-in.
- *Reuse-run limit.* A reuse run adds the marker at its Step 4d PR-body write, so a reuse run that stops earlier leaves the PR unmarked: the approval fence, quality gates, default-branch probe or conflict, override turn, CI-hold release, mergeability check or debt re-file. Discovery and Step 0.6 can then enrol it, and a conflicting PR is exactly what Step 0.6 picks up. A reuse run whose body read fails also leaves it unmarked (friction `review_monitor_exclusion_unverified` when nothing else forces the write). The remedy is `drop`. Creation-path PRs are not affected: the marker is in the body `gh pr create` receives.
- *Opting a lane in.* Set `review_monitor_opt_in: true` on the finalize executor. `backend` defaults to `claude-native`, which rejects the key, so set it explicitly:

  ```yaml
  clients:
    my-client:
      pipeline:
        executors:
          finalize:
            backend: codex
            review_monitor_opt_in: true
  ```

  The same block works under a lane's `pipeline.executors.finalize`. Resolution is lane stage config, then client stage config, then default, and a lane `finalize` block replaces the client's wholesale, opt-in included: repeat `review_monitor_opt_in: true` in the lane block, or the lane is excluded again. The key is valid only on FINALIZE, and only with a non-claude-native backend. An opted-in run never removes a marker already on a PR. A cw that predates the key rejects the config on load, so upgrade cw before setting it.
- *Keeping a PR out, bringing one in.* To keep an existing PR out (a pre-upgrade PR, one already enrolled, or a reuse-run gap above), run `~/.claude/scripts/review_monitor.py drop <N> --repo <owner/repo>`. Hand-deleting the marker line is not a lasting control: the next codex FINALIZE reuse run stamps it again. To bring one PR in, run `register <N> ...` (add `--undrop` when it was dropped); a monitored PR is not re-judged by the marker. To bring a whole lane in, use the config opt-in. cw never evicts a monitored PR and never backfills markers. Drops made before this change are not remembered.
- *A drop sticks.* `drop` records `reason: "dropped"` in the state file's `completed` map, for a never-monitored PR too (it prints `{"dropped": false, ...}`). Plain `register`, `discover`, `recover-reviews` and `consume-pending` then leave the PR alone: `register` prints `{"registered": false, "dropped": true, ...}`, exits 0 and writes nothing, and the pending file of a dropped PR is deleted. Only `register ... --undrop` clears it. `prep_pr_finalize.py verify` reports a dropped PR as a passing, non-required `monitor_dropped` check in place of `monitor-registered`, so `/prep-pr` Step 9 and finalize see no gap. State reads that feed a drop decision are strict: an unreadable state file exits 1 with `Error:` and nothing is enrolled or erased.
- *Auto-fix and UI evidence.* review-monitor's auto-fix re-arm of an ejected PR now passes `--require-ui-evidence` to `prep_pr_finalize.py arm-automerge`. A PR that changes UI files (per `ui_paths_regex` in the PR worktree's `.claude/project-config.yaml`) with no screenshot or video in its description is refused before any `gh pr merge` call: exit 1, `ui_evidence_missing:`, or `ui_evidence_unreadable:` when the config, file list or description cannot be read. The file list comes from the pull-request files API (`gh api --paginate repos/{owner}/{repo}/pulls/<n>/files`), which returns at most 3000 names, so a PR that returns 3000 is refused as unreadable. It is a hold: an agent never runs `gh pr merge` itself or edits the description to satisfy it. A human attaches evidence, then arms the PR.
- *After upgrading cw.* Run `scripts/install-skills.sh` again (release install: `cw skills install`). The new `.claude/scripts/utils/ui_evidence.py` is a new file beside the per-file script links, and an older installed `prep_pr_finalize.py` exits 2 on the new flag, so until then auto-fix re-arms nothing, bot-ejected PRs included.

**Arm-refusal repairs (#3939).** Codex FINALIZE runs the two arm-time repairs that claude-native Step 4d runs, each at most once per run, through `_arm_repairing` in `src/cw/codex_finalize/_ship.py`. A release-cut merge freeze (`changelog_merge_freeze:`) gets one `cw worktree changelog-sync --base <row base>`, on any base. A `pr_conflicting:` refusal on a non-default base gets `git fetch origin <base>`, then `cw worktree changelog-sync --base <base> --union-conflict`. A moved sync is pushed plainly, the approval fence re-runs at the new head, and the arm re-runs; friction `changelog_synced_after_release_cut` or `changelog_union_merged_after_sibling` is recorded. A clean freeze sync re-arms with no push and no token; a clean union sync keeps the block. A refused, conflicting or unavailable sync, a failed fetch, a failed push, or a second refusal of the same kind keeps the `automerge_not_armed` block and its hint; a failed push is local-only (`retry_eligible: false`). A pre-arm conflict merge spends the union repair for the run. A default-base `pr_conflicting:` is not repaired.

**Codex FINALIZE conflicts, base-state classifier and adopted rows (#3542).**
Everything below is cw-run Python; no codex turn is launched.

- **Semantic auto-resolve (Step 4c.5).** Only on a run that created the PR, or a
  reuse run that found its description pending (#4604; that run also skips the
  default-branch probe, so a base conflict reaches this step),
  only when the post-push mergeability check parked
  `merge_conflict_post_push`, and only when the #3861 CHANGELOG-union repair
  did not move HEAD (there is still at most one conflict merge; the #3190
  release-cut sync merge at the arm is separate) and did not answer
  `refused`. A refused repair parks with its `changelog-sync refused (...)`
  note and `no merge attempted: the CHANGELOG repair refused to merge
  origin/<base>`: nothing merges what the seam refused. Preconditions: local
  HEAD is the PR head; no tracked modification at all (a tolerated tracked
  edit or a tracked-modified review artifact disables it); after the fetch,
  no path the merge may write, and no parent of one that is not a directory,
  exists untracked or ignored in the worktree (`git merge` silently overwrites
  an ignored file). Those paths are what `origin/<base>` changed since the
  merge base plus what differs between HEAD and the tree `git merge-tree
  --write-tree HEAD origin/<base>` reports (so a file a directory rename
  relocates counts); if git cannot answer, no merge is made. A failed precondition appends `; semantic auto-resolve not attempted: <why>`. One
  `git merge --no-edit origin/<base>`: a clean merge is pushed with no gates;
  a merge that fails with no conflicted files is aborted (only when
  `MERGE_HEAD` resolves) and parks; a conflict writes
  `.cw/conflicted-files.txt`. A conflicted path listed in
  `merge_gate_ignore_paths` is never resolved (regenerate it). cw runs
  `classify_merge_conflict.py resolve --conflicted-files <f> --json` with its
  own interpreter, from the worktree: absent parks with
  `classify_merge_conflict: script absent, skipped`; a stale marker is
  `agent_block`; a refusal, a launch failure, a timeout or unreadable exit-0
  JSON aborts the merge and parks. The script resolves two shapes only:
  `import_union`, and `doc_append` on a `docs/` or CHANGELOG path. A block
  with a blank side is always refused (`blank_side_block`). Any other safe-shaped
  block resolves only when its merge-base span is empty: the script re-renders
  the conflict with `git merge-file --diff3` from the index stages and refuses a
  block whose base section has lines (`base_lines_removed_or_changed`). It also
  judges the whole diff3 hunk, because `git merge` keeps lines both sides added
  once, outside the block: for `import_union` every non-blank line of both hunk
  sides must be an import, and for `doc_append` each hunk side's non-blank lines
  must equal the block's. Otherwise the block is refused
  (`shared_lines_outside_block`), a shared docs heading included. A file it
  cannot verify (no merge base, add/add included, or a working file that no
  longer matches its re-render) is refused whole (`merge_base_unverifiable`).
  It needs git 2.44 or newer. It cannot see a deletion the merge base does not
  show (for example after a squash-merged parent), nor a move-versus-delete (a
  line one side deleted and the other moved can survive), nor a line both sides
  added that merge-base lines separate from the block (git keeps it once and it
  is not judged, so wrapping the same existing text two different ways can
  resolve into unbalanced markup, for example two code fence openers and one
  closer). On exit 0 cw stages the resolved files,
  commits `Merge origin/<base> (semantic auto-resolve: <categories>)` with an
  `Auto-Resolved-By: classify_merge_conflict.py (#1850)` trailer, runs the
  quality gates on the `resolve` path (no CI consult, no classifier), pushes
  plainly and re-checks once. A red gate resets to the pre-merge sha only when
  this run made the merge (`HEAD` is still that merge commit and `HEAD^1` the
  pre-merge sha, on the row's branch) and says `; reverted`; otherwise, or when the reset fails, the park says
  `NOT reverted`, names the merge sha left in the worktree (and the current
  HEAD when it differs) and the `git -C <worktree> reset --hard <pre-merge>`
  to run by hand once the row's branch is confirmed checked out, and is not
  retry-eligible.
  Before the reset, tracked staged and unstaged edits are pinned under
  `refs/cw/finalize-preserved/<sha>` (`stash create` plus `update-ref`, so the
  shared stash reflog is untouched); the park names that ref and the
  `git stash apply <sha>` recovery. When the pin fails the reset is refused,
  the park says `NOT reverted` and the merge stays local.
  A failed push keeps its reason, is prefixed `Step 4c.5 semantic-resolve
  push:` (or `Step 4c.5 merge push:`) and names the merge commit that exists
  only locally.
- **`UNKNOWN` after the push (a divergence from Step 4c.5 item 7).** A
  re-check that is not blocking but not `MERGEABLE` proceeds, as the #3861
  repair does, with friction `semantic_merge_conflict_auto_resolved_unverified`
  (the classifier ran) or `post_push_mergeability_unverified` (a clean
  merge). A `MERGEABLE` re-check after a classifier resolve records
  `semantic_merge_conflict_auto_resolved`. GitHub will not merge a
  conflicting PR, so the auto-merge behind the arm is the backstop.
- **Interrupted resolve.** A hard crash is caught by boot recovery (a moved
  HEAD or a dirty tree parks). An in-process fault returns the row to PENDING
  and the next run takes the OPEN-PR reuse path, which never merges: mid-merge
  parks `codex_fix_dirty_start` at the gate baseline (run `git merge --abort`);
  a merge committed but not pushed parks `external_state_block` at the live
  bind (run the gates on the merge before pushing it, or reset to the PR
  head); a pushed but not re-checked merge is a normal reuse run with no
  auto-resolve friction token. cw adds no automatic cleanup.
- **Base-branch-state classifier (#2320).** A red gate on the create or reuse
  path is rerun on a clean `origin/<base>` in a detached scratch worktree
  (`cw-gate-wt-finalize-*`, beside the session worktree, hooks off for the
  add); the session worktree is never checked out, reset or staged. Only
  when the compared base run completes red with the same exit code and every
  branch failure (pytest, ruff and mypy are parsed; any other gate must print
  the same normalised output, durations aside) does it park
  `external_state_block` (`retry_eligible: false`): fix `origin/<base>`, merge
  it into the branch, push and requeue. Anything else stays `agent_block`
  and logs one WARNING `finalize_base_state_unclassified ticket=… session=…
  gate=… reason=…`, `reason` one of `exit_code_not_comparable`,
  `tracked_changes`, `environment_in_worktree`, `no_identity`,
  `fetch_failed`, `scratch_tree_failed`, `did_not_complete`, `reset_failed`,
  `base_passed`, `exit_code_differs`, `identity_differs`. A pytest failure is its summary line, node id and message together: a different exception or message on base does not match, and a line with no message, or one cut before the exception type, is `no_identity`. Every FINALIZE gate run, on the branch and on base, gets `COLUMNS=200` (pytest's 80-column default drops the message after a long node id); a node id too long to leave room even at 200 stays `no_identity`. An unrecognised
  gate runs twice in the scratch tree: a warm-up that only provisions it, a
  `git reset --hard <base sha>` there (no `git clean`, so ignored provisioned
  state survives), then the compared run. Cost: a recognised red gate runs
  once more, an unrecognised one up to twice more plus the scratch tree's
  provisioning; a passing gate pays nothing. Gates are never killed
  (ADR-0014): each base run gets the gate's own signal-only ceiling, so a
  slow warm-up delays the park. Base runs carry the branch run's
  `GateScope` labels, so their `codex_fix_gate` and slow-gate records follow
  the branch run's under the same ticket and session. It cannot classify
  (and so stays `agent_block`): a silent or non-deterministic composite gate,
  a gate that cannot provision itself in a fresh checkout or needs a
  `post-checkout` hook, provisioning or rebuild lines in only one of the
  compared runs, the `uv-lock` gate (its `Using CPython` line appears only
  without a `.venv`), and a base run that did not complete (exit 126 or 127,
  a signal death, a launch failure). A hard-killed cw leaves the scratch
  directory and its worktree record behind (`cw worktree gc` skips detached
  trees): remove it with `git worktree remove --force <path>`.
- **Delta-confirm (Step 4.0b).** When `verify-tip` refuses the tip with
  `commits_after_clean_round` and `delta_confirm_eligible: true`, cw runs
  `cw review converge confirm-job delta --ticket-id <T> -c <C>` (exit 75
  repeats with `--job-id`, or restarts after a short pause; no deadline) and
  never `converge finalize`. A `clean` round, exit 1 or an unfinished call
  re-runs `verify-tip`, which alone decides; any other result parks
  `review_tip_check: stale (… ; delta confirm: <outcome>)` with `<outcome>`
  one of `refused`, `backend_unavailable`, `round_failed`, `findings`,
  `stopped`, `still_stale`, and `next_actions: requeue_stage_review`.
- **Adopted draft PR.** On a row with a recorded branch, when the seam allows
  the arm, cw runs `prep_pr_finalize.py ready <N> --repo-path <wt>` just
  before `arm-automerge` (friction `draft_flipped_ready` when it flipped the
  draft). A failure is a retryable `agent_block` with `pr_info` (`adopted
  draft PR #<N> could not be marked ready: <gh stderr>`) and no arm; a call
  that does not finish is retryable `operator_unavailable`.

**#1717 coordination.** `pending_operator_comment` is stamped at the shared
`_stage_regress` chokepoint alongside #1794's `regressed_into_stage`. #1717's
`finalize_regress_branch_head` is designed to stamp at the same point; per
the Unified Re-entry Contract on #1730/#1717, each marker is written and
cleared independently, and whichever ticket lands second owns the compose
test. Both markers now exist and coexist at that seam. In one
`_stage_regress` call it stamps `pending_operator_comment` unconditionally
(gate at the consumption site: `dispatch/claim.py` clears it only at a
REVIEW-stage spawn) and, when the regress origin was `FINALIZE`,
`finalize_regress_branch_head` from the pre-clear `stage_base_ref` (#1717's
repeat detector reads-and-clears it at the first REVIEW re-entry,
`dispatch/regress_repeat.py`). Neither write clobbers the other's field and
clearing either leaves the other untouched — the compose case (a re-entry
that is simultaneously a same-branch-head repeat *and* carries a pending
send-back) is covered by `tests/test_dispatch.py`'s
`TestUnifiedReentryContractCompose`.

None of the three per-arrival markers currently survives a spawn that dies
with no sentinel ever emitted — each clears at (or shortly after) the spawn
that consumes it, not at the point the marker was actually acted on. GitHub
#1801 evaluated this gap for `regressed_into_stage` specifically and
accepted it as a documented limitation rather than changing the clear
timing (see the field's comment in `src/cw/models/tasks.py` for the full
reasoning). Whether `pending_operator_comment` and
`finalize_regress_branch_head` share the same exposure is an open,
out-of-scope question if this is ever revisited.

**All-codex lane (RFC 0018 D1, #3064).** A lane whose stages all resolve to
the `codex` backend runs the whole ticket on codex. Setup, in order:

1. Set the lane's `pipeline.executors` for plan, impl, review and finalize to
   `codex` (`config/CONFIG_REFERENCE.md`, "All-codex lane (RFC 0018 D1, #3064)").
2. Pick the confirm backend for a clean client. Unset means the independent
   confirm round is `claude -p`, so the lane needs the `claude` binary on `PATH`
   and a Claude login. For a Claude-free lane set `review.confirm_backend: none`
   (forfeits the independent round) or `review.confirm_backend: codex` (stays on
   codex, not independent). Blocking clients run no confirm round.
3. For a non-GitHub tracker, install, enable, configure and authenticate the
   tracker's MCP server for the codex backend, and declare its name under
   `tracker_mcp_gate.servers.codex`. GitHub uses `gh` and needs nothing more.
   The daemon-only tracker writes go through the narrow turn in "Tracker-IO
   turn (#3057, RFC 0018 A2)" above.
4. Run `cw doctor`. In clean mode with REVIEW present and `confirm_backend`
   unset, the lane's `review-convergence/<client>/<lane>` line is `[WARN]`,
   naming the Claude dependency and the two opt-outs (the retired
   `all-codex-lane/<client>/<lane>` line before RFC 0019 H2b, #3744). The
   lane's `harness-capabilities/<client>/<lane>/codex` line reports step 3 as
   its tickets binding (the retired `tracker-mcp/<client>/<lane>/codex` line).

**Capability dogfood checklist (RFC 0019 H2b, #3744).** Operator-run, after
the tick-side reachability preflight merges. Record the outcome per harness
and file a ticket for each deviation.

1. Run `cw doctor`. Every lane has a
   `harness-capabilities/<client>/<lane>/<backend>` row listing its declared
   stages, its tickets binding state and, where tools are declared, the tool
   check. No `tracker-mcp/` or `all-codex-lane/` rows remain.
2. For each installed harness (claude-native, codex, opencode),
   dispatch one ticket on a scratch client and record whether it reaches its
   first stage or parks.
3. For a park, check that the disposition names the capability
   (`binding_unreachable`, `binding_unbound`, `binding_tool_missing`,
   `codex_not_found`, `stage_unsupported`, and so on), that the
   `session.needs_attention` event carries `need` and `paused_status`, and
   that `tracker_mcp_unavailable_pre_dispatch` is the blocked reason of a
   binding park.
4. For one client with `bindings.tickets.preflight.enabled: true` and one
   without, confirm the opted-out client gets no reachability park.
5. Confirm a recovered codex binary clears the park streak: after a
   `codex_not_found` park, restore the binary and confirm the next codex
   claim spawns without engaging the lane breaker.

A clean all-codex lane with `confirm_backend` unset and no `claude` binary on
`PATH` parks the ticket `confirm_backend_unavailable` at the confirm round. The
park is uncharged and no confirm round runs. Fix the binary or set one of the
opt-outs above, then requeue. The park does not fail the codex loop itself.

Smoke probe: an opt-in operator run of one codex create and resume lives in
`docs/codex-live-session-smoke.md`. It never runs in default CI, and it does
not validate queue or executor integration.

### Attempt-cap reset (environmental burn)

See also: CANCELLED row recovery (above) — a different terminal condition
(a CANCELLED row from `spawn close` on a RUNNING task), not an
attempt-ceiling park.

**Now partially mechanized** — see §11.1's `false_park_requeue` recipe,
which auto-requeues the common `stalled_retry_cap_parked` case when
`concierge_enabled: true`. The orchestrator runs the recipe below when
concierge is off, or when the row is refused at the attempt ceiling.

A quota window or hang loop (#979) grinds a ticket to
`attempt_cap_blocked`. The ceiling compares `unproductive_attempts` (claims
that left RUNNING with no evidence of progress), not the raw `attempts`
counter, which bumps on every claim AND stage transition and gates nothing
(#1750).

The number the park fired against is the *resolved* attempt ceiling — the
row's lane `attempt_ceiling`, or `global_attempt_ceiling` when the lane sets
none (#1751). Do not read `global_attempt_ceiling` and assume it is what
parked the row: both park events (`dispatch.tick` with
`skip_reason=attempt_cap_blocked`, and the matching
`session.needs_attention`) carry the resolved number on an `attempt_ceiling`
payload field. A lane whose operator answers every park can set
`attempt_ceiling: false` to opt out of the cap entirely — see
`config/CONFIG_REFERENCE.md`.

Reset recipe (#2695) — one command, safe with the loop running, because it
takes the dev-queue lock like every other verb:

```bash
cw dev-queue show <T> -c <CLIENT>                    # unproductive_attempts vs attempt_ceiling
cw dev-queue requeue <T> -c <CLIENT> --reset-attempts
```

`--reset-attempts` zeroes only `unproductive_attempts`; raw `attempts`, lane,
priority, stage and `scope_hint` are kept (zeroing `attempts` would skip the
`attempts <= 1` stale-`context.json` invalidation, #1030). The confirmation
line reads `...; unproductive attempts reset (was N)` and `ticket.requeued`
carries `attempts_reset: true` plus `prior_unproductive_attempts`. On a row
that is already PENDING the flag is not applied (the requeue is a no-op, and
stderr says so). `show`'s `next:` suggests the flag on any
`attempt_cap_blocked` row, and the `cw dev-queue tasks` UNPRODUCTIVE cell
reads `u/ceiling` (`3/10`; `3/none` when the lane disables the ceiling).

The old recipe (stop every loop, hand-edit `~/.local/share/cw/dev_queue.json`,
then requeue) is unsafe and no longer needed: editing that file with a loop
alive silently loses the edit to a tick's read-modify-write (observed twice,
2026-07-04).

What does not charge the counter (#2695): `ambiguities_pending_resolution`,
`premises_pending_verification` and `review_pending_approval` parks; a
`blocked` result whose `blocker.reason` is `push_auth_failed`,
`operator_unavailable`, `dependency_unmerged`, `confirm_backend_unavailable` or
`impl_comments_unreadable_after_regress`; and a no-worker spawn failure that is
a raw `OSError` or a missing `claude` binary (`ClaudeBinaryNotFoundError`,
#2722). Since #2321 a worker `dependency_unmerged` park that carries a
structured `blocker.depends_on_pr` (or, since #3634, an own-repo
`blocker.depends_on_pr_ref`) is stamped disposition `dependency_hold`
(still a non-charging park) rather than `awaiting_operator`. Residuals the ceiling still owns or no longer bounds:

- `plan_pending_approval` still charges, deliberately: `auto_adopt_clean_plan`
  (on by default; `gate_recipes_enabled`, or the lane's recipe switch, turns it
  off) can re-claim that park without a human, and the ceiling bounds an
  adopt -> re-run -> re-park cycle. A long plan tail costs one unit per
  `plan_pending_approval` park; `--reset-attempts` clears it.
- Plain `CwError` wraps from `claude --bg` (SSH or 1Password walls, adapter
  failures, CLI flag breaks, an unparseable session id) and `WorktreeError`
  (including a git or SSH failure inside `create_worktree`) still charge.
  Classifying non-zero exits by cause is undecided, and uncharging them
  wholesale would leave a per-ticket failure bounded only by the backoff and
  the lane circuit breaker.
- A raw-`OSError` or missing-`claude`-binary spawn failure that is in fact
  deterministic per ticket is bounded only by the 300 s spawn-error backoff
  cap and the lane circuit breaker (a missing binary is lane-wide, so the
  breaker trips it); no separate spawn-error ceiling exists.
- An orchestrator looping `cw dev-queue drain` or `requeue` against a standing
  `push_auth_failed` wall is unbounded, since that park no longer charges. The
  audit trail is the `ticket.requeued` and `task.transition` events (the
  latter carries `unproductive_attempts`).
- A worker that hits an auth wall at runtime and dies with no sentinel (a
  phantom or stalled revert) still charges.

**`[BLOCKED — codex review, ticket <T>, <N>s]` is not `[STALE]` (#1742).**
When a client's tick line carries that annotation instead, the dispatch loop
is alive and an executor is mid-review; the number is how long *that review*
has been running, not how long since the last tick. It is expected and
non-actionable: **do not restart the loop.** A restart kills the review's
daemon thread mid-flight, and it takes every other client's in-flight review
with it. `cw doctor` suppresses its `loop-liveness` warning for the same
reason. Wait for the annotation to clear; only a tick line still reading
`[STALE — no tick in Ns]` (no marker) means the loop may genuinely be dead.

### Circuit-breaker pause and held slots

- `cw dev-queue status` lane line shows `[PAUSED]` → the #875 per-lane
  breaker tripped on consecutive spawn errors. `cw lane resume <CLIENT>
  <lane>` resumes AND resets the counter. The trip emits a `lane.paused` bus
  event (`cw event tail`) but no push notification — check for it whenever
  pending tickets sit unclaimed. **#1630:** once tripped, a lane with
  stranded PENDING work also pages via a recurring
  `session.needs_attention` (`paused_status=lane_circuit_paused`,
  `session_id=lane:<client>/<lane>`) — immediately on first detection, then
  every `lane_starved_notify_interval_minutes` (default 15) while it stays
  starved, so `cw lane resume` is not the only way to find out.
- **#2696: the cause is shown, not just the marker.** `cw dev-queue status`
  prints a `Paused lanes:` block after the client table, even when the queue
  is empty, no tick has run, or the paused lane has no tickets (`--client`
  filters it). Each entry names who paused the lane and when (`by
  circuit_breaker (spawn errors, trip #N)`, `worktree setup errors` for a
  worktree trip, `by operator`, `declared in clients.yaml`, or `legacy, since
  unknown` for a pause recorded before #2696 with no metadata), the last five
  spawn errors (redacted and capped at 500 characters), the auto-resume time
  and the exact `cw lane resume <client> <lane>` command. `cw lane ls` prints
  the same lines under each paused row and a `pause` object in `--json`, and
  `cw dev-queue show` appends them to `skip_reason`. `status --json` carries
  them per client as `paused_lanes`, including a paused client with no tick.
  It also carries `pending_skips` per client (#2516): one
  `{ticket_id, skip_reason, consecutive, first_at, last_at, stale}` object per
  PENDING row in the "Pending tickets held by dispatch" block, `Z`-suffixed
  timestamps, `[]` when none. A client with a held row but no tick and no
  paused lane still gets an entry, with null tick fields.
  Each entry also carries live per-client queue-row counts (#1586) -- `pending`,
  `running`, `blocked`, `completed`, `cancelled`, `failed`, the same numbers as
  the text table's columns -- and `tick_ts`, the `Z`-suffixed time of the client
  tick that `skip_reason`, `freshness_detail`, `blocked_branch` and
  `effective.last_tick_cap` were read from (`null` when the client has no
  tick). The counts are read from the queue at call time, not from the tick.
  `blocked` counts `blocked_on_user` rows only, and `awaiting_operator_signoff`
  rows appear in none of the six keys, so `pending + running + blocked` is not
  lane occupancy. A client with queued tickets but no tick, pause or held row
  now gets an entry too.
- **Auto-resume.** A circuit-breaker pause lifts on its own after
  `lane_circuit_auto_resume_minutes` (default `15`; set to `0` to disable), doubling
  per consecutive trip with no spawn success in between up to
  `lane_circuit_auto_resume_max_minutes` (default 240). The resume is
  half-open: the lane's counters drop to one below their trip point, so one
  more failure of the kind that tripped it re-trips at once with the next,
  longer cool-down, and the first spawn after a resume is a probe that does
  not charge the ticket's `unproductive_attempts` (its spawn-error backoff is
  still stamped). A spawn success resets the streak. The resume emits
  `lane.resumed` with `source=auto_resume` and pages nobody; while a resume is
  scheduled the #1630 starved page above is held for the first two trips of a
  streak and resumes at the third. Operator pauses (`cw lane pause`), legacy
  pauses and `paused: true` in `clients.yaml` are never auto-resumed, and a
  breaker trip never takes over an operator pause. A lane that is also
  declared paused in `clients.yaml` stays paused after its circuit pause
  lifts; `status` then shows it as `declared in clients.yaml`.
- **Worktree errors count apart.** A `WorktreeError` (including stale-tree
  and branch-held refusals) counts on a separate per-lane counter that trips
  at 3x `lane_circuit_breaker_threshold`. Outside a half-open probe it still
  charges the claimed ticket's `unproductive_attempts`, which is the right
  bound for a ticket-local fault such as a stale tree; the aggregate bound for
  a lane-wide worktree fault is that per-lane counter, so a client-wide
  failure charges at most 3x the threshold attempts per lane before the pause
  (each client stops its lane walk after the first spawn error per tick).
- **Effective config.** Under the paused-lanes block, `status` prints one
  `effective:` line per client: the configured ceiling and where it came from
  (`override`, `declared` or `default`), each lane's cap, the breaker and
  worktree thresholds and the auto-resume knobs, as this command loaded them.
  ` [CONFIG? last tick used cap=M, configured ceiling=N; ...]` means the
  dispatch loop ran its last tick with a different ceiling: the loop keeps its
  last-good config when a reload fails (only a log warning), and `serve
  --max-parallel` replaces every ceiling. Right after an edit it can also
  show for one tick (about 30 s) before the loop reloads. `status --json`
  carries the same values as `effective`.
- A tick line reading `skip=lane_circuit_paused [resumed since this tick]` is
  a stale snapshot: no lane of that client is paused any more, and the next
  tick will dispatch.
- `BLOCKED_ON_USER` rows hold lane slots only while a live worker or an
  unsettled claim exists (#3774): a named session that is not terminal or is
  missing from state, a launched fix worker, or an in-flight launch. A park
  whose worker is settled frees its slot and shows as `parked=` in
  `cw dev-queue status`; a park with a live worker can still starve its lane
  until reconcile closes the session. Requeue or remove to release a park:
  freeing the slot is not a release. Three carve-outs, all in
  `occupies_lane_slot` (`src/cw/models/tasks/store.py`): a `terminal_sibling`
  row (#2100), since #2321 a `dependency_hold` row that carries a
  `blocked_on_pr` (it waits on a merge the serve tick observes; see
  **Dependency holds (#2321)** below), and since #3774 the settled-worker
  park. A dependency park with no id now frees its slot once its worker is
  settled. The client ceiling and host budget are session based and
  unchanged.
- A session wedged in `needs_salvage` with a park marker poisons every
  respawn of its ticket (claim → revert → attempts+1, plus per-tick
  `session.salvage_skipped` noise): `cw spawn close --confirmed-dead <sid>`
  clears it, once the session is verified dead (absent from `~/.claude/daemon/roster.json`, transcript flat, no live process). **Now partially mechanized** — see §11.1's
  `park_marker_poison_clear` recipe (requires `concierge_enabled: true` and
  `consecutive_salvage_skips >= 1` on a confirmed-dead session).
- `disposition: unresolved_subagent_spawn` (#1646) is **not** an ordinary
  `phantom_surface` crash — do not just requeue it. It means the worker died
  or hung with a sub-agent spawn still in flight, so committed work may exist
  behind a verification tail that never ran. **Check the worktree and branch
  before requeueing:** look for commits ahead of the base branch, and for a
  half-finished stage the transcript never reported. Once you know what
  landed, requeue at the right stage (or close the ticket, but only when its acceptance criteria are verified satisfied, citing the merged PR/commit in the close comment, or it is verified duplicate/obsolete, citing the superseding ticket). The evidence is durable — `agent_spawn_stamp.unresolved_count`
  in the worktree's `.claude/cw-context.json`, with `last_stamped_at` giving
  the time the spawn began.
- **This one class parks even on a `reap_policy: auto` lane.** That is a
  deliberate, documented exception (see
  [`docs/session-disposition.md` §6b](session-disposition.md)), not a bug in
  your lane config: `auto`'s silent PENDING revert would re-run a session over
  possibly-committed work with nobody looking, which compounds the exact
  failure the stamp exists to catch. Everything else on an `auto` lane keeps
  reverting as configured. The reason is escalation-eligible (§11.2), so a row
  left parked here still pages after 45 minutes; it is deliberately excluded
  from concierge's auto-requeue (§11.1) for the same reason the override
  exists.
- `disposition: fix_dispatch_merge_conflict` means merging `origin/<base>`
  into the fix branch would conflict. Nothing was merged; the row parks
  `BLOCKED_ON_USER` on the first failure and keeps `pending_fix_dispatch`
  (not a resume point). Release: merge the base branch in the ticket worktree,
  commit, `git push origin HEAD:refs/heads/<branch>`, then
  `cw dev-queue requeue`. A requeue also raises one `fix_dispatch_stale_row`
  page when the retained handoff is dropped, as the ref park does.
- `disposition: fix_dispatch_ref_unresolved` (#2209) means the fix-loop
  dispatcher found **no remote ref whose tip matches the worktree's HEAD**,
  across all three rungs of its ladder: the branch the impl session's sentinel
  reported pushing (`last_result.branch`), the local branch's configured
  `@{u}`, and the templated `origin/<prefix>/<ticket>` guess. Either nothing
  was pushed, or everything that was pushed is behind the worktree.
  `pending_fix_dispatch` is **retained** on this park — as on
  `fix_dispatch_merge_conflict` and no other disposition here — preserving the REVIEW round's action list so you can read
  what the fix agent was going to be told. It is **not** a resume point:
  `cw dev-queue requeue` sets the row back to PENDING, which stops matching the
  parked-row exemption (that check gates on `BLOCKED_ON_USER`), so the #2142
  stale-handoff sweep drops the retained handoff and the ticket is claimed into
  a **fresh REVIEW session**. Whether requeue should resume the handoff instead
  is #2265. **Check before requeueing:** the
  worktree's HEAD versus what `origin` actually holds, and the impl session's
  reported branch name. If the work was never pushed, push it before requeuing;
  a requeue alone will re-derive the same failure. The reason is
  escalation-eligible (§11.2) and deliberately excluded from concierge's
  auto-requeue (§11.1), on the same reasoning as `unresolved_subagent_spawn`
  above: an agent-authored branch name is not automatically safe to keep
  retrying against.
- `disposition: running_row_session_lost` (#2715) means the row was RUNNING
  and bound to a session that has **no record in `sessions.json`**, usually
  because the state write failed after the worker launched
  (`spawn_post_launch_failed`). Reconcile parked it, keeping the dangling
  `session_id` as evidence, and charged no unproductive attempt. The
  leaked-worker sweep stops a live worker with no cw session once it is older
  than the grace window (180 s) and in a cw worktree base (#2670), so by the
  time you look the worker is normally gone. A worker the sweep spares (for
  example, its client was removed or its `worktree_base` changed) stays on the
  roster: `cw doctor` lists it as `spared-unrecorded-workers`, and you stop it
  with `claude stop <short_id>`. **Check before requeueing:** the
  ticket's worktree for unsaved work (commit and push it, or confirm it is
  junk), then run `cw dev-queue requeue <ticket> -c <client>`. Doctor class 5
  also lists this park as `wedge/blocked-on-user-dead-session` (a session
  absent from state counts as dead); its `--reap` release is the same as the
  requeue. Escalation-eligible (§11.2) and excluded from concierge's
  auto-requeue (§11.1). At most three rows park per tick; if `sessions.json`
  is empty or missing and more than three bound rows would park, reconcile
  parks none and logs a WARNING (inspect `sessions.json` before acting).
- `blocked_reason: tool_denied` with a dead session (#2617) is a class-5 finding with a provenance recipe, not the generic reap hint. The auto-mode classifier denied a tool call, often because an unmarked ticket comment that says it was relayed by an orchestrator steered the worker. Check the ticket's comments first. At the plan stage, record the decision with `cw dev-queue resolve`, which also requeues the row; `resolve` refuses any other stage. At the impl and review stages, use `cw review constrain` followed by `cw dev-queue requeue`. At every other stage (finalize included), no row command records a decision that stage reads: correct the cause of the denial (the text the denial cites), then `cw dev-queue requeue <T> -c <C>`; when the remedy is a code change, use `cw review constrain` followed by `cw dev-queue requeue <T> -c <C> --stage impl --regress`. A denial unrelated to provenance needs only the requeue. A plain `cw doctor --reap` revert is the same as a requeue and re-dispatches into the same denial when the cause is provenance.
- A `session.needs_attention` with `paused_status=running_row_no_session`
  (#2715) is page-only: a RUNNING row has had **no session bound** for at
  least 30 seconds after its claim. Nothing was changed. Read the breadcrumbs
  for live same-ticket sessions, then check `cw list` (sessions as recorded,
  not reconciled) and
  `cw dev-queue tasks`. A slow worktree phase or an unstamped worker looks
  like this and reconcile adopts the row once the evidence ties (#2591). Only
  when no worker is live for the ticket, release it with `cw doctor --reap`
  (class 2) or `cw dev-queue cancel` followed by
  `cw dev-queue requeue --from-cancelled`. The row's `advisory_note` reads
  `?no_session` until it is bound or claimed again. That "adopts once the
  evidence ties" holds only when the evidence can tie: a stale context (an
  earlier claim's session) never ties, and a row whose claiming process may
  still be alive waits. Those rows get the `unowned_running_*` outcomes below,
  or stay on this page.
- `disposition: unowned_running_row` (#3328) means the row was RUNNING with
  **no session bound**, its launch marker proved the claiming dispatcher gone,
  the daemon roster was readable and listed no worker homed on the worktree,
  and the worktree's `cw-context.json` tied the row to no session. Under
  `signal_only` reconcile parked it BLOCKED_ON_USER (one
  `session.needs_attention` with this `paused_status`), stopping, reverting
  and deleting nothing, and charged no unproductive attempt. The release
  authority is `cw dev-queue requeue <ticket> -c <client>` or
  `cw doctor --reap` (class 5, `wedge/blocked-on-user-dead-session`);
  `cw orchestrate run` does **not** authorize this park, because its
  `session.reap_proposed` names no session. `cw dev-queue wait` exits this
  park as BLOCKED, not ATTENTION: the ATTENTION mapping needs a Session with
  `reap_proposed_at`, and there is none (the same gap as
  `running_row_session_lost`; a separate ticket covers both). Under `auto` the
  row is reverted PENDING instead, with no page, but only when the in-lock
  re-read of `roster.json` is readable, non-empty and homes no worker on the
  worktree: `claude agents --json` cannot be re-read under the lock, so an
  empty roster proves nothing, and a lone unowned row on a quiet fleet waits
  for the page or for you. Not escalated and not auto-requeued. At most three
  rows act per tick, oldest claim first.
- A `session.needs_attention` with `paused_status=unowned_running_unconfirmed`
  (#3328) is page-only: reconcile cannot confirm who owns an unbound RUNNING
  row, and the breadcrumbs name the cause (`duplicate`, `bound_elsewhere`,
  `conflicting_session`, `stale_session`, `naive_datetime`,
  `unreadable_context`, `non_native` or `roster_unproven`). cw changed
  nothing: the row **stays RUNNING, keeps its lane slot**, and
  `cw dev-queue wait` keeps polling. The row's `advisory_note` reads
  `?unowned_unconfirmed: <cause>: ...` until a transition or an adoption
  clears it, and the page does not repeat for the same claim and cause. Check
  the roster and `cw list` for a worker on the ticket's worktree; only once
  you confirm none runs, release it with `cw dev-queue cancel <ticket> -c
  <client>` then `cw dev-queue requeue <ticket> -c <client> --from-cancelled`.
  Do not use `cw doctor --reap` class 2 for it: class 2 releases the row even
  with a live worker.
- **Launch-marker limits (#3328).** A failed post-launch stamp leaves the
  launch marker set, so while the dispatcher that claimed the row lives, the
  row reads as in flight and only an adoption or the generic `?no_session`
  page recovers it: no claim age ever triggers a park. That weakens the
  "release a stale claim" goal in practice, but it fails safe. A dispatcher
  or observer outside the host's initial pid namespace (a container or a
  sandboxed shell) stamps no marker and honours no "process gone" verdict,
  so such a row only ever waits or pages.

### Dependency holds (#2321)

A row that cannot start until an upstream PR merges is parked as a
`dependency_hold`: `BLOCKED_ON_USER`, `blocked_reason: dependency_unmerged`,
`blocked_on_pr: <N>` (or `<owner/repo#N>` for a cross-repo PR, #3634). It frees its lane slot (see
`occupies_lane_slot`, `src/cw/models/tasks/store.py`), so a waiting row no
longer starves its lane. The per-client ceiling is unchanged: it is session
based, so a still-live old session of the row keeps counting toward it.

Two ways in:

- **Operator:** `cw dev-queue hold <ticket> --until-pr-merged <N | owner/repo#N> -c <client>`
  or `cw dev-queue hold <ticket> --until-ticket-merged <T2> -c <client>` (give
  exactly one) replaces the old cancel, comment and requeue workaround. `<N>`
  is a same-repo PR number; `owner/repo#N` names a PR in any repo (one naming
  the client's own repo is stored as a same-repo hold). `--until-ticket-merged`
  resolves another ticket of the same client once, at hold time, to its
  recorded `pr_url` (or `adopted_pr_url`); a ticket with no PR yet is refused
  (hold on the number once it exists). The verb makes one `gh pr view` call
  outside any lock and refuses a PR that is MERGED (requeue instead), CLOSED,
  not found or unverifiable, or whose returned url names another repo or
  number than requested. An explicit or ticket-sourced ref needs the client's
  origin slug, resolved locally before the gh call.
- **Worker:** a `blocked` sentinel with `blocker.reason: "dependency_unmerged"`
  and `blocker.depends_on_pr` set (positive same-repo integer) or
  `blocker.depends_on_pr_ref` (`owner/repo#N`) is routed to the same
  `dependency_hold` disposition. A worker ref arms the auto-release only for
  the holder's own repo: the stale-dispatch registrar normalises an own-repo
  ref and refuses any other repo, restamping the row to a no-id
  `awaiting_operator` park, logging one WARNING and paging one
  `session.needs_attention` with `paused_status: dependency_ref_not_own_repo`.
  Release it yourself with `cw dev-queue hold <T> --until-pr-merged owner/repo#N -c <C>`
  (an operator hold accepts any repo). Without the id the park stays
  `awaiting_operator`; since #3774 it frees its slot once its worker is
  settled (nothing releases it but an operator requeue). A
  worker park with an id emits `session.needs_attention` (the existing
  worker-park emission is unchanged) and, because `dependency_hold` is not an
  attention-digest disposition, is not digest-buffered.

**COMPLETED is not merged.** Only the PR's own recorded merged state releases a
hold: a hydrated `pr_state` on a same-client row or an active client-tagged
watch. A dependency ticket that is COMPLETED, `shipped`, `merge_pending` or
`no_op` releases nothing on its own.

**Refusals.** `hold` accepts PENDING and BLOCKED_ON_USER rows. It refuses
RUNNING, COMPLETED, FAILED, AWAITING_OPERATOR_SIGNOFF and CANCELLED rows (the
last with a `requeue --from-cancelled` hint). It refuses a row that already has
a PR (`row already has PR #<n>; a hold applies before a PR exists`) and a row
whose bound session is still live (close it first with `cw spawn close`; `hold`
stops no session and never leaves an unowned ceiling session). It is an
operator verb: a dispatched worker may not call it.

**Repeats and conversion.** A repeat with the same N on an operator hold (no
bound session) is `unchanged`, exit 0, with no gh call. A different N moves the
hold in place. `hold` on a worker-parked `dependency_hold` clears `session_id`
and reports `updated (converted from worker park)`, so the row then releases on
merge under any `reap_policy`.

**Overwriting a parked row.** Holding an already-BLOCKED_ON_USER row replaces
its disposition and `blocked_reason`. `hold` prints what it replaced
(`replaced disposition <d>, blocked_reason <r>`) and writes an INFO log line. A
same-status move emits no `task.transition` event; the audit record is the
`ticket.held` event every mutating `hold` records (held, moved or converted),
which carries `previous_disposition`, `previous_blocked_reason`, `previous_pr`
and `cleared_session_id`. An `unchanged` repeat records none.

**Release.** Release is serve-tick only (`release_stale_gated_tasks`); there is
no other hook, and `cw dev-queue drain` and `cw doctor --reap` do not touch a
hold.

- An operator hold (no bound session) releases to PENDING when the PR merges,
  whatever the lane's `reap_policy`.
- A worker park with an id follows `reap_policy`: under the default
  `signal_only` the tick only stamps `stale_gate_detected_at`; under `auto` it
  releases.
- A PR closed unmerged never releases a hold. The tick emits one
  `session.reap_proposed` per episode with `proposed_action:
  dependency_hold_pr_closed_unmerged` and `evidence {"blocked_on_pr": N}`
  (plus `"blocked_on_repo": "owner/repo"` for a cross-repo hold, #3634); the
  row stays held until you requeue or re-hold it.
- An unknown PR state releases nothing.

`dev-queue wait` on a held row returns exit 2 immediately, since the row is
BLOCKED_ON_USER. Cancelled rows are not swept; the hold verb is the supported
path instead of cancelling.

**Watch retirement and hydration cap (#3654).** A `WatchedPr` is dismissed
(`status: dismissed`, kept in the store, not deleted) once its PR is MERGED or
CLOSED and no non-terminal row of its client still references it through
`blocked_on_pr` (matched on the ref's repo too: a `cross_repo` watch is never
kept alive by a same-repo hold on the same number, #3634). Retirement runs in the serve tick's release pass, and the
hydrate pass sweeps it too. Hydration fetches at most 20 active watches per
pass, oldest-hydrated first, and never fetches a dismissed or terminal watch.
A dismissed watch neither collides with a new registration nor feeds the
release evidence index.

Accepted limits, operator-visible:

- **Reopened closed-unmerged holds regress.** A CLOSED-unmerged dependency
  hold whose PR is later reopened and merged is no longer re-observed, because
  a terminal watch is not fetched while still referenced. The hold stays parked
  until the operator requeues or re-holds it. Before this change the watch was
  re-fetched and the hold released on merge.
- **Failing fetches take a slot.** A watch whose fetch always fails keeps no
  `pr_state`, sorts first and costs one of the 20 slots every pass. More than
  20 such watches would starve the rest. Follow-up debt, not fixed here.
- **Dismissed entries accumulate.** Dismissed watches are never pruned. Follow-up
  debt (prune or age-out).
- **No board badge.** A held row whose PR closed unmerged or whose id cannot be
  resolved has no `tasks` or board badge; the one `session.reap_proposed` event
  is the only signal. Follow-up debt.

- **Two clients, one PR.** Two clients cannot actively watch the same
  `owner/repo#N`; the second client's hold is refused with the collision
  message (#3634 keeps this rule).
- **Same-repo task-row evidence.** A same-repo hold on `#N` is satisfied by any
  same-client row whose `pr_state` is MERGED on number N, without comparing
  that row's `pr_url` repo with the client's slug (that needs git, which never
  runs under the queue lock). An explicit `owner/repo#N` hold matches only that
  exact repo.

An older cw reading a `WatchedPr` with `source: dependency_hold` fails
validation of that field.

**Rolling back past #3634.** The dev-queue schema version does not change, so
cross-repo data is recognised by content, not by `schema_version`. Before
rolling back, requeue or cancel every hold whose `blocked_on_pr` is an object
(`{"repo": ..., "number": ...}`; an older cw fails to load the whole store
with one), AND dismiss or remove every `watched_prs` entry with
`"cross_repo": true` (an older cw ignores the flag and would read it as an
own-repo fact, which can falsely release a same-numbered own-repo hold). No
CLI verb dismisses a watch: edit `dev_queue.json` with the dispatcher stopped.
Same-repo-only stores are byte-identical and need nothing.

### Merge prerequisites (#3791)

A merge prerequisite says: do not dispatch this row to any stage until a
same-repo PR merges. Unlike `hold`, it applies to a row that already has a PR
or a live session (the motivating case is a REVIEW row with an adopted PR whose
review needs another PR merged first), and it does not park the row now.

- **Declaration (operator only).**
  `cw dev-queue prerequisite <ticket> -c <client> --pr <N>` appends an entry to
  `TicketTask.merge_prerequisites`. The verb is refused inside a dispatch
  worker, and nothing derives an entry from review findings, ticket comments
  or the ticket body. Before any gh call it refuses a stale or unverifiable
  dispatch loop (`require_dispatch_loop_safe`; restart `cw dev-queue serve`),
  because a stale loop would drop the field on its next save and has no claim
  gate. It refuses a terminal row (COMPLETED, FAILED, CANCELLED), `owner/repo#N`
  (use `hold --until-pr-merged owner/repo#N` for a cross-repo wait), the row's
  own `pr_url` / `adopted_pr_url`, a PR another client already watches, and a
  ninth entry. A PR already listed is `unchanged` with no gh call. Otherwise one
  `gh pr view` outside any lock requires the PR OPEN and in the client's repo.
  The entry records the verified slug, the OS user as `actor` and
  `declared_at`.
- **Trust model.** The only input is the operator's `--pr`, verified once at
  declaration. Merge is observed later only through the PR's own recorded
  merged state (an active client watch or a same-client row), as for any hold.
- **Gate.** At the claim (`_screen_and_claim`, the sole PENDING-to-RUNNING
  transition), a row with an unsatisfied entry is parked as `dependency_hold` /
  `dependency_unmerged` with `blocked_on_pr` set to the first unsatisfied
  entry, `session_id` cleared and the stage unchanged. No attempt, unproductive
  attempt or regress attempt is charged, no lane slot is held and nothing is
  spawned. The park records `ticket.held` (the `hold` payload shape, with the
  entry's verified slug as `repo`) and pages no one. The closed-ticket guard
  runs first, so a closed ticket is still cancelled, not parked. Entries are
  applied one at a time, in declared order.
- **Release.** The park is a sessionless dependency hold, so the
  stale-dispatch registrar watches the PR from the next tick and
  `release_stale_gated_tasks` releases it to PENDING on a verified merge,
  under any `reap_policy`. Just before that release, every entry whose PR is
  in the client's merged evidence is stamped `satisfied_at`; the stamp is the
  durable record, because the merged watch is retired in the same save. An
  unknown or open state releases nothing. A PR closed unmerged leaves the row
  held and emits the usual once-per-episode `dependency_hold_pr_closed_unmerged`
  `session.reap_proposed`. A `requeue` while the PR is unmerged re-parks the
  row at its next claim.
- **`--remove`.** `cw dev-queue prerequisite <ticket> -c <client> --pr <N> --remove`
  drops the entry with no gh call and no loop guard (removal is the fail-open
  direction). If the row is a sessionless `dependency_hold` on that PR, removing
  the last unsatisfied entry returns it to PENDING (`task.transition`), and
  removing one of several moves `blocked_on_pr` to the next one. An operator
  `hold` on the same PR is indistinguishable from a gate park and is released
  the same way.
- **Claim-only limit.** The gate applies at stage dispatch only. The in-stage
  review fix-agent spawn of an already-claimed attempt
  (`cw.reconcile.fix_dispatch`) is not gated, so a prerequisite declared
  mid-review takes effect at the row's next claim.

Operator notes:

- **Downgrades.** The dev-queue schema is v70; read "Plan scope drift recovery
  (#4042)" below before any downgrade. An older cw that resaves the queue drops
  the v70 `posted_comments` claims (#4598), so an unmarked comment a session
  posted counts as operator text again. The v68 `plan_ledger_digest` field
  (#4245) is dropped by an older cw that resaves the queue, and the next
  codex PLAN then starts a new findings-ledger lineage, silently losing the
  open decisions and carried obligations the old ledger held. The merge-prerequisite field
  arrived at v65: an older cw that loads and resaves `dev_queue.json` drops
  `merge_prerequisites`, and the gate stops applying (fail-open on downgrade
  only). After any downgrade, re-declare the prerequisites. The v66
  `base_branch` field (#3779) is the dangerous direction: an older cw that
  resaves the queue drops it, which silently retargets an epic row to the
  client's default branch. Do not downgrade cw while such a row is queued.
- **A park that never releases by itself.** If the client's origin slug cannot
  be resolved, the registrar never watches the PR and nothing releases the
  row. `cw dev-queue show <T> -c <C>` lists
  the requeue and `cw dev-queue prerequisite <T> -c <C> --pr <N> --remove`, in
  that order; remove the entry to clear it (a requeue alone re-parks).
- **Shared wording.** The verb reuses `hold`'s verifier, so its refusals may
  mention "hold", "requeue instead" or `owner/repo#N`. This verb is same-repo
  only; cross-repo prerequisites belong to `hold --until-pr-merged owner/repo#N`.
- **Hand edits.** An entry edited to carry a `pr.repo` is ignored (never parks
  a row and never matches evidence). A structurally invalid entry (for example
  `pr.number` 0) fails the store load like any other typed row field.

### Plan scope drift recovery (#4042)

An adopted row parked `BLOCKED_ON_USER` at `impl` as `plan_scope_drift` has two
exits that grant **no file**:

```bash
cw dev-queue recover-plan-scope-drift <T> -c <C> \
  --action replan|retry-original-plan \
  --expected-head <full adopted head sha> \
  --expected-park <recovery-... token>
```

All options are required. The third exit, `approve --scope-drift <paths>`
(§"Which verb for which park"), grants files and is unchanged; its park token is
a different token, and each verb rejects the other's.

**Who may run it.**

- Native self-recovery by the worker or an unattended recipe is **not**
  allowed: a dispatched worker is refused, and recipes never sign.
- An authorized external queue supervisor **may** invoke the guarded CLI
  unattended while the normal dispatch loop is healthy. There is no
  confirmation prompt. A stale or unverifiable loop is refused
  (`require_dispatch_loop_safe`; restart `cw dev-queue serve`).
- Only the later returned-plan **signature** (`cw dev-queue approve`) belongs to
  the operator personally.

**Which rows.** The row must be adopted, own its park alone (no other
non-terminal row of the ticket, branch or adopted PR; a terminal session record
that parked it with this blocker), and have no fix dispatch, usage-limit act or
adoption re-pin in flight. An **active** human-kept gate refuses `human_gate`.
Future gates (`hold_finalize`, signoff, `scope_hint: large`) neither block a
recovery nor are spent by it: they fire later as usual.

**Reading the park.** `cw dev-queue show <T> -c <C> --json` carries
`scope_decision.recovery`: `park_token` and the open `actions`, each with its
full command. The text view appends `recovery_park=` and `recovery=`. The view
reads only files and the queue, so the daemon roster, the live PR, the checkout
and the merge are checked when the command runs. Retry is never listed without a
signature and a matching blocker record.

#### Choosing the action

- **`replan`** returns the row to `plan`. The approval, plan signature, file
  grants and review feedback move into the transition receipt; the old `.cw`
  plan and review artifacts move to `.cw/archive/scope-replan-<transition_id>/`
  (nothing is deleted); the row holds a **plan signature hold**. No attempt is
  charged. Adoption, branch, constraints, resolutions, prerequisites,
  `hold_finalize`, signoff and `scope_hint` are unchanged.
- **`retry-original-plan`** re-runs `impl` on the unchanged signed plan. Use it
  only when one external PR caused the whole park and that PR has since merged.
- When retry is refused and replan is open, the error says
  `Reviewed replan remains available: --action replan.`

**Supported backends.** Replan needs a PLAN stage that runs the review
stations: `claude-native` or `codex`. OpenCode's PLAN runs no station, so
replan refuses `backend_unsupported` there (and `stage_unavailable` on a lane
with no PLAN stage); an old signoff marker in `.cw/plan.md` changes
nothing. Retry needs an IMPL backend that checks the boundary: `claude-native`
or `codex`. Neither verb changes a lane's configuration.

#### Signing a returned plan

While the hold is unsigned the row cannot enter any stage past `plan`:
`requeue` past it, the plan auto-bypass, gate recipes and `resolve --approve`
are all refused or skipped, and a `no_op` result does not retire the PR. When
planning finishes, cw parks the row `approval_gate`.

- A **reviewed** plan pages `returned plan reviewed (<fingerprint>); awaiting
  signature: cw dev-queue approve <T> -c <C>`. That `approve` is an
  operator-only human gate at every scope tier; it records the signature and
  advances the row. A signer whose operator login cannot be resolved signs
  nothing.
- An **unreviewed** plan raises no petition. `approve` then re-runs planning and
  signs nothing; `requeue` re-runs it too.
- **Review evidence.** On `claude-native`, signoff markers prove nothing: cw
  reads the Claude Code harness's own subagent records, outside the worktree,
  and requires that the planning session spawned both a Plan Reviewer and a Plan
  Soundness Reviewer after the replan, that each finished, and that each read
  text equal to the final `.cw/plan.md` (comment lines starting `<!-- plan-`
  aside). A plan changed after its review, or reviewed from pasted prompt text,
  is unreviewed. These records have the same trust level as the transcript
  result sentinel cw already reads: a process that can write the operator's home
  directory could forge either. On `codex`, cw runs both stations itself and
  stamps the markers only when both are clean, so the markers are the evidence.
- A plan that lists no file under `## Files Modified` is never signable: the
  scope gate could not measure it. `approve` re-runs planning.

#### Retrying the original plan

Retry requires all of:

1. **A native signature of the original plan.** It is recorded when an
   `approve` (or an authorized recipe, where no human signature was required)
   advances an adopted row out of PLAN and the sentinel's plan fingerprint
   matches the plan file. **Limit:** an ordinary approval whose sentinel carried
   no fingerprint (null or omitted, as when no draft was in hand) records no
   signature, and nothing reconstructs one from a file or a tracker marker. Such
   a row refuses `plan_unsigned`: retry is possible only after a replan, whose
   returned plan is signed by `approve`. An adopted row enters at impl or
   review, so only a PLAN approval made after adoption qualifies.
2. The plan, its file list, its worktree and both policies (review settings and
   the installed scope gate) unchanged since signing, and no grant naming a path
   outside the signed list.
3. **The blocker recorded while it was still open:**

   ```bash
   cw dev-queue prerequisite <T> -c <C> --pr <N> \
     --expected-park <recovery-... token>
   ```

   This declares the merge prerequisite (or annotates an existing one) and
   binds it to this park, head, plan and path list as the **sole** external
   blocker. A merged PR cannot be bound, a binding is never copied to a later
   park, and `--expected-park` cannot be combined with `--remove`. A refusal
   prints `{"scope_blocker":"not_recorded","reason":"<code>"}` and changes
   nothing. Re-running it for the same park prints `unchanged`.
4. The bound PR merged, and a proof that its merge cleared the park. cw runs the
   installed scope gate on `merge-base(base, head)..head`, once with the base tip
   recorded at binding (it must reproduce the park's extra files) and once with
   today's base tip (it must pass), and requires the removed files to be the
   PR's own.

**Merge-base limit.** The proof uses gate 2's own comparison. Merging the
dependency into the base moves the fork to it when the head already contains its
commits, so the extra files disappear. A **squash** merge leaves the fork where
it was, so the same extras remain: retry refuses `scope_still_exceeded` and the
way forward is replan. cw never rewrites the branch and never substitutes a
two-dot or synthetic merge diff. A head that shares no commits with the merged
dependency, or a codex park over uncommitted turn files, cannot retry either.

An applied retry stays open until the row passes IMPL. Dispatch rereads
everything it rests on before each spawn, and the worker rechecks origin's head
and base tips and its local HEAD before its first write.

- **Diverged** (a value was read and differs): the retry is invalidated, the
  drift park is restored as a new park with new tokens, and one
  `session.needs_attention` (`scope_retry_stale`) is recorded. Re-read `show`:
  it lists the recovery actions and the guarded grant that the restored park
  supports. If the parking session's record is gone, neither exists: remove the
  row (`cw dev-queue remove`) and re-adopt the PR.
- **Deferred** (a value could not be read: gh or origin access, the gate script,
  the plan, the session record): nothing is written. The claim returns to
  PENDING for 60 seconds, uncharged, with `scope_retry_deferred` logged and a
  `dispatch.tick` `skip_reason: scope_retry_unverified`. A streak that lasts 15
  minutes pages **once** (`scope_retry_unverified`). Restore the unreadable
  source and dispatch re-checks automatically, or end the retry with
  `cw dev-queue cancel <T> -c <C>`. A streak that includes a worker's own
  unreadable boundary report survives a successful dispatch check: it ends only
  when a worker gets past that check or the retry closes.

#### Output, replay and refusal codes

The first output line is JSON. `applied` and `already_applied` exit 0; `stale`
and `not_applied` exit 1 and write nothing. Repeating the command with the same
token replays it: `already_applied`, which finishes an incomplete archive or a
missing event and changes nothing else. A token that no longer names the
effective transition returns `stale`, with the receipt as history only:

- `other_action`: the token applied the other `--action`.
- `stale_head`: a different `--expected-head`.
- `owner_changed`: another row now carries this ticket.
- `row_cancelled`: the row was cancelled.
- `retry_invalidated`: the retry was closed by a divergence, regress or later
  drift park.
- `park_replaced`: a later park or transition replaced this one.

Refusal (`not_applied`) codes:

- Row and park: `park_changed` (not that adopted drift park any more, or the
  token moved), `human_gate`, `ownership_unproven`, `session_not_terminal`,
  `session_pruned` (record archived: replan only), `live_session` (cw never
  stops it; after it finishes, `cw spawn close <id>` without `--requeue`),
  `roster_unreadable`, `row_held`, `pin_unsettled`.
- PR, head and checkout: `stale_head`, `head_unavailable`, `base_moved`,
  `worktree_mismatch`.
- Lane: `stage_unavailable`, `backend_unsupported`.
- Plan and signature (`plan_unreadable` also refuses replan for a symlinked or
  non-regular `.cw` plan path; the rest are retry only): `plan_unsigned`,
  `human_signature_unproven`, `plan_unreadable`, `plan_changed`,
  `policy_changed`, `scope_gate_unavailable`, `prior_grant`.
- Blocker (retry and binding): `external_blocker_open`, `blocker_unrecorded`,
  `blocker_not_sole`, `park_paths_unreadable`, `blocker_unmerged`,
  `blocker_unverified`, `blocker_not_reproduced`, `scope_still_exceeded`.

#### Holds and releases

- `approval_gate` with a returned plan: `approve` (operator-only when the plan
  is reviewed; otherwise it re-runs planning).
- `plan_signature_hold`: something tried to move an unsigned plan past `plan`.
  `cw dev-queue requeue <T> -c <C>` re-runs planning.
- `backend_unsupported` / `stage_unavailable`: restore the stage on
  `claude-native` or `codex`, then `requeue`. An open retry survives this park.
- `scope_archive_incomplete`: resolve the named file (the archive refuses to
  overwrite a copy that differs), then re-run the recovery command `show` lists,
  or `requeue`; the next claim finishes the archive. Nothing spawns while an
  archive is pending.
- `scope_retry_unverified`: a PENDING row; see **Deferred** above.
- **A blocker that closed unmerged** keeps the row held, replan included (a
  replan keeps prerequisites, so the row parks `dependency_hold` at its next
  claim). Release it with
  `cw dev-queue prerequisite <T> -c <C> --pr <N> --remove`; the signature hold
  stays. A squash-merged bound PR costs one ordinary hold and release.

#### Restart and downgrade

The row, its hold and the receipt are saved in one write before anything else
moves, so a crash leaves either the untouched park or the applied transition.
Re-running the command, or the next claim, finishes a pending archive, and the
`ticket.requeued` event is recorded at most once per transition.

**Downgrade requirement (schema v67).** An older cw drops holds and receipts
when it saves the queue, so a returned plan could advance unsigned. Before any
older cw touches the queue: stop `serve`; drain affected workers; sign, or
remove with `cw dev-queue remove`, every unsigned held row and open retry (find
them in `cw dev-queue tasks --json`: `plan_hold` without `signed_at`, or a
`scope_recoveries` entry of action `retry-original-plan` in state `pending`;
cancelling is not enough). Otherwise keep the older install isolated from this
state directory.

### Dispatch-loop staleness page (`dispatch_loop_stale`)

A `session.needs_attention` with `paused_status=dispatch_loop_stale` (#1875)
says: **this client has pending work, its last `dispatch.tick` is older than
90s, and it is not sitting behind a live executor-blocked marker.** It recurs
every `dispatch_stale_notify_interval_minutes` (default 15) until the
condition clears. `breadcrumbs` carries `pending=<n> age_s=<n>`; the client
is in the `client` field (`ticket_id` is null — this signal is client-scoped,
not ticket-scoped).

Triage in this order — the page does *not* tell you which of these it is:

1. **Did the loop process die?** `cw doctor` (its `loop-liveness` check is the
   on-demand form of this exact predicate) plus a process check for the
   `cw dev-queue serve` / `run` process. Dead → restart it:
   `cw dev-queue run`.
2. **Is a scoped `serve` starving this client?** If a loop is running but was
   started as `cw dev-queue serve -c OTHER`, it holds the #1362 singleton
   lock and will never tick this client. Look for the boot-time
   `scoped serve (client=…)` WARNING in that process's log. Fix by restarting
   it unscoped, or rescoping it once the scoped client drains.
3. **Is it legitimately blocked?** A paused lane or a tripped circuit breaker
   halts dispatch without stopping the ticks, so this page usually means the
   loop itself is not running — but a lane paused *and* a loop that exited is
   a real combination. `cw dev-queue status` shows `[PAUSED]` lanes;
   `cw lane resume <CLIENT> <lane>` clears one.

Do **not** treat a recurrence as a new incident: the recurrence cadence is the
signal deliberately re-firing while the condition persists, exactly like the
`lane_circuit_paused` page above. The debounce stamp clears itself the moment
the client ticks again, so the next genuine episode pages immediately.

### Reading lock-hold numbers (#2637)

cw records how long the **sessions** lock (`.sessions.lock`) and the
**dev-queue** lock (`.dev_queue.lock`) are held, so a slow or wedged holder
shows up as a number instead of a guess.

**What is measured.** Both locks go through one seam,
`cw.config._guarded_state_lock`. The *hold* runs from the `flock` acquisition
returning to just before the unlock. The *wait* (from just before the
acquisition to it returning) is recorded separately. The *caller* is the
first frame outside the lock plumbing, as `module:qualname` (for example
`cw.dispatch.tick:dispatch_tick`; a `mutate_state` call is labelled with the
function that called `mutate_state`). Each sessions-lock record also carries
`state_io_s`, the time spent inside `load_state`/`save_state` during that
hold, and `state_bytes`, the `sessions.json` size when the record was written.
A hold is recorded when it was **held or waited for at least 0.25 s**.

**Where to read it.**

- `cw doctor`, check `lock-holds` (also in `cw doctor --json`): each lock's
  longest completed hold in the last hour with caller and age, "at least N
  recorded", the longest wait when it reached 10 s, the aggregate state
  load/save share, and the `sessions.json` size at the longest hold.
- `cw dev-queue status` (text mode only): one footer line,
  `Longest completed lock hold, last hour: …`. `--json` is unchanged.
- The raw records: `~/.local/share/cw/lock_holds.<YYYY-MM-DD>.jsonl` (one
  file per UTC day; today's and yesterday's are kept). Every recorded hold is
  also logged at DEBUG on logger `cw._lock_hold`, before the cap below
  applies.

**Thresholds.** Recorded at or above 0.25 s held or waited; doctor warns
(advisory, `ok` stays true) at or above 10 s held or waited.

**Limits.**

- *Completed holds only.* A hold still in progress, or a process killed
  mid-hold, leaves no record. For a lock that is held right now, find the
  holder with `lsof ~/.local/share/cw/.sessions.lock` (or `.dev_queue.lock`).
  A bounded acquisition that timed out was never held and leaves no record
  either.
- *Counts are lower bounds.* Records are capped at 1 MiB per UTC day. Past
  the cap only records with a hold or wait of at least 10 s are appended, up
  to a hard ceiling of 2 MiB, and one marker line is written when the cap
  trips (another when the ceiling does). Doctor then prints "record cap
  reached; counts are lower bounds", and after the ceiling also "nothing more
  is recorded today". The DEBUG log is not capped.
- *The share is survivor-biased once the cap trips.* Past the cap only the
  10 s+ holds are kept, and past the ceiling nothing is, so the aggregate
  state load/save share is computed over the holds that survived, not over
  every hold that day.
- *Notes can be stranded.* A hold is written only once its thread holds no
  guarded lock. A dev-queue hold taken while the thread holds a guarded lock
  that does not go through this seam (the dispatch-plan lock,
  `dispatch_state_lock`, the focus lock) stays in memory until that thread's
  next sessions or dev-queue release, and is lost if the process exits first.

**Kill switch.** `CW_LOCK_HOLD_RECORD=0` (read once at process start; default
on) turns off recording and the state load/save timer in that process.
Existing sidecar files are still read by doctor and status.

**The pruning decision rule.** Use the *aggregate* state load/save share over
the window's sessions-lock holds: `state_io_fraction = sum(state_io_s) /
sum(held_s)` over the recorded sessions holds that carry a `state_io_s`
figure. It is not the longest hold's own ratio, and it covers recorded holds
only. `dev_queue` holds have no such figure ("n/a").

- **Aggregate `state_io_fraction >= 0.5`:** load/save of `sessions.json`
  dominates, so a smaller file shortens holds. Run `cw session prune`
  manually. Doctor adds the `cw session prune` pointer in exactly this case.
- **Below 0.5:** pruning will not fix long holds. Look at what the named
  callers do while they hold the lock: the in-lock work the #1232 family
  moved out, the ADR-0019 allowlist of in-lock subprocesses, and the
  bounded-wait history in #2491, #2500 and #2501.

**Automatic pruning (#2965).** `cw dev-queue serve` also prunes on its own.
The loop body calls a guarded step right after the stale-client watchdog,
once `dispatch_tick` has returned and the loop thread holds no guarded lock.
The step runs at most once per `sessions_auto_prune_interval_minutes` (default
60), gated by the `last_run_at` in the `sessions_auto_prune.json` sidecar in
the state dir, and takes one bounded `sessions_lock` per run. It archives at
most `sessions_auto_prune_max_per_run` (default 500) terminal sessions older
than `sessions_auto_prune_age_days` (default 30), oldest first, so a large
backlog drains over several runs. Set `sessions_auto_prune_enabled: false` in
`orchestrator.yaml` to turn it off.

- *Exemptions* are the manual command's, plus one: ACTIVE and IDLE sessions,
  terminal sessions with any dev-queue row for their `(client, ticket_id)` in
  any status, and the session whose id is any row's `session_id`.
- *Audit:* a run that archived or deleted at least one session emits one
  `sessions.auto_pruned` event (docs/events.md). A run that finds nothing
  updates the sidecar and emits nothing.
- *Doctor:* `cw doctor` check `sessions-auto-prune` reads the sidecar: last
  run, counts, cutoff, `sessions.json` size before and after, and "capped;
  more eligible" while a backlog remains. It is advisory (`ok` stays true) and
  warns only when the last run failed (for example a bounded lock timeout).
- *Failure:* an operational failure is logged, recorded in the sidecar and
  retried at the next interval. A lock-discipline violation is a programming
  error and is re-raised, never recorded as a failed run. If `save_state`
  fails persistently after the archive append succeeded (for example disk
  full), each hourly run re-appends the same sessions (at most
  `max_per_run`) to the archive: duplication is bounded, and the doctor `warn`
  surfaces it.
- *Measurement:* the auto-prune's own load and save hold is recorded by the
  lock-hold seam under the caller `cw.session_retention:prune_sessions`, so it
  counts toward the `state_io_fraction` the decision rule above reads.
- `cw session prune` remains the manual path (no `--max`, everything eligible
  in one run) and the decision rule's remediation when auto-prune is disabled.

### Fallback tmp retention (#2682)

Workers whose per-worktree env block is not honored fall back to the shared
`~/.cw/tmp` (#2672). The dispatch loop sweeps that dir after each tick, gated by
`worker_tmp_fallback_retention_interval_minutes` (default 60) through the
`worker_tmp_retention.json` sidecar. Removal rules: a file or symlink goes when
the newer of its mtime and ctime is older than `worker_tmp_fallback_retention_days`
(default 7) and no live process holds it open or as cwd. A directory goes only
if it was stale at scan time and is empty when its turn comes. Symlinks are
unlinked, never followed. The root is never removed, and entries on another
device are skipped. A run is capped at 5000 removals.

- *Ownership:* on Linux, `/proc/<pid>/cwd` and `/proc/<pid>/fd/*` protect the
  path and its ancestors up to the root. Without `/proc` the sweep is age-only,
  and the sidecar records `proc_guard: false`. A `/proc/<pid>` entry that cannot
  be read (any error other than the process vanishing) protects nothing and is
  counted, once per pid, as `unreadable_procs` in the sidecar; same-uid cw
  workers are readable, so foreign-uid entries are the expected count. An empty
  or missing root skips the scan but still records whether `/proc` is readable.
  Residual risk: an unheld file
  re-read by path after more than the retention window of idleness. A bound
  unix-socket file is never removed: the `/proc` fd guard cannot see a socket as
  a path, so the sweep keeps it regardless of age.
- *Disk pressure:* the dispatch disk-pressure gate also probes this mount when it
  is not the worktree-base mount. Pressure here holds every client PENDING. The
  WARN line and the skip and bypass events name the mount (`disk_gb_mount`,
  `disk_inode_mount`).
- *Doctor:* `cw doctor` check `worker-tmp-fallback` reports the mount's free GB
  and inodes, a bounded tree measurement, and the last run, including the guard
  state (`/proc guard on`, `/proc guard on, N processes unreadable` or `age-only
  (no /proc guard)`). It is `ok=false` on a shortfall, and warns only when
  retention is enabled and the last retention run failed. The guard state never
  warns.
- Disable with `worker_tmp_fallback_retention_enabled: false`. Retention is not
  gated by `reap_policy`.

### Event archive retention (#4026)

The inbox auto-prune moves trimmed events into `events/inbox.<UTC date>.jsonl`
under the events dir. Only `cw usage-report --flow` reads those files back
(#4244), and it never changes them. The dispatch loop
sweeps them after a tick, at most once an hour, gated by the
`event_archive_retention.json` sidecar in the state dir. A file whose filename
date is more than `event_archive_retention_days` (default 30) before today (UTC)
is deleted; `0` keeps archives forever.

- *Scope:* only regular files named `inbox.<YYYY-MM-DD>.jsonl` with a valid
  date. The live `inbox.jsonl`, `.inbox.lock`, `cursors/`, symlinks and the
  session-store archives (`sessions.*.json` in the state dir, which
  `find_session_by_id` reads) are never touched.
- *Locking:* none. The archive writer only appends to today's file, and the
  cutoff is always at least a day before today.
- *Failure:* a file that cannot be removed is counted and the sweep continues.
  A sweep that cannot list the events dir is logged, recorded as failed in the
  sidecar and retried next hour. No event is emitted.
- *Doctor:* `cw doctor` check `event-archives` reports the archive count, total
  size, oldest date, the retention setting and the last sweep. It is advisory
  (`ok` stays true) and warns only when the last sweep failed.

**Tie-in to the watchdog.** A `cw dev-queue serve` wedged on `.sessions.lock`
stops emitting `dispatch.tick`. The mainstream watchdog's dead-man's switch
pages on exactly that (see §11.3), and so does `dispatch_loop_stale` above,
but the watchdog only runs if the orchestrator ran `cw watchdog install` and
activated the timer. The lock-hold numbers then tell you who held the lock and
for how long once it was released.

### Reading the no-result session breakdown (#2840)

`cw event session-outcomes` splits every worker session (`session.spawned`) in a
window into those that emitted a result and those that did not, and buckets the
latter by cause. It is read-only: it writes no event, history or session data.

```bash
cw event session-outcomes --days 42 --json > outcomes.json
cw event session-outcomes --days 42 -c <client>   # multi-client hosts
```

Options: `--days N` (default 14), `-c/--client` (repeatable or comma-separated),
`--samples N` (default 3 session ids per cause), `--json` (schema
`schema_version: 1`).

**Buckets.** A session with no `session.result_emitted` lands in the first
matching bucket, in this order:

- `late_sentinel_superseded` (#2407): a same-ticket predecessor was released
  (requeue, phantom revert, timed out, reap proposed, or operator close) and then
  emitted a result after this session spawned. Derived from events, so it is a
  heuristic with false positives.
- `operator_close`: closed by `cw spawn close` (history record, detail
  `operator_close`).
- `usage_limit`: usage-limit completion, cutoff or pause.
- `phantom`: phantom revert, phantom surface reap, or merged phantom reap.
- `crash`: `session.completed` with `crashed: true` (includes codex boot orphans).
- `reap`: any other reap proposal or authorization, or a timeout.
- `parked_needs_attention`: needs-attention with no terminal event (the #2652
  wedge shape).
- `completed_no_result`: completed, not crashed, no result. The result append
  is best-effort (#2465), so this can over-count.
- `in_flight`: the session is still non-terminal in `sessions.json`. Not a
  failure. A wedged-but-live session with no attention or reap event reads here.
- `unclassified`: no terminal evidence and not live (events may be pruned).

Invariant: the bucket counts sum to `spawned - with_result`. `no_result_rate`
includes in-flight. `largest_cause` excludes in-flight. `failure_rate_excl_in_flight`
removes in-flight from both numerator and denominator.

**Window truncation.** `window_truncated` is true when the window starts before
the oldest event of the types the report reads. Inbox retention and
`cw event prune` bound the lookback. On a young inbox this can be a false
positive.

**Samples.** `sample_session_ids` are the entry point for investigation:
inspect those sessions' transcripts before deciding a cause.

**Doctor.** The `session-outcomes` check shows the 7-day rate, the largest cause
and the command to run. It is informational on the rate and never warns on it.
It warns only when the inbox or history cannot be read. That warning names the
exception type and its message (for a file error, the `OSError` text with the
failing path) and points at `cw event session-outcomes --days 7`, which reads
the same files and reproduces the error (#3123).

**Follow-up procedure.** Run the command on the real host, attach the output to
the tracking ticket, and file one fix ticket per non-empty cause, largest first.
Link #2840, #2652 and #2407 where relevant. Do not automate action on the
heuristic buckets.

### Quota walls: probe before pausing

Worker transcripts ending in "You've hit your session limit" are evidence of
a PAST window, not the current one. Before pausing a wave:
`claude -p "Reply with exactly: WORKER-OK" --model <worker-model>` — if it
answers, the wall is gone. During a genuine wall, STOP the dispatch loop
(each tick burns an attempt per pending ticket into the wall). Once the wall
is gone but a back-off window is still armed, lift it with
`cw dev-queue usage-limit clear` (see "Clearing a window early" below), which
runs this same probe first.

### Usage-limit back-off windows

- Windows are per client. `usage_limited_until` in `dispatch_state.json` maps
  client name to deadline; one client's limit does not park the fleet.
- `usage_limit_armed_at` is FLEET-LEVEL (#2276): the LATEST arm time across
  clients, not a per-client time. Do not read it as "when client X was
  limited". It feeds only the single fleet-level `dispatch.usage_limit_cleared`
  `detected_at`. It is a historical marker, not expiry-checked.
- A transcript-derived (reconcile) detection does not touch a client whose
  window is still open. It arms only the known clients with no open window.
- For a worker missing from the roster, the limit message must be within
  five minutes of both the transcript tail and the reconcile tick (#4431).
  For messages without a timestamp, the worker transcript's modification
  time supplies the age. A shorter configured back-off also limits the
  age. Clearing the source client suppresses earlier evidence from that
  client. A fresh limit from another client can still trigger back-off.
- A failed persist of a window logs a warning and emits no
  `dispatch.usage_limit_armed` event. The loop still backs off in memory for
  that process. Check the log for `did not persist` when an expected armed
  event is missing. If the event write fails after the window is persisted,
  the next restart recovers the missing audit event before dispatch resumes.
- A per-client arm time is a separate ticket if it is wanted.

#### Inspecting windows

- `cw dev-queue status` prints a `Usage-limit windows:` block, one line per
  active window:
  `  <client>: until <iso> (armed-at <iso|none>, fleet-level; source <parsed_reset|flat_backoff|none>)`.
  `armed-at` is the fleet-level `usage_limit_armed_at` described above, not a
  per-client time. `source` is from the latest matching
  `dispatch.usage_limit_armed` event, `none` when there is none.
- `cw dev-queue status --json` carries the same data as a per-client
  `usage_limit` object (`client`, `until`, `armed_at`, `source`), or `null`.
- `cw doctor` reports one advisory `usage-limit/<client>` line per active
  window: `usage-limit window for <client> is active until <iso>; lift it
  early with: cw dev-queue usage-limit clear -c <client>`.

#### Clearing a window early (#3547)

`cw dev-queue usage-limit clear -c <client> [--dry-run] [--force]` lifts a
client's window after the account limit was reset by hand.

- It reads first. With no active window and no waiting rows it prints
  `nothing to clear for <client>: no active usage-limit window and no waiting
  rows` and exits 0. `--dry-run` prints `dry run: would clear ...` /
  `dry run: would release <ticket>: next_eligible_at <iso> -> <iso|none>` /
  `dry run: no changes made`, changes nothing and runs no probe.
- Otherwise it runs the probe above (`claude -p "Reply with exactly:
  WORKER-OK"`, `--model <worker_model>` when the client pins one) once, with
  no lock held:
  - limited: `refusing to clear <client>: the account probe reports the usage
    limit is still in effect (...). Re-run with --force to clear anyway.`
  - probe error (timeout, `claude` missing, unrecognised reply) fails closed:
    `refusing to clear <client>: the account probe could not determine the
    account state (...). Re-run with --force to clear without probing.`
  - `--force` skips the probe entirely, for example when the `claude` binary
    is unavailable on the host.
- What it removes: the client's `usage_limited_until` entry, and every future
  `next_eligible_at` on the client's PENDING rows. That stamp is shared by
  usage-limit, spawn-error and worktree-occupied waits and a row does not
  record which one wrote it, so all of them are released (the dry run says
  so). What it keeps: gate-block waits (`gate_block.until ==
  next_eligible_at`; a gate wait layered under a later wait is restored),
  `spawn_error_count`, and RUNNING, BLOCKED_ON_USER and terminal rows.
- A running dispatch loop needs no restart. The clear records a per-client
  clear mark (`usage_limit_cleared` in `dispatch_state.json`) in the same lock
  hold as the window pop. The loop drops its in-memory copy of the window on
  its next tick, and its post-tick arm never re-persists the stale copy.
- It records one `dispatch.usage_limit_cleared` with `trigger: "operator"`
  (see `docs/events.md`); the loop does not emit its own lapse event for it.
- The state changes come first: the window pop and clear mark, then the row
  release. The audit event is recorded after both, so its payload reports what
  the clear actually did. If the window clear itself fails, no event is
  written and the error propagates; nothing was cleared.
- If the audit event cannot be written after the state has changed, the
  clear is NOT rolled back. The command prints the success summary
  (`cleared usage-limit window for <client> (was until <iso>)`, plus the rows
  released), then exits non-zero with `usage-limit window for <client> was
  cleared (was until <iso>; released <n> row(s)) but the
  dispatch.usage_limit_cleared audit event could not be recorded: <error>`.
  The window stays cleared, so a re-run finds nothing to clear and exits 0
  without recording a second event. That audit line is lost; the stdout
  summary and the non-zero exit are the record. Fix the event log before the
  next clear.
- If the row release fails after the window was cleared, the command still
  records the event (its `rows_released` lists only the rows actually
  released) and then exits non-zero. A re-run releases the remaining rows.

A clear can be overridden by a detection that really happened. Each of these
re-arms the window after a clear; the remedy is to re-run the clear:

- a spawn-time usage-limit detection in the same tick as the clear;
- a reconcile "phantom" sweep that re-arms the known fleet on the first tick
  after the clear;
- a mid-turn act whose session hit the wall before the clear, but which
  reconcile first notices after it;
- a clear that lands between a mid-turn act's arm and its finish, which leaves
  the requeued row stamped.

A mid-turn act decided BEFORE the clear is treated as moot instead: it does
not re-arm the window and requeues its row with no stamp.

#### The host-wide codex hold (#4171)

Codex auth is per host, not per client, so a codex usage limit holds every
codex-backend row on the host through one deadline: the
`codex_usage_limited_until` key in `dispatch_state.json`. The per-client
`usage_limited_until` map above is Claude's and is neither read nor written by
the codex hold.

- **Arm.** A codex turn whose terminal message contains "hit your usage limit"
  arms the hold from the detached codex job, before the stage completes. The
  deadline is the reset the message names ("try again at 3:05 PM", read in the
  host's local zone, or "try again at Dec 15th, 2026 3:05 PM"), plus one
  minute; with no time ("try again later") it is `usage_limit_backoff_seconds`
  from now. The hold only grows: a later arm with an earlier deadline changes
  nothing. Each arm that changes it logs `codex usage limit reported for
  <ticket>: holding codex-backend dispatch until <iso>; lift early with: cw
  dev-queue usage-limit clear-codex` and records `dispatch.usage_limit_armed`
  with `backend: "codex"`.
- **What is held.** The claim leaves every PENDING row whose current stage
  resolves to the codex backend unclaimed, with no write and no attempt
  charged; each one emits `dispatch.tick` with `skip_reason:
  codex_usage_limited`. Claude and opencode rows, including those behind a
  held row in the same lane, claim as usual, and a held row takes no lane
  slot. RUNNING codex sessions are not stopped.
- **The failed row.** The stage parks `blocker.reason: "codex_usage_limit"`
  and dispatch requeues it PENDING at the same stage (`ticket.requeued` with
  `reason: "codex_usage_limit_retry"`). It is uncharged while the hold is
  live. When no hold is live (the arm write failed, an operator cleared it,
  or the reset already passed), the requeue charges one unproductive attempt
  and logs `dispatch: codex usage limit on <ticket> but no codex hold is live
  ...`, so the attempt ceiling still bounds a relaunch loop.
- **Inspect.** `cw dev-queue status` prints `  codex (host-wide): until <iso>;
  lift it early with: cw dev-queue usage-limit clear-codex` under
  `Usage-limit windows:`, also with `--client`; `--json` adds
  `codex_usage_limit: {"until": <iso>}` (or `null`) to every client entry.
  `cw doctor` reports the advisory `codex-usage-limit` check.
- **Clear early.** `cw dev-queue usage-limit clear-codex [--dry-run]` removes
  the key. It takes no client and runs no probe, so run it only after the
  codex limit has really reset; a row that hits the limit again re-arms the
  hold. It records `dispatch.usage_limit_cleared` with `backend: "codex"` and
  `trigger: "operator"`, and a running dispatch loop re-reads the hold on its
  next tick. A lapsed hold needs no clear: every reader ignores a deadline
  already passed.
- **Per-model limits.** A per-model limit ("usage limit for <model>") arms the
  same fleet-wide hold, so every codex-backend row is held, not only the rows
  on that model. `clear-codex` gives no lasting relief for it: the next row on
  that model hits the limit again and re-arms the hold. Wait for the reset, or
  move the affected lanes off that model.

---

## Review debt filing

#3041, RFC 0017 (pending merge) D-7. cw files the deferred review findings of a
queue ticket at the moment each deferral is recorded, instead of leaving the
filing to the merge-time Step H3 sweep. Since the roll-up change the filing is
**one `review-debt` issue per queue ticket**, not one per finding: the issue is
a checklist with one item per deferred finding (see "The roll-up issue" below).
Ticket #3060 filed 52 separate issues in two minutes before this; it now files
one.

**What is filed (#3996).** The severity bar acts through severity and the recorded outcome. cw's filing code applies no test of its own and files every `defer` it is given. The bar itself is `REVIEW_SEVERITY_BAR` in `src/cw/models/review_severity_bar.py`. A built-in `SHOULD_FIX` is deferred only for a concrete failure, or a requirement the stage cannot fix; a below-bar one is rejected and nothing is filed. Evidence gaps, contests, operator-dictated defers, engine findings and `MUST_FIX` deferrals are handled as before. Code defers every `SHOULD_FIX` in the codex lane, in the OpenCode confirm round (`--defer-should-fix`) and in a confirm round after an engine pass; the Claude-native confirm round after a built-in loop is adjudicated under the (4c) SHOULD_FIX bar. The baselined-mypy record is still filed, because it records a failing configured gate. Step H3 tests unticketed `SHOULD_FIX` entries only. Round recording writes neither `rule_id:` nor `fingerprint:`, so on a client that sets `review.engine` H3 files every unticketed entry.

**Where it happens.**

- `cw review adjudicate` (review Checkpoint 3a) files every ticketless `defer`
  entry after it stamps the verdict and writes `.cw/deferred-findings.md`. It
  takes `-c/--client` and `--ticket`, defaulting from
  `.claude/cw-context.json`. A failure never changes the verdict or the exit
  code.
- Finalize Step 4d step 2a runs `cw review debt file` once more, as the
  re-file-once gate. Exit 1 parks the ticket `blocked` with
  `blocker.reason: "review_debt_unfiled"` before auto-merge is armed.
- Finalize Step 4d step 2b runs `cw review debt link-pr --pr <n>`, which adds
  the `<!-- cw-review-debt-pr: <url> -->` marker and one comment to each filed
  ticket (once per issue, however many findings it lists). It never blocks.

**Tracker modes.**

- `tracking.primary.system: github-issues` with
  `tracking.primary.auto_create_issues: true` in `.claude/project-config.yaml`
  (read from the client's `workspace_path`): cw files through `gh` with the
  `review-debt` label, ensured once per run with `gh label create --force`,
  into the queue ticket's roll-up issue.
- `github-issues` with `auto_create_issues` false, absent or not a YAML bool:
  cw emits redacted payloads to `.cw/review-debt/` and records `mode: emitted`
  rows. Nothing is filed; Step H3 or the operator files them. Payloads stay one
  per finding: the roll-up is what cw itself files through `gh`.
- `linear`: always the MCP path below, one payload and one ticket per finding
  (a roll-up is a GitHub-only format).
- Any other or unset tracker: skipped, friction `debt_filing: skipped_no_tracker`.
- No client or ticket identity: skipped loudly, friction
  `debt_filing: skipped_no_context`.

**Session gate (#3113).** The default artifact `.cw/deferred-findings.md`
exists only inside a cw session: the git toplevel (the cwd when there is no
repo) must carry a `.claude/cw-context.json` whose `ticket_id` is a non-empty
string, and the artifact lives under that root. Outside one,
`cw review adjudicate` without `--deferred-findings-out` reads, writes and
files nothing, and `cw review debt file` / `emit` without
`--deferred-findings <path>` read nothing and report `status: skipped`; all
three print friction `debt_filing: skipped_no_session`. `-c/--ticket` names
the identity but does not make a session. This stops a test run from the
operator's checkout writing fixture deferrals into a real artifact.

**Fixture-path guard (#3113).** `adjudicate`, `debt file` and `debt emit`
refuse an unticketed entry whose file is the test suite's fixture path
`src/cw/foo.py`: one `debt filing refused [fixture_path] <file>: ...` stderr
line per entry and friction `debt_filing: refused_fixture_entry`, and the run
still exits 0. Known limitation: the refused entry stays in the artifact, so
finalize step 2 would still copy it into the PR body; finalize step 2a deletes
it from the artifact first.

**The roll-up issue.** All of a queue ticket's deferred findings share one
`review-debt` issue, titled `review-debt: #<ticket> — <N> deferred findings
(<M> MUST_FIX)` (the MUST_FIX part is omitted when `M` is 0, and `finding`
is singular for 1). The first line is the legacy scope line, `Deferred during
review of #<ticket> on branch `<branch>`.`, followed by a
`<!-- cw-review-debt-rollup: part=<n> -->` marker. Each finding is one checklist
item with its own key marker:

````markdown
Deferred during review of #3060 on branch `dev/3060`.

<!-- cw-review-debt-rollup: part=1 -->

Deferred review findings for #3060 (part 1). Each item is one finding; check it
off when it is fixed or dismissed. cw never re-adds an item, checked or not, and
appends later findings for #3060 below.

- [ ] **MUST_FIX** `src/cw/foo.py`:12 - Helper swallows the error
  - **Why deferred:** Out of scope for this ticket
  - **Rule:** py.bare-except
  <!-- cw-review-debt: 4f0c...e1 -->
  ```text
  except Exception:
      pass
  ```
- [ ] **SHOULD_FIX** `src/cw/bar.py` - Missing test for the empty case
  - **Why deferred:** Follow-up
  <!-- cw-review-debt: 9ab2...07 -->
  ```text
  (evidence not recorded)
  ```

<!-- cw-agent-authored -->
````

- **Append, not a second issue.** A later pass for the same queue ticket finds
  the newest open roll-up for it (first line names the ticket and the body has
  the roll-up marker), re-reads its body, and inserts only the findings not
  already listed before its trailing marker block (PR link markers and the
  agent marker stay last). A re-read before the edit keeps a box a person ticked
  since the listing. A checked-off item is not re-added: its key marker is still
  in the body.
- **Size cap and continuation.** A roll-up body stays at or under
  `ROLLUP_BODY_MAX_CHARS` (60000, below GitHub's 65536 limit). A finding that
  would pass it opens a continuation issue, `part 2`, `part 3`, and so on, for
  the same queue ticket; later passes append to the newest part. No finding is
  split or dropped. A single item is itself bounded (evidence 6000 characters,
  summary and rationale 2000 each, each cut with an explicit marker) so one
  finding can never exceed the budget alone.
- **Title.** The title is set when an issue is created and counts the findings
  it was created with. An append does not rewrite it, because that would be a
  second write that can fail halfway; the body is the live list. A continuation
  title reads `review-debt: #<ticket> — part 2, <N> deferred findings`.
- **Legacy issues.** The roughly 250 per-finding issues filed before the
  roll-up are never edited or migrated. Their first line and key marker are the
  same ones a roll-up item uses, so a finding already ticketed in a legacy
  issue, open or closed-and-recorded, is found by the same marker match and is
  not listed again. A legacy issue is never an append target: only a body with
  the roll-up marker is.
- **Several records, one issue.** Each finding keeps its own `review_debt` row
  record (`key`), so every record of a roll-up carries the same `ticket_id` and
  `ticket_url`, and every artifact entry's `ticket:` line names that one
  issue. `cw review debt link-pr` links each issue once and counts per record;
  the enqueue consumer (below) and the close sweep work per issue.

**Dedup.** The authoritative record is the `review_debt` row list on the
dev-queue row (schema v57). A row-recorded ticket counts only while it is still
OPEN: each distinct ticket costs one `gh issue view <n> --json state` read (a
roll-up's records share it), inside the
90 second budget. A CLOSED ticket is a miss and the entry is filed again, with a
fresh row record that does not inherit the old ticket's PR link. An unknown
state (a `gh` failure), a non-numeric ticket id or a spent budget still count
as a hit, so a `gh` failure never files a duplicate (#3044). One consequence:
an operator who closes a debt ticket by hand, fixed or won't-fix, while its
deferral is still in `.cw/deferred-findings.md` sees a fresh ticket filed on
the next `cw review debt file` or finalize re-file gate (a roll-up closed by
hand likewise re-lists its still-deferred findings in a new roll-up). If no row matches, cw lists OPEN `review-debt`
issues (`gh issue list --label review-debt --state open --json number,body
--limit 1000`) and looks for the body marker `<!-- cw-review-debt: <key> -->`,
scoped to the same queue ticket. A CLOSED match is a miss: a closed debt ticket
does not stop a fresh deferral from filing a new one. A full 1000-item page with
no match fails closed (`lookup_failed`) rather than risk a duplicate. The
listing is capped at 1000 open issues, so a page of exactly 1000 is treated as
possibly truncated; a listing of 800 or more (80% of the limit) logs a
`cw.gh.filing` WARNING naming the count and the limit. cw never closes
`review-debt` issues because the backlog is large; pruning it is an operator
decision. Roll-ups cut the open count by roughly the number of findings per
ticket, so the cap is reached far later.

**Budget and concurrency.** One run has a 90 second total budget
(`DEBT_FILING_BUDGET_S`); entries still unfiled when it runs out stay
unticketed, with failure kind `budget_exhausted`, for the next run. A run makes
one create (or one read plus one edit) per roll-up part it touches, not one
call per finding. A failed append or continuation fails exactly the findings
bound for that issue (`network` for a failed read, `other` for a failed edit or
create); the rest still file, and a retry lists only the unlisted ones. Filing is
single-writer per queue ticket: do not run two `cw review debt file` for the
same ticket at once.

**Visibility.** Filing refuses (entries stay unticketed, kind
`visibility_undetermined`) when `gh repo view` cannot determine the repo's
visibility. A PUBLIC repo does not refuse. Ticket titles and bodies pass
through `redact_post_text`, and that redaction is the only content gate: with
`auto_create_issues: true` on a public repo, a deferred finding's summary,
rationale and evidence are published without a human looking. Auto-publication
is opt-in per repo; set `auto_create_issues: false` where that is not
acceptable.

**The MCP (Linear) path.** The worker runs
`cw review debt emit --out-dir .cw/review-debt/`, searches the tracker for each
payload's `marker` string, files the missing ones through MCP, writes
`[{key, ticket_id, url}]` to a JSON file and runs
`cw review debt record --ids <file>`. `record` checks the ID shape
`^<PREFIX>-\d+$` with PREFIX owned by the client in `linear_prefix_map`,
exactly one ID per emitted key (none missing, extra or duplicated), and that the
URL contains the ID. Note that `record`
proves the shape of the reported IDs, not that the tickets exist: cw has no Linear client.
Any failure exits 1 and the stage exits `blocked` with
`blocker.reason: "review_debt_unfiled"`.

**Recovery.** `review_debt_unfiled` is `retry_eligible: true` and a plain
charged park, not an operator-unavailable one. Re-run
`cw review debt file -c <client> --ticket <id> --deferred-findings <path>`
(`<path>` is the worktree's `.cw/deferred-findings.md`; the flag is needed
outside a cw session; it dedupes, so it is safe to repeat) or requeue the
ticket. For `mcp_pending`, finish the MCP path above. On a codex lane with a
Linear (MCP) tracker this block is an accepted per-backend hard-fail (no codex
agent files the payloads): `cw review debt emit -c <client> --ticket <id>
--deferred-findings .cw/deferred-findings.md` from the ticket worktree lists the
payloads (use its `files` list, not the directory); file one ticket per payload
(search the tracker for its `marker` first, use its `title` and `body`
verbatim), write `[{"key": ..., "ticket_id": ..., "url": ...}]` to a file, run
`cw review debt record --ids <file> -c <client> --ticket <id>
--deferred-findings .cw/deferred-findings.md`, and when it exits 0 run
`cw dev-queue requeue <id> -c <client> --stage finalize`. A rerun of
`cw review debt file` alone stays `mcp_pending` until the ids are recorded.
Stderr carries one `debt filing failed [<kind>] <key12>: <detail>` line per
failure and a closing `friction: debt_filing_failed: <n>`. Best-effort audit
event persistence warnings use their separate `friction: debt_audit_warning:
<n>` line and do not count as filing failures.

**Orphaned ticket risk (clean convergence mode).** In clean mode
`cw review adjudicate` files before `cw review converge record-round` commits
the round. A round that is never committed (the session dies between the two)
can leave an orphaned ticket: filed, but attached to a round the ledger never
recorded. This is accepted. A re-run of the round dedupes against the row and
the marker, so it does not file a second ticket for the same finding.

**PR link gap.** This is a known limitation: a row that never reaches a PR (a large-scope
`review_pending_approval`, or a BLOCK before Step 4d) leaves its debt records
with no PR link, and the only signal is the
`friction: debt_pr_link: skipped_no_pr` line. The close sweep below acts only
on PR markers, so it never closes such a ticket either.

### Closing debt of PRs that close unmerged

#3044, RFC 0017 III2. A debt ticket linked to a PR that is closed without
merging describes a finding that never reached the default branch.
`cw dev-queue serve` closes such tickets as not planned.

- **When.** A dispatch-tick step after PR-state hydration and the
  red-shipped-PR sweep, at most once per 600 seconds per `serve` process
  (`DEBT_CLOSE_SWEEP_INTERVAL_S`). A restart may sweep early; the sweep is
  idempotent, so that is harmless. Set `review_debt_close_enabled: false` in
  `orchestrator.yaml` to turn it off; it is read each tick.
- **Which clients.** Every client in `clients.yaml`, paused lanes included,
  whose `tracking.primary.system` is exactly `github-issues`.
  `auto_create_issues` does not gate closing. Linear and other trackers get no
  `gh` call at all.
- **The rule.** cw lists the OPEN `review-debt` issues once per client and
  parses each body's `<!-- cw-review-debt-pr: <url> -->` markers. An issue is
  closed only when every linked PR is CLOSED and not merged. An open, merged
  or unreadable PR leaves it open. So does a marker URL that is not
  `https://github.com/<owner>/<repo>/pull/<n>` or that names another repo than
  the client's origin. An issue with no PR marker is never touched.
- **Successor PRs.** The rule is literal: if the first PR closes unmerged
  before a second one links, the ticket is closed. The close comment says to
  reopen it if the work moved to another PR. Nothing is lost either way: the
  dedup above treats the closed ticket as a miss, so the next deferral of the
  same finding files a fresh ticket.
- **The close.** One `gh issue close <n> --comment <body> --reason "not planned"`
  call, so the comment never lands without the close. The comment names the
  newest PR and the first 12 characters of the debt key, is redacted, and
  carries the agent-authored marker. A roll-up names no single key: its comment
  says the deferred findings never reached the default branch and has no key
  line, and its events carry `key: null`. A roll-up that links several PRs
  closes only when every one is CLOSED unmerged. Events: `review.debt_closed`, and
  `review.debt_close_failed` (rate-limited) when the close fails; see
  `docs/events.md`.
- **Failures.** A failed close gets one `gh issue view --json state` re-read.
  If the issue is already CLOSED (a race) it counts as closed; otherwise it
  stays open and the next sweep retries it.
- **Bounds and locking.** One sweep has a 60 second budget
  (`DEBT_CLOSE_BUDGET_S`) and makes at most 10 close attempts
  (`MAX_DEBT_CLOSES_PER_SWEEP`), across all clients; the rest waits for the
  next sweep. The sweep writes nothing to the dev-queue store and holds no
  lock while it runs. GitHub issue state is its ledger: a closed ticket is
  never listed again.
- **Known limitation.** A client with 1000 or more open `review-debt` issues
  fills the listing's 1000-item page. The sweep cannot tell which issues it
  missed, so it skips that client and logs a WARNING naming it. Nothing is
  paginated; the client is swept again once the open count drops below 1000.

## Review debt auto-enqueue (#3045)

RFC 0017 D-8. With `review.debt_autoenqueue` set, a merged PR's review-debt tickets are
queued into a debt lane automatically. The consumer is `dev_queue_review_debt_enqueue`, a
cursor over `pr.merged` events, run from the dispatch loop straight after the stale-gate
release and before `dispatch_tick`. A row it enqueues is dispatchable in the same tick.

**Enabling it is the operator's action.** This change edits no live
`~/.config/cw/clients.yaml`. Add the block yourself and declare the lane:

```yaml
clients:
  acme:
    lanes:
      - name: default
      - name: debt
    review:
      debt_autoenqueue:
        lane: debt
```

`cw` refuses to load a config whose `lane` is not in that client's explicit `lanes:`, and
`cw lane rm` refuses to remove it.

- **Forward-only first run.** The consumer starts at the end of the inbox, so an enabled
  toggle never back-fills historical merges. To queue older debt, enqueue each ticket by hand
  with `cw dev-queue add <ticket> -c <client> --lane debt --stage plan`.
- **First run on an empty inbox.** `init_cursor_at_end` writes no cursor when the inbox has no
  events yet, so the first run also writes an explicit empty-inbox marker. A merge recorded
  after that run is therefore consumed on the next tick, not treated as history. Only a merge
  recorded before the first run is skipped as history.
- **Idempotency.** Each candidate is a strict add: an existing row for the same
  `(client, ticket_id)`, at any status or stage, returns `row_exists` and mints no sibling.
  A crash between an insert and the cursor advance replays the event, and the replay hits
  `row_exists`. The insert's audit events are written under the same lock, right after the save,
  so only a crash or failed event write in the narrow gap between the save and the event
  leaves a row without them. That stays at-most-once: the replay hits `row_exists` and
  does not re-emit.
- **Known limitation (R10).** A replay can re-enqueue a pruned debt row only when the cursor
  file survives but the inbox is replaced by an older copy (a restored backup or a rotated
  inbox) that lacks the cursor's event: `read_events` logs `cursor <id> not found in inbox;
  replaying from start` and re-reads every retained `pr.merged`, and `row_exists` no longer
  protects a pruned row. When that replay delivers nothing, `read_events` now re-points the
  lost named cursor to the inbox head (#4039), so the warning fires once, not on every tick. Pruning alone does not do this: it keeps the newest contiguous suffix
  of the inbox, so a pruned cursor event leaves only merges newer than the cursor, none already
  consumed. A deleted cursor file does not replay either: it is forward-only, because
  `init_cursor_at_end` re-seeds the cursor at the inbox end, so merges recorded between the
  loss and the next tick are skipped, not replayed.
- **Skip reasons.** `one_level`, `row_exists`, `no_parent_row`, `lane_undeclared`,
  `pr_mismatch` and `unknown_client`, all carried by `review.debt_enqueue_skipped`; see
  [events](events.md).
- **Poison events and retries.** A malformed `pr.merged` payload is logged and consumed. A
  candidate the lane or stage refuses is logged and skipped (`lane_undeclared`), and the
  cursor advances. A lock timeout or an `OSError` does not advance the cursor, so the event
  retries on the next tick.
- **Linear.** cw checks only the shape of a Linear ID, not that the ticket exists. A debt
  ticket closed between filing and merge is still enqueued, because there is no ticket-state
  check at merge time. Close the row by hand if that is wrong.
- **One level deep.** A debt ticket filed from a row already in the debt lane is filed but
  never auto-queued. The lane is read at merge time.
- **A roll-up is one candidate.** The records of one roll-up share a ticket ID, so the
  existing dedupe by ID enqueues it once, as one row for the whole issue; the
  `review.debt_enqueued` `key` is one record's key. For that ID the consumer uses the first
  record linked to the merged PR (or to no PR), so a finding linked to an earlier PR does not
  hide a roll-up the merged PR also carried. The row's worker is handed the whole checklist,
  which can be large; split or trim the issue by hand if one worker should not take it all.

---

**Codex and opencode lanes (#3137).** A codex loop round and a Claude confirm
round write their new SHOULD_FIX `defer` entries to `.cw/deferred-findings.md`
through `cw.codex_review_debt.file_codex_deferrals`, before the ledger commit,
and file nothing. `cw review converge record-round` does the same for the
non-engine defers it records (a key already in the artifact is skipped). Filing
happens once per ticket, at finalize Step 4d item 2a (`cw review debt file`),
from the artifact's final state. A per-round filer opened one issue per
wording, because a reviewer rewords a finding from round to round and the dedup
key is the finding's text (one ticket produced 39 issues over six rounds,
another 24). The engine-confirm path (`file_confirm_deferrals`) still files at
record time. A codex lane runs PLAN, IMPL, REVIEW and FINALIZE (#3060, #3061, #3062);
the codex FINALIZE executor runs item 2a itself (#3543, Step 4d above), so item
2a is the normal-completion path on both executors, not only a retry. The review-debt filer registry (`register_debt_filer`) is gone: nothing
files from the codex process.

**Stale-defer filter.** The ledger's `settled` entries carry an additive
`last_seen_round` (`schema_version` stays 1): the round that settled the
finding, moved forward each time a later recorded round re-raises it. `cw
review debt file` reads the ledger beside the artifact
(`.cw/review-convergence.json`) and skips an unticketed entry whose debt key
matches a settled `defer` not raised in the last `DEBT_CURRENT_ROUND_WINDOW`
(2) recorded rounds. It prints `debt filing skipped <n> deferral(s) not raised
in the last 2 review rounds` on stderr; the artifact keeps the entry. Two
rounds, not one, because the last round is often a confirm or delta round that
re-raises only part of what the loop rounds raised. An entry with no
`last_seen_round` (a ledger written before this field, or an operator settle)
is unknown and counts as current, an engine finding (no built-in `debt_key`)
is never filtered, and an absent or unreadable ledger files everything (the
unreadable case is logged and printed). Known gaps: a codex round with only
defers is not recorded (`codex_loop_rounds.py`, `_record`), so a re-raise in
it does not move `last_seen_round`; and the interactive Step H3 harvest still
reads the PR body's artifact copy, where a skipped entry has no `ticket:`
line.

## Outbox drain

RFC 0019 O2 (#3706). The per-client outbox (`state_dir()/outbox/<client>/`)
holds prose posts made with no agent present. `cw outbox drain` posts them to
the client's `bindings.tickets` tracker when that binding has `cli: gh`, or
through one codex courier turn per entry (1 to 3 turns, ADR-0023) when it has a
codex MCP realization. A `--force` drain clears each unreachable marker and with
it the episode's gate-record bit.
Since RFC 0019 O3 (#3707) the codex verdict comment enqueues under
`codex-verdict`. Since #4603 and #4702 that covers only a per-role or manifest
review lane, its Claude confirm verdict included; a session that runs a whole
review round posts its own findings. Codex PLAN enqueues nothing since #4601 and codex FINALIZE nothing
since #4604, because their turns post their own comments; a `codex-plan` or
`codex-pr-link` entry queued before then still drains. A non-GitHub entry drains only through a codex MCP realization;
without one it stays `binding_unreachable`.
Since RFC 0028 P5 (#4605) `cw dev-queue approve`, `cw dev-queue resolve`,
`cw review settle` and the gate recipes queue nothing. The three commands print
their comment for the caller to post, and a recipe release is recorded on the
row (`gate_releases`). An entry they queued earlier (producer
`approve-post-marker`, `resolve-post`, `review-settle` or `gate-recipe`) still
drains as before.
`outbox.enabled: false` stops the drain, not the enqueue.

**Tick launch.** Each dispatch tick launches at most one detached
`python -m cw outbox drain --client <c>` per client, before the usage-limit
returns (a usage-limited fleet still drains) and outside every lock. It
launches only when the client has `outbox.enabled: true`, at least one
`pending` entry that is not held, a pending role without an unreachable
marker, no drain already running, and progress since its last launch (below).
A lone `unverified` entry does not trigger a launch: the next launched or
manual drain re-checks it. The tick reads at most the 200 newest records per
client and warns once (naming #3715) when there are more; run
`cw outbox drain -c <client>` to drain the rest. The drain's output goes to
`state_dir()/outbox/<client>/drain.log`, truncated on each launch.

**`cw outbox drain`.** Options: `-c/--client` (default: every configured
client that has an outbox directory), `--limit N` (1 to 100; default the
client's `outbox.max_entries_per_run`), `--force`, `--json`. One line per
client on stdout:

```text
<client>: drained=<n> delivered=<n> unverified=<n> skipped=<n> released=<n> held=<n> lease_held=yes|no unreachable=<roles or ->
```

`drained` is `delivered + unverified + skipped`. `released` counts entries
returned to `pending` and `held` the subset added to the held list. `skipped`
(bodies the store found unreadable) is not bounded by `--limit`. Clients with
no usable `gh` tickets binding are listed on stderr as `unconfigured`; a
configured one still runs, so its entries are released and announced. A client
with no `bindings.tickets` block and an explicitly resolved GitHub tracker targets
`gh` in its git dir and is not listed (RFC 0019 O3, R9); an unresolved tracker
also uses this fail-open fallback, while a non-GitHub tracker with no block
stays unreachable. `--json`
prints `{"schema_version": 1, "clients": [...], "unconfigured": [...]}`.
Exit codes: `0` drained or nothing to do; `1` an internal error, an unknown
`-c` client, or a plain drain of a client with `outbox.enabled: false`
(refused: run it with `--force`); `2` a usage error; `75`
(`EX_TEMPFAIL`) another drain holds the client's lease. With several clients
the precedence is `1`, then `75`, then `0`.

**Dedup.** Each posted part ends with a
`<!-- cw-outbox:<marker>:<i>/<n> -->` line. Before posting, the drain lists
the ticket's comments once and posts only the parts whose line is missing, so
an entry whose record was lost and re-enqueued settles
`delivered/marker_already_present` with no second comment.

**Unreachable marker versus held entries.** Two different stops:

- *Binding-level* (the role has no usable binding, or `gh` cannot read the
  ticket's comment listing): the drain writes
  `outbox/<client>/drain.unreachable.<role>` and handles the rest of that role
  in the run without `gh`. Pending entries go back to `pending`
  (`binding_unreachable` or `transient_failure`) and `outbox.entry_pending` is
  emitted once per entry per episode. The tick does not launch for a client
  whose every pending role is marked. A manual `cw outbox drain -c <client>`
  still runs (it is the probe) and clears the marker when it delivers.
- *Per-entry* (the first part was refused with nothing public, or the body
  could not be read): that entry alone is released `transient_failure` and
  added to `outbox/<client>/drain.held`, with one `outbox.entry_pending`
  (`held: true`). Every later drain and the tick skip it. It never blocks
  another ticket.

After fixing the cause, run `cw outbox drain --force -c <client>`: it clears
the held list and every marker first, so those entries are retried. There is
no timer-based retry of either.

**Anything that may be public settles `unverified`** (a later part failed, a
timeout, no comment URL, a read-back that is missing or differs), with
`outbox.entry_unverified`. Check the ticket; the next drain re-checks the
entry against one listing and posts only missing parts. An entry claimed from
`unverified` never goes back to `pending`.

**No persisted progress state.** The tick keeps no progress counter, launch
baseline or warning registry (#3706 item 35). Every pending entry a drain cannot
progress on ends held or under a binding marker, so the tick needs no more state
to decide. A crash-looping drain (a bug) is visible only as an in-memory streak:
each non-zero exit (other than the lease-held status 75) logs one WARNING with
the client, the exit code and the streak count, naming `cw outbox drain -c
<client>`. Nothing suppresses the relaunch, and the streak is never written to
disk; a restarted loop starts the count again.

**Claimant and orphan claims.** A drain claims entries as
`current_launch_marker()`. Outside the initial pid namespace (a container) the
claimant is `None`, and such a claim is never auto-recovered: an operator acts.
A drain killed mid-entry leaves that entry `claimed`; the next drain's claim
recovers it once its owner is provably gone. The tick does not launch for a
`claimed` entry alone, so run `cw outbox drain -c <client>` if one lingers
(`cw outbox list --state claimed` shows the claimant verdict).

**Undelivered entries before the outbox goes away (#4607).** `cw doctor` lists
every entry that is not `delivered`, including those of disabled or
unconfigured clients, with the record (`.json`) and body (`.body`) paths. A
later release removes the outbox. The drain still delivers `pending`, `claimed`
and `unverified` entries, so try `cw outbox drain -c <client>` first (`--force`
for held entries and for a client with `outbox.enabled: false`). It refuses a
client that `clients.yaml` does not name, and it never retries a `failed`
entry: post or drop those by hand. For `unverified`, check the ticket before
posting, to avoid a duplicate.

- *Posting by hand.* The drain finds an earlier post only by its marker line. If
  a `pending`, `claimed` or `unverified` entry stays in the outbox, end each
  part you post with its own `<!-- cw-outbox:<marker>:<i>/<n> -->` line
  (`marker` and the `parts` byte spans are in the record; `i` counts from 1 to
  `n`), or the drain posts it again. Otherwise copy the body out and drop the
  entry before you post.
- *Dropping.* There is no command. Delete the entry's `.json` and `.body`
  files. Do not delete a `claimed` entry while a drain may be working it:
  `cw outbox list --state claimed` must not show `in_flight`, and for `unknown`
  first confirm that no drain is running.

### Comments the orchestrator posts itself: operator dogfood checklist

Operator-run, after the RFC 0028 P5 change (#4605) merges, on this repo against a
real dogfood ticket. Nothing here has been run by the change's author: each step
is unchecked until the operator runs it, and the outcome is recorded on the
ticket or PR, not in this file.

- [ ] 1. On a plan-parked ticket run `cw dev-queue approve <T> -c <client>`. It
  prints a comment holding `<!-- auto-dev-plan-approved: <sha> -->` and the agent
  marker, and `cw outbox list -c <client>` shows no new entry.
- [ ] 2. Run `cw dev-queue resolve <T> -c <client> --file f.md`. It prints the
  relay block with the resolutions marker and the agent marker, and queues
  nothing.
- [ ] 3. With a recipe enabled, after a reconcile tick that auto-approves a clean
  plan, `cw dev-queue tasks --json -c <client>` shows the release under
  `gate_releases`, and the ticket gets no comment from cw. The IMPL worker's own
  comment names the recipe, the time and the predicate values.
- [ ] 4. Optional: run `cw review settle <file> --reason '<why>' --ticket <T>
  -c <client> > marker.md`. The file starts with the `## Review Finding
  Dispositions` title and ends with the agent marker. Post it and check
  `cw review dispositions <T> -c <client>`.

### MCP snapshot refresh (RFC 0019 T2b, #3760)

What runs: on a client whose `bindings.tickets` has a codex MCP realization, the
snapshot refresh is one `codex exec` turn that writes nothing (allowlist: the binding's
`get` and `list_comments` tools only), not a `gh` call. Its result is the ticket
snapshot document; cw computes `agent_authored` itself. See ADR-0023.

When it runs: once per codex REVIEW pass on a per-role or manifest lane, and on
every claude confirm round such a lane runs from the codex stage. Codex PLAN, IMPL and FINALIZE
sessions and the one-session review and confirm rounds read the ticket themselves
(#4601, #4602, #4603, #4604, #4702). Never on the dispatch tick or in `reconcile()`.

How it fails: it degrades to one `ticket.snapshot_degraded` event with reason
`courier_unreachable` (no codex realization, the server is declared but disabled,
an unreadable config layer, codex unavailable), `turn_failed` (timeout, non-zero
exit, no or invalid output), `refused` or `no_binding`. The stage runs on the
last snapshot. It never parks and files no gate record. Nothing is retried.

Paths that keep today's behavior (`no_binding` on a non-GitHub tracker): the CLI
`cw review confirm` and `cw review converge delta-confirm` claude round on a
per-role or engine lane (a one-session round reads the ticket itself), claude IMPL and claude FINALIZE.

Reversal: there is no config switch. For REVIEW, remove `refresh=True` from the
`context_for_client(...)` call in `cw.codex_background`. For FINALIZE,
remove the `courier=` argument at the `snapshot_for_stage(...)` call. For the CLI
confirm seam, make `_courier_for` return `None`.

Operator checklist (unchecked; no result recorded here):

- [ ] On a host where Linear comes from a codex plugin app, run one real refresh:
  confirm the refreshed snapshot carries real comments and ids, and that a
  comment posted mid-review reaches the next pass.

## Orchestrator permission allowlist

Docs only: cw does not write your permission settings beyond what `cw init`
already adds. `cw init` puts one broad `Bash(cw:*)` entry in
`~/.claude/settings.json` (see [`docs/INSTALL.md`](INSTALL.md)), and that entry
covers every verb below. The per-verb list is for operators who want a
narrower allowlist for the orchestrator session: these are the read-only verbs
an orchestrator runs on every monitoring pass, so allowlisting them keeps the
loop free of permission prompts without pre-approving anything that changes
state.

- `Bash(cw dev-queue tasks:*)`
- `Bash(cw dev-queue status:*)`
- `Bash(cw dev-queue show:*)`
- `Bash(cw dev-queue wait:*)`
- `Bash(cw queue peek:*)`
- `Bash(cw session result:*)`
- `Bash(cw session show:*)`
- `Bash(cw session list:*)`
- `Bash(cw event tail:*)`
- `Bash(cw orchestrate watch:*)`
- `Bash(cw review dispositions:*)`
- `Bash(cw review history:*)`
- `Bash(cw lane ls:*)`
- `Bash(cw config show:*)`
- `Bash(cw config concurrency get:*)`
- `Bash(cw preflight:*)`
- `Bash(cw usage-report:*)`

State-changing verbs are intentionally not listed: `cw lane set`,
`cw config concurrency set|clear`, `cw dev-queue approve|resolve`,
`cw review settle` and `cw review constrain`. Approve those per call, or add them yourself knowing each
one mutates queue, review or lane state. The old script-based attention
watcher was removed in #2693 in favor of `cw orchestrate watch`; drop any
allowlist entry that still names it.

**Command shapes.** Orchestrator-run skills (`.claude/skills/*` and
`.claude/commands/queue-issues.md`) prescribe one plain command per Bash call:
no command substitution, backtick substitution, shell loops or jq filter
flags, because those shapes do not match a per-verb allowlist entry and are
rejected by worktree-isolation hooks. Where one command's output feeds the
next, the skill says to read the field from the printed JSON and substitute it
literally. `tests/test_orchestrator_command_shapes.py` enforces this, and its
exemption map is empty. The `cw-session-watch` arm-automerge recovery fence was
the one exemption until #2753 rewrote it: it now prints the head SHA with a
plain `git rev-parse HEAD`, has the operator substitute the printed 40-hex
value into `--head-sha`, and checks the PR state with
`gh pr view ... --json state | grep -Eq`.
`tests/test_arm_automerge_markdown_sites.py` still pins its exit-code ladder,
NOT-arming default-deny and `--head-sha` pin. Worker-run docs (`auto-dev*`, `prep-pr`, `ship-it`, `review-monitor`)
are out of scope.

### Orchestrator bootstrap

An orchestrator started in a fresh Claude Code worktree needs no setup step:

- **No context file.** With no `.claude/cw-context.json`, `cw review settle`,
  `cw review constrain`, `cw dev-queue resolve`, `cw preflight` and
  `cw orchestrate watch` all run.
  Only a headless dispatch worker (`headless: true` in the nearest context
  file, or a `$TMPDIR` inside such a worktree) is refused (ADR-0020
  invariant 4). Do not hand-author a context file: hooks read it as a
  cw-spawned session.
- **Pre-flight.** `cw preflight <TICKET> -c <CLIENT>` runs the dispatch
  readiness checks and prints one JSON object (`ok`, `ticket_id`, `client`,
  `repo`, `repo_root`, `tracker`, `checks`); it exits 1 when a hard check
  failed. `-c` is required. With no `clients.yaml` the repo root is the
  nearest ancestor of the current directory holding `.git`, which in a linked
  worktree is the worktree itself. `--repo OWNER/NAME` overrides the derived
  slug.
- **Lane limits.** `cw lane set <CLIENT> <LANE> KEY=VALUE...` (or
  `<LANE> KEY=VALUE... -c <CLIENT>`; alias `cw config lane set`) sets only
  `max_parallel` (a positive integer) and `attempt_ceiling` (a positive
  integer, `false`, or `null`); `KEY=null` removes the key so the lane
  inherits. Several assignments apply together or not at all. Everything else
  is refused with the supported-key list: the gate keys `signoff`,
  `finalize_gate`, `impl_gate` and `review_gate` (human opt-in gates, ADR-0020: agents never touch gate
  keys), `reap_policy`, the guard toggles, the codex fix-loop toggle,
  `priority`, `description` and `paused` (use `cw lane pause` /
  `cw lane resume`). Edit `clients.yaml` by hand for those.
- **Client ceiling.** `cw config concurrency set ceiling=N -c <CLIENT>` and
  `cw config concurrency clear ceiling -c <CLIENT>` set or clear one client's
  dispatch ceiling override. Without `-c` both commands keep their existing
  host-wide behavior (`max_parallel_clients`), which has no worker guard.
- **Audit.** `cw lane set` and the `-c` ceiling setter refuse inside a
  dispatch worker and print each change as `old -> new`. Each call that
  changes something emits one `lane.config_changed` event,
  `{client, lane, changes: {<key>: [<old>, <new>]}}` (`lane` is null for a
  client ceiling), after the file is written; refusals, validation failures
  and no-ops emit nothing. If the emit itself fails, the command reports that
  the change WAS applied. See [`docs/events.md`](events.md).

---

## 8. Related docs

- [`docs/session-disposition.md`](session-disposition.md) — how to read a session's outcome from the transcript sentinel.
- [`docs/headless-contract.md`](headless-contract.md) — `AUTO_DEV_RESULT` schema, status enum, `ReapReason` taxonomy, `queue.session_reaped` bus event.
- [`docs/events.md`](events.md) — event bus reference.

---

## 9. Recovery: worktree leaks (#766) and false-failed runs (#774)

### 9.1 Symptom checklist

> **First diagnostic when the dispatcher is up but nothing dispatches.** If
> `serve`/`run` is alive yet tickets sit `pending` with free slots, check
> `cw dev-queue status` skip_reason **before** suspecting the monitor, the
> daemon roster, or lane caps. A healthy dispatcher that emits a fresh
> per-client tick snapshot (not `[STALE …]`) but claims nothing is almost
> always gated, not hung. The freshness WARN is emitted **once per ticket**
> to the `serve` stdout (invisible under `--quiet` + background redirect) and
> then de-duplicated to silence — so short of the escalation latch (a
> `session.needs_attention` with `paused_status: freshness_block_escalated`
> after 5 consecutive blocked ticks, #974), a persistent block leaves no live
> trace except the `skip_reason` in `cw dev-queue status`. Do not "restart
> the monitor" reflexively; read the skip_reason first. (See #908.)
> `skip=no_pending` beside `pending>0` is not "nothing to do": cross-check
> the "Pending tickets held by dispatch" block, which names a row skipped
> every tick for a per-ticket reason such as `worktree_occupied` (#2516).

`cw dev-queue status` shows `pending > 0` but `claimed = 0` across multiple
ticks. The per-client footer reads something like:

```
skip_reason=freshness_gate  claimed=0  running=0
```

This means `dispatch_tick` is refusing to claim tickets because the local
`main` branch of the client repo is not clean/current relative to
`origin/main`. The gate auto-fast-forwards a **pure-behind** main and clears
itself; it does **not** auto-resolve `ahead`/`diverged`/dirty/non-main-HEAD —
those block indefinitely until the orchestrator reconciles them. Three root causes — check
in order (§9.2 dirty checkout, §9.3 worker-diverged, §9.3b release/merge
artifacts).

---

### 9.2 Dirty-main-checkout variant (#766)

**What happened.** A `cw dev-queue run` worker wrote files into the main
checkout instead of (or in addition to) its assigned worktree. `git status`
inside the client repo shows modified or staged tracked files whose paths
match an in-flight ticket's scope.

**Diagnose.**

```bash
# 1. Confirm the main checkout is dirty
git -C <client-repo> status

# 2. Identify the in-flight ticket branch that owns those files
git -C <client-repo> diff HEAD origin/dev/<ticket> -- <paths>
```

If step 2 produces **empty diff**, the leaked content is a byte-identical
duplicate of what is already on `origin/dev/<ticket>`. The worker's real
work is safe on the remote branch; the main-checkout copy is droppable.

**Fix.**

```bash
# Stash the leaked files (label for traceability)
git -C <client-repo> stash push -m "#766 leak" -- <paths>

# Verify clean
git -C <client-repo> status
# → nothing to commit, working tree clean

# Verify not diverged
git -C <client-repo> rev-list --left-right --count HEAD...origin/main
# → 0    0   (ahead=0, behind=0)
```

Once main is clean the freshness gate clears on the next tick. Resume the
dispatch loop normally (`cw dev-queue run`).

> **If the diff is non-empty** (leaked files differ from the branch), do NOT
> stash. Investigate the discrepancy (the orchestrator does this itself) before
> dropping any content — the branch may have been overwritten or the wrong
> ticket branch identified.

---

### 9.3 Clean-but-diverged-main variant (#766)

**What happened.** The worker committed directly onto local `main` instead of
its worktree branch. `git status` is clean but `rev-list` shows local-only
commits:

```bash
git -C <client-repo> rev-list --left-right --count HEAD...origin/main
# → 3    0   (3 ahead, 0 behind — local commits exist that origin/main lacks)
```

**Diagnose.** Confirm the local commits are byte-identical to the ticket
branch — they should not introduce any net-new content:

```bash
git -C <client-repo> diff origin/dev/<ticket> HEAD
# → empty (no diff means local commits are a safe duplicate)
```

**Fix.** This is a destructive reset. The orchestrator runs it after the
evidence check above (the `diff origin/dev/<ticket> HEAD` is empty) — the
evidence, not a human, is the gate (ADR-0020):

```bash
# Only after the diff above came back empty
git -C <client-repo> reset --hard origin/main
```

Verify afterwards:

```bash
git -C <client-repo> status
# → nothing to commit, working tree clean

git -C <client-repo> rev-list --left-right --count HEAD...origin/main
# → 0    0
```

The worker's real work is safe on `origin/dev/<ticket>`. Resume the dispatch
loop after the reset.

Related issues: #766 (root cause), #786 (usage-limit re-spawn churn that
amplifies leak frequency), #787 (diff-cover skipped pre-PR).

---

### 9.3b Release/merge-artifact divergence (not a worker leak)

**What happened.** `main` is `diverged` (ahead AND behind) but **no worker
leaked** — the local ahead-commits are release-tooling or merge artifacts: a
local `chore(release): vX.Y.Z` that was superseded by the squash-merged
release PR on origin, plus stray `Merge branch 'main'` commits. There is **no
`origin/dev/<ticket>` to diff against** (the §9.3 test does not apply), so the
worker-leak diagnosis dead-ends here.

**Diagnose.** Confirm the local ahead-commits introduce **no net-new content**
versus origin — i.e. all real work is already on `origin/main`:

```bash
# What origin has that local lacks (the real work you must NOT discard):
git -C <client-repo> log --oneline HEAD..origin/main

# What local adds over origin — should be only release/merge artifacts:
git -C <client-repo> log --oneline origin/main..HEAD

# The content delta local adds over origin. For a safe reset this should show
# ONLY version-bump/changelog churn (or be empty) — never unique feature work:
git -C <client-repo> diff origin/main..HEAD
```

If the only delta is release/changelog churn (or the diff shows local merely
*missing* origin's newer commits), the ahead-commits are droppable.

**Fix.** Same destructive reset as §9.3 — the orchestrator runs it after the
evidence checks above (`git diff origin/main..HEAD` shows only release/changelog
churn, or nothing); the evidence, not a human, is the gate (ADR-0020):

```bash
# Only after the diff above showed release churn only
git -C <client-repo> reset --hard origin/main
git -C <client-repo> rev-list --left-right --count HEAD...origin/main   # → 0  0
```

**Then RESTART `serve`** so the editable install reloads the now-current `main`
(Python won't hot-reload), and verify a representative merged symbol imports.
Re-running PRs that auto-merge re-introduce a pure-*behind* state, which the
gate auto-fast-forwards — keep local `main` ff-pulled between waves so it never
re-accumulates an `ahead`/`diverged` state. (Recurs every release cycle; the
#974 escalation latch — `freshness_block_escalated` after 5 consecutive
blocked ticks — now surfaces a persistent block proactively.)

---

### 9.4 Manual-finalize for false-failed runs (#774)

**Symptom.** A task is marked `failed` or `no_sentinel` in the queue, but
inspection of the transcript shows the review actually passed. Look for a
`tool_result` block containing:

```json
{
  "status": "review_pending_approval",
  "health": { "recommendation": "PROCEED" },
  "next_actions": ["create_pr"]
}
```

And `origin/dev/<ticket>` has pushed commits (the work is complete).

**Why it happens.** The session was reaped or interrupted after the review
sentinel fired but before the orchestrator processed it. The queue recorded
`failed`/`no_sentinel` from the reap, losing the sentinel result.

**Recovery.** The orchestrator runs these itself:

```bash
# 1. Create the PR (the branch already exists on origin)
gh pr create \
  --base main \
  --head dev/<ticket> \
  --title "<ticket title>" \
  --body "Manual finalize — sentinel showed PROCEED (#774)"

# 2. Arm auto-merge, only where the repository permits it (exit 3: leave the PR
#    open for a human; never run `gh pr merge --auto`)
~/.claude/scripts/prep_pr_finalize.py arm-automerge <PR-number> \
  --repo-path <worktree> --head-sha <head-sha>

# 3. Once the PR merges, reap the stale queue task
cw dev-queue cancel <ticket> --client <client>
```

Do **not** re-dispatch the ticket. Re-dispatching risks a second worker
picking up an already-complete ticket and hitting the same drift that caused
the false-failure in the first place.

Related issues: #774 (false-failed sentinel), #766 (worktree leak that can
co-occur), #786 (re-spawn churn), #787 (diff-cover skipped pre-PR).

---

### 9.5 Manual PR for a tombstoned finalize-blocked session (#816)

**Symptom.** A task is stuck at `blocked_on_user` with `paused_status:
finalize_blocked` and a `rescue_attempted: true` marker. By this point the
branch is reliably on origin — the post-merge push in `auto-dev-finalize.md`
Step 4c.2 and `/prep-pr`'s own Step 1 push (both added by #1414) land the
branch before the quality-gate window this scenario's transient `gh pr
create` failure (permission error, usage limit, or network blip) occurs in
— and the rescue loop will not retry.

**Diagnose.**

```bash
cw dev-queue status           # task shows BLOCKED_ON_USER
cw session show <session-id>  # last_result contains rescue_attempted: true
                              # (session id from cw dev-queue tasks -t <T>)
```

Verify the branch exists on origin:

```bash
gh pr list --head dev/<ticket-id>
# or
git ls-remote origin dev/<ticket-id>
```

**Recovery.** The branch is preserved; the orchestrator creates the PR and
enables auto-merge itself:

```bash
# 1. Create the PR
gh pr create \
  --base main \
  --head dev/<ticket-id> \
  --title "<ticket title>" \
  --body "Manual finalize — rescue_attempted tombstone (#816)"

# 2. Arm auto-merge, only where the repository permits it (exit 3: leave the PR
#    open for a human; never run `gh pr merge --auto`)
~/.claude/scripts/prep_pr_finalize.py arm-automerge <PR-number> \
  --repo-path <worktree> --head-sha <head-sha>

# 3. Once the PR merges, retire the stale queue task
cw dev-queue cancel <ticket-id> --client <client>
```

The `rescue_attempted` tombstone prevents duplicate PR creation on every
subsequent reconcile tick. It is NOT automatically cleared — the steps above
are the orchestrator's reset. Do not re-dispatch the ticket.

Related issues: #812 (finalize-blocked detection), #816 (tombstone hardening).

---

## 10. Push producer: webhook relay (GitHub #930)

`cw_pr_events_server`'s `POST /pr-event` endpoint accepts pushed PR lifecycle
events from GitHub Actions, feeding the exact same
`apply_pr_state_observation` persist/diff/emit path as the poll producer
(`cw.pr_hydrate.hydrate_pr_states`, #929). This is a **latency** optimization
on top of the poll producer, not a replacement for it — see the degradation
contract in §10.4.

### 10.1 Relay tunnel setup (operator infrastructure, not code)

`cw_pr_events_server` binds to `127.0.0.1` by default and is not meant to be
exposed directly to the internet. GitHub Actions runners cannot reach a
`127.0.0.1` endpoint on your machine, so a relay tunnel is required between
the Actions workflow and wherever `cw pr-channel serve` is actually running.
Two options, either works — this repo does not prescribe or automate either:

- **[smee.io](https://smee.io)**: create a channel at smee.io, run
  `smee --url <channel-url> --target http://127.0.0.1:8788/pr-event` on the
  machine running `cw pr-channel serve`, and set the smee channel URL as the
  `CW_PR_EVENTS_RELAY_URL` repo variable.
- **[cloudflared](https://github.com/cloudflare/cloudflared)**: run
  `cloudflared tunnel --url http://127.0.0.1:8788` (quick tunnel, no account
  needed for testing) or a named tunnel for a stable URL, and set the
  resulting `https://*.trycloudflare.com` (or your custom domain) URL as
  `CW_PR_EVENTS_RELAY_URL`.

Either way, the relay's job is just to forward POST bodies unmodified from
the public internet to the local `/pr-event` endpoint — it does not need to
understand the payload shape. It does need to leave the body unmodified: the
HMAC signature is computed over the exact request bytes, so a relay that
re-serializes the body breaks verification. `event_id` does not depend on the
bytes: it is derived from the identity fields only (`schema_version`, `repo`
case-folded, `pr_number`, `event_type`, `source_id`), with no body hash (see
[`pr-channel.md`](pr-channel.md), "Event identity").

### 10.2 Secret wiring

**Set `CW_PR_EVENTS_HMAC_SECRET` on the server BEFORE provisioning the relay
tunnel from §10.1.** Standing up the tunnel first, even briefly, opens an
unauthenticated internet-facing window (see the blast-radius note below).

Two repo-level settings gate the workflow (`.github/workflows/pr-events.yml`):

- **`CW_PR_EVENTS_RELAY_URL`** (repo **variable**, not secret — it's a URL,
  not sensitive): the relay's public ingress URL from §10.1. The workflow's
  post-event job is entirely skipped (`if: vars.CW_PR_EVENTS_RELAY_URL !=
  ''`) when this is unset — repos that haven't provisioned a relay simply
  keep relying on the poll producer.
- **`CW_PR_EVENTS_HMAC_SECRET`** (repo **secret**): shared secret for
  request signing. Set it identically as:
  - a GitHub Actions repo secret (`gh secret set CW_PR_EVENTS_HMAC_SECRET`),
    consumed by the workflow to compute the `X-Cw-Signature` header, and
  - an environment variable on the machine running `cw pr-channel serve`
    (`export CW_PR_EVENTS_HMAC_SECRET=...` before `serve()` starts), consumed
    by `cw.pr_events_auth.verify_signature` to validate incoming requests.

  If `CW_PR_EVENTS_HMAC_SECRET` is unset server-side, `/pr-event`
  **default-denies unsigned requests with 401** (#1127) and `serve()` logs a
  startup INFO line noting the safe posture. To restore the old open
  behavior (pre-#1127, unsigned requests accepted), the operator must pass
  `cw pr-channel serve --allow-unsigned` explicitly; doing so also flips the
  startup log to a WARNING so the weakened posture is visible, not silent.
  **`--allow-unsigned` never bypasses a configured secret** — when
  `CW_PR_EVENTS_HMAC_SECRET` *is* set, HMAC verification is enforced
  unconditionally regardless of the flag. **Blast radius of running
  `--allow-unsigned` behind a public tunnel**: any POST reaching the relay
  can mutate `pr_state` for *any* `(repo, pr_number)` currently tracked
  across *all* clients in `dev_queue.json`, with no rate limiting or origin
  check beyond JSON shape. Relaying this endpoint over the open internet
  without the secret set (or with `--allow-unsigned`) is not recommended.
- **Fork PRs cannot authenticate.** `pull_request`/`pull_request_review`
  events triggered by a fork-originated PR run with no access to repo
  secrets, so `secrets.CW_PR_EVENTS_HMAC_SECRET` resolves empty and the
  workflow falls through to the unsigned `curl` branch (a `::warning::`
  annotation on the run, nothing louder). This is a known, accepted
  limitation (#930) — not worked around via `pull_request_target`, since
  that would expose secrets to untrusted fork checkout content — because
  this pipeline's tracked PRs are same-repo/bot-originated, never forks.
  The poll producer still covers fork PRs on its own schedule regardless.
  Note the server-side auth posture this hits: when the server *has* a
  secret configured, that unsigned `curl` request already failed closed
  (401) before #1127 — unrelated, pre-existing behavior. When the server has
  **no** secret configured, #1127 means it now also fails closed by default
  (the same 401), whereas before it would have been silently accepted. Either
  way the fork-PR push path is a no-op; the poll producer is what actually
  covers it.

### 10.3 Config

No `cw` config file changes are needed — `OrchestratorConfig` does not gain a
relay-URL field (nothing host-side reads it; the relay URL lives only in the
GitHub Actions repo variable above). The only host-side state is the
`CW_PR_EVENTS_HMAC_SECRET` environment variable read at request-handling
time.

### 10.4 Degradation contract

If the relay tunnel goes down, GitHub Actions runs fail to reach
`/pr-event`, or `CW_PR_EVENTS_RELAY_URL` is simply unset: **no events are
silently lost** at the inbox: no inbox transition is lost, because the poll
producer (`hydrate_pr_states`, gated by `pr_hydration_interval_seconds`,
default 150s) independently re-derives the same PR state on its own schedule
and emits the same `pr.*` events through the same
`apply_pr_state_observation` chokepoint. The PR channel itself is a wake-up
hint and loses missed relay deliveries, so author-wide reconciliation is
required. Push is a latency optimization on top of an already-complete poll
producer, not a dependency of it. The coverage matrix is in
[`pr-channel.md`](pr-channel.md). The one caveat: a `COMMENTED` review's `pr.review_received` event
(#930's carve-out — it never mutates `pr_state`, so the poll producer's diff
has nothing to compare against) is push-only; if the relay is down when a
`COMMENTED` review lands, that specific notification is missed, though the
review itself remains visible via `gh pr view`.

### 10.5 Live-only delivery; no replay cursor or /ack (#3972, supersedes #3172)

All three channels (`cw-pr-events`, `cw-queue-events`, `cw-operator`) are live
only. A subscriber receives the records broadcast after its connection opens,
and nothing before. There is no `subscribe_with_cursor` replay, no per-subscriber
cursor, and no `POST /ack` or `POST /operator/ack` endpoint. The SSE URL carries
no `client_id`, and the servers ignore one if an older proxy still sends it. The
`cw-operator` proxy sends `connection_id` (#3979), which names its subscription
and selects no backlog.

- **Why:** replay on subscribe re-sent the whole log to any new subscriber, and
  the cursors never advanced (#3993). The ack and cursor surface had no consumer
  inside cw (#3973).
- **Gap events:** a session that connects after a broadcast is never sent it. A
  bridge or poller that catches up after a restart can still broadcast gap events
  as live pushes, so a pushed item may be old. Read current state at its source
  (`cw dev-queue`, the PR, the ticket).
- **Legacy files:** `channel-cursors.json`, `queue-channel-cursors.json` and
  `operator-channel-cursors.json` under the state directory are ignored. They may
  be deleted. Nothing needs to be repaired or rewound, so the #3209 recovery
  (edit the cursors file) no longer applies.
- **Restart:** after this change, restart `cw pr-channel serve`,
  `cw queue-channel serve` and the sessions that use them, so the proxies stop
  sending `client_id`.
- Out of scope: the events-log retention floor (#1991). The log is still written,
  and each record carries its `offset`.

---

## 11. Concierge & Watchdog (RFC 0008 capstone, #1015)

Two independent daemon-side additions that mechanize/backstop patterns
previously handled one ticket at a time by the orchestrator (see §7's "Attempt-cap reset" and "park marker
poisons every respawn" notes above — the concierge partially mechanizes
both).

### 11.1 Mechanical recovery reactor (`cw.reconcile.concierge`)

Runs inside every reconcile tick (both branches of `_reconcile_locked`), but
is **opt-in**: nothing fires unless `concierge_enabled: true` is set in
`orchestrator.yaml` (default `false`), mirroring `reap_policy`'s own
fail-safe default. See `config/CONFIG_REFERENCE.md` for the config surface.

Three recipes, each individually toggleable via `concierge_recoveries`:

1. **`false_park_requeue`** — a row parked `stalled_retry_cap_parked` (or
   with no disposition at all) whose owning session is confirmed dead
   (absent from the daemon roster, transcript flat) is requeued to PENDING
   at its current stage. This is the automated version of §7's "Attempt-cap
   reset" recipe for the common case; the orchestrator still runs the
   recipe (editing `dev_queue.json` directly) for a ceiling-refused row (see
   below) or when `concierge_enabled` is off.
2. **`park_marker_poison_clear`** — a row behind a session whose park marker
   (`silently_idle`/`needs_salvage`) has persisted for
   `consecutive_salvage_skips >= 1` and whose transcript is confirmed dead
   (per-stage-floor 45-minute staleness) is closed and requeued. This is the
   automated version of §7's "a session wedged in `needs_salvage`... poisons
   every respawn" note — the orchestrator no longer needs to run `cw spawn
   close --confirmed-dead <sid>` for this case.
3. **`cancelled_row_restore`** — a CANCELLED row whose worktree still has
   committed work ahead of its base branch is restored to PENDING, so work
   is never silently lost to a stray cancel.

Both recipe 1 and recipe 2 gate on `unproductive_attempts` being below the
resolved attempt ceiling (the row's lane `attempt_ceiling`, or
`global_attempt_ceiling` when the lane sets none — #1751; a lane with
`attempt_ceiling: false` has no ceiling and is never refused here). At the
ceiling, the row is refused and left parked rather than requeued — that
refusal is itself an escalation-eligible state (see 11.2) for
`stalled_retry_cap_parked` rows, so an operator still gets paged rather than
the ticket silently spinning forever. Every recovery emits a
`concierge.recovered` event (audit-trail only, not forwarded to the operator
channel by default) **before** mutating the row — see `docs/events.md`.

Recipe 1 (`false_park_requeue`) also has an internal churn backoff (#1030):
if a row's *previous* recovery produced a session that died within seconds
of spawn (dead-on-arrival — active lifespan under 2 minutes), the recipe
arms an exponential deferral (5 min → 1 hr cap) before it will consider that
row again, emitting `concierge.recovery_backoff_armed`; the requeue still
happens on every detect, this only defers the *next* cycle. Missing
evidence (no session record, or an unlocatable transcript) never arms the
backoff — a legitimately-stalled row is never penalized, and evidence-less
churn stays covered by the 11.2 escalation latch below.

Recipe 1 additionally **refuses** (not merely defers) a requeue that has
already been proven impossible (#1674). A DAEMON session that dies under the
default `reap_policy: signal_only` never gets its `Session.status` flipped,
so the `.claude/cw-context.json` it left in the worktree keeps failing every
reuse with `HookContextConflictError`. The dispatch claim path records the
blocking session on the row (`hook_context_conflict_session_id`); when the
row's currently-resolved session **is** that session and its status is still
non-terminal, recipe 1 leaves the row parked and emits
`concierge.hook_context_conflict_refused` instead of requeuing — otherwise
every cycle burns another `attempts` increment for a spawn that cannot
succeed. Clear it with `cw spawn close --confirmed-dead <id>` once the session is
verified dead (absent from `~/.claude/daemon/roster.json`, transcript flat, no live process): that flips the
session's status (it never changes its id), which is exactly what makes the
refusal predicate go False on the next concierge cycle — the ticket then
requeues normally with no separate unblock step. A fresh session superseding
the old one by id clears it the same way, and any successful spawn wipes the
recorded id.

### 11.2 Durable escalation latch (`cw.reconcile.escalation`)

Runs **unconditionally** every reconcile tick (not gated by
`concierge_enabled`) — a `TicketTask` sitting in the escalation-eligible set
(disposition ∈ `ambiguities_pending_resolution` / `plan_pending_approval` /
`review_pending_approval` / `stalled_retry_cap_parked` / `silently_idle` /
`idle_stall` / `wall_clock_budget` / `phantom_surface` /
`unresolved_subagent_spawn` / `running_row_session_lost` / `None` while
`BLOCKED_ON_USER`, or any `AWAITING_OPERATOR_SIGNOFF`/`FAILED` row) for more
than 45 minutes fires one `operator.escalation` event — a single page per
parked episode, not a repeat-every-tick alarm. See `docs/events.md` for the
full formula and `docs/operator-channel.md` for its default-forwarded status.

### 11.3 Mainstream watchdog (`cw watchdog`)

A standalone, one-shot `cw watchdog tick` command meant to run from a
per-user systemd timer (Linux) or launchd agent (macOS) — **independently**
of the `cw dev-queue run` dispatch loop, so an operator still gets paged even
when that loop itself is down. Three checks per tick: (1) the same durable
escalation sweep as 11.2 (fires a desktop notification for anything newly
escalated), (2) a dead-man's-switch on `dispatch.tick` event recency, and
(3) park-marker cycling (a `BLOCKED_ON_USER` row whose session's
`consecutive_salvage_skips` has crossed `salvage_skip_attention_threshold`).
Detections append to `~/.local/share/cw/watchdog.log` (log-on-detection
only) and fire a desktop notification (`notify-send` on Linux, `osascript`
on macOS).

Install/manage the timer/agent:

```bash
cw watchdog install     # writes the unit file(s); prints the activation command
cw watchdog status      # shows whether the unit file(s) are installed
cw watchdog uninstall   # removes the unit file(s)
cw watchdog tick        # run one tick manually (also what the timer/agent invokes)
```

`install` only writes the systemd `.service`/`.timer` files under
`$XDG_CONFIG_HOME/systemd/user/` (falling back to `~/.config`) or the
launchd `.plist` under `~/Library/LaunchAgents/` — it does not itself run
`systemctl`/`launchctl`; the orchestrator runs the printed activation command
(`systemctl --user daemon-reload && systemctl --user enable --now
cw-watchdog.timer`, or `launchctl load <plist>`).

A `dispatch.tick` gap is often a `serve` stuck behind `.sessions.lock`. Once
the lock is released, "Reading lock-hold numbers (#2637)" earlier in this
runbook shows which caller held it and for how long.
