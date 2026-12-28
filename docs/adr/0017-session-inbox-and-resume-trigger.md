# A session's inbound channel is a durable mailbox plus a paused-only resume trigger

**Status:** Accepted
**Driven by:** #2212 (and #1889, whose spike finding forces the shape), #2287, #4606

## Decision

An operator can answer a paused cw session with `cw session send`. The message
is appended to a per-session, append-only mailbox that is durable independent
of `sessions.json`, and a separate adapter then attempts to wake the session by
respawning it with `--resume`. The two halves are independent: queuing succeeds
or fails on its own, and delivery is best-effort on top of it.

The resume trigger is restricted, deliberately and as an architecture decision,
to sessions that are **already paused AND whose park an operator message can
resolve** (#2287). The owning `TicketTask` row decides:

- Row `BLOCKED_ON_USER` with a `disposition` in `PAUSED_FOR_USER_INPUT_STATUSES`
  (`ambiguities_pending_resolution`, `premises_pending_verification`,
  `plan_pending_approval`, `review_pending_approval`), or
  `stopped_without_sentinel` (the abandoned-exit park, the awaiting-operator
  signal this ADR already names under Alternatives), or `blocked` with
  `blocked_reason == "plan_ambiguous"` (the one reason that means the agent has
  an open question): **eligible**.
- Row `BLOCKED_ON_USER` with any other disposition, or none (`merge_gate_blocked`,
  `dirty_worktree`, `attempt_cap_blocked`, `blocked` with any other reason,
  `awaiting_operator`, ...): **refused** with `delivered=False` and a reason
  naming the disposition. A message cannot clear these; respawning only wastes
  a run. The message stays queued. The check is an allowlist, so an unknown
  disposition fails closed.
- No `BLOCKED_ON_USER` row owns the session (an ad hoc USER-origin session, or a
  row in another status): a `Session` that is `SessionStatus.IDLE` is eligible.
  `IDLE` does **not** override a `BLOCKED_ON_USER` row's park; the row is the
  only authoritative park-reason signal, because `Session.status` says nothing
  about why a session stopped.

A row links to its session through `session_id`, or `codex_orphan_session_id`
for the codex boot-orphan park. Delivering to a genuinely live, mid-task
session through this trigger is **not implemented**; a live session reads its
own mailbox instead (see the
[2026-12-27 amendment](#amendment-4606-2026-12-27)).

## Invariant

1. **The mailbox is append-only.** Consumption advances a cursor file; the
   `inbox.jsonl` itself is never rewritten, truncated, or compacted by a
   consumer. Anything that "removes" a message by editing the inbox breaks
   replay idempotence.
2. **Delivery is at-least-once.** A cursor that no longer appears in the inbox
   replays every message from the start, exactly as `events.read_events` does.
   Every consumer must be idempotent.
3. **Queuing and delivery are separate outcomes.** A command or caller must not
   report a queued-but-undelivered message as a failure, and must not treat a
   delivery success as evidence the message was queued.
4. **The resume trigger touches no harness client until the gate passes.** A
   session that is neither `IDLE` nor `BLOCKED_ON_USER` for a park a message
   can resolve, or that is `BLOCKED_ON_USER` for a mechanical park, must
   produce zero calls into `NativeDaemonClient` — no `spawn_bg`, no `stop`, not even
   `list_live_session_short_ids`.
5. **The resume trigger never calls `daemon.stop()`.** See Consequences.
6. **The mailbox is not session state.** It has its own lock and its own
   files, and `cw session send`'s append path mutates no `Session` field, so
   it never contends with the ADR-0005 state lock.
7. **The per-session resume-trigger lock re-checks the full eligibility
   gate, not just daemon liveness.** A second concurrent call that reaches
   the lock after the first one's outer check must be refused if the task
   has moved out of `BLOCKED_ON_USER`, or onto a disposition a message cannot
   resolve, in the meantime, exactly as if it had
   never passed the outer gate at all -- not just refused because the
   surface is already live.
8. **A failure after the daemon commits state is not compensated by
   stopping the surface.** Compensation (`daemon.stop()`) applies only to a
   failure *before* `mutate_state` commits -- a spawned process with nothing
   committed is an orphan, and stopping it is correct. Once `mutate_state`
   commits `surface_ref`/`status`/`resumed_at`, the surface is genuinely
   live and authoritative; stopping it afterward would make `sessions.json`
   assert a live surface for a process just killed, manufacturing the exact
   phantom shape `compute_drift` exists to detect. See Consequences.

## What this means for callers

- `src/cw/cli/session_send.py` — appends first, triggers second, and exits 0
  whenever the append succeeded. Exit 1 is reserved for the cases where
  nothing was queued (unknown session, terminal session, bad flags).
- `src/cw/queue_peek/rows.py` — reports a `BLOCKED_ON_USER` row as
  `AWAITING_OPERATOR` rather than scoring it on the age/idle ladder. A parked
  row is awaiting a human, not wedged, and it is never a "suggested stop."
- Any future consumer that drains a session's mailbox must call
  `acknowledge` after acting (never `advance_cursor`, the unlocked write under
  it that can rewind), and must tolerate seeing a message twice.

## What this means for producers

- `cw.session_inbox.append_message` is the only writer. A session id becomes a
  directory name, so it is validated at that boundary rather than trusted.
- Anything adding a second `ResumeTriggerAdapter` implementation must keep the
  gate check first, before its own harness client is touched.

## Consequences

- **This is a respawn, not an injection, and the naming says so.** #1889's
  spike concluded there is no code path that injects a message into a running
  `claude --bg` process, and `NativeDaemonClient` exposes no such method. The
  trigger therefore composes exactly what `resume_session`'s dead-surface
  branch already does. The cost is honesty about what the feature is; the
  benefit is that it reuses a proven path rather than inventing a shaky one.
- **No `daemon.stop()` call.** `grep -n "\.stop(" src/cw/session.py` returns
  nothing: the branch being reused has never needed a stop, for any session it
  has ever respawned. The gate is what makes that safe — a paused session is
  by definition not concurrently mid-task. A gate-eligible session that
  nevertheless still holds a live roster entry respawns without a preceding
  stop, which is pre-existing accepted behavior on that branch, not a new risk.
- **Manual resume was ungated (#2287).** `resume_session` does not read
  the owning row's disposition. It is an explicit operator action on a
  `BACKGROUNDED` or `IDLE` session, there is no message whose delivery could be
  wasted, and the operator may deliberately resume a mechanically parked
  session to fix it by hand (a dirty worktree, a merge gate). Gating it would
  block that path and need a `--force`. The disposition gate lives only in the
  `cw session send` trigger.
- **Known gap: parks that clear `session_id` are invisible to the gate
  (#2287).** The row lookup matches `session_id` or `codex_orphan_session_id`.
  Several mechanical parks (`dirty_worktree` from the reconcile backstop,
  `terminal_sibling`, `fix_dispatch_ref_unresolved`) clear `session_id`, and
  claim-time parks (`stale_dispatch_gate`, `attempt_cap_blocked`) never had one.
  A session with no matching row keeps the pre-#2287 behavior (IDLE-only). A
  ticket-id fallback was rejected for now: it risks attributing a newer
  episode's park to an older, stale session.
- **The trigger does not serve the live case.** A `RUNNING`/`ACTIVE`
  session's message queues and is reported as not yet delivered. The session
  can read it itself (see the amendment below). This is the
  common outcome, which is exactly why it is a warning and exit 0 rather than
  an error.
- **No busy/idle signal is invented.** `SessionStatus` (`ACTIVE`, `IDLE`,
  `BACKGROUNDED`, `COMPLETED`, `TIMED_OUT`) carries nothing that distinguishes
  "mid-tool-call" from "paused, safe to interrupt," and neither does any
  derived signal in `src/cw/session.py`. Designing that signal is #2255's
  first problem, and this ADR is the context it starts from.
- **One production harness, one adapter.** The `ResumeTriggerAdapter` Protocol
  boundary exists with a single real implementation. codex is wired in this
  repo only as a one-shot review subprocess, not a resumable worker session, so
  a second real adapter would mean inventing worker-spawn machinery that does
  not exist. The boundary makes that a follow-up rather than a rewrite.
- **A post-commit history/cursor write failure is accepted, not reverted or
  compensated by a stop.** Two remedies were considered once `mutate_state`
  has committed the new `surface_ref`: revert the state change, or accept
  the mailbox's own at-least-once/idempotent-replay invariant and
  reconcile's phantom-detection safety net. Reverting was rejected -- the
  new surface is a real, live process, so reverting `surface_ref` back to
  the old one would point state at a process that, pre-#2212, was already
  why the operator needed to send a message in the first place (paused or
  dead). The trigger instead logs the failure loudly
  (`session_resume_trigger.py`'s `_respawn`) and surfaces it in
  `ResumeTriggerResult.reason`, but reports `delivered=True`: the resume
  itself succeeded, and a missed `SESSION_RESUMED` history event or a
  cursor that replays one already-delivered message on the next trigger are
  both within the invariants this ADR already commits to (Invariant 2).
- **Disk cost is negligible and unbounded in principle.** The mailbox is never
  pruned. A session's inbox holds only operator-typed messages, so growth is
  human-rate; if that ever stops being true it needs the retention treatment
  `cw event prune` already gives the global bus.

## Alternatives considered

- **Parameterize `cw.events` by session.** Rejected: that inbox is the
  fleet-wide orchestrator bus, one file and one lock for every session, whose
  producers correlate through `ticket_id`. A session-partitioned mailbox routed
  through it would serialize unrelated sessions' appends behind one lock and
  force every reader to filter a fleet-wide stream — the opposite of a mailbox
  that is greppable per session in a post-mortem.
- **A second worker-side marker for "I am awaiting an operator."** Rejected as
  duplication: `cw signal-park` plus `_route_stopped_without_sentinel`'s
  BLOCKED_ON_USER routing already *is* that signal. #2212 makes the existing
  signal visible in `cw queue peek`, where it was not, rather than minting a
  parallel one.
- **Auto-unpark the dev-queue row on send.** Rejected: the acceptance text
  describes the session resuming, not dev-queue disposition automation, and
  transitioning a row's status on an unrelated trigger would invite a fresh
  ambiguity of the same flavor #2212 exists to remove.
- **Resume on any `BLOCKED_ON_USER` row (the pre-#2287 gate).** Rejected: a
  message cannot clear a mechanical park (merge gate, dirty worktree, attempt
  cap), so the respawn is a wasted run that ends parked again.
- **Fail the command when the message cannot be delivered.** Rejected: see
  Invariant 3. Pre-#2255 that would make the common case look like an error.

## Amendment (#4606), 2026-12-27

An active session can now read its own mailbox. `cw session-channel proxy` is a
stdio MCP server with two tools, `inbox_read` and `inbox_ack`. The session calls
them between steps. Nothing is injected into a turn, and nothing is interrupted,
stopped or respawned to deliver a message.

- **Reading never consumes.** `inbox_read` returns the unread messages and leaves
  the cursor alone. `inbox_ack` calls `session_inbox.acknowledge`, which marks
  every message up to and including the given id as handled. Delivery stays
  at-least-once: a message not acknowledged is returned again with the same id.
- **The cursor never moves backwards.** The mailbox now has two consumers, the
  session's own server and the resume trigger. Both use `acknowledge`, so a late
  acknowledgement of an older message cannot replay a newer one.
- **The tools take no session argument.** The server reads cw's session id from
  `.claude/cw-context.json` (from `CLAUDE_PROJECT_DIR`, then the working
  directory), pins it at start, and re-checks it on every use. A later stage
  spawn rewrites that file, and the old server must not switch mailboxes: it
  answers `identity_changed`.
- **Identity fails closed.** The pinned id must name a session row, and the
  harness's own `CLAUDE_CODE_SESSION_ID` must agree with that row:

  | Harness id | Recorded `claude_session_id` | `surface_ref` | `inbox_read` | `inbox_ack` |
  |---|---|---|---|---|
  | absent or empty | any | any | `no_harness_id` | `no_harness_id` |
  | set | equal | any | allowed | allowed |
  | set | different | any, a matching prefix included | `session_mismatch` | `session_mismatch` |
  | set | none yet | a prefix of the harness id | allowed | `identity_unconfirmed` |
  | set | none yet | unset, or not a prefix | `session_mismatch` | `session_mismatch` |

  Another `claude` process in the same worktree, such as a reviewer, has a
  different harness id and is refused.
- **The limit is the tool surface, not the files.** "A session reads only its own
  messages" is a guarantee of these two tools. Any local process running as the
  same user can read or change the files under `inboxes/`, and the environment
  the check relies on is not an authentication.
- **Presence is a lock, not a pid.** Each server holds an exclusive `flock` on its
  own marker file under `inboxes/<session_id>/servers/`. `cw session send` probes
  the markers to say whether a server is running. Presence does not mean the
  session has read, or will read, a message.
- **Push is never delivery.** The server also sends one `claude/channel` notice
  per new message id, naming the id and no body. It never moves the cursor, a
  harness without the channel enabled drops it, and a restarted server sends it
  again for a message still unacknowledged.
- **A message carries no authority.** It is coordination only. Approvals,
  resolutions and settlements still arrive only through their row-side commands.
- **cw configures nothing on a worker.** No launch or settings file gains the
  server, a channel flag or a permission entry. The user loads the server and
  allows its tools.
- **The trigger's gate is unchanged.** Every invariant above still holds. Only the
  wording of the live refusal changed.

The live evidence is recorded in the
[session inbox live run](../rfc-0028-o1-live-run-2026-12.md).

## Referenced by

- #2212, #2255, #2287, #1889, #4606, ADR-0005, ADR-0011, ADR-0019
