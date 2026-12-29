# cw — orchestrating a sprint

`cw` runs parallel Claude Code sessions to ship work across your repos. You stay the
coordinator: you harden tickets, dispatch workers, watch, and verify. Workers implement.
This guide is the operator-facing how-to; it ships with the tool, so it always matches the
version you have (`cw guide`). For internals, see the repo's `docs/`.

"You" and "the operator" mean whoever is operating cw — by default the long-lived
orchestrator Claude session, not a human at a keyboard (ADR-0020). Run every recovery
command in this guide yourself (`cw doctor --reap`, `cw dev-queue requeue|approve|drain`,
`cw spawn close --confirmed-dead`, ...), after checking the evidence the docs name. Escalate
to a human only for a genuine product/scope fork (batched into one question) and for gates
the human explicitly opted into (`signoff: operator`, a finalize hold, `scope_hint: large`).

## Vocabulary

One name per thing. The canonical term comes first; the names you will still
meet in older docs, events, or field names follow in parentheses. Three
different things are called a "status" — a task has one, a session has one, and
a sentinel carries one — and they never share values, so always say which.

**Work items**

- **Ticket** — the tracker issue (GitHub issue or Linear ticket). `ticket_id`
  is its number or key. What you enqueue, harden, approve, and close.
- **Task** (queue row, `TicketTask`, "entry") — the dev-queue record for one
  ticket on one client. `cw dev-queue tasks` prints one row per task; a ticket
  that is requeued keeps its row. `add`, `remove`, `cancel`, `clear`, and
  `prune` all act on tasks, addressed by ticket id. A PENDING task changes
  stage with `requeue --stage`; `remove` discards its recorded state.
- **Client** (project) — one configured repo in `clients.yaml`, selected with
  `-c <client>`. `cw init` calls it a project; the config calls it a client.
- **Lane** — a scheduling boundary inside a client: its own `max_parallel`
  concurrency cap, `reap_policy`, and executor overrides. `--lane`, `cw lane`.

**Runtime**

- **Session** — cw's record of one worker run in `sessions.json`: `session_id`
  (short hex), client, purpose, worktree, branch, `surface_ref`,
  `claude_session_id`, `last_result`, and a **session status** of its own:
  `active`, `idle`, `backgrounded`, `completed`, `timed_out`.
- **Worker** — the process behind a session: a `claude --bg` daemon session, or
  a codex or opencode run. Docs say "worker" for the thing doing the
  work and "session" for cw's record of it; they are one object. (In
  `cw orchestrate workers` and `--parent`, "worker" narrows to a session an
  orchestrator session spawned.)
- **Surface** (`surface_ref`) — the daemon-side handle for a worker: the
  native daemon's short id in `~/.claude/daemon/roster.json`. Its id-space is
  different from the cw `session_id` and from `claude_session_id`
  (the transcript file name) — three ids, one worker.
- **Worktree** — the git checkout a worker is homed in, one per client and
  ticket. **Occupied** means a live session or roster worker is homed there.
- **Purpose** — a static label stamped on a session at spawn (`impl`,
  `orchestrate`, `fix`, and the codex stage purposes). It never changes
  and is *not* the pipeline stage: read `stage` for where the work is.
- **Stage** — where a task is in the pipeline: `harden` → `plan` → `impl` →
  `review` → `finalize`. Both the task and the session carry it. The
  `/auto-dev` skill numbers its internal steps (Stage 0 Intake … Stage 5 CI
  wait) and the sentinel's `stage_reached` uses `stage1_plan` … `stage5_post_create`;
  those are the worker's own bookkeeping, not the queue's `stage`.

**Task status** (`cw dev-queue tasks` STATUS column; `QueueItemStatus`)

- `pending` — eligible for the next dispatch tick.
- `running` — claimed; a session is, or should be, live. Holds a lane slot.
- `blocked_on_user` — **parked**: waiting for the orchestrator to triage it. Holds a lane slot
  only while its worker is live or its claim unsettled; a settled park frees it
  and shows as `parked=` in `cw dev-queue status` (#3774).
  "Park" is the verb, `blocked_on_user` is the status, and `disposition`
  says why.
- `awaiting_operator_signoff` — parked for a `--signoff operator` gate before
  it ships (a gate the human opted into, so the human clears it). Holds a lane
  slot; cleared by a second `approve`.
- `completed` / `failed` / `cancelled` — terminal. The row frees its slot.

**Why a row stopped** — three fields, read in this order:

- **Disposition** (`disposition`, DISPOSITION column) — the one-word reason
  the row reached `completed`, `blocked_on_user`, or `failed`: usually the
  sentinel status (`shipped`, `plan_pending_approval`, …), otherwise a
  reconcile reason (`attempt_cap_blocked`, `stale_dispatch_gate`,
  `finalize_gate_held`, `awaiting_operator`, …), or an RFC 0016 adoption park
  (`adopted_head_drift`, released only by `requeue --repin-adopted-head`;
  `adopt_pr_state_unknown`, released by a `requeue` that re-reads the PR,
  as is the legacy `adopt_pr_not_green` cw no longer stamps: a non-green PR
  now enters at impl with synthesized repair feedback), or
  `review_approval_gate` (a large-tier row with no valid review approval;
  released only by `requeue --stage review`), or `worktree_setup_failed` (a
  client `worktree_setup` command failed before the worker started; read
  `.cw/worktree-setup.log` in the worktree, fix it, `requeue`), or
  `plan_copy_write_failed` (cw could not save its copy of the plan, so the row
  stays at plan; fix the cw state directory, `requeue`). Cleared on requeue.
- **Blocked reason** (`blocked_reason`, REASON column) — the sentinel's
  `blocker.reason` (`ci_check_failed`, `dirty_worktree`,
  `codex_must_fix_findings`, …), copied onto the row when a `blocked`-shaped
  sentinel parked it. Absent when the park carried no blocker.
- **Advisory note** (`advisory_note`, the same REASON column with a `?`
  prefix) — a live, per-tick hint on a row that is *not* parked. Clears itself.
- **Gate** — a checkpoint the pipeline will not pass without evidence: plan
  approval, review approval, operator signoff, the merge gate, the finalize
  hold, the attempt ceiling. A gate that stops a row parks it;
  `cw dev-queue approve` supplies the evidence. `finalize_gate_held` is the
  deliberate `--hold-finalize` stop; `drain --held` releases only
  `awaiting_operator` parks, never that hold.

**Results**

- **Sentinel** (result, `AUTO_DEV_RESULT`, `AutoDevResult`) — the
  `<<<AUTO_DEV_RESULT … >>>` JSON block a worker emits at the end of a stage.
  "The sentinel" and "the result" are the same artifact; `AutoDevResult` is
  its parsed form. It is the only authoritative statement of what a run did.
- **Sentinel status** (`status` inside the sentinel; §4 of
  `docs/headless-contract.md`) — `shipped`, `stage_complete`, `no_op`,
  `blocked`, `merge_pending`, `merge_gate_blocked`, `plan_pending_approval`,
  `review_pending_approval`, `ambiguities_pending_resolution`,
  `premises_pending_verification`, `scope_exceeded`, `forbidden_area`,
  `empty_diff_blocked`, `stale_dispatch`. Not a task status.
- **Blocker** (`blocker.reason`, `blocker.retry_eligible`, `blocker.details`) —
  the structured payload inside a `blocked` sentinel. The task's
  `blocked_reason` is a copy of `blocker.reason`.
- **`last_result`** — the sentinel as recorded on the session (`cw session
  result`). It is written through one door; `last_result_source` names which:
  `emit_cli` (`cw result emit`), `stop_hook_harvest`, `executor_direct`,
  `git_synthesis`, `salvage_transcript`.
- **Emit** — a worker printing the sentinel into its transcript, or `cw result
  emit` staging it onto the session. **Harvest** — reconcile reading a
  finished session's sentinel and routing it to the task. **Salvage** —
  reconstructing an outcome for a session that died with no sentinel from its
  branch and transcript.

**Operator actions**

- **Approve** (`cw dev-queue approve`) — records approval on the row
  (`plan_approved_at` + `plan_approved_fingerprint`, bound to the draft as it
  stands) and moves the row past a plan, review, signoff, or finalize-hold
  gate. A plan approval prints an audit-only comment for the caller to post; nothing reads it back.
  Opted-in human gates (`signoff: operator`, a finalize hold,
  `scope_hint: large`) are the operator's `approve`; an agent notifies the
  human. Every refusal names the legal next command (`Run: ...`).
- **Requeue** (`cw dev-queue requeue`) — `blocked_on_user` → `pending`, at the
  same stage or `--stage`; a backward `--stage` on a parked row is an inferred
  regress (announced; `--regress` optional). Requeueing a row that is already
  `pending` is an exit-0 no-op. `--from-cancelled`, `--from-failed`,
  `--from-completed` recover terminal rows. `--reset-attempts` also zeroes
  `unproductive_attempts` (only the ceiling counter), for an
  `attempt_cap_blocked` row.
- **Recover red PR** (`cw dev-queue recover-red-pr <T> -c <C>`) — for a
  `completed` shipped row paged as `shipped_pr_checks_failed` (a required check
  failed after finalize): disarms auto-merge (verified), then regresses the row
  to impl with head-pinned CI-failure feedback so the fix is re-reviewed.
  The row records that a re-arm is owed until finalize reads the arm back or
  PR hydration confirms merge/closure. `cw dev-queue show` and `cw queue peek`
  display the marker; cancelling it pages immediately, and a continuous
  `blocked_on_user` park pages after 30 minutes (the 15-minute watchdog tick
  makes the alert arrive within 30–45 minutes of the park).
- **Recover plan scope drift** (`cw dev-queue recover-plan-scope-drift <T> -c
  <C> --action replan|retry-original-plan --expected-head <sha> --expected-park
  <token>`) — for an adopted row parked `plan_scope_drift` at impl; grants no
  file. `replan` returns it to plan under a signature hold: it passes plan again
  only when the operator's `approve` signs a freshly reviewed plan.
  `retry-original-plan` re-runs impl on the unchanged signed plan after its
  external blocker, recorded while open with `prerequisite --expected-park`,
  merged. Actions and token: `scope_decision.recovery` in `show --json`. A
  dispatched worker is refused and recipes never sign; an authorized external
  queue supervisor may run it unattended while the dispatch loop is healthy.
  Only the returned plan's signature is the operator's own. Runbook: "Plan scope
  drift recovery".
- **Resolve** (`cw dev-queue resolve --file <decisions.md>`) — for a row parked
  at the plan stage (open ambiguities or unverified premises): records the
  operator's answers on the row's `operator_resolutions`, then requeues it at
  the same stage, lane and priority kept. The plan stage reads them from
  `cw-context.json` as binding resolutions; no tracker comment is needed (the
  printed relay block is an optional mirror the caller posts). Interactive only:
  refused inside a dispatch worker. A re-enqueued row starts with an empty list.
  The list is append-only with a 256 KiB total cap (4 entries at the 64 KiB
  per-entry cap), enforced at record time; an over-cap `resolve` is refused with
  nothing recorded and the row is not requeued. The row wins where a
  tracker resolutions comment or body section conflicts; both still bind. To consolidate: merge the
  decisions into one file, then `cw dev-queue remove <T> -c <C>`,
  `cw dev-queue add <T> -c <C>` (re-pass lane, priority and scope; remove then
  add also resets the row's attempt count, cost totals and session binding, not
  only the ledger), wait for the plan stage to re-park, and `cw dev-queue resolve <T> -c <C> --file <merged.md>`.
  `cancel` does not work: re-adding a cancelled row at the same stage is a no-op.
  Restart `cw dev-queue serve` before using it (a loop run by `serve --supervised`
  restarts itself on a checkout change): a dispatch loop older than the
  release that ships `resolve` rewrites the queue without the ledger and erases
  recorded resolutions. A stale loop is flagged by a `warning:` line on stderr
  from `resolve` and `approve` and by `cw doctor` check `dispatch-loop-code`.
  That check compares the checkout HEAD only, does not see a `serve --force`
  loop (it records nothing), and silence is not proof the loop is current.
- **Unblock** (`cw dev-queue unblock`) — requeue plus clearing the session's
  salvage-park markers (`last_result`, `reap_reason`). Salvage parks only.
- **MUST_FIX park (codex)** — `approve --override-must-fix --reason "<why>"`
  records the override, then `requeue --stage finalize` ships it; if the
  ticket or lane has a finalize hold, operator signoff or scope_hint: large,
  this step is the human's.
- **Signoff** — the `awaiting_operator_signoff` gate armed by `add --signoff
  operator` or a lane's `signoff:`; distinct from plan/review approval.

**Attempts** (two counters, one gate)

- `attempts` (ATTEMPTS column) — claims, one per stage entry. A healthy
  ticket accrues them as it advances. **Gates nothing.**
- `unproductive_attempts` (UNPRODUCTIVE column, shown as `u/ceiling`, e.g.
  `3/10`, `3/none` with the ceiling disabled) — claims that left `running`
  with no evidence of progress. The attempt ceiling (`global_attempt_ceiling`,
  overridden per lane by `attempt_ceiling`) compares *this* counter and parks
  the row `attempt_cap_blocked`; clear it with `requeue --reset-attempts`.
- Not charged: `ambiguities_pending_resolution`,
  `premises_pending_verification` and `review_pending_approval` parks, a
  `blocked` result whose reason is operator-unavailable (`push_auth_failed`,
  `operator_unavailable`, `dependency_unmerged`, `confirm_backend_unavailable`,
  `impl_comments_unreadable_after_regress`), and no-worker spawn failures that
  are a raw `OSError` or a missing `claude` binary (`ClaudeBinaryNotFoundError`).
  (#2321: a `blocked` result with that dependency reason may carry
  `blocker.depends_on_pr`, a positive same-repo PR number, or since #3634
  `blocker.depends_on_pr_ref`, an `owner/repo#N` ref that arms a release only
  for the client's own repo. With the id the row parks as `dependency_hold`,
  frees its lane slot, and the serve tick releases it when that PR merges.
  Without it the park has no release trigger and frees its slot once its
  worker is settled (#3774); hold it with
  `cw dev-queue hold <T> --until-pr-merged <N | owner/repo#N>` or
  `--until-ticket-merged <T2>`. A row that already has a PR takes a declared
  merge prerequisite instead, `cw dev-queue prerequisite <T> -c <C> --pr <N>`
  (#3791), which parks it the same way at its next claim, uncharged.)
  `plan_pending_approval` still charges (`auto_adopt_clean_plan` can re-claim
  it without a human), and SSH/adapter/CLI-flag failures that surface as a
  non-zero `claude --bg` exit still charge.

**Reconcile** (what the sweeps are called)

- **Reconcile** — the pass run on each dispatch tick and by
  `cw doctor --reap`: compare `sessions.json`, the queue, and the daemon
  roster, then act on drift. `cw list` and `cw status` never run it. There is
  no background daemon of cw's own.
- **Phantom** — a `running` session whose surface is gone from the roster.
- **Stalled / idle** — a live session whose transcript has stopped advancing
  (liveness buckets `live`, `stale_15m`, `stale_30m`, `stale_45m`). The idle
  sweep routes a staged result or pages `session_unresponsive`.
- **Leaked worker** — a roster entry whose session is already terminal;
  stopped every tick. (The runbook's "worktree leak" is stray commits or
  files in a worktree — unrelated.)
- **Orphan** — a session that finished before reconcile read its sentinel,
  or a codex review whose driver crashed (`cw codex migrate-legacy`).
- **Reap** — the destructive act on a phantom or stalled session: revert the
  row to `pending` and stop the daemon surface (no reconcile act removes the
  worktree). Under the default `reap_policy: signal_only` reconcile only *proposes*
  (`session.reap_proposed`) and parks the row; `reap_policy: auto` on the lane
  or an explicit `cw doctor --reap` performs it.
- **Wedge** — `cw doctor`'s word for a lane that cannot make progress
  (`wedge/<class>` findings); `--reap` is the remedy.

**Which command reads what**

- `cw status`, `cw list`, `cw session show` — sessions.
- `cw dev-queue status`, `cw dev-queue tasks` — the queue (task status).
  `BLOCKED` in the status summary counts `blocked_on_user` only.
  `dev-queue status --json` carries per-client live `pending`, `running`,
  `blocked`, `completed`, `cancelled` and `failed` counts (the same
  `blocked_on_user`-only `blocked`; `awaiting_operator_signoff` rows appear in
  none of the six) plus `tick_ts`, the time of the tick that its `skip_reason`,
  `freshness_detail` and `blocked_branch` come from.
- `cw dev-queue show <ticket>` — one task in full plus the legal `next:`
  commands; `add`/`move`/`requeue`/`approve`/`cancel` print the same block.
- `cw board` — lanes × stages. `cw queue peek` — a liveness verdict per
  `running` session. `cw session result [--field a.b]` — one session's
  `last_result` (or one dotted field of it).

**Pure reads (safe for external pollers)**

These are safe to poll from cron, a status bar or a dashboard at a modest
cadence. Each one only reads: it never runs `reconcile()`, never takes `sessions_lock` or
the dev-queue lock, never rewrites `sessions.json`, `dev_queue.json`, the
event inbox or dispatch state, and never launches `gh`, `git` or a daemon
subprocess.

Polling cost is not flat: `cw status` and the event-reading `cw dev-queue`,
`cw orchestrate` and `cw board` commands read and parse the event inbox on
every call, so their cost grows with event history. Poll those at a modest
cadence; `cw session list --json` is the cheapest machine path.

- `cw list`, `cw status`
- `cw session show|list|result|wait` (`wait` re-reads `sessions.json` every
  5 s until the status is reached)
- `cw dev-queue status --json`, `cw dev-queue tasks|show`
- `cw orchestrate status`
- `cw board --once`

For scripts use the `--json` forms (`cw session list --json`,
`cw session show --json`, `cw dev-queue tasks --json`,
`cw dev-queue show --json`, `cw orchestrate status --json`);
`cw session list --json` is the stable machine path. `cw list` and
`cw status` print human tables whose columns are not a contract.

Not pure reads, do not poll: `cw queue peek` (asks `gh` for PR state),
`cw dev-queue status` without `--json` (its `Commit hooks:` block runs
`git rev-parse` for each client that declares commit-stage hooks; run it by
hand, as in Orient, but poll `--json`), `cw doctor --reap`
(runs `reconcile()`),
`cw dev-queue refresh-all` (`git pull`), and every dispatch, spawn or mutating command. `cw doctor` without
`--reap`, `cw peek`, `cw dev-queue wait` and `cw orchestrate watch` have not
been audited and are not listed.

Staleness: `cw list` and `cw status` do not reconcile, so a session whose
worker died keeps showing as recorded until the next dispatch tick
or `cw doctor --reap`. Neither read-only command detects phantoms. Bare
`cw doctor` does report one without mutating anything (a
`wedge/active-no-daemon-entry` finding for an ACTIVE/IDLE session with no
daemon entry), but it queries the daemon, so it stays outside the pure-read
list above. To act on a dead session
run `cw doctor --reap` (it reaps wedge findings and runs `reconcile()`, which
may reap or park per `reap_policy`) or wait for the next dispatch tick.

Caveats: a pure read writes no session, queue or event data, with two
first-touch exceptions. (1) Commands that read the event inbox open, and
create if absent, the zero-byte lock file `events/.inbox.lock`. (2) Commands
that load the orchestrator config create `orchestrator.yaml` with defaults if
it is absent. A legacy `sessions.json` is migrated in memory on read; its
pre-migration copy to `.sessions.json.0.x-backup` is taken by the first write
(any command that saves state), not by a read (#2951).

## Orient (start of every sprint)

```bash
# from the target repo (cw operates by configured path, not your cwd)
cw dev-queue status      # expect empty / known state
cw doctor                # expect: status healthy
```

If you just pulled new cw code, reinstall with a real rebuild — `uv tool install --force`
alone serves a STALE cached build when the version string is unchanged:

```bash
uv tool install --force --reinstall --no-cache "<path-to-claude-workspace>[mcp]"
cw orchestrate run --help   # verify the NEW command exists — don't trust `cw --version`
cw upgrade-workers          # restart daemon workers so they pick up the new binary
```

## The toolkit

**Harden first.** Before dispatching any non-trivial ticket, run the `harden-ticket` skill:
it sweeps the ticket against real code, resolves the technical ambiguities, escalates the
genuine forks, and posts a binding **Pre-flight Resolutions** comment the worker reads. This
is the single biggest lever for first-try ships.

> **What makes resolutions binding is a marker, not the heading.** The plan stage greps
> the live-fetched ticket comments and body for the literal string
> `<!-- auto-dev-preflight-resolutions -->`. Only a source carrying that marker is injected
> into the plan agent's prompt as binding constraints. On GitHub its author must be an owner,
> member or collaborator of the repository; on a declared non-GitHub tracker any commenter
> qualifies. Anything else is ordinary comment
> text the agent may or may not follow. `harden-ticket` appends it for you.
>
> **If you write a resolutions comment by hand, you must append the marker yourself.**
> Omitting it fails silently — the comment still reads as authoritative to a human, the plan
> agent often complies anyway out of good judgment, and nothing anywhere reports that the
> mechanism never engaged. Two related consequences: the plan is also told to *omit* its
> `## Pre-flight Resolution Conformance` section when no marker-bearing source exists, so a
> reviewer's "missing conformance section" finding is a false positive in that case — check
> for the marker before acting on it.
>
> Use **exactly one** marker-bearing source per ticket. Two trip a multi-marker gate. When
> re-resolving on a later round, post one consolidated comment restating every prior
> resolution plus the new ones, and leave the earlier unmarked comments as history.

**Readiness check.** `cw preflight <ticket> -c <client>` runs the mechanical dispatch
checks (ticket open, no open PR, not already queued, `cw doctor` healthy, reviewer agents
present) and prints one JSON object; it exits 1 when a hard check failed. `-c` is required.

**One ticket by hand, with no dispatcher.** In a Claude Code session, `/guided-issue <ticket>`
runs intake, plan, implementation, review and finalize in order. It stops only before
something leaves the machine, changes host setup or needs your decision; other steps run and
are reported. One answer releases one stop. It ends in an open PR with auto-merge off, or in
a reviewed local branch. After an interruption, run it again: `cw guided status <ticket> -c
<client>` names the phase it resumes at, and `cw guided push` and `cw guided comment` do
nothing when the push or comment already happened. To let cw arm that branch later, run
`prep_pr_finalize.py no-arm release` yourself. The path has been run live on v1.135.0 up to PR
creation, in one session; the merge and a resumed run have not been shown
(`docs/rfc-0026-a2-guided-rehearsal-2026-12.md`).

The run happens in a linked worktree on the ticket's branch. A session already in a clean
worktree with no commits of its own, such as one `claude -w` made, is switched to that branch
with `git switch` and continues. `cw guided switch-check <ticket> [-c <client>]` decides
this and lists every reason when it refuses. When the directory cannot be switched, the skill
creates a second worktree and you open a new session there. Claude Code may remove a worktree
it created when you exit, and ignored `.cw/` run files do not count as work, so keep the
worktree if asked; otherwise a resumed run starts again at Intake.

After a complete run, cw offers once to automate stages for that client. A run that ends in
a pull request gets the offer only when cw can read the PR's required checks and none is
failing, pending or cancelled. A refusal for pending checks does not use up the offer: once
they finish green, record the finalize phase and run `cw guided offer` again. When no
required checks were reported for the PR head, cw cannot tell whether the run was clean, so
a repository without CI gets no offer after a PR run. A local result is not affected.

`cw guided preview` shows the `clients.yaml` change, and you save it yourself with the
`cw guided apply` command it prints. `cw guided undo <ticket> -c <client>` restores the keys
it changed. Neither runs while the client has work in flight, and neither changes a merge
setting.

**Skills** (ship with the repo; each wraps a whole operator motion):
- `guided-issue` — work one ticket through the five phases by hand, stopping before each
  outward effect, host change and decision (above).
- `harden-ticket` — pre-flight a ticket before dispatch (above).
- `sprint-buildout` — turn a hardened RFC into filed GitHub tickets (drives `cw sprint plan|apply`).
- `cw-fanout` — enqueue a batch, start the loop, and monitor the whole wave to terminal.
- `cw-queue-peek` — inspect RUNNING sessions; WAIT / PEEK / STOP verdict per session.
- `cw-session-watch` — "did session X finish, and how?" (sentinel status, PR, routing).
- `cw-validate-result` — forensic PASS/FAIL on a finished run's AUTO_DEV_RESULT sentinel.
- `cw-followup` — do whatever a finished run's sentinel says next (close no_op, ship a
  merge_gate_blocked branch, draft Decisions, escalate a blocker).
- `cw-smoke-test` — one-ticket end-to-end dogfood of the `/auto-dev --headless` pipeline.
- `orchestrate-sprint` — run a whole sprint as a long-lived orchestrator session (harden →
  dispatch → monitor → triage → handoff), composing the skills above.
- `queue-issues` — pick open tickets from the tracker and enqueue them for dispatch.
- `adopt-pr` — adopt an open human-authored PR (RFC 0016): resolve its ticket, echo it,
  then `cw dev-queue add <ticket> --adopt-pr <N> -c <client>` (pinned to its head: a
  green PR enters at review, a non-green one at impl with synthesized repair feedback).

**Dispatch:**
```bash
cw dev-queue add <ticket…> -c <client> -s large|small \
    [--lane <lane>] [--signoff operator] [--base <branch>]  # enqueue (large = more auto-approval; --base merges into an epic branch, RFC 0020)
cw dev-queue run --once                          # one dispatch tick (drop --once to loop)
cw dev-queue serve                               # dispatch loop with auto-restart on crash
cw dev-queue serve --supervised                  # ...and re-exec onto new code when the checkout moves
cw up -c <client>                                # the supervised loop plus both channel servers, one command
cw dev-queue approve <ticket> -c <client>        # clear a plan/review/signoff gate
cw dev-queue requeue <ticket> -c <client>        # BLOCKED_ON_USER → PENDING (--stage/--regress;
                                                 #   --from-cancelled / --from-failed to recover;
                                                 #   --reset-attempts for attempt_cap_blocked)
cw dev-queue resolve <ticket> -c <client> --file <decisions.md>
                                                 # answer a plan park on the row, then requeue
                                                 #   (--approve at an approval gate; prints a relay block)
cw dev-queue unblock <ticket> -c <client>        # clear salvage-park markers and requeue
cw dev-queue move <ticket> -c <client> --to|--lane <lane>   # re-lane
cw dev-queue cancel|remove -c <client>           # queue hygiene, one ticket at a time
cw dev-queue hold <ticket> --until-pr-merged <N> -c <client>
                                                 # park behind an unmerged same-repo PR (#2321);
                                                 #   frees the lane slot, released on merge.
                                                 #   Applies before a PR exists: refuses a row
                                                 #   with a PR or a live bound session
cw dev-queue prerequisite <ticket> -c <client> --pr <N> [--remove]
                                                 # no stage dispatches until same-repo PR N
                                                 #   merges (#3791): verified OPEN with one
                                                 #   gh call; the next claim parks the row as
                                                 #   a dependency_hold, released on merge.
                                                 #   Works on a row with a PR; operator only
                                                 #   (--expected-park <token> also records N as
                                                 #   a drift park's blocker, #4042)
cw dev-queue recover-plan-scope-drift <ticket> -c <client> \
    --action replan|retry-original-plan \
    --expected-head <sha> --expected-park <token>
                                                 # adopted plan_scope_drift park, no file grant
cw dev-queue prune --older-than <days> -c <c>    # bulk-retire stale terminal rows (dry-run
                                                 #   by default; needs --confirm to delete)
cw dev-queue clear -c <client> [-s <status>]     # DESTRUCTIVE: previews by default; needs
                                                 #   --confirm to delete. With no -s, excludes
                                                 #   RUNNING/BLOCKED_ON_USER/
                                                 #   AWAITING_OPERATOR_SIGNOFF; name one via -s
                                                 #   to delete it explicitly. Bulk-only --
                                                 #   prefer `prune` for age-based cleanup.
cw dev-queue refresh-all                         # fast-forward main on every client repo
```

**Lanes & authority:**
```bash
cw lane add|ls|pause|resume|rm|set       # manage lanes; per-lane concurrency + reap_policy
                                         #   (set: max_parallel / attempt_ceiling only)
cw orchestrate start --lane <name>       # bind a lane's reap authority (records the binding)
cw orchestrate run   --lane <name> [--once]   # cw-side loop: authorize reaps for the lane
```
`orchestrate run` only matters for **signal_only** lanes — under `reap_policy: auto`,
reconcile already self-heals, so the loop is an idempotent no-op there.

**Watch & inspect:**
```bash
cw board [--once]                        # lane x stage pipeline cockpit (--once for a snapshot)
cw status                                # recorded sessions (pure read; no reconcile)
cw dev-queue status|tasks [--json]       # queue summary / typed per-task rows
cw dev-queue show <ticket> [--json]      # one task in full + legal next commands
cw queue peek [-c <client>]              # RUNNING sessions: age, idle gap, WAIT/PEEK/STOP verdict
cw peek <session> [-n <lines>]           # tail a worker's output — no manual transcript digging
cw session show|result|wait <session>    # one session's state / last sentinel / block-until-status
cw dev-queue wait <ticket>... -c <client> # block until terminal (6h; --any for several);
                                         #   exit 4 human gate, 5 stuck
cw event tail [-f] [--type <t>…]         # orchestrator event bus (poll or follow)
cw doctor [--reap]                       # health; --reap clears a wedged lane
cw doctor --reap --ticket <T> -c <C>     # reap only that (client, ticket); no global reconcile
cw orchestrate status|workers            # orchestrator view (live board: `cw board`)
cw orchestrate watch -c <client>         # attention stream for one Monitor: silent while
                                         #   healthy; first line is the resolved scope
```
Prefer the **event bus and blocking waits** (`cw dev-queue wait`, `cw session wait`,
`cw event tail -f`) over hand-rolled timed polling. `cw watchdog install` sets up a
standalone systemd/launchd tick (escalation sweep + dispatch liveness) when no loop is
running.

> **Silence is not proof of life — run `cw queue peek` at checkpoints.** Every event on the
> attention stream is a *failure* event: something the pipeline noticed and named. A session
> that claims a ticket, registers in the roster, reports RUNNING and then simply stops
> produces none of them, and is indistinguishable from a healthy session doing slow work.
>
> One case is worth knowing by name: **a session waiting on a subagent will not page you at
> all.** `session_unresponsive` fires only when there is no sentinel *and* no pending
> subagent spawn (`docs/events.md`), so a spawn that never completes suppresses the distress
> signal indefinitely rather than for a bounded window.
>
> `cw queue peek` is the positive check. Read `idle_m` (minutes since the session's last
> transcript **record**) against `age_m`: `idle_m` well below `age_m` means it is producing
> output; `idle_m ≈ age_m` means it has done nothing since spawning. Run it after a gate,
> after a merge, and before telling anyone a wave is healthy — not on a timer.

**Push channels (MCP):** `cw queue-channel serve` (default `127.0.0.1:8789`; also hosts the
`cw-operator` topic) and `cw pr-channel serve` (default `127.0.0.1:8788`) push events into
subscribed Claude sessions; `cw up` runs both next to the dispatch loop. Wire
`cw queue-channel proxy`, `cw pr-channel proxy`, and `cw operator-channel proxy` into `.mcp.json` (examples in `config/*.mcp.json.example`).
`cw session-channel proxy` is different: it needs no server and gives an active session the
tools `inbox_read` and `inbox_ack` for the messages you queue with `cw session send`. cw adds
it to no worker; load it in your own MCP configuration and allow the two tools there.
`cw orchestrator-start` wires `cw-operator` per session and writes no hook or context
files. That launch is `claude --bg`, and push delivery in it is unconfirmed (#4031): do not
rely on its pushes alone; read `cw dev-queue tasks -c <client>`. To attach one session by
hand, pass the proxy inline with
`--dangerously-load-development-channels=server:cw-operator` (`docs/operator-channel.md`).
The `cw-operator` channel is the low-volume "operator should look at this" stream — see
`docs/operator-channel.md`. The server filters it per session: the proxy subscribes to
`--client-id` or the client inferred from the working directory, and serves the MCP tools
`subscribe`, `status` (parked and stuck rows in scope, overlapping sessions), `mark` and
`unmark` (advisory). A subscribed session gets no client-less pages; read those with
`cw event tail`. After an upgrade restart `cw queue-channel serve` before the sessions.

**Find a worker's transcript** — `cw peek <session>` covers most reads. For the raw file
(canonical — do NOT grep the daemon roster by the cw session id; it keys on the daemon
short-id, a different id-space):
cw `session_id` → `sessions.json` `surface_ref` / `claude_session_id` →
`~/.claude/projects/<encoded-cwd>/<csid>*.jsonl`.

## Sprint recipe

1. **Orient** (above): fetch + reset to main, reinstall cw (`--reinstall --no-cache`), confirm
   `cw dev-queue status` empty and `cw doctor` healthy.
2. **Scope**: take the epic; split into sub-tickets if large (note sequential deps). Starting
   from an RFC? `cw sprint plan|apply` (or the `sprint-buildout` skill) files the ticket block.
3. **Harden** each sub-ticket → post Pre-flight Resolutions. Escalate only genuine product/
   architecture forks (one batched question, with a recommendation); resolve technical things.
4. **Dispatch**: `cw dev-queue add <id> -c <client> -s large` → `cw dev-queue run --once`
   (or `serve` for a self-healing loop). `--base <epic-branch>` merges the row into an epic base instead of the default branch (RFC 0020). The `cw-fanout` skill does steps 4–6 for a whole
   batch in one motion.
5. **Watch**: `cw dev-queue wait <id>` / `cw board` / `cw queue peek` (status + >15-min
   transcript silence). Gates park as BLOCKED_ON_USER — adjudicate them and clear with
   `cw dev-queue approve` (opted-in human gates — `signoff: operator`, a finalize hold, `scope_hint: large` — you notify the human about instead).
   After a MUST_FIX override, if the ticket or lane has a finalize hold, operator signoff or
   `scope_hint: large`, the `requeue --stage finalize` step is the human's.
6. **Verify on terminal**: read the worker's OWN sentinel (assistant/`tool_result`, never the
   prompt's illustrative example) — `cw session result <session>` or the `cw-validate-result`
   skill — run the gate, check the PR. Sequential deps: harden N+1 against post-N main and
   reinstall cw before dispatching it.
7. **Salvage** if a worker dies mid-run (rate limit, or a turn that never completes after the
   sentinel): the branch is usually pushed — verify the full gate in a clean worktree
   (`git worktree add /tmp/v origin/dev/<n>`), then `gh pr create`.
   Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any
   direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed
   --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits
   0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml`
   in your current directory.
   Pure local compute; no model quota. The `cw-followup` skill automates this per sentinel;
   `cw dev-queue unblock` (salvage-parked) and `requeue --from-cancelled/--from-failed`
   put recovered tickets back in the queue.

   > **Salvaging directly? Check what branch you are standing on first.** `/ship-it` and
   > `/prep-pr` push `git branch --show-current` — correct in a normal dev session, wrong in
   > an orchestrator session, where you are on the *session* branch and not the feature
   > branch you mean to ship. Delegating from there pushes the session branch. `/ship-it`
   > also resolves to whichever project's `ship-it.md` the cwd belongs to, which in a
   > cw-managed worktree is cw's own — not the client repo's — and it arms auto-merge
   > wherever that repo permits it, even when you meant to leave the PR open.
   >
   > The fix is one step, not an exception: **check out the feature branch before
   > delegating** (or cut it yourself, as when shipping orchestrator-authored work). All
   > three failure modes come from the same wrong assumption about where you are standing.
   > Otherwise create the PR directly with `gh pr create` from the correct branch.
8. **Clean up**: `cw worktree gc` for squash-merged or
   closed branches; `cw dev-queue clear -c <client> -s completed` (one status per call);
   `cw doctor` to confirm green.

## Gotchas

- **Stale binary:** `uv tool install --force` caches by version string; use `--reinstall
  --no-cache` and verify by invoking the new subcommand's `--help`, not `cw --version`.
- **Turn-never-completes:** a worker can ship the PR + emit a real sentinel, then its turn
  hangs → the task is stuck `running` and never routes. Detect via silence + a role-filtered
  sentinel + a real merged PR; salvage and clean up.
- **Sentinel example:** the `/auto-dev` prompt embeds an illustrative result. Any monitor/parser
  reading raw transcript text will latch it as "shipped." Always role-filter to the worker's
  own output.
- **Diverged main:** check `git branch --show-current` and `git fetch` before reading ranges; an
  unpushed local commit or a worktree-vs-checkout mixup can look like divergence.
- **Confusing `claimed=0`:** a lane cap filled by `BLOCKED_ON_USER` tasks can report a misleading
  skip reason — read it skeptically rather than assuming a stuck dispatcher.
- **Operator answer, not observation:** a gate answer and monitor events arrive through the
  same channel, both as tool results. When an answer lands in the same turn as a burst of
  monitor events, it reads as one line among many instead of an instruction — execute the
  authorized action (`cw dev-queue approve`/`requeue`, plus any tracker-side evidence) as the
  *next* step, before summarizing queue state. Narrating the events first is the sign the
  answer was never executed.
- **`approve` is approval evidence, bound to one draft:** `cw dev-queue approve` stamps
  `plan_approved_at` + `plan_approved_fingerprint` on the row, and the plan stage's
  Checkpoint 1 reads them as operator approval (the row path). It accepts the row while the
  approved draft is unchanged, or while no operator-authority comment postdates the approval
  and the persisted `body_sha` still matches the live ticket body. Edit the body or post a
  new operator comment *after* approving and the re-dispatched plan stage re-parks
  `plan_pending_approval` quoting both fingerprints — a stale-approval re-ask, not operator
  inaction. `approve` prints an audit-only comment for the caller to post; nothing reads it back. The comment
  path (`<!-- auto-dev-comment-approval -->` as its own reply) is the CLI-free alternative;
  Linear-tracked tickets have only the row path. `cw dev-queue resolve --approve` stamps
  through the same gate; an approval survives the plan stage's row-delivered revision
  only if the revised draft's fingerprint is unchanged, otherwise it is revoked and asked
  again.
- **Monitor noise drowns the signal:** a watcher that emits on every status change reports
  `pending → running` inside a single stage — roughly half of all events, none actionable.
  Key emission on stage transitions plus arrivals at `blocked_on_user`; let the periodic beat
  carry `cw queue peek` for liveness, and use `cw event tail --type`/`--dedup-terminal` to
  narrow the stream yourself.
