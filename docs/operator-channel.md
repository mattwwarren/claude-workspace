# Operator-Attention Channel (RFC 0008 W3, #1002)

A server-side filter over the orchestrator event bus (`cw.events`,
`~/.local/share/cw/events/inbox.jsonl`) that forwards only the subset an
operator actually needs to act on, onto a distinct `cw-operator` SSE topic
mounted on the **existing** queue-events server (`cw_queue_events_server`).
No new server, no new port — `cw-operator` shares the same host/port as
`cw-queue-events` (default `127.0.0.1:8789`).

## Why a filtered channel

The orchestrator bus carries every lifecycle signal (`dispatch.tick`,
`stage.entered`, `session.spawned`, ...) — most of it is noise for a human
operator watching a session. `cw_operator_events` narrows that firehose down
to the handful of event types that mean "an operator should look at this,"
so an agent subscribed to `<channel source="cw-operator">` sees a low-volume,
high-signal stream instead of hand-filtering the raw bus.

## Filter semantics

Declared via `OrchestratorConfig.operator_channel_forward`
(`~/.claude-workspace/orchestrator.yaml`) as an `OperatorChannelForward`
submodel with three fields:

```yaml
operator_channel_forward:
  event_types:
    # The types `cw orchestrate watch` pages on (WATCHED_TYPES)
    - session.needs_attention
    - operator.escalation
    - session.timed_out
    - session.reap_proposed
    - session.stage_timed_out_retried
    - session.phantom_reverted
    - session.liveness_changed
    # Channel-only types
    - task.transition
    - task.deleted
    - pr.registered
    - pr.ci_failed
    - pr.review_received
    - pr.mergeable
    - pr.merged
    - ticket.approval_failed
    - gate.auto_approve_failed
    - gate.auto_approve_held
    - pr.action_taken
    - pr.action_failed
    - gate.ssh_key_bypassed
    - gate.disk_pressure_bypassed
    - requeue.review_delivery_degraded
    - review.verdict_comment_skipped
    - ticket.snapshot_author_conflict
    - outbox.entry_unverified
    - outbox.entry_skipped
    - outbox.entry_pending
  task_transition_statuses:
    - blocked_on_user
    - awaiting_operator_signoff
    - completed
    - failed
    - cancelled
  liveness_min_bucket: stale_30m
```

The values above are the **defaults** — this block does not need to appear
in `orchestrator.yaml` unless you want to override it.

- **`event_types`** — the admitted `OrchestratorEventType` set. An event
  whose type is absent from this set is dropped outright, regardless of the
  two sub-condition fields below.
- **`task_transition_statuses`** — for `task.transition` events only: the
  event is admitted iff its `new_status` payload field is in this set. The
  default set is exactly the terminal/attention-worthy statuses — a
  transition to `running` or `pending` never forwards, even though
  `task.transition` itself is in `event_types`.
- **`liveness_min_bucket`** — for `session.liveness_changed` events only: the
  event is admitted iff its `new_bucket` payload field is at or above this
  rung on the closed `live < stale_15m < stale_30m < stale_45m` ladder. The
  default (`stale_30m`) skips the earliest, most speculative staleness
  signal (`stale_15m`) and only surfaces once a session has been quiet for a
  more concerning window.
- Every other admitted type forwards unconditionally once present in
  `event_types` — there is no sub-condition for them. The latch below still
  drops a repeat of a watched type.

The default set is the attention watch's `WATCHED_TYPES`
(`cw.models.enums`) plus the channel-only types; a test pins this block to
the code default. `task.pending_stuck` (below) is not an event type, so it
is not listed and an `event_types` override cannot suppress it.

`operator.escalation` (RFC 0008 capstone, #1015) was added to the default
forward set: it is the durable-escalation-latch's operator-facing signal,
firing once per parked episode past a 45-minute threshold (see
`docs/events.md`). Its sibling event, `concierge.recovered` (the mechanical
recovery reactor's audit trail), is deliberately **excluded** from the
default set — it records a non-destructive, already-resolved recovery the
operator does not need paging for.

Four autonomous-action signals were later added to the default set:
`gate.auto_approved` / `gate.auto_approve_failed` (RFC 0009 P1+P2, #1065 — a
gate recipe approving a plan/review with no human in the loop, and its
failed-mutation companion so a lone "approved" never stands uncorrected) and
`pr.action_taken` / `pr.action_failed` (RFC 0010 P2, #1097 — a review recipe
dispatching an `/address-review` action, with the same failed-companion
rationale). Each is operator-attention-worthy precisely because no human was
in the loop when it fired.

`gate.auto_approved` was removed from the default set in v1.63.0, when the
gate recipes were armed by default. They now release every Large gate whose
only reason was the ticket's size, and forwarding each release would page the
operator for the noise the recipes exist to remove. It stays in the event log
and in the ticket's audit comment; add it to `event_types` to be notified
anyway. `gate.auto_approve_failed` and `gate.auto_approve_held` still forward:
each marks a row the orchestrator must look at (a held-finalize row is the
opted-in human's gate, ADR-0020).

**Fail-loud validation:** unlike `reap_policy` (which silently coerces an
invalid value to its safe default per ADR-0006), an invalid
`operator_channel_forward` value — an unknown event type, an unknown
`QueueItemStatus`, or an unknown `LivenessBucket` — raises a
`pydantic.ValidationError` that crashes `cw queue-channel serve` at startup.
This mirrors `default_signoff`'s asymmetry with `reap_policy`
(config/CONFIG_REFERENCE.md): under-forwarding here is a silent
operator-facing regression, so a config typo must fail loudly rather than
quietly dropping events an operator is relying on.

## Parity with `cw orchestrate watch` (#3976)

The channel forwards what the attention watch pages on, through the watch's
own classifier and rules, so a session subscribed to `cw-operator` does not
also need the `cw orchestrate watch` Monitor.

- **Watched types.** The default forward set includes every type in
  `WATCHED_TYPES`: `session.needs_attention`, `operator.escalation`,
  `session.liveness_changed`, and since #3976 `session.timed_out`,
  `session.reap_proposed`, `session.stage_timed_out_retried` and
  `session.phantom_reverted`. An `operator_channel_forward` override stays
  authoritative: a type removed from `event_types` is not forwarded.
- **Repeat suppression.** A watched-type page is keyed and latched exactly as
  in the watch (`cw.attention_watch.Latch`): a repeat of the same key and
  `renotify_marker` is dropped until a resolving event clears it
  (`task.transition` for the ticket, except one that parks the row,
  `ticket.requeued`, `task.deleted`, `lane.resumed` for the lane, a
  client-wide `dispatch.tick` for `dispatch_loop_stale`, or a non-surfaced
  liveness bucket for the ticket's liveness pages). The bridge reads those
  clear types, and `session.liveness_changed` for the non-surfaced liveness
  recovery, even when they are not in `event_types`; an event read only for
  that is never pushed. Channel-only types (PR, outbox, `task.transition`,
  ...) are never latched. A page with no `client` (such as the gh-availability outage
  page) is never repeat-suppressed, because the watch cannot show it either
  and no event clears its key. Nor is a page that names neither a ticket nor
  a lane (such as `host_tmp_exhausted` or `freshness_gate_blocked`), because
  no clear event can resolve its key; the one exception is the
  `dispatch_loop_stale` page, which a client-wide `dispatch.tick` clears and
  which therefore still latches. The latch runs before the digest step, so a
  held `session.needs_attention` is still digest-buffered and its repeat is
  dropped.
- **Latch persistence.** One latch, saved in the bridge cursor record's
  `extra` with the watch's `latch_version`. A latch saved under another
  version, or whose saved cursor event is no longer in the inbox (pruned),
  is dropped: some pages may repeat, none is lost.
- **`next_command`.** Every forwarded watched-type push carries a
  `next_command` key: the row's first next command, computed as the watch
  computes its `next:` field (`null` when the event has no row, or when it
  cannot be resolved). A payload key of the same name keeps its own value.
  Other pushes are unchanged.
- **`task.pending_stuck`.** Every 30 s the bridge runs the watch's
  stuck-pending scan over PENDING rows of every client. A row held for 15
  minutes by something that will not clear itself (a paused lane, the
  ssh-key or disk-pressure gate) is pushed once per code as an ephemeral
  `task.pending_stuck`, in the digest's envelope:

  ```json
  {
    "event": "task.pending_stuck",
    "ticket_id": "GEN-123",
    "client": "acme",
    "lane": "default",
    "code": "lane_circuit_paused",
    "detail": "lane default circuit breaker tripped (spawn_errors); no auto-resume is scheduled",
    "pending_minutes": 15,
    "next_command": "cw lane resume acme default",
    "created_at": "2026-12-05T12:00:00+00:00"
  }
  ```

  It is not a registered `OrchestratorEventType`, is never written to the
  inbox, has no `id` or `correlation_id`, and is not digest-buffered. It is
  always pushed and cannot be suppressed through `event_types`; a
  client-scoped proxy still filters it by `client`. The stuck timer lives in
  the server process, so a restart re-arms it.
- **Live only.** As every push on this channel (#3972); the digest, its
  delivery window and its idle floor are unchanged.

## Digest coalescing (RFC 0011 A6, #1162)

A `session.needs_attention` event whose ticket is currently parked in a
*hold* class (`TicketTask.disposition` in `HOLD_DISPOSITIONS` --
`awaiting_operator` or `finalize_gate_held`) is **buffered** instead of
forwarded immediately: "we could not reach the operator or a dependency"
parks pile up quietly overnight rather than paging once per park. Every
other admitted event -- a genuine `blocked`/broken park (any other
disposition), a ticketless fleet-wide event (e.g. `gh_availability_outage`,
no owning ticket), or a ticket the bridge can't resolve to a known row --
still forwards immediately, unbatched, exactly as before. Classification
joins the event's `ticket_id`/`client` payload fields against the live
dev-queue store; it does **not** match `payload["paused_status"]` against
`HOLD_DISPOSITIONS` -- those are two disjoint string namespaces (see
`AWAITING_OPERATOR_DISPOSITION`'s docstring in
`cw.dev_queue.dispositions`), so the classification always resolves the actual
`TicketTask.disposition`.

The buffer is durable, not in-memory: the first held event for a ticket
stamps `TicketTask.attention_digest_buffered_at` (idempotently -- a later
re-fire of the same episode does not reset it), which survives a daemon
restart and is cleared unconditionally by `transition_task_status` on any
subsequent status transition. A ticket resolved between buffering and flush
therefore drops out of the digest automatically -- the flush always
re-derives live held state from the dev-queue store, never replays a
buffered event.

The buffer flushes to a single digest SSE push once two gates both pass:

- **Delivery window** -- a local-timezone daily window
  (`attention_digest_window_tz` / `_start_hour` / `_end_hour`, default
  `America/New_York` 08:00-20:00), resolved via `zoneinfo` so it tracks DST
  correctly. Outside the window, held parks keep buffering indefinitely --
  nothing flushes overnight.
- **Idle-drain floor** (`attention_digest_idle_floor_seconds`, default 60) --
  inside the window, a flush additionally waits until this many seconds
  have elapsed since the **most recently buffered arrival** in the current
  batch, not the oldest. A fresh held park arriving mid-wait pushes the
  flush back out, giving it a chance to land in the same digest instead of
  triggering a second push moments later.

When the window opens after a quiet overnight buildup, every currently
buffered held ticket flushes together in one digest -- there is no
additional per-ticket wait once the window is open and the idle floor has
already elapsed for all of them.

The digest notification shares the same three-key outer envelope as every
other `cw-operator` push (`notification_type`, `message`, `title`); only the
inner `message` differs:

```json
{
  "event": "session.needs_attention.digest",
  "digest": true,
  "count": 2,
  "created_at": "2026-07-30T12:00:00+00:00",
  "entries": [
    {"ticket_id": "GEN-123", "client": "acme", "breadcrumbs": "operator unavailable"},
    {"ticket_id": "GEN-456", "client": "acme", "breadcrumbs": null}
  ]
}
```

`entries` carries exactly `ticket_id` / `client` / `breadcrumbs` per held
ticket -- `breadcrumbs` is `TicketTask.blocked_reason` verbatim (`null` when
the park carried no reason). `"event"` is a literal string, not a registered
`OrchestratorEventType` -- the digest is never persisted as an
`OrchestratorEvent` (it has no single owning ticket to attribute one to);
it exists only as this one ephemeral SSE push. `count` is uncapped: a large
overnight batch flushes in full, every ticket listed.

## Cadence

The bridge (`cw.cw_operator_events.poll_and_forward_operator_channel`) runs
on the same 2-second poller thread `cw_queue_events_server` already uses for
`queue.*` deltas (`_poller_tick`), immediately after that tick's queue.*
broadcasts. Events are visible to a `cw-operator` subscriber within ~2
seconds of landing in the orchestrator inbox — an acceptable latency bound
for attention events, which are inherently lower-frequency and less
time-critical than the queue channel's own per-tick deltas.

The `task.pending_stuck` scan is due at most once every 30 seconds. The tick
checks that and, after the bridge has saved its cursor, hands the scan to a
dedicated daemon worker thread (`cw.operator_attention.StuckScanWorker`,
started on the first due scan); the poller thread never runs it and never
waits for it. The scan costs seconds on a large queue, because each PENDING
row's ticket view re-reads the whole dev queue and session state; running it
inline once delayed every tick's `queue.*` and operator-channel pushes by
that long every 30 seconds. The worker reads the dev queue without a lock,
builds a ticket view only for PENDING rows (none when no row is PENDING),
makes no network call, and broadcasts the pushes itself. Only one scan is in
flight: a scan still running when the next is due is skipped, not queued, so
that interval is lost and the next is due 30 seconds later. A scan failure is
logged as `"operator stuck-scan error"` and neither kills the worker nor
blocks or re-forwards events.

The bridge call is isolated in its own `try/except`, outside the queue
poller's `_file_lock`, so a bug in the bridge can never block or delay the
`queue.*` broadcasts running in the same tick. A bridge failure logs
`"operator-bridge error"` (distinct from the poller's own `"poller error"`)
and the next tick simply retries — no crash-loop, no lost `queue.*` delivery.

## Attention delivery without Claude Channels

Pick one watcher per client and scope. These experimental alternatives deliver
the attention and stuck-ticket lines from `cw orchestrate watch`. Channel-only
events such as PR updates, MCP ticket tools and subscription handoff are outside
this path. Check existing work with `cw dev-queue tasks -c "$client"` at startup.
On first use the watcher starts at the end of the log.

The [delivery matrix](rfc-0026-b4-operator-delivery-2026-12.md#delivery-matrix)
lists every path with its limits and its live-test status. Fallbacks on these
paths:

- **PR updates** are never pushed. Read them with `gh pr view`. cw itself learns
  of a PR change only from a dispatch tick or the `pr-channel` webhook.
- **Reconnects** are not automatic for a `--codex` or `--opencode` target. Restart
  the watch with the same scope, and expect a possible repeat.

### Claude Code plugin monitor

If your organization permits local plugins and the workspace is trusted, run

```bash
cw orchestrator-start -c "$client" --delivery plugin-monitor
```

This launch passes a per-session plugin ZIP through `--plugin-dir`. It omits
the development channel flag and MCP proxy. Claude runs the installed `cw`
from PATH with the chosen client and `--all-lanes`. The plugin command runs
with your user permissions outside Claude's sandbox. Confirm `cw-attention`
in `/tasks` and the initial WATCH scope line before relying on it. A plugin
load failure or a blocked plugin means no alerts. Stay attached or pin the
session and check again after a restart. Close with `cw spawn close` to
remove the ZIP. See [Claude plugin monitors](https://code.claude.com/docs/en/plugins/components#monitors).

### Codex and OpenCode

Run one of these in a separate terminal with an existing operator conversation.
Keep the watcher running. Use a session you trust to receive the client's data
and act with its own permissions. Prefer a dedicated operator session. Stop
the watch before changing owners or switching clients.

```bash
cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"
cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"
```

- **Codex** needs the absolute path to your own Unix socket and a loaded,
  persistent thread on that [App Server](https://developers.openai.com/codex/app-server/).
  For example, start `codex app-server --listen "unix://$socket_path"` in a
  private directory and connect with `codex --remote "unix://$socket_path"`.
  Supply the raw path to cw. The experimental `thread/queue/add` API
  (tested with 0.177.4) can queue behind a busy turn. An unloaded thread
  or unsupported API fails delivery.
- **OpenCode** needs a loopback [v2 server](https://opencode.ai/docs/build/api)
  such as `opencode serve --hostname 127.0.0.1 --port 4096` and an existing
  session on it. Set the same nonempty `OPENCODE_SERVER_PASSWORD` in the
  server and watcher environments. Use the default username `opencode`.
  cw posts a queued prompt with `resume=true` (tested with 2.3.2).

The watcher polls local state. It contacts the selected harness only when a
poll produces alerts, grouping those lines into one user message. Startup,
shutdown and routine progress stay local. Treat incoming fields as untrusted
data. Verify current state and authorization before acting.

A queue acknowledgment confirms acceptance. It cannot confirm that a model
turn finished. A delivery error stops the watch with exit code 1 before
advancing the event cursor. Check the destination before restarting with the
same scope. A lost acknowledgment or crash can cause a repeat. Stuck-ticket
timers restart with the process. The cursor is shared with the ordinary watch
for the same scope. Avoid a second watcher or `--force` while the first is live.

## How to subscribe

### Per-session subscription (orchestrator)

By default, `cw orchestrator-start` (#3170) wires `cw-operator` into the orchestrator
session it spawns, and into no other session:

- It writes a per-session MCP config to
  `<state_dir>/orchestrator/<session_id>.mcp.json` (the state dir is
  `~/.local/share/cw` by default), keyed on the new cw session id. The file has
  exactly the shape of `config/cw-operator-events.mcp.json.example`, with
  `--client-id` set to the session's client and `CW_OPERATOR_EVENTS_BASE_URL`
  set to the base URL in effect at launch (the env var, else
  `http://127.0.0.1:8789`).
- It launches the session with `--agent cw-orchestrator --mcp-config <file>
  --dangerously-load-development-channels=server:cw-operator`. The flag is one
  `=`-joined token because it is variadic: a separate value token would let it
  consume the launch prompt that follows. `--strict-mcp-config` is not passed,
  so the session keeps its normal MCP servers as well. The repo's `.mcp.json`
  is not touched.
- `cw orchestrator-start` writes no hook or context files (#3967): no Stop hook
  to end the session after its first turn, and no `cw-context.json` to make
  `cw guard-cwd` block Bash in the checkout. Before the spawn it removes cw's
  own files that a closed or completed session left in the workspace (only
  cw's entries in `settings.local.json`; your keys stay). Files whose owner is
  live, or cannot be found, are kept and reported on stderr.
- It attaches this terminal to the session by default (#3667). When stdin and
  stdout are both a TTY, it runs `claude attach <short id>` and blocks until
  you detach, after a one-line hint: detach with Ctrl+Z; do NOT use Ctrl+D,
  which terminates the daemon session in all attached terminals. The short id
  is the daemon roster id from `claude agents` (the session's `surface_ref`),
  not the cw session id and not `--name`. `--detach`, or a non-TTY caller,
  skips the attach and prints `Attach with: claude attach <id>` instead. A
  non-TTY caller never blocks. An attach failure (`claude` missing, or a
  non-zero attach) prints the attach command to stderr and never fails or
  removes the session: the command exits 0 whenever the spawn succeeded.
- `cw spawn close <id>` removes the file, on a first close and on a re-close of
  an already-completed session. Other completion paths (reconcile,
  `cw spawn complete`, `cw doctor --reap <SESSION>`) leave it behind; it is a
  small file named by the session id.
- Before spawning, it probes the base URL's host and port. When nothing
  listens it prints `warning: cw-operator channel server not reachable at
  <url>; start it with: cw queue-channel serve --host <h> --port <p>. ...` on
  stderr and still starts the session. A session with no pushes falls back to
  the `cw orchestrate watch` Monitor, per `/cw-orchestration`.
- Without `-c`, the client is inferred from the current directory (its
  workspace, repo or a dispatch-worktree base). A tie between clients or no
  match refuses with a "pass -c <name>" message; there is no first-client
  fallback. A nested match uses the more specific client and warns.

**Delivery is unconfirmed.** This launch uses `claude --bg`, and #4031 reports
that a background session drops the development-channel flag. That has not been
tested with a real `cw orchestrator-start`, so do not rely on its pushes alone:
read `cw dev-queue tasks -c <client>`, or arm `cw orchestrate watch`. The
command says so on every channel launch and prints an interactive command; an
interactive session is known to receive pushes
([Attaching one session by hand](#attaching-one-session-by-hand)). To check a
session, see [Protocol era](#protocol-era-3968): a
`Channel notifications skipped` line in `mcp-logs-cw-operator/` means pushes
are being dropped. The
[delivery matrix](rfc-0026-b4-operator-delivery-2026-12.md#delivery-matrix)
records the result once it is tested. After a reconnect, read state again,
because pushes from the gap are not replayed.

**Idle stop.** The Claude daemon stops a finished or waiting session that is
left unattached for about an hour, and its `cw-operator` pushes stop with it.
Stay attached, or pin the session with Ctrl+T in `claude agents`; otherwise
pushes stop after about an hour. cw adds no keep-alive and no scheduled wakeup
(#4309).

**Restart.** A stopped and restarted orchestrator session does not keep the
`--dangerously-load-development-channels` flag, so it receives no more pushes
(cw's resume trigger does not apply to orchestrators): start a new one with
`cw orchestrator-start`.

**Tool surface.** Removing the orchestrator agent's `tools:` line gives the
unattended orchestrator your full tool surface: every MCP server and connector,
Skill, Monitor, and unrestricted Bash, subject to your permission settings.
Claude selects the permission mode and `disallowed_mcp_tools` still applies. The
session has this while it consumes `cw-operator` events whose content can
originate outside the machine. `disallowed_mcp_tools` covers MCP tools only and
is not per client; ADR-0003's #3967 amendment records the acceptance.

### All sessions via `.mcp.json`

The all-sessions alternative: add the `cw-operator` MCP server to your
`.mcp.json` (see `config/cw-operator-events.mcp.json.example`), and every
session started in that workspace loads it:

```json
{
  "mcpServers": {
    "cw-operator": {
      "command": "cw",
      "args": ["operator-channel", "proxy", "--client-id", "<client-name>"],
      "env": {
        "CW_OPERATOR_EVENTS_BASE_URL": "http://127.0.0.1:8789"
      }
    }
  }
}
```

`cw init` does not auto-wire `cw-operator` into `.mcp.json` the way it does
for `cw-queue-events`/`cw-pr-events`; copy the example in by hand when you want
this route. The file loads the server in every session in the workspace. Start
those sessions with `--dangerously-load-development-channels=server:cw-operator`
too; whether pushes arrive without the flag is unverified. The skills and
runbook now adopt the channel through `cw orchestrator-start` (the per-session
route above; push delivery on that route is unconfirmed (#4031)), which
supersedes the deferral once tracked in #1003.

There is no `operator-channel serve` subcommand — the channel rides the
existing `cw queue-channel serve` process (`cw_queue_events_server.make_app()`
mounts the two `cw-operator` SSE routes and the `/operator/` subscription
routes alongside its own three). Start (or
keep running) `cw queue-channel serve` as usual; `cw-operator` becomes
available on the same host/port automatically.

**Pushes are live only (#3972).** A connection receives the events broadcast
after it connects and nothing earlier, so a session reads current state with
`cw dev-queue tasks` when it starts. An event or digest broadcast while no
session is connected is not pushed later; it stays in the channel log, and a
held ticket stays visible in the dev queue. See
[`event-channel-wire-contract.md`](event-channel-wire-contract.md).

### Attaching one session by hand

Any `claude` session can subscribe to `cw-operator` without the per-client
`.mcp.json` entry, because the proxy infers the client from the session's
working directory (#3979). Pass the server inline, with the dev-channels flag:

```
claude --mcp-config '{"mcpServers":{"cw-operator":{"command":"cw","args":["operator-channel","proxy"]}}}' \
  --dangerously-load-development-channels=server:cw-operator
```

To override the inferred client, add `"--client-id","<client>"` to `args`. A
session attached this way is not registered with cw and gets none of the
orchestrator launch's wiring. It needs no `cw orchestrate watch` Monitor while
the channel is up, and it is subject to the same idle-stop limit as above.

### Subscriptions (#3979)

The server filters `cw-operator` pushes per connection. Each proxy process
makes a connection id (`uuid4().hex`), dials
`/sse/operator/?connection_id=<id>`, and registers a **subscription** for it
in an in-memory registry on the `cw queue-channel serve` process: one client,
optionally narrowed to lanes and tickets. The rule is the one
`cw orchestrate watch --client/--lane/--ticket` applies. A connection without
the query parameter (an older proxy) still gets the unfiltered stream. The
registry is not persisted and records no orchestrator event; it changes no
dev-queue row.

**Initial scope.** At start the proxy subscribes to, in order:

- nothing, in a dispatched worker session (a worker does not subscribe; its
  `subscribe` tool is refused). Logged and pushed at warning;
- `--client-id`, else `CW_OPERATOR_EVENTS_CLIENT_ID`;
- the client inferred from the current directory (its workspace, repo or a
  dispatch-worktree base), as `cw orchestrator-start` infers it.

When inference fails (two clients claim the directory, no client does, or
`clients.yaml` cannot be read) the session is subscribed to nothing: the
proxy logs the reason at ERROR, forwards nothing, and pushes
`subscription_empty` at error level once. It never falls back to the
unfiltered stream (ARCHITECTURE.md §7 principle 12). Call `subscribe`.

**Held until registered.** The server holds a connection's records until its
first registration is answered, then filters them against the result, so
nothing broadcast between connect and registration is lost on success. An
empty or rejected scope discards them.

**What a scoped session receives.** Events whose `client` matches, narrowed by
lane and ticket. Events with no client are not forwarded, except
`pr.registered`, whose payload has no `client` key (a producer gap, #1002) and
so goes to every connection that has a client. Client-less pages, such as a
fleet-wide `session.needs_attention` (`gh_availability_outage`) or the roster
skip-streak page, reach `cw event tail` and connections without a
subscription only. The `session.needs_attention.digest` each connection gets
holds only the entries in its scope, with `count` and `title` recomputed; a
connection with no matching entry gets no digest.

**Latch gap.** The server keeps one page latch for all connections. A page
sent while no connected session matched it is not sent again; the row stays
parked, and `status` shows it.

**Tools.** The proxy serves four MCP tools, each returning JSON text (an
error sets `is_error`). None changes a dev-queue row:

- `subscribe(client, lanes?, tickets?)`: replace the subscription. An
  unknown client or lane is refused and the previous scope stays.
- `status()`: the subscription, the rows in scope that are parked (including
  held) or stuck right now with their next `cw` command, and other sessions
  whose scope or marks overlap. An error means the state is unknown, not that
  nothing is parked.
- `mark(ticket | pr)` and `unmark(ticket | pr)`: tell other sessions you are
  working on a ticket or PR. Advisory only. Marks are dropped when the
  connection drops and are not re-sent after a reconnect.

**`peer_marks`.** When another connection holds a mark in the same client for
the push's ticket or PR, the push carries
`peer_marks: [{connection_id, ticket, pr, marked_at}]` (per entry in a
digest). Connection ids outside the proxy are always the first 8 characters.
A push with no peer mark is unchanged, and the channel log on disk never is.

**HTTP routes.** On the queue-events server, next to `/sse/operator`:

- `PUT` / `GET /operator/subscriptions/{id}`: set the scope / read `status`;
- `PUT` / `DELETE /operator/subscriptions/{id}/marks`: add / remove a mark;
- `GET /operator/presence?client=&lane=&ticket=`: `{"present": bool}`,
  whether any connected session's subscription matches that row.

Errors are `{"error": <code>, "detail": <text>}`. **These routes carry no
authentication and are for loopback use**, on the same terms as
`/sse/operator`: binding `cw queue-channel serve --host` to a non-loopback
address exposes parked rows and presence, as it already exposes the events.

**Failure behaviour.** On every connect the proxy registers after the client's
`initialized` and before relaying, then sends `upstream_reconnected` with a
note that marks were dropped. A rejected registration (400, 422, 503) pushes
`subscription_rejected`; the server holds an empty scope until `subscribe`. A
server with no subscription routes (404, an older cw) pushes
`subscription_unsupported` and the proxy forwards nothing until the server is
restarted. Unreachable state is always an error, never an empty list.

**Upgrade order.** Restart `cw queue-channel serve` first, then the sessions.
A new proxy against an old server forwards nothing; an old proxy against a
new server keeps its unfiltered stream.

## Degradation contract

If `cw queue-channel serve` is not running, or `cw-operator` is not wired
into `.mcp.json`: **no events are silently lost from the orchestrator's own
record.** The underlying orchestrator inbox (`inbox.jsonl`) is unaffected —
it is written by `cw.events.record_event` regardless of whether any bridge
or subscriber is running. `cw event tail --type task.transition --type
session.needs_attention ...` (see `docs/events.md`) remains the documented
polling fallback for any operator without a live `cw-operator` subscription.
This mirrors the push/poll coexistence framing in `dispatch-runbook.md` §10:
the operator channel is a low-latency convenience on top of the durable
inbox, not the inbox's only means of consumption.

The queue-events server itself follows its own established degradation
story (documented in `dispatch-runbook.md`): if `cw queue-channel serve`
crashes and restarts, the bridge's own cursor
(`~/.local/share/cw/events/cursors/operator-channel-bridge.json`) picks up
exactly where it left off — no replay, no gap, since the orchestrator inbox
cursor semantics (`cw.events.read_events`) are already at-least-once and
idempotent for this consumer. That covers the step from the inbox to the
channel log only. A proxy reconnects with backoff (1 s, doubling to 30 s) when
the server is down or restarts, and it pushes `upstream_disconnected` and
`upstream_reconnected` so the session can tell. Events from the gap are not
replayed and may not have been sent: after `upstream_reconnected`, read
`cw dev-queue tasks`. The proxy exits when the client closes its stdin.
Sessions started before this change need one restart to get the reconnecting
proxy (#3975).

The channel is live only (#3972): a session that connects after a broadcast is
never sent it, and it is not pushed later. A bridge or poller that catches up
after a restart can broadcast events from the gap as ordinary live pushes to the
sessions connected at that moment, so a pushed item may be old.

## Protocol era (#3968)

Claude Code delivers channel notifications only on a connection opened with the
`initialize` handshake. It first probes with `server/discover`; every channel
proxy answers `Method not found` so the client falls back.

A connected proxy is not proof of a registered channel. Check the session's MCP
log (`mcp-logs-<server>/` under the Claude Code cache directory): a line reading
`Channel notifications skipped: ...` means pushes are being dropped, and its
text names the reason.

## `cw pr-channel proxy` repo scoping (#2146)

The `cw-pr-events` proxy is a sibling of this channel with a different
scoping axis, documented here because operators wire both from the same
`.mcp.json`.

One `cw pr-channel serve` process serves every client, so a proxy started
with `--client-id <client>` used to still forward every repo's PR events
into that client's session. It now forwards only events whose `repo` matches
the repo `<client>` resolves to — `clients.yaml` entry → workspace path →
`origin` remote → `owner/repo` slug, the same composition
`reconcile/stale_dispatch_watch.py` already uses. The compare is
case-insensitive.

Scoping is by **repo, not ticket**: a PR event carries `repo`/`pr_number`
plus the v1 envelope keys (see [`pr-channel.md`](pr-channel.md)), and still no
lane or ticket identity (`PREventRequest` has no client field). The repo a client works in
is the coarsest identity already present on every event.

```json
{
  "mcpServers": {
    "cw-pr-events": {
      "command": "cw",
      "args": ["pr-channel", "proxy", "--client-id", "<client-name>"]
    }
  }
}
```

### Fail-closed on resolution failure

Repo resolution is a cross-tenant isolation boundary, so it **fails closed**
(ARCHITECTURE.md §7 principle 12). If `--client-id` was given and the repo
cannot be resolved — the client is missing from a populated `clients.yaml`
("dangling client"), or its workspace has no parseable GitHub `origin`
remote — the proxy forwards **nothing** for that client rather than falling
open to every repo. An operator sees both of:

- a `logger.error` on the proxy naming the client and which resolution step
  failed, and
- one `notifications/message` at level `error` on the subscribed session,
  carrying `event: repo_resolution_failed` and the client name.

The fix is to repair `clients.yaml` or the workspace remote. `--all-repos`
is the only supported path to an intentionally unfiltered stream; it skips
repo resolution entirely and therefore never trips the fail-closed path.
Omitting `--client-id` (and `CW_PR_EVENTS_CLIENT_ID`) is also unfiltered —
no filtering was requested, so there is nothing to fail.

## Related docs

- [`docs/events.md`](events.md) — full `OrchestratorEventType` catalogue and
  the underlying event bus this channel filters.
- [`docs/event-channel-wire-contract.md`](event-channel-wire-contract.md) — the
  item envelope, offset identity, cursor and ack semantics for the channels.
- [`docs/dispatch-runbook.md`](dispatch-runbook.md) §10 — the `cw-pr-events`
  push producer, whose push/poll degradation framing this channel's
  degradation contract mirrors, and the server-side webhook relay setup
  behind the repo-scoped proxy documented above.
- `config/CONFIG_REFERENCE.md` — `operator_channel_forward` field reference
  alongside the rest of `orchestrator.yaml`.
