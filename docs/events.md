# Event Bus

Global orchestrator event bus for cw. Skills and the daemon post events here;
the daemon and other consumers read from it using cursor-based consumption.

## Storage

- **Inbox**: `~/.local/share/cw/events/inbox.jsonl` — append-only JSONL log
- **Cursors**: `~/.local/share/cw/events/cursors/<consumer>.json` — per-consumer read position
- **Lock**: `~/.local/share/cw/events/.inbox.lock` — `fcntl` exclusive lock prevents concurrent writes

`EVENTS_DIR` is already defined in `config.py` as `STATE_DIR / "events"`.
The `inbox.jsonl` file coexists with any other state in this directory without conflict.

**Not append-only-forever**: `inbox.jsonl` is unbounded by default, and
`cw event prune` (see below, #856) can truncate or rotate it — the file's
byte size is no longer guaranteed monotonic. `cw doctor` warns when the
inbox exceeds configurable size/line-count thresholds.

## Event Model

```python
class OrchestratorEvent(BaseModel):
    id: str                          # uuid4().hex[:16]
    type: OrchestratorEventType
    payload: dict[str, Any]          # event-type-specific fields
    correlation_id: str | None       # links related events
    created_at: datetime             # UTC, auto-set on creation
    consumed_at: datetime | None     # set by consumer when acknowledged
```

## Event Types

### `ticket.enqueued`

A new ticket has been added to the work queue for an orchestrator client. Emitted by
`cw dev-queue add` and by the review-debt auto-enqueue consumer (#3045), through the same
`emit_ticket_enqueued` helper, so both write this payload.

```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "priority": 0
}
```

### `ticket.needs_sync`

**Emitter:** `dispatch_tick`
**Payload:** `{"ticket_id": "<str>", "client": "<str>", "lane": "<str>"}`
**Semantics:** Emitted once per PENDING task when the client's local
`<default_branch>` is behind `origin/<default_branch>`. The task stays
PENDING; the slot is skipped for this tick. The orchestrator runs
`cw dev-queue refresh-all` to fast-forward and unblock dispatch.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "lane": "default"
}
```

### `session.spawned`

A dev-queue worker session was spawned for a claimed ticket.

**Emitters:** the dispatch claim loop in `cw.dispatch`, and the fix-agent
dispatch (`cw.reconcile.review_recipes.fix_agent`).

```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "session_id": "<str>",
  "lane": "<str>",
  "cw_version": "<str>"
}
```

`cw_version` (#4674) is the version of the cw process that spawned the worker,
the same value stored on the session. Events written before #4674 lack the key,
which means unknown. A source tree with no installed distribution reports
`0.0.0+unknown`.

### `session.completed`

An orchestrator-managed session completed.

**Emitters:** the Stop-hook consumer (`cw signal-stop`, the canonical path),
the executor's synchronous completion path, reconcile's salvage/routed
paths, and reconcile's shipped release (`cw.reconcile.shipped_release`,
#2715). Payload keys vary slightly by emitter; the Stop-hook shape is:

```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str | null>",
  "ticket_id": "<str | null>",
  "claude_session_id": "<str | null>",
  "hook_event": "<str | null>",
  "crashed": false
}
```

Optional keys: `rescued: true` + `rescue_reason: "late_sentinel"` when a late
Stop-hook sentinel salvaged an idle-parked task (#918); `salvaged: true` +
`status: "<sentinel status>"` on reconcile's routed-sentinel backstop paths;
`pr_url` (string) only from the shipped release (#2715), beside
`salvaged: true` and `status: "shipped"`: the URL of the sentinel's own PR,
which gh reported OPEN or MERGED when the release closed a stranded session
(its `merged_at` goes to the INFO log only). The dispatch consumer completes
no row for it, since no lane-occupying row is bound to that session;
`reason: "usage_limited_mid_turn"` (with `crashed: false`) plus
`act_started_at` (the ISO 8601 `started_at` of the act's write-ahead intent)
when reconcile's mid-turn usage-limit sweep closes the session (#2324). The
dispatch consumer skips that one, as it does a `crashed: true` event: the
sweep records it before closing the session (the surface stop is queued
post-lock after the close, #2549) and owns the row's disposition, resuming an
interrupted act on a later tick. It is at-least-once — a crash
before the act marks its audit done re-emits it — and every copy of one act
carries the same `(session_id, act_started_at)`.
`reason: "fix_turn_ended"` (with `crashed: false`) when reconcile's finished
fix-session sweep completes a FIX-purpose session whose harness roster entry
reports `state == "done"` (#4034; `ticket_id` is the row's). The dispatch
consumer completes no row for it: it matches rows by `session_id`, which holds
the review session's id, and the fix-dispatch completions phase unparks the
row instead.
`reason: "idle_teammates"` (with `crashed: false`) when reconcile completes a
session whose result was already routed and that only idle teammates held open
(#4597; `ticket_id` comes from the session name). The sweep writes no queue row.
A Stop hook that finishes such a session itself emits the ordinary payload.

The boot pass over crash-orphaned codex reviews
(`reap_orphaned_codex_sessions_at_boot` in `cw.reconcile.codex_boot`, #2285)
emits this event as the audit record of each orphaned session it closes. It
records the event *before* persisting the close, so a failed write leaves the
session ACTIVE for the next boot to retry rather than closed with no audit:

```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "ticket_id": "<str>",
  "crashed": true,
  "salvaged": false,
  "reason": "codex_orphaned_at_boot",
  "disposition": "requeued | parked",
  "detail": "<requeue reason, or the park reason appended to the breadcrumbs>"
}
```

`disposition` is the task transition the pass decided on; the transition
itself confirms with `ticket.requeued` or `session.needs_attention` once it
lands. A session whose worktree may still hold a live codex writer is never
closed (and never signalled): it stays ACTIVE and its reap is proposed via
`session.reap_proposed` instead, so no `session.completed` is emitted for it.
Its parked row keeps the session's id (`TicketTask.codex_orphan_session_id`,
#2307), and every reconcile tick re-scans for the writer
(`run_codex_live_writer_reparks` in `cw.reconcile.codex_reparks`, at most once
per 300 s per row). Once the scan affirmatively finds no writer, that sweep
closes the session with this same payload under `"reason":
"codex_orphaned_at_reconcile"`, and a requeue it performs is reported as
`ticket.requeued` with `"reason": "codex_orphan_clean_requeue_at_reconcile"`.
The dispatch loop consumes this event (consumer cursor `"dispatch"`) to
transition the matching `TicketTask` to COMPLETED.

### `pr.registered`

A pull request has been registered with the orchestrator for monitoring.

```json
{
  "pr": 42,
  "repo": "owner/repo",
  "branch": "feat/my-feature",
  "session_id": "<str>"
}
```

### `pr.ci_failed`

CI checks on a tracked PR transitioned from passing to failing.

**Emitter:** `apply_pr_state_observation` in `cw.pr_hydrate` (shared by both
the poll producer, `hydrate_pr_states`/`_persist_and_emit`, and the webhook
push producer, `observe_pushed_event` — GitHub #929/#930).
**Semantics:** Dedup'd against the task's persisted `pr_state.ci_ok` — fires
once per true->false transition, not on every still-failing observation.
`correlation_id` is the `ticket_id`.

```json
{
  "repo": "owner/repo",
  "pr_number": 42,
  "ticket_id": "CW-42",
  "client": "my-client",
  "failing_checks": ["check-name"]
}
```

### `pr.review_received`

A review was submitted on a tracked PR.

**Emitter:** `apply_pr_state_observation` in `cw.pr_hydrate` (poll + push,
same chokepoint as `pr.ci_failed` above).
**Semantics:** For `APPROVED`/`CHANGES_REQUESTED`, dedup'd against the
task's persisted `pr_state.review_decision` — fires once per value change.
`COMMENTED` reviews are a carve-out (#930): they are not a merge-gate signal,
so they never mutate `pr_state` and are NOT deduped — every `COMMENTED`
webhook delivery (including redelivered/duplicate ones) emits its own event.
`correlation_id` is the `ticket_id`.

```json
{
  "repo": "owner/repo",
  "pr_number": 42,
  "ticket_id": "CW-42",
  "client": "my-client",
  "review_decision": "APPROVED|CHANGES_REQUESTED|COMMENTED"
}
```

### `pr.mergeable`

A tracked PR entered a genuinely-mergeable `mergeStateStatus` (CI green,
approvals met) from outside that set.

**Emitter:** `apply_pr_state_observation` in `cw.pr_hydrate` (poll producer
only today — see "Push producer" below).
**Semantics:** Fires on ENTERING one of GitHub's mergeable statuses (`CLEAN`,
`UNSTABLE`, `HAS_HOOKS`) from outside the set, not on merely leaving a
blocking status into `UNKNOWN`/`DRAFT` (#929). `mergeStateStatus` is a
deliberate camelCase passthrough of the raw `gh` field name, unlike every
sibling payload key. `correlation_id` is the `ticket_id`.

```json
{
  "repo": "owner/repo",
  "pr_number": 42,
  "ticket_id": "CW-42",
  "client": "my-client",
  "mergeStateStatus": "CLEAN"
}
```

### PR attention routing

The poll and push producers share the same `pr_hydrate` attention ladder.
`DIRTY` is the merge-conflict signal; `BEHIND` alone is healthy for routing
and does not emit `escalate_merge_block`. A BEHIND PR with failing CI routes as
`ci_failing`, and a BEHIND PR with a change request routes as
`changes_requested`. The `pr.ci_failed` and `pr.review_received` events remain
deduplicated from their own persisted CI and review transitions.

### `pr.merged`

A tracked PR was merged.

**Emitter:** `apply_pr_state_observation` in `cw.pr_hydrate` (poll + push).
**Semantics:** Fires on the first observation of a `MERGED` state (even if no
prior baseline exists, so a re-discovered merge still retires the ticket).
`correlation_id` is the `ticket_id`.

```json
{
  "repo": "owner/repo",
  "pr_number": 42,
  "ticket_id": "CW-42",
  "client": "my-client"
}
```

### Push producer: GitHub webhook -> `/pr-event` (#930)

The four `pr.*` events above are also fed by a **push** producer (five wire
types reach the PR channel; see [`pr-channel.md`](pr-channel.md)), not just
the serve-tick poll pass: a per-repo GitHub Actions workflow
(`.github/workflows/pr-events.yml`) posts mapped payloads to
`cw_pr_events_server`'s `POST /pr-event` endpoint via an operator-provisioned
relay tunnel (smee.io / cloudflared — see
[`dispatch-runbook.md` §10](dispatch-runbook.md#10-push-producer-webhook-relay-github-930)).
`cw.cw_pr_events_server.handle_post_pr_event` authenticates the request (HMAC
via `X-Cw-Signature` when `CW_PR_EVENTS_HMAC_SECRET` is set), then calls
`cw.pr_hydrate.observe_pushed_event`, which resolves the `(repo, pr_number)`
to a dev-queue task and routes it through the exact same
`apply_pr_state_observation` chokepoint the poll producer uses — so push and
poll share transition-dedup and both land in `dev_queue.json` (`pr_state`)
and `inbox.jsonl` (this same `pr.*` event stream). `pr.mergeable` has no
webhook trigger wired (no GitHub event carries `mergeStateStatus` directly)
— the poll producer covers it exclusively. Push is a latency optimization,
not a replacement. The coverage matrix in [`pr-channel.md`](pr-channel.md)
states which changes the push path sees and which only reconciliation covers.

### `stage.entered`

The headless `/auto-dev` worker entered a new stage of its pipeline. Used
by `cw orchestrate status` to derive a per-session `last_stage` display.
Producer contract is in
[`headless-contract.md` §10](headless-contract.md#10-stage-event-taxonomy-producer-contract);
the invariant that `STAGE_ERRORED` does not redefine `last_stage` is
captured in [ADR-0004](adr/0004-stage-events-on-orchestrator-bus.md).

```json
{
  "session_id": "<str>",
  "ticket_id": "<str>",
  "client": "<str>",
  "stage": "s2_impl_started",
  "prev_stage": "s1_plan_reviewed",
  "started_at": "2026-05-23T13:01:42Z"
}
```

`stage` and `prev_stage` MUST match the closed enum in headless-contract
§10.2 (`s0_intake` … `done`). `session_id` is derived from the nearest
`.claude/cw-context.json` by `cw event record` (#2651); a producer's own value
is replaced on disagreement. When the context names a `client`, the payload must carry the same `client`; a different, missing or empty one records the event without the derived `session_id` and warns once on stderr (#3986), as it does for a different `ticket_id` (#3312). The codex executors and the fix-dispatch signal record `client` themselves. The codex PLAN executor (#3060) records
`s1_plan_generated` (`prev_stage: s0_intake`) and `s1_plan_reviewed` (`prev_stage:
s1_plan_generated`) itself from the driver, with `correlation_id` the ticket. The
codex IMPL executor (#3061) records `s2_impl_started` (`prev_stage:
s1_plan_reviewed`) immediately before its turn and `s2_impl_complete`
(`prev_stage: s2_impl_started`) only after cw's commit and verified push.
The codex FINALIZE executor (#3062) records `s4_pr_created` (`prev_stage:
s3_review_complete`) as a `stage.entered` event when the stage starts, and
`s5_ci_waiting` (`prev_stage: s4_pr_created`) then `done` (`prev_stage:
s5_ci_waiting`) only on a shipped result. A block records `stage.errored` at
`s4_pr_created` with `error_kind` set to the blocker reason.

### `stage.errored`

The headless `/auto-dev` worker hit a transient error inside a stage. The
worker may recover and continue. Visible in `cw event tail` and
`recent_events`; deliberately does NOT update `last_stage` (per ADR-0004).

```json
{
  "session_id": "<str>",
  "ticket_id": "<str>",
  "stage": "s2_impl_started",
  "error_kind": "agent_block",
  "started_at": "2026-05-23T13:04:11Z"
}
```

`error_kind` is an open enum — consumers MUST tolerate unknown values. The
codex PLAN executor (#3060) records one per blocked result it builds, with
`error_kind` the `blocker.reason` and `stage` `s1_plan_generated` or
`s1_plan_reviewed`; its unexpected-error path records none. The codex IMPL executor
(#3061) records one per blocked or empty-diff result it builds or passes through,
with `error_kind` the `blocker.reason` (an existing reason, for example
`impl_failed`, `plan_missing`, `plan_scope_drift`, `empty_diff_no_commits`,
`impl_not_pushed`, `codex_fix_hook_failed`) and `stage` always `s2_impl_started`.

### `dispatch.tick`

**Emitter:** `dispatch_tick` in `cw.dispatch`
**Payload:**
```json
{
  "client": "<str>",
  "claimed": 0,
  "pending": 2,
  "running": 1,
  "cap": 3,
  "skip_reason": "availability_gate | ssh_key_gate | disk_pressure_gate | freshness_gate | usage_limited | host_capacity_gated | cap_full | lane_cap_blocked | attempt_cap_blocked | stale_pr_blocked | binding_blocked | worktree_occupied | ticket_closed | scope_retry_unverified | codex_usage_limited | spawn_error | lane_circuit_paused | spawn_error_backoff | no_pending | none"
}
```
**Semantics:** Emitted once per client per tick, except for idle repeats
(#4026): a client-wide tick with `skip_reason: no_pending`, `claimed`,
`pending`, `running` and `occupied` all 0, and no `last_error`, is not appended
when its payload equals the client's previous tick. Any change in the payload
is logged, and every non-idle tick is logged. Every client-wide tick, logged or
not, also overwrites that client's `{seen_at, payload}` entry in the
`dispatch_client_ticks.json` sidecar in the state dir. The tick-freshness
readers (`cw dev-queue status`, `cw dev-queue show`, `cw orchestrate status`
without `--since`, `latest_tick_summary_by_client` and the watchdog's
dispatch-liveness check) add that snapshot as a synthetic tick when it is newer
than the client's newest logged one, so an idle client is not reported stale.
`cw event tail` and the inbox show only the logged ticks. Per-task ticks (with
`ticket_id`) are always logged. `claimed` is the number of
tasks newly spawned this tick. `pending` is the pre-claim count (read before
the claim loop). `running` is the count of RUNNING tasks at tick start.
`skip_reason` follows first-match precedence: `availability_gate` (fleet-wide
gh-availability preflight probe, RFC 0011 A5, checked before any per-client
gate so a real GitHub outage short-circuits every client before any pays the
freshness git-fetch cost) → `ssh_key_gate` (#927; per-client `ssh-add -l`
preflight — a session spawned without an unlocked SSH key cannot push and
would burn a slot on a guaranteed-failing session; only engaged when the
client's effective `origin` push URL is an `ssh` transport or unresolvable
(#1495) — an `http`/`local` push remote skips the probe entirely — and the
skip payload then carries `remote_scheme: "ssh" | "unknown"` naming which
one engaged it) → `disk_pressure_gate`
(client's worktree-base mount below `disk_pressure_min_free_gb` free,
checked before the freshness gate's `git pull`) → `freshness_gate` (local
branch behind origin) → `usage_limited` (API rate limit; backoff armed) →
`host_capacity_gated` (#1444; fleet-wide `host_session_budget` ceiling on
concurrently-running DAEMON sessions across the whole host, checked ahead of
the per-client cap so an operator can distinguish "this client's own cap is
full" from "the whole host is out of budget") → `cap_full` (running ≥ cap)
→ `lane_cap_blocked` (pending tasks exist but all lane slots occupied) →
`spawn_error` (exception during spawn) → `lane_circuit_paused` (per-lane
circuit breaker tripped after consecutive spawn errors, #875) →
`spawn_error_backoff` (pending tasks exist but all in exponential backoff
after spawn_error, next_eligible_at in the future; the same claim backoff also
covers a gate-block park's wait, #2717, which reuses this value) → `no_pending` (nothing
to claim) → `none` (at least one session spawned). Some values sit outside
this per-client precedence chain, emitted **per task** instead:
`attempt_cap_blocked` (payload carries `ticket_id`) when the attempt
ceiling parks a task, additionally carrying `attempt_ceiling` (int) — the
*resolved* ceiling that actually fired (#1751); read that field, not
`global_attempt_ceiling`, since the ceiling is lane-scoped and the row's
lane may have overridden the global value. `stale_pr_blocked` (#1862) when
the pre-dispatch open-PR gate parks a PLAN/IMPL-stage task whose branch
already carries an open, unmerged PR — payload carries `ticket_id`, no
`attempt_ceiling`. `binding_blocked` (#2442, renamed from
`tracker_mcp_gate_blocked` by RFC 0019 H2b #3744) when the tick-side binding
reachability preflight parks a task whose harness verifiably cannot reach
the client's tickets binding — payload carries `ticket_id`, no
`attempt_ceiling`; events written before #3744 carry the legacy
`tracker_mcp_gate_blocked`, which readers map to `binding_blocked` through
`cw.stage_preflight.canonical_reason` until the alias-removal release.
`worktree_occupied` (#2077) when a PENDING task's
per-ticket worktree is currently held by a live session or daemon worker —
caught either by the pre-claim occupancy screen (before the row is claimed)
or by a genuinely-live `HookContextConflictError` during spawn (after a claim
that must now be released) — payload carries `ticket_id`, no
`attempt_ceiling`. The pre-existing post-claim `WorktreeOccupiedError`
release (#2213) emits the same event. `ticket_closed` (#1605) when the
closed-ticket guard cancels a PENDING PLAN/IMPL-stage task whose GitHub issue
is CLOSED — payload carries `ticket_id` and `cancel_reason: "ticket_closed"`
(the row loses `disposition` on CANCELLED, so the reason lives here), no
`attempt_ceiling`; a `task.transition` PENDING→CANCELLED accompanies it, and
the dispatcher log names the reversal `cw dev-queue requeue <T> -c <client>
--from-cancelled`. A row the guard's per-tick read cap or budget defers emits
no event at all. `scope_retry_unverified` (#4042) when the pre-spawn gate
defers a claimed row whose open plan scope drift retry could not be re-read:
payload carries `claimed: 0` and `ticket_id`, the row returns to PENDING for 60
seconds and nothing is written to the retry's authority. A streak of 15 minutes
also pages once (see `session.needs_attention`). `codex_usage_limited` (#4171)
when the host-wide codex usage-limit hold (`codex_usage_limited_until` in
`dispatch_state.json`) leaves a PENDING row whose stage resolves to the codex
backend unclaimed: payload carries `claimed: 0` and `ticket_id`, nothing is
written to the row, and a Claude or opencode row behind it claims as usual.
None of these is a failure: no
attempt is charged and the lane circuit breaker is not incremented.

Optional extra keys, grouped by which skip-reason path emits them: `lanes`
(per-lane breakdown) is present on the main claim-loop tick and every
per-client skip path (`availability_gate`, `ssh_key_gate`,
`disk_pressure_gate`, `freshness_gate`, `usage_limited`), but absent on the
per-task ticks (`attempt_cap_blocked`, `stale_pr_blocked`,
`binding_blocked`, `worktree_occupied`, `ticket_closed`,
`scope_retry_unverified`, `codex_usage_limited`).
`lane_occupants` (`dict[str, list[{"ticket_id": str, "status": str}]]`, a
top-level key — deliberately *not* nested inside `lanes`, since
`orchestrate.py`'s `_extract_lanes` hard-filters `lanes` values to
numerics and would silently strip a nested ticket-id string, #1243) and
`occupied` (int, total occupant count across lanes) are present on that
same set of ticks. Since #2321, `blocked` and `lane_occupants` no longer list
a `dependency_hold` row that carries a `blocked_on_pr`: `occupies_lane_slot`
frees its lane slot, the same way it already excludes a `terminal_sibling` row.
Since #3774 they also omit a settled parked row (no live worker, no unsettled
claim), so `lanes[...]["blocked"]` now counts slot-occupying parks only, not
every `BLOCKED_ON_USER` row; `cw orchestrate` prints that smaller `blocked=`.
No key was added or renamed. `cw dev-queue status` keeps the raw count in its
own `blocked=` and adds `parked=` (text only). `host_running` (int) and `host_budget` (int | null) are
present only on the main claim-loop tick — the one tick that can carry
`host_capacity_gated`. `disk_free_gb` / `disk_min_free_gb` (float) and
`disk_free_inodes` / `disk_min_free_inodes` (int | null — null when the
inode probe failed or the filesystem reports no fixed inode count, #2470)
are present only on `disk_pressure_gate` ticks. `disk_gb_mount` /
`disk_inode_mount` (str: `worktree` | `worker_tmp_fallback`, #2682) name the mount
each dimension was probed on, and are present on the same ticks. `freshness_detail` carries the
legacy freshness gate detail (`non_main_head | main_behind_origin |
main_dirty_checkout | main_diverged_from_origin | main_detached_head`) on
`freshness_gate` ticks, and `blocked_branch` is present only there. On a
freshness-gated auto-fast-forward failure it carries `<reason>: <message>`,
where the stable reason is `dirty_tree`, `diverged`, `detached_head`,
`not_a_work_tree`, `fetch_failed`, `auth_failed` or `unknown`. The message is
the redacted first Git/error line, capped at 120 characters. A failed freshness
fetch is fail-open, so the same failure detail may appear on an ordinary
claim-loop tick; this reports a warning while dispatch proceeds and does not
change admission. `last_error` (str, #1679) is present
only on a main claim-loop tick where a spawn failure occurred (the generic
spawn exception, a non-live `HookContextConflictError`, or the codex
capability breaker engaging) and carries the failure text, so an operator
reading `skip_reason=spawn_error` can see why without opening the dispatcher
log. It is a single line (whitespace collapsed), redacted for secret shapes,
and truncated to the first 500 characters followed by `…` (so up to 501
characters); an exception with no message yields `""`. It holds `str(exc)`,
not the traceback, which stays in the dispatcher log. It is keyed on a spawn
failure having occurred, not on the resolved `skip_reason`, so it is still
present when a higher-precedence reason (`cap_full`, `lane_cap_blocked`)
masks `spawn_error`. It is absent on every other tick, including the per-task
ticks (`worktree_occupied` deferrals carry none) and `usage_limited`. It is
the same text `lane.paused` reports as `last_error` when the lane circuit
breaker trips (`lane.paused.last_error` is collapsed but not redacted). The
lane override's persisted `recent_spawn_errors`, which `lane.paused` reports
as `recent_errors` (#2696), go through the same collapse, redaction and cap as
this field, unlike `lane.paused.last_error`.

`correlation_id` is `None` (per-client aggregate, not per-ticket).
Consumers MUST tolerate unknown `skip_reason` values.

### `gate.ssh_key_bypassed`

**Emitter:** `_emit_ssh_key_bypass` (`cw.dispatch.gating.ssh_key`, called from `cw.dispatch.tick`)
**Payload:**
```json
{
  "client": "<str>",
  "probe_result": false,
  "gate_enabled": false,
  "remote_scheme": "ssh | unknown"
}
```
**Semantics:** GitHub #1437. Emitted when `ssh_key_gate_enabled` is `false`
and the per-client `ssh-add -l` preflight probe (#927) reports the SSH
agent key unavailable — the operator has explicitly disabled the gate, so
the client dispatches anyway instead of being held PENDING, and this event
records that the skip was suppressed. `probe_result` is the raw probe
outcome (`false` means unavailable) and `gate_enabled` echoes the config
flag that suppressed the skip. `remote_scheme` (#1495) is the transport of
the client's effective `origin` push URL that engaged the probe — `ssh`, or
`unknown` when the URL could not be resolved (treated as `ssh`, fail-closed);
a client whose push remote is `http` or `local` never reaches the probe, so
neither this event nor the `ssh_key_gate` skip is ever emitted for it.
Earlier sibling of
`gate.disk_pressure_bypassed` (#1887), which mirrors this bypass shape;
forwarded to the operator-attention channel by default, since an
SSH-key-gate bypass is attention-worthy.

`correlation_id` is `None` (per-client, not per-ticket).

### `gate.disk_pressure_bypassed`

**Emitter:** `_emit_disk_pressure_bypass` (`cw.dispatch.gating.disk_pressure`, called from `_apply_disk_pressure_gate`)
**Payload:**
```json
{
  "client": "<str>",
  "disk_free_gb": 1.2,
  "disk_min_free_gb": 5.0,
  "disk_free_inodes": 10000,
  "disk_min_free_inodes": 50000,
  "disk_gb_mount": "worktree",
  "disk_inode_mount": "worktree"
}
```
**Semantics:** GitHub #1887 (split from #1858). Emitted when
`disk_pressure_gate_enabled` is `false` and the claim-time disk-pressure
probe (`cw.disk.check_disk_usage` on
`cw.worktree.resolve_worktree_base(client)`, and, since #2682, the same probe
on the `~/.cw/tmp` fallback dir when it sits on a different filesystem;
`disk_gb_mount` / `disk_inode_mount` name which mount each dimension came from)
reports free space below
`disk_pressure_min_free_gb`, or (since #2470, via `cw.disk.check_inode_usage`)
free inodes below `max(disk_pressure_min_free_inodes,
disk_pressure_min_free_inode_fraction × total)` — the operator has explicitly
disabled the gate, so the client proceeds to claim this tick instead of being
held PENDING, and this event records that the skip was suppressed. The
inode fields are `null` when that dimension does not apply. Mirrors
`gate.ssh_key_bypassed` (#1437)'s bypass shape; forwarded to the
operator-attention channel by default, since a disk-pressure bypass is
attention-worthy.

`correlation_id` is `None` (per-client, not per-ticket).

### `dispatch.loop_exited`

**Emitter:** the `cw dev-queue run` loop in `cw.dispatch` (a `finally` guard)
**Payload:**
```json
{
  "normal": true,
  "exception_type": "<str | null>",
  "codex_threads_still_running": 0
}
```
**Semantics:** Fires whenever the dispatch loop exits, cleanly or not —
`normal` is `true` for a clean exit or Ctrl-C, `false` with
`exception_type` set otherwise. `codex_threads_still_running` counts the codex
review threads still alive after the loop's bounded drain (#1727). When the
loop exits because the installed cw package version drifted from the loaded
one, the payload also carries `reason: "version_drift"` plus
`loaded_version`/`installed_version` (`installed_version` is omitted when the
lookup itself fails).
Operator-relevant: if you see this without the orchestrator having stopped the
loop, dispatch is down and pending tickets will not be claimed until the
orchestrator restarts it.

Two more `reason` values come from `cw dev-queue serve --supervised` (#3726):

- `reason: "reexec"`, from the child loop when SIGHUP asked it to restart onto
  new code and it returned at its idle point. The supervisor starts a fresh
  child, so dispatch is not down:
  `{"normal": true, "exception_type": null, "codex_threads_still_running": <int>, "reason": "reexec"}`.
- `reason: "supervisor_gave_up"`, from the supervisor when the child was
  killed by a signal, exited non-zero where no restart applies, or failed to
  start three times in a row after a re-exec. Dispatch is down:
  `{"normal": false, "exception_type": null, "codex_threads_still_running": 0, "reason": "supervisor_gave_up", "child_returncode": <int | null>, "failed_starts": <int>}`.
  The supervisor has no codex threads; the child's own event carries its
  drain count.

### `dispatch.restart_stalled`

**Emitter:** `cw.dispatch_supervisor` (the `cw dev-queue serve --supervised` parent)
**Payload:** `{"child_pid": <int>, "stalled_seconds": <float>, "checkout": "<str>"}`
**Semantics:** Emitted at most once per forwarded restart SIGHUP when the child
loop has not exited 600 s after it. `checkout` is the label of the code the
restart targets. A tick is probably stuck on an external call. It is a signal
only: the supervisor never signals again, terminates or kills the child because
of it, since that could interrupt a tick. The supervisor also prints a stderr
line naming the pid. Inspect the child (it writes to the supervisor's
terminal) or stop it yourself with SIGINT. Fleet-level, not in the
operator-forward defaults.

### `dispatch.channel_down`

**Emitter:** `cw.up` (`Channels`, the channel servers `cw up` runs)
**Payload:** `{"channel": "queue-channel" | "pr-channel", "child_returncode": <int | null>, "failed_starts": <int>, "reason": "restart_budget_exhausted" | "spawn_failed"}`
**Semantics:** Emitted once each time `cw up` stops restarting a channel server:
after three fast failures in a row (`restart_budget_exhausted`), or when the
process could not be started at `cw up` start or during a restart onto new code
(`spawn_failed`). `child_returncode` is null when the last attempt did not start
a process. It is a signal only: `cw up` and the dispatch loop keep running, and
nothing retries the channel on a timer. The next restart onto new code whose
channel import check passes, or `kill -HUP <cw up pid>`, tries it again.
`cw up` also prints a `cw up: <channel> is NOT running` line on stderr.
Fleet-level, not in the operator-forward defaults.

### `codex_fix.cycle_preserved`

**Emitter:** `cw.codex_fix_loop.cycle_restore` (`preserve_and_reset`)
**Payload:** `{"ticket_id": "<str>", "client": "<str>", "cycle": <int>, "reason": "<str>", "ref": "<str>", "paths": ["<str>", ...], "reset_requested": true, "head": "<short sha or empty>", "stage": "<str or null>", "refusal_kind": "<str or null>", "provenance_version": <int or null>, "provenance_sha256": "<str or null>", "ref_object": "<str>"}`
**Semantics:** Emitted once for each refused codex fix cycle that pinned its
edits under `refs/cw/refused-cycles/<ticket>/cycle-<N>-<reason>-<stamp>`, before
the reset is attempted. The pinned commit holds the cycle's edits; `paths`
names what the cycle touched. `reset_requested: true` records the authorized
reset intent, not a completed reset; the final reset and clean-tree outcome is
reported by the fix-cycle result. Recover the edits with `git stash apply
<ref>`. Fleet-level audit record, not a page.

The pinned commit's message also carries a versioned provenance record (RFC 0024
D-I3, #4248): a first line `cw-refused-cycle-provenance v1` and canonical JSON on
the second (the stage, the base, the plan digest, the file fence, the sorted
manifest of changed paths, the refusal kind, reason and redacted diagnostics,
and, when a gate repair turn ran, the first refusal and the repair outcome).
`stage` is `impl` or `fix`, `refusal_kind` the typed kind, `provenance_version`
the record's version, `provenance_sha256` the digest of its canonical JSON and
`ref_object` the pinned commit. The event is pruned with the inbox, so the ref
object is the durable anchor: re-read the record from the commit, never from the
event. `stage`, `refusal_kind`, `provenance_version` and `provenance_sha256` are
`null` when the record could not be built or written; the edits are still pinned
(the probe commit, with no record) and the ref reads as legacy.

Two further record fields serve the codex IMPL restore (RFC 0024 I2, #4252),
both optional and `null` on records written before them and on fix refusals:
`final_kind` is the refusal's kind after any repair turn (a repair that ended
out of fence, in the secret scanner or failed to launch is `other`, so it is
never restorable), and `merge_head` is the default-branch commit the attempt was
merging. The manifest lists the paths `ref^1..ref` changed, so a record stays
valid after `HEAD` moves. The next codex IMPL attempt on the ticket may re-apply
the newest such ref before its turn (`docs/dispatch-runbook.md`, "Restoring
preserved edits"). No event is added and this payload is unchanged.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "cycle": 1,
  "reason": "codex_fix_growth_budget_exceeded",
  "ref": "refs/cw/refused-cycles/CW-42/cycle-1-codex_fix_growth_budget_exceeded-20261110T010738123456",
  "paths": ["src/app.py"],
  "reset_requested": true,
  "head": "",
  "stage": "fix",
  "refusal_kind": "other",
  "provenance_version": 1,
  "provenance_sha256": "<sha256 of the canonical record>",
  "ref_object": "<sha of the pinned commit>"
}
```

### `read_only_role.refused`

**Emitter:** `cw.read_only_guard` (`ReadOnlyTurnGuard.verify` / `ScratchTurnGuard.verify`, through `_restore.record_refusal`)
**Payload:** `{"ticket_id": "<str>", "client": "<str>", "role": "<str>", "head_before": "<sha or empty>", "head_after": "<sha or empty>", "paths": ["<str>", ...], "paths_omitted": <int>, "ref": "<str> | null", "reset_requested": <bool>, "why_not": "<str> | null", "failed_step": "<str> | null"}`
**Semantics:** A read-only role wrote during its turn (#4249, RFC 0024 S1).
Every key is always present and `correlation_id` is the ticket id. `role` is
the raw role name (a reviewer role, a plan station, `engine-aggregator`,
`engine-turn`, `codex-review-session` (#4603), `claude-review-session` (#4702), `codex-plan`, `codex-finalize`,
`tracker-courier` or `capability-probe`).
`head_before` and `head_after` are full shas; both are empty for a scratch-dir
turn (courier, probe), and `head_after` is empty when the after-state could not
be read. `paths` is sorted, C-quoted and capped at 100, with `paths_omitted`
counting the rest.

Emitted exactly once per refusal: a restored write, a preserve-and-stop, a
failed pin, an unverifiable after-state, an artifact-only change, an
ignore-source change, and a scratch-dir violation. Not emitted for a failed
before-snapshot (the role is not launched; the stage parks `codex_error` with
details `read_only_guard_snapshot_failed`) or for the compare-only checks of
`cw review confirm` / `delta-confirm`.

- A restorable write (clean before-state with no `assume-unchanged` or
  `skip-worktree` path, same branch, HEAD unchanged or a
  descendant, a stable after-state, no pre-existing or tolerated path at risk)
  is pinned under `refs/cw/read-only-role-writes/<ticket>/<role>-<stamp>`
  (`ref`), this event is recorded with `reset_requested: true`, and only then is
  the worktree reset. `reset_requested` records the authorized reset, not its
  outcome.
- Anything else is left untouched: `ref: null`, `reset_requested: false`, and
  `why_not` is one of `before_dirty`, `detached_head`, `branch_changed`,
  `head_not_descendant`, `unfinished_operation`, `after_state_unstable`,
  `changed_before_restore`, `ignore_source_changed`, `preexisting_path`,
  `tolerated_path_at_risk`, `unpinnable_path`, `hidden_paths`, `artifact_only`, `unverifiable`,
  `pin_failed` or `restore_lock_failed`. A scratch-dir refusal has
  `why_not: null`.
- `failed_step` names a failed pin step: `collect paths`, `git add`,
  `git stash create` or `git update-ref`.
- When this event itself cannot be recorded, nothing is reset; the ref is kept
  and only the WARNING log (`read-only role write refused: ...`) carries it,
  with `failed_step=audit event`. Failures after the reset is authorized
  (`reset`, `checkout`, `unlink`, `verify restore`) appear only in that WARNING.

Recover a pinned write: `git log <ref>` shows committed work. Uncommitted work
is pinned as a stash commit, so `git stash apply <ref>` brings it back; its
first parent is the after-HEAD, so when HEAD had also moved, cherry-pick
`<head_before>..<ref>^1` first. Neither command touches the shared stash list.

Trade-off (A9): a commit or edit made by someone else while the turn runs on a
clean tree cannot be told apart from the role's own write, so it is pinned and
reset too (also when the turn is interrupted). It is recoverable from the ref.
Fleet-level audit record, not a page; see it with
`cw event tail --type read_only_role.refused`.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "role": "Code Quality Reviewer",
  "head_before": "0031e1a17c2cc6c6fc5fc4388336022aa693b7e5",
  "head_after": "0031e1a17c2cc6c6fc5fc4388336022aa693b7e5",
  "paths": ["src/app.py"],
  "paths_omitted": 0,
  "ref": "refs/cw/read-only-role-writes/CW-42/code-quality-reviewer-20261213T010738123456",
  "reset_requested": true,
  "why_not": null,
  "failed_step": null
}
```

### `codex_fix.gate_slow`

**Emitter:** `cw.codex_fix_loop.gates` (`run_cycle_gates` / `plan_cycle_gates`)
**Payload:** `{"ticket_id": "<str>", "client": "<str>", "session_id": "<str>", "cycle": <int>, "gate": "<str>", "elapsed_s": <float>, "ceiling_s": <float>}`
**Semantics:** Emitted once per subprocess when a codex fix cycle's quality gate
(or the `detect-gates` / `gate-timeout <name>` lookup that plans it, named by
`gate`) outlives its ceiling. It is a signal only: the runner keeps waiting and
honors the real exit code, and nothing is killed, parked or reset because of
elapsed time. A gate that never exits holds the review until the operator acts;
the recovery is to stop the codex job and its gate first (the detached
`cw codex run` job is its own session leader, so `kill -- -<job pid>` stops the
job and the gate child together, and `cw spawn close` alone does not stop a
codex job), then run `cw spawn close <session> --requeue`. See it with `cw event
tail --type codex_fix.gate_slow`. `ceiling_s` is the gate's `gate-timeout`
`foreground_ceiling_s`, which `prep_pr_state.py` clamps to 600 s, so a gate
configured above 600 s signals at 600 s (advisory only); a slow helper signals
at 60 s. Fleet-level audit record, not a page.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "session_id": "3f9a1c",
  "cycle": 1,
  "gate": "pytest",
  "elapsed_s": 601.25,
  "ceiling_s": 600
}
```

### `sessions.auto_pruned`

**Emitter:** `auto_prune_sessions` (`cw.session_auto_prune`), called by the
`cw dev-queue serve` loop after each tick.
**Payload:**
```json
{
  "archived_count": "<int>",
  "deleted_count": 0,
  "kept_count": "<int>",
  "cutoff": "2026-05-02T12:00:00+00:00",
  "age_days": 30,
  "max_per_run": 500,
  "capped": false,
  "bytes_before": "<int>",
  "bytes_after": "<int>",
  "archive_path": "<str | null>"
}
```
**Semantics:** GitHub #2965. One automatic prune run archived (or deleted)
at least one terminal session out of `sessions.json`. `cutoff` is an ISO-8601
string: sessions completed (or started) before it were eligible. `capped` is
`true` when `max_per_run` left eligible sessions for a later run.
`bytes_before`/`bytes_after` are the `sessions.json` sizes around the run. A
run that prunes nothing, and a failed run, emit no event (the sidecar and
`cw doctor`'s `sessions-auto-prune` check carry those). Fleet-level:
`correlation_id` is null. Not in `_DEFAULT_OPERATOR_EVENT_TYPES`: an audit
record, not a page.

### `dispatch.usage_limit_armed`

**Emitter:** `record_usage_limit_armed` in `cw.dispatch_state`, the one
arming audit shared by `run_dispatch_loop` in `cw.dispatch.loop` (via
`_arm_usage_limit_windows`) and `reconcile`'s mid-turn usage-limit sweep in
`cw.reconcile.usage_limit_mid_turn` (#2324)
**Payload:**
```json
{
  "client": "<str>",
  "until": "<iso8601>",
  "source": "parsed_reset | flat_backoff"
}
```
**Semantics:** Fires once per client whose usage-limit back-off window is
opened, on the tick that opens it — the set-side counterpart to
`dispatch.usage_limit_cleared` below, which only ever fired on the way out.
Per client, not per fleet: since #1409 the back-off window is keyed by client
name, so a limit one client hit no longer parks the rest. A tick that arms
three clients emits three events.

`until` is the deadline that was persisted for that client. `source` says
where it came from: `parsed_reset` when the usage-limit message named a reset
time that parsed (and survived the 7-day clamp), `flat_backoff` when it did
not and the window fell back to `usage_limit_backoff_seconds`. The phantom
sweep's transcript-derived detection (`ReconcileReport.usage_limited`, a
roster-absent session) names no client at all, so the dispatch loop arms every
known client with no open window with `source: "flat_backoff"` for it. A
client whose window is still open is left alone: re-arming it would overwrite
a live parsed deadline with the flat one (#2276).

Startup recovery of a persisted window whose armed event is missing also uses
`source: "flat_backoff"`: the sidecar stores the deadline, but not the parser
provenance.

**Order decision (#2276, recorded once here; the docstrings point at this
section).** The two arming paths deliberately differ. On the dispatch-loop
path (`_arm_usage_limit_windows`) the window is PERSISTED first, read back to
verify, and only then is this event recorded: an armed event must never claim
a window the write lost. The save swallows `OSError`, so the read-back is the
only check. A failed save records no event and logs a warning, but the window
stays in the returned map and the loop still backs off in memory for this
process. Reconcile's mid-turn path (`cw.reconcile.usage_limit_mid_turn`) is
the reverse, audit FIRST then persist, by design: its resume path skips
re-arming once the window lands (`_lockout_covers`), so the audit must
precede the write to stay idempotent. The residual cost of the dispatch-loop
order: an event-write failure after a successful persist leaves a durable
window with no audit line. The loop errors out rather than continuing. On
restart, before the first normal tick, the loop compares active sidecar
windows with the retained armed events and records a recovery event for each
missing audit line; if recovery cannot be recorded, normal dispatch does not
resume. Because the original failing event write raises before
`save_usage_limit_armed_at` runs, the fleet-level marker may remain stale or
null; recovery repairs the audit line without changing that marker. The
mid-turn sweep (#2324)
is different: it detects a roster-present worker whose transcript tail is the
limit message, arms only that session's client, and parses the message's reset
time, so it can report either `source` — see `"usage_limited_mid_turn"` under
`session.needs_attention` below. It arms only when the persisted window does
not already reach its `until`, so resuming an interrupted act does not
re-emit this event.

Operator-relevant: this is how you find out a window is open and how long it
runs, without reading the dispatch log. Only an operator clear lifts a window
early (`cw dev-queue usage-limit clear`, #3547, recorded as
`dispatch.usage_limit_cleared` with `trigger: "operator"`);
`_merge_persisted_usage_limited_until` never shortens one, so a
`parsed_reset` far in the future is the line to check when dispatch looks
idle. `--once` mode never arms a window and so never emits this.

**Codex variant (#4171).** A codex turn that fails with "You've hit your usage
limit" arms the host-wide codex hold (`codex_usage_limited_until` in
`dispatch_state.json`) through `arm_codex_usage_limit` in
`cw.codex_limit_window`, called by the detached codex job before its stage
completes. Its payload has no `client` key, since codex auth is per host:
```json
{
  "backend": "codex",
  "ticket_id": "<ticket whose turn hit the limit>",
  "until": "<iso8601>",
  "source": "parsed_reset | flat_backoff"
}
```
`parsed_reset` means the message named a reset time ("try again at 3:05 PM",
read in the host's local zone, or "try again at Dec 15th, 2026 3:05 PM"),
plus one minute; `flat_backoff` means it did not ("try again later") and the
hold runs `usage_limit_backoff_seconds`. The hold is persisted first and the
event follows, only when the write changed the hold: a re-arm inside a later
live hold, or a failed write, emits nothing. A lapse of the codex hold emits
no event.

### `dispatch.usage_limit_cleared`

**Emitters:** two.
- The lapse: `run_dispatch_loop` in `cw.dispatch.loop` (via
  `_handle_usage_limit_window_transition`/`_emit_usage_limit_cleared`). Its
  payload carries no `trigger` key; an absent `trigger` means a lapse.
- The operator clear (#3547): `cw dev-queue usage-limit clear`, via
  `apply_usage_limit_clear` in `cw.usage_limit_window`, with
  `trigger: "operator"`.
- The operator codex clear (#4171): `cw dev-queue usage-limit clear-codex`,
  via `record_codex_usage_limit_cleared` in `cw.codex_limit_window`, with
  `trigger: "operator"` and `backend: "codex"`.

**Payload (lapse):**
```json
{
  "clients_affected": ["<str>", "..."],
  "sessions_affected": 3,
  "detected_at": "<iso8601 | null>",
  "cleared_at": "<iso8601>"
}
```
**Payload (operator clear):** the same four keys plus additive ones.
```json
{
  "clients_affected": ["<client>"],
  "sessions_affected": 0,
  "detected_at": "<iso8601 | null>",
  "cleared_at": "<iso8601>",
  "trigger": "operator",
  "cleared_by": "<github login, or empty>",
  "old_until": "<iso8601 | null>",
  "rows_released": ["<ticket_id>", "..."],
  "forced": false,
  "probe": "available | skipped"
}
```
The operator variant is per client and fleet-agnostic: `clients_affected` is
the one cleared client and `sessions_affected` is always `0` (no
`session.timed_out` cohort scan runs). `detected_at` is
`load_usage_limit_armed_at()` (the fleet-level arm time) or `null`; the clear
never writes that marker. `old_until` is the removed deadline, `null` when
only a clear mark was recorded. `rows_released` lists the PENDING rows whose
`next_eligible_at` wait was released. `forced` is `--force`; `probe` is
`skipped` when forced. State changes happen first: the window and clear mark
are written, then qualifying rows are released, and only then is the event
recorded outside both locks. `rows_released` records only the rows actually
released; a row that no longer qualifies under the lock is left alone. If the
audit write fails, the cleared window and rows remain cleared, the command
prints that result and exits non-zero, and a re-run is safe and idempotent. A
row-release failure is likewise reported after the audit event is recorded,
with `rows_released` containing only rows released before the failure; a
re-run can release the remainder.

**Payload (operator codex clear, #4171):** every operator key, plus
`backend`.
```json
{
  "backend": "codex",
  "trigger": "operator",
  "clients_affected": [],
  "sessions_affected": 0,
  "detected_at": null,
  "cleared_at": "<iso8601>",
  "cleared_by": "",
  "old_until": "<iso8601>",
  "rows_released": [],
  "forced": false,
  "probe": "skipped"
}
```
The codex hold is not per client, so `clients_affected` is empty; no codex arm
time is recorded, so `detected_at` is `null`; the command resolves no
operator login, so `cleared_by` is empty; held rows carry no stamp, so
`rows_released` is empty; and no account probe runs. It is recorded only when
a live hold was removed, after the sidecar write; if the event write fails the
hold stays cleared and the command exits non-zero.

**One audit line per lift.** The running loop suppresses its own lapse
emission on the tick where it newly observes an operator clear mark, so an
operator clear of the last open window produces only the operator event.
Edge: the suppression is fleet-level, like the lapse event, so if an operator
clear and the natural lapse of another client's last window land on the same
tick, only the operator event is emitted.
**Semantics (lapse):** Fires exactly once, on the tick that observes the fleet-wide
usage-limit back-off window (`usage_limited_until`) transition from active
to lapsed — never per-client; `clients_affected` carries the full cohort in
a single event. `clients_affected` and `sessions_affected` are computed by
scanning `session.timed_out` events with `cause: "usage_limit_cutoff"`
recorded since `detected_at`. `detected_at` is the persisted arm timestamp,
which is fleet-level: the LATEST arm time across clients, not a per-client
time (#2276; no per-client arm time is recorded). It is the moment the window
was opened, not derived from
`usage_limit_backoff_seconds`); it is `null` when that timestamp failed to
persist or predates this window's arming — the event still fires rather
than being dropped, but the cohort scan degrades to unbounded history in
that case. `cleared_at` is when the loop *noticed* the lapse, which can lag
the window's true expiry instant by up to `tick_interval_seconds` — the loop
is itself only tick-granular.

Two caveats:
- **`--once` mode never emits this event.** A single tick cannot observe a
  two-tick armed→cleared transition, and the detector is not invoked at all
  in `--once` mode.
- **In-process-local detector state.** The armed/cleared tracking lives in
  plain locals inside one `run_dispatch_loop()` call, not a persisted latch
  — this depends on the single-long-running-loop-per-fleet invariant (only
  one dispatch loop process running at a time). A second concurrent loop
  would each independently observe the same transition and double-emit.
  Tracked as a known gap by #1362 (confirmed still OPEN).

### `session.timed_out`

**Emitter:** `cw spawn close` when an operator closes a RUNNING session.
(Historically also the idle watchdog and the stalled wall-clock sweep —
those emitters were removed with the process-kill timeouts, ADR-0014; the
`cause`/`branch_state` variants below appear only in old logs.)
**Payload:**
```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "ticket_id": "<str | null>",
  "claude_session_id": "<str | null>",
  "elapsed_seconds": 1234.5,
  "last_assistant_message_excerpt": ""
}
```
**Semantics:** The session was stopped and its owning RUNNING task reverted
to PENDING for retry. Idle-watchdog emissions add a `cause` key
(`idle_stall_recovered` or `usage_limit_cutoff`); stalled-sweep emissions may
add `branch_state: "absent_no_merged_pr"` when the feature branch is gone
with no merged PR. This is a retry signal, not a park — parks emit
`session.needs_attention` instead.

### `session.stage_timed_out_retried` — historical (ADR-0014)

**Emitter:** none since the process-kill-timeout removal (was the stalled
sweep in `cw.reconcile.stalled`); documented for reading old logs.
**Payload:**
```json
{
  "ticket_id": "<str>",
  "session_id": "<str>",
  "stage": "harden | plan | impl | review | finalize",
  "client": "<str>",
  "elapsed_seconds": 1234.5,
  "attempts": 1
}
```
**Semantics:** Visibility-only companion to a stage-timeout revert (#724):
a stage blew its wall-clock budget and the ticket is being retried at the
same stage. Edge-triggered — fires only on the tick that first proposes the
revert, not on every re-detect (#782). Skipped for merged-PR and gh-blocked
tickets (those are not genuine timeouts). `correlation_id` is the
`ticket_id`.

### `session.reap_authorized`

**Emitter:** `cw doctor --reap` (and the automated reap consumer) in
`cw.doctor`
**Payload:**
```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "ticket_id": "<str | null>",
  "lane": "<str>",
  "authority": "<str>",
  "proposed_action": "<str>",
  "mutations": ["<str>", "..."]
}
```
**Semantics:** ADR-0006 audit companion to `session.reap_proposed`: records
that a proposed reap was explicitly authorized and acted on, so the
propose → authorize → act chain is fully traceable in the inbox. `mutations`
lists the destructive actions actually performed (e.g.
`blocked_task_reverted_to_pending`).

`cw doctor --reap`'s stranded routed-result close (#2524) emits this event
with `proposed_action: "close_routed_result_session"` (the same value as its
`session.reap_proposed`, so the two link), `authority: "operator"` and
`mutations: ["session_status_completed", "daemon_stopped"]`; it never reverts
a queue row.

### `session.spawn_unregistered`

**Emitter:** `cw.spawn` roster-registration poll
**Payload:**
```json
{
  "surface_ref": "<str>",
  "ticket_id": "<str>",
  "reason": "unregistered_worker",
  "poll_timeout_secs": 30.0
}
```
**Semantics:** A spawned `claude --bg` worker never appeared in the daemon
roster within the poll timeout — the spawn is treated as failed (the
dispatch tick reports `spawn_error` and the task re-enters backoff).
`correlation_id` is the `ticket_id`.

### `wave.collision`

**Emitter:** `detect_wave_collisions` in `cw.collision` (run from the
dispatch loop)
**Payload:**
```json
{
  "ticket_ids": ["CW-41", "CW-42"],
  "files": ["src/cw/models.py"],
  "client": "my-client"
}
```
**Semantics:** Two RUNNING tasks for the same client have overlapping
changed-file sets in the current wave — their PRs are likely to conflict.
Emitted once per colliding pair per loop run (deduped in-memory). Purely
advisory: nothing is paused or reverted; the operator can serialize or
reorder the tickets.

### Operator-command events (`lane.*`, `ticket.*`)

CLI commands emit thin audit events; payloads carry the obvious fields:

| Event | Emitted by | Payload |
|---|---|---|
| `lane.created` | `cw lane add` | `{client, lane, max_parallel, priority}` |
| `lane.paused` | `cw lane pause`, or the per-lane circuit breaker after consecutive spawn errors (#875) or, at 3x the threshold, consecutive worktree setup errors (#2696) | `{client, lane, source: "operator" \| "circuit_breaker"}`; circuit-breaker emissions add `consecutive_count` (the tripping counter's value), `last_error` (collapsed, not redacted), `trigger` (`"spawn_errors"` \| `"worktree_errors"`), `trip_streak` (consecutive trips with no spawn success between), `recent_errors` (the last 5 recorded errors, oldest first, redacted and capped) and `auto_resume_at` (ISO-8601 `Z`, whole seconds; null when auto-resume is off) |
| `lane.resumed` | `cw lane resume` (also resets the circuit-breaker counters), or the dispatch loop's auto-resume of a circuit-breaker pause once its cool-down elapsed (#2696) | `{client, lane, source: "operator"}`; an auto-resume emits `{client, lane, source: "auto_resume", trip_streak, paused_since}` (`paused_since` ISO-8601 `Z` or null). An `auto_resume` event means the circuit pause was lifted, not that the lane is dispatching: it can fire while a `paused: true` declared in `clients.yaml` keeps the lane paused, so a consumer must not read it as the lane being live. |
| `lane.config_changed` | `cw lane set` / `cw config lane set` (`lane` = the lane name), `cw config concurrency set\|clear ceiling -c CLIENT` (`lane` = null) (#2697), and `cw guided apply` / `cw guided undo` (one event per changed scope: the lane name, or null for a client key) (#4424) | `{client, lane, changes: {<key>: [<old>, <new>]}}`; only changed keys appear, and null means unset. Recorded after the config file is written; refusals, no-ops and validation failures emit nothing. If the emit itself fails, the command exits non-zero saying the change WAS applied and logs the failure at WARNING. Not in `_DEFAULT_OPERATOR_EVENT_TYPES`: an audit record, not an attention page. |
| `ticket.enqueued` | `cw dev-queue add`; the review-debt auto-enqueue consumer (#3045) | `{ticket_id, client, priority}` (see top of file) |
| `ticket.moved` | `cw dev-queue move` | `{ticket_id, client, from_lane, to_lane}` |
| `ticket.reprioritized` | `cw dev-queue move --priority` | `{ticket_id, client, from_priority, to_priority}` |
| `ticket.approved` | `cw dev-queue approve` | `{ticket_id, client, from_stage, to_stage}`; scope-drift approvals also carry `{old_status, new_status, scope_drift_approved_extra_files, scope_drift_approved_head, approved_at, actor}` and `scope_grant` (the durable grant recorded on the row, #3772: `{client, ticket_id, row_created_at, repo, pr_number, head, policy, plan_fingerprint, paths, actor, recorded_at}`; `repo` is null when the origin slug was unresolved, and such a grant is never reused), plus `dropped_review_feedback_sha` only when stored review feedback was pinned to a head the approval moved past (#3637). A MUST_FIX override (`--override-must-fix`, recorded before the row is saved) carries `{ticket_id, client, from_stage, to_stage, actor, reason, reviewed_sha, finding_ids, review_approver_kind, review_approval_before, review_approval_after}` with `correlation_id=ticket_id`: the override also stamps an `operator` review approval bound to `reviewed_sha` (#2779). On a clean-mode client whose convergence ledger the override converges past a dirty Claude confirm round (#2834), the payload adds `ledger_override: {round, prior_status, prior_stop_reason, identities}` (`identities` are the overridden findings' audit keys) and one `review.finding_settled` per identity follows. Both are recorded before the row and ledger saves, so `ledger_override` records an attempt, not proof that the ledger converged: the ledger's `confirm_overrides` list is the record of fact. The review-less lane release (a plain `approve` of a finalize Step 4.0 park on a lane with no review stage, #2779; recorded before the row is saved, and the CLI adds no second event) carries `{ticket_id, client, from_stage, to_stage, actor, reason: "review_less_lane_release", reviewed_sha, review_approver_kind, review_approval_before, review_approval_after}` with `correlation_id=ticket_id`; `reviewed_sha` is the worktree HEAD at approve time and `actor` is `""` when the operator login is unresolved. |
| `ticket.resolution_recorded` | `cw dev-queue resolve` (#2702; recorded before the row is saved; not recorded for a pure duplicate) | `{ticket_id, client, round, actor, duplicate, approved, operator_initiated, plan_approved_fingerprint, plan_reviewed, text_sha256, text_bytes}` with `correlation_id=ticket_id`; the decisions text itself is never in the payload |
| `ticket.constraint_recorded` | `cw review constrain` (#2964; recorded before the row is saved; not recorded for a pure duplicate) and `cw dev-queue record-plan-decisions` (#2984; run by the plan stage, actor is the fixed label `plan` with `actor_resolved` true) | `{ticket_id, client, round, actor, actor_resolved, kind, text_sha256, text_bytes, total_bytes, row_status}` with `correlation_id=ticket_id`; `kind` is `operator` (from `cw review constrain`), `adopted_assumption`, `non_goal` or `plan_decision`; the constraint text itself is never in the payload |
| `ticket.snapshot_recorded` | `cw ticket snapshot` (RFC 0019 T1, #3711) and the codex PLAN driver's GitHub snapshot write; recorded after the store write and before the row is saved, under `dev_queue_lock` | `{ticket_id, client, snapshot_digest, previous_digest, refresh, comments, row_updated}` with `correlation_id=ticket_id`; `previous_digest` is null on a first write or with no row, `row_updated` is false when no row matches; the ticket text is never in the payload |
| `ticket.snapshot_render_failed` | dispatch spawn, when `.cw/context.json` cannot be rendered from the snapshot store (RFC 0019 T1, #3711) | `{ticket_id, client, snapshot_digest, cause}` with `correlation_id=ticket_id`; `cause` is one of `missing`, `mismatch`, `invalid`, `too_new`, `render_error`; never ticket text. Not in the default operator forward-set: the spawn proceeds without the file and the row is not parked |
| `ticket.snapshot_author_conflict` | `cw ticket snapshot --from-json -` (RFC 0019 T2, #3712), when recording a snapshot newly flags a comment as `author_conflict`: the same comment id reported with a contradicting `author_id` (against the row's previous snapshot or elsewhere in the same document); recorded after the store write, once the lock is released, best-effort | `{ticket_id, client, snapshot_digest, comments}` with `correlation_id=ticket_id`; `comments` is the count of newly flagged comments, never a comment id or text. Emitted only from the stdin (non-GitHub) path, never on carry-forward of an earlier flag. A flagged comment binds nothing in the trust evaluator. In the default operator forward-set |
| `ticket.snapshot_degraded` | a review pass (RFC 0019 T2, #3712; codex FINALIZE entry too before #4604), or a one-session codex review round off GitHub that recorded no fresh ticket (#4603: `refresh_failed` with `turn_failed`, or `read_untrusted` with `missing` when nothing is stored), or the recording of a submission a session left behind (#4599), when the snapshot refresh failed or the stored snapshot could not be read; exactly one event per degraded stage call | `{ticket_id, client, kind, reason, snapshot_digest, stage}` with `correlation_id=ticket_id`; `kind` is `refresh_failed`, `read_untrusted` or `submission`; `reason` for `refresh_failed` is one of `gh_failed`, `cap`, `no_binding`, `refused`, `turn_failed`, `courier_unreachable` (`no_binding`: no courier, or an unsupported tracker; `courier_unreachable`: no codex realization, the server is declared but disabled, an unreadable config layer, unwritable scratch, or codex unavailable (a server absent from every codex config layer is treated as a plugin app and a turn launches, so it does not report this reason by itself); `turn_failed`: failed, timed-out or unparseable turn; `refused`: refused document or plan, or a store error); for `read_untrusted` it is one of `missing`, `mismatch`, `invalid`, `too_new` (`missing` with `snapshot_digest: null` means the row has no digest); for `submission`, a ticket document a session left in its worktree because cw's state could not take the record (#4599), it is `invalid` (not a readable submission; set aside) or `record_failed` (kept for a later try), and `snapshot_digest` is the row's digest; `snapshot_digest` is the digest of the snapshot the stage ran on, or null; never ticket text. A read failure after a failed refresh is reported as `read_untrusted`. The stage continues on the last snapshot and is not parked. Not in the default operator forward-set (per-pass noise) |
| `ticket.claimed_comment_unmarked` | a session reported posting a comment that carries no agent marker (#4598); found when the snapshot is recorded, or when a reported id is looked up | `{client, ticket_id, comment_id, session_id}` with `correlation_id=ticket_id`; `session_id` is the session that reported the id. Once per comment on a ticket; never comment text. The comment already grants nothing. Not in the default operator forward-set |
| `plan.ledger_recorded` | Plan ledger writers on both lanes after commit, best effort, outside the queue lock. Excluded from default operator forwarding. | `{ticket_id, client, action}` with action `review`, `revision` or `decision_park`. A review adds `binding`, `rule_bar_active`, `decision_park` (a new park) and `must_fix`, a list of newly recorded MUST_FIX findings with only `rule_id` (null if absent or `other` if malformed), `kind`, `effective_severity` and `outside_delta`. A standalone Codex park carries `decision_park: true`. Event failure leaves the ledger committed. |
| `plan.approval_revoked` | `cw dev-queue revoke-plan-approval` | `{ticket_id, client, previous_fingerprint, revoked_at, initiating_service, resolutions_source, reason}` |
| `plan.approval_body_drift_warned` | `cw dev-queue approve` (advisory-only; never blocks or mutates the approval) | `{ticket_id, client, persisted_body_sha, live_body_sha, plan_approved_fingerprint, actor}`. Both shas come from `cw.plan_fingerprint.compute_body_sha`, which strips trailing whitespace before hashing, so a trailing-newline difference never warns (#2761). |
| `ticket.approval_failed` | scope-drift approval compensation | `{ticket_id, client, approval_event, approval_payload, error, rolled_back, recovery_required}` |
| `ticket.requeued` | `cw dev-queue requeue`, `cw dev-queue drain --held` (RFC 0011 A4, #1161), and dispatch's automatic FINALIZE→IMPL regress path (#770) | `{ticket_id, client, from_stage, to_stage, reason, regressed}`; `cw dev-queue requeue --reset-attempts` adds `attempts_reset: true` and `prior_unproductive_attempts` (the counter before it was zeroed, #2695), present only when the flag was passed. `cw dev-queue recover-red-pr` (#2945) records `reason: "cli_recover_red_pr"` with `regressed: true` plus `pr_url`, `head_sha`, `failing_checks`, `was_armed` and `disarmed` (true once the read-back verified auto-merge off). `cw dev-queue recover-plan-scope-drift` (#4042) records `reason: "cli_recover_plan_scope_drift"`, one event per transition, with the keys listed under "Plan scope drift recovery payload" below. Dispatch's same-stage retries (`from_stage` equals `to_stage`) carry `{ticket_id, client, from_stage, to_stage, reason, blocker_reason, session_id, unproductive_attempts}`: `reason: "provider_overload_retry"` (#1948, always charged) and `reason: "codex_usage_limit_retry"` (#4171, uncharged while the host-wide codex hold is live, charged with a WARNING when it is not) |
| `ticket.unblocked` | `cw dev-queue unblock` | `{ticket_id, client}` |
| `ticket.held` | `cw dev-queue hold` (`cw.dev_queue.hold.record_hold_event`, #2321), written after the queue write and before watch registration, for every mutating outcome (an `unchanged` repeat records none); also the claim-time merge-prerequisite gate (`cw.dispatch.claim.merge_prerequisite`, #3791), written after the park's queue write with `outcome: "held"`, `pr_repo: null`, `via_ticket: null` and the entry's verified slug as `repo` | `{ticket_id, client, pr_number, repo, outcome: "held" \| "updated", previous_pr, previous_disposition, previous_blocked_reason, converted_from_worker_park, cleared_session_id, pr_repo, previous_pr_repo, via_ticket}`. Since #3634: `pr_repo` is `null` for a same-repo reference and the `owner/repo` slug (gh's canonical case) for a cross-repo one; `previous_pr_repo` applies the same rule to the prior hold and is `null` when there was none (then `previous_pr` is `null` too) or it was same-repo; `via_ticket` is `null` unless the hold was made with `--until-ticket-merged`, when it is the dependency ticket's id. `pr_number` and `previous_pr` stay ints. The durable audit record of a hold: a same-status (`BLOCKED_ON_USER` to `BLOCKED_ON_USER`) overwrite emits no `task.transition`, so `previous_disposition`/`previous_blocked_reason` (set only when the row was already `BLOCKED_ON_USER`) live only here. Unlike the older `ticket.*` family it carries `correlation_id=ticket_id`. Not in the default operator-forward set. |

See the "Known legacy gap" note under `task.deleted`: the `ticket.*` family
carries `correlation_id=None` — read `payload["ticket_id"]` to correlate.

#### Plan scope drift recovery payload (#4042)

`ticket.requeued` with `reason: "cli_recover_plan_scope_drift"` is built from the
transition receipt saved on the row, and unlike the rest of the family carries
`correlation_id=ticket_id`. A replay of the command searches the inbox for
`transition_id` first, so a crash on either side of the write yields one event.
A failed event write leaves the transition applied (`event_recorded: false` in
the command output); the next replay records it. Recording a blocker
(`cw dev-queue prerequisite --expected-park`) records no event.

Every transition carries:

- `ticket_id`, `client`, `from_stage`, `to_stage`.
- `regressed`: `true` for `replan`, `false` for `retry-original-plan`.
- `action`: `"replan"` or `"retry-original-plan"`.
- `transition_id`: the receipt id.
- `head_sha`, `pr_url`: the adopted head and PR the transition is bound to.
- `park_token`: the recovery token the command named.
- `actor`: the caller's operator login, `""` when unresolved. It is a routing
  audit, never a signature.
- `applied_at`.
- `granted_files`: always `[]`.

`replan` adds `archive_state` (the receipt state, `"pending"` while the archive
is incomplete, else `"settled"`) and `archived` (the archived `.cw/` names).
`retry-original-plan` adds `base_branch`, `bound_base_oid` (the base tip when the
blocker was recorded), `proof_base_oid` (the base tip the proof measured),
`blocker_repo`, `blocker_pr` and `merge_commit`.

### `focus.set`

**Emitter:** `focus_set` (`cw focus set`) in `cw.cli.focus`
**Payload:**
```json
{
  "session_id": "<str>",
  "client": "<str>",
  "lane": "<str | null>"
}
```
**Semantics:** GitHub #1644. Audit trail for `cw focus set <client>[/<lane>]`,
which points a Claude Code session at a client (and optionally a lane) for
`cw statusline render` to read. `session_id` is the resolved
`--session`/`$CLAUDE_CODE_SESSION_ID` value; `client`/`lane` are the
already-validated CLI values, never a re-read of the focus store the command
just wrote. `lane` is `null` when the operator targets a bare client with no
lane suffix. No `correlation_id` is passed (defaults to `null`) — focus is a
session-scoped operator pointer, not a ticket-scoped event. Not in
`_DEFAULT_OPERATOR_EVENT_TYPES`: a low-volume operator-command audit record,
not an attention signal.

### `focus.cleared`

**Emitter:** `focus_clear` (`cw focus clear`) in `cw.cli.focus`
**Payload:**
```json
{
  "session_id": "<str>",
  "client": "<str | null>",
  "lane": "<str | null>"
}
```
**Semantics:** GitHub #1644. Audit trail for `cw focus clear`, which drops a
session's focus entry. `client`/`lane` report what was cleared (captured via
`get_focus` before the delete) — both are `null` when the session had no
focus entry to begin with; the command is idempotent but still emits
unconditionally, mirroring `lane pause`/`resume`'s no-prior-state-check
convention. No `correlation_id` (same rationale as `focus.set`). Not in
`_DEFAULT_OPERATOR_EVENT_TYPES`.

### `session.phantom_reverted`

**Emitter:** `reconcile` in `cw.reconcile` (phantom sweep)
**Payload:**
```json
{
  "session_id": "<str>",
  "ticket_id": "<str>",
  "client": "<str>",
  "worktree_dirty": false,
  "worktree_dirty_reason": "<str | null>",
  "worktree_path": "<str | null>",
  "queue_status": "pending",
  "provider_overload_detected": false
}
```
**Semantics:** Emitted for each DAEMON-origin session that is reaped as a
phantom (present in state but no longer backed by a live multiplexer surface)
and whose owning ticket is reverted to PENDING (clean worktree) or routed to
BLOCKED_ON_USER (dirty worktree, to preserve work for operator inspection).
`worktree_dirty` is `true` when `worktree_has_unsaved_work` reports uncommitted
changes in the session's worktree. `worktree_dirty_reason` names which predicate
fired and the count (`unsaved_work_reason` in `cw.worktree`, e.g. `"2 uncommitted
path(s)"`) — non-null iff `worktree_dirty` is `true`; `null` for a clean
worktree (#2118). `worktree_path` is the absolute path to the
worktree set on the session at time of reap (populated from `session.worktree_path`,
which is always set for DAEMON sessions; `session.branch` is always `null` for
DAEMON sessions and is NOT used for path resolution). `queue_status` is
`"pending"` when the ticket was re-queued for retry or `"blocked_on_user"` when
it was parked for operator inspection due to a dirty worktree. `provider_overload_detected`
is `true` when the session's transcript carries the provider-overload (API 529)
signature (#1923) — diagnostics-only, it carries no routing weight and never
overrides `reap_policy` or the ticket's `queue_status`. `correlation_id`
is the `ticket_id`.

### `session.needs_attention`

**Fix-dispatch merge-conflict park.** `cw.reconcile.fix_dispatch` emits it when merging `origin/<base>` into the fix branch would conflict. `paused_status` is `fix_dispatch_merge_conflict`, with `breadcrumbs` carrying the conflict text and the release order (merge, commit, push, `cw dev-queue requeue`). It pages on the escalation timer like `fix_dispatch_ref_unresolved`, and a `stage.errored` with `error_kind: fix_dispatch_failed` is emitted alongside it.

**Permission-wait page (#3957).** `cw.reconcile.permission_wait` emits it when a
live DAEMON worker's roster entry reads `status: waiting` with `waitingFor:
permission prompt`. `paused_status` is `permission_prompt_blocked`; the
`correlation_id` is the ticket, or the session id when there is none. Extra
keys: `renotify_marker` (`<tick time>|<session id>`, so sessions sharing a ticket
or lane each page) and, when a queue row joins the session, `stage`. `breadcrumbs` carries the redacted request (`needs` from the job
state, or `unreported request`), a statement that nothing was approved, and
the `claude attach` and `cw spawn close` commands. It pages once per distinct
request and is signal-only: it never approves, stops, parks or times out.

**Emitter:** `revert_timed_out_tasks`, `revert_completed_silent_tasks`, the
liveness sweep's distress check (`record_session_liveness_changes`), and the
Stop hook's abandoned-exit park (`_route_stopped_without_sentinel`, invoked
from `cw signal-stop`, #2135), the local dead-process harvest's
stage-mismatch refusal (`_act_on_local_harvest_candidates`, #2490) and the
idle, stalled and phantom sweeps' stage-mismatch refusals (via
`emit_stage_refusal_pages` in `cw.reconcile._shared`, #2513) in
`cw.reconcile`; `apply_staged_decision`,
`dispatch_tick` (via `_record_client_freshness_block`), and the dispatch
loop's per-tick staleness watchdog (via `_notify_stale_clients_with_pending`)
in `cw.dispatch`; and `spawn_create_impl` in `cw.spawn` plus the dispatch
claim path's `_handle_post_launch_failure` in `cw.dispatch.claim.spawn`, both
through `cw.spawn.emit_spawn_post_launch_attention` (#2502).
`_spawn_fire_and_forget` in `cw.executor.core` also emits it, through
`cw.spawn.emit_spawn_post_launch_attention` (#2592). The reconcile mid-turn
usage-limit sweep emits it from `_record_needs_attention` (#2324) and, for an
act whose stop stays pending past its bound, from `_escalate_if_stalled`
(#3397), both in `cw.reconcile.usage_limit_mid_turn`. (The former
idle-watchdog / salvage / salvage-skip emitters were removed with the
process-kill timeouts, ADR-0014.) The liveness sweep's
distress check is skipped entirely for a row parked with
`stopped_without_sentinel` — see that value's bullet below.
**Payload:**
```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "ticket_id": "<str | null>",
  "claude_session_id": "<str | null>",
  "paused_status": "<str>",
  "breadcrumbs": "<str>",
  "crashed": false,
  "lane": "<str | null>"
}
```
`lane` is the ninth of the canonical nine fields. It is stamped by the
task-scoped emitters (the phantom sweep's park, the dispatch claim path, the
Stop hook's abandoned-exit park) and is what `cw event tail --lane` filters
on — `_event_matches` drops any event whose `payload["lane"]` is not in the
requested lane names. It is **absent** from the liveness sweep's distress
payload and from the client-scoped `dispatch_loop_stale` payload, both of
which carry their own extra fields instead.

**Semantics:** Emitted when a session requires operator intervention (the
orchestrator session, per ADR-0020 — a human only for a product/scope fork) —
the dispatch loop cannot automatically retry or complete it. `paused_status` is an
open enum; consumers MUST tolerate unknown values. Known values:

- `"binding_unreachable"`, `"binding_unbound"`, `"binding_tool_missing"` —
  the tick-side binding reachability preflight (#2442, #3055, RFC 0019 H2b
  #3744) refused to claim a PENDING PLAN/IMPL row whose harness
  verifiably cannot reach the client's tickets binding for a stage that needs
  it (opt-in: `bindings.tickets.preflight.enabled`). `binding_unreachable`:
  the plugin or MCP server is absent or disabled; `binding_unbound`: a codex
  PLAN row on a non-GitHub tracker whose `servers.codex` is unset
  or not a valid name; `binding_tool_missing`: the server is enabled but its
  codex `enabled_tools` allowlist excludes a declared
  `bindings.tickets.mcp.codex.tools` name. No session ran: `breadcrumbs` is
  empty. Extra keys beside the canonical nine, in this order: for a
  claude-native row `branch`, `file_inspected` (the branch's settings path),
  `expected_plugin`, `backend` (`"claude-native"`) and `details`
  (`branch=<b>; file_inspected=<f>; expected_plugin=<p>`); for an opencode or
  codex row `branch`, `file_inspected` (the user-layer config path, or
  `clients.yaml tracker_mcp_gate.servers` for `binding_unbound`), `backend`,
  `expected_server` and `details`
  (`branch=<b>; file_inspected=<f>; backend=<backend>; expected_server=<s>`,
  plus `; missing_tools=<a,b>` for `binding_tool_missing`), with no
  `expected_plugin`; then, last, `need` (`"tickets"`, the role the stage
  needs; additive, #3744). All values are strings. The row is BLOCKED_ON_USER
  with `blocked_reason: tracker_mcp_unavailable_pre_dispatch`; `cw doctor
  --reap` never reverts it. Release: fix the config, then
  `cw dev-queue requeue`.
- `"tracker_mcp_gate"` — the legacy name of the park above, written before
  #3744 (same extra keys, no `need`). No longer emitted; readers map it to
  `binding_unreachable` through `cw.stage_preflight.canonical_reason` until
  the alias-removal release.
- "review_capability_unmet" — dispatch refused to claim a PENDING REVIEW row
  whose lane runner does not declare every runtime capability the client
  `review.engine.requires_runtime_capabilities` names (#3790). No session ran:
  `breadcrumbs` is empty. Extra keys beside the canonical nine: `backend`,
  `required_capabilities`, `declared_capabilities`, `missing_capabilities`,
  `compatible_lanes` and `details`, which names the missing slugs, the lane, the
  config fix, and the release `cw dev-queue requeue`; to re-lane it names pausing the
  incompatible lane, `requeue`, `move --to`, then resuming the lane (`move` needs
  PENDING, and a tick may re-park an unpaused lane's row).
- `"worktree_setup_failed"` — a client `worktree_setup` command failed or could
  not run before the worker spawned (#4445). No session ran. Unlike the other
  pre-dispatch parks, `breadcrumbs` is set: the command's index and first
  argument, its exit code (or the OS error) and the log path, never the
  command's output. No extra keys. The row is BLOCKED_ON_USER with no
  `blocked_reason`; `cw doctor --reap` never reverts it. Release: fix the
  command or environment, then `cw dev-queue requeue`.
- `"plan_copy_write_failed"` — `.cw/plan.md` is readable but cw could not write
  its own copy, so the row was not advanced past PLAN (#4600). Only the canonical
  nine fields: `session_id` is the session that finished PLAN, or empty when the
  claim path parked the row, and `breadcrumbs` names the path, the error, the
  stage and the retry command. The row is BLOCKED_ON_USER at PLAN, uncharged,
  with `blocked_reason` `plan_copy_write_failed: <path and error>`;
  `cw doctor --reap` never reverts it. Release: fix the cw state directory, then
  `cw dev-queue requeue`.
- `"plan_missing"` — when the claim path stamps it, an IMPL row's `.cw/plan.md`
  was gone and cw's copy failed a check (#4600). No session ran. `breadcrumbs`
  names the check and the `requeue --stage plan --regress` command.
- `"stage_stop_held"` — an operator stop (`impl_gate` / `review_gate`, #4420)
  held a row that finished PLAN or IMPL. Only the canonical nine fields:
  `session_id` is the session that finished the stage, and `breadcrumbs` names
  the key, its source, the lane and the release. It pages at once and is never
  buffered into the digest. The row is BLOCKED_ON_USER at the stage it finished.
  Released only by a per-ticket approval: `cw dev-queue approve <T> -c <C>`, or
  an operator's `cw dev-queue requeue <T> -c <C> --stage <next stage>` run
  outside a dispatch worker (#4423). Either is the human's (ADR-0020);
  `cw dev-queue drain --held` never releases it.
- `"stage_stop_unenforceable"` — dispatch refused to claim a PENDING row because
  a stop on its lane names a stage the pipeline lacks or starts with (#4420). No
  session ran. `breadcrumbs` is the row's `blocked_reason`: the key, the problem
  and the release. Extra keys beside the canonical nine: `stop_key`,
  `stop_stage` and `problem` (`"absent"` or `"first"`). Release: fix the config,
  then `cw dev-queue requeue`.
- `"review_approval_gate"` — dispatch refused to claim a PENDING FINALIZE row
  whose tier is `large` on the row because its review approval is missing,
  stale or unreadable for the branch head (#2773; the predicate finalize
  Step 4.0 applies, `cw review check-approval`). No session ran: `breadcrumbs`
  is empty. Extra keys beside the canonical nine: `branch`, `approval_token`
  (`missing`, `stale` or `unreadable`) and `details`, which names the token and
  the one release, `cw dev-queue requeue <T> -c <C> --stage review`. The row is
  BLOCKED_ON_USER with `blocked_reason: review_approval_missing_pre_dispatch`.
- Plan scope drift recovery (#4042), on adopted rows only. The payload keeps
  the canonical nine fields and `breadcrumbs` says what to do next.
  - `"approval_gate"` — a row holding a returned plan parked for its signature.
    `breadcrumbs` is `returned plan reviewed (<fp12>); awaiting signature: cw
    dev-queue approve <T> -c <C>`; or `no current reviewed .cw/plan.md; nothing
    to sign yet: ... re-runs plan review`; or `returned plan lists no files;
    nothing to sign: ... re-runs planning`. When a codex PLAN session did not
    post the plan, `; plan is not on the ticket: <draft path>` follows (#4601).
  - `"plan_signature_hold"` — something tried to move an unsigned returned plan
    past PLAN at claim time; the release is `cw dev-queue requeue`.
  - `"backend_unsupported"`, `"stage_unavailable"` — the claim gate found a lane
    that cannot run the stage the recovery needs.
  - `"scope_archive_incomplete"` — a replan's artifact archive could not be
    finished at claim time.
  - `"scope_retry_stale"` — an open retry was invalidated by an observed
    divergence at claim or at the worker boundary, and its drift park restored.
    `breadcrumbs` starts `<reason>: retry proof no longer holds; re-read cw
    dev-queue show`.
  - `"scope_retry_unverified"` — an open retry could not be re-verified for 15
    minutes or more; nothing is written, and one streak pages once.
    `breadcrumbs` names the first unverified time, the reason and the
    `cw dev-queue cancel` exit.
- `"changelog_repair_unarmed"` — the `repair_changelog_conflict` review
  recipe (#2771) force-pushed a repaired head but did NOT arm auto-merge,
  because the rewritten head failed the review-approval (finalize Step 4.0) or
  clean-mode tip (Step 4.0b) fence, which a history rewrite fails by
  construction. Not a failure: the repair succeeded and `pr.action_taken` was
  recorded. Emitted once per repair (the recipe's latch is saturated). Extra
  keys beside `client`, `ticket_id`, `recipe`, `session_id` and `lane`:
  `review_tip_check` (always `"stale"`, finalize's park token),
  `review_approval_check` (the Step 4.0 token: `not_required`, `recorded`,
  `missing`, `stale`, `unreadable` or `unresolved_tier`), `disposition`
  (`"unarmed_review_fence"`), `expected_sha` (the pre-repair head),
  `new_sha` (the pushed head), `auto_merge_was_armed` (bool, read before the
  push; an armed PR was disarmed first) and `breadcrumbs`, whose release line
  is `cw dev-queue requeue <T> -c <C> --from-completed` (the row is
  `COMPLETED` at FINALIZE, so `--stage review` is refused).
- `"shipped_pr_checks_failed"` — the red-shipped-PR sweep (`cw.shipped_pr_signal`,
  #2945): a `COMPLETED` shipped row's OPEN, auto-merge-armed PR has a failing
  REQUIRED check. Signal-only: the row stays `COMPLETED`. **One event per
  episode.** An episode is the row `COMPLETED`, the PR head SHA unchanged and a
  required check still failing; a changed required-failing set inside an
  episode refreshes the latch silently and does not re-emit.
  `renotify_marker` is an episode id, `<head_sha>@<alerted_at>`, never the
  check-name fingerprint. The event is a pointer: `cw dev-queue recover-red-pr`
  reads the live checks, pinned to the head SHA. An episode ends when the PR
  turns green, when a successful required-checks lookup reports no failing
  required check (so a required failure at the same head after such an end is a
  new episode with a new `renotify_marker`), when the head SHA changes, or when
  the row leaves `COMPLETED`; a failed or unparseable lookup changes nothing.
  Extra keys beside the canonical nine (`session_id`, `session_name`, `client`,
  `ticket_id`, `claude_session_id`, `paused_status`, `breadcrumbs`, `crashed`,
  `lane`): `pr_url`, `failing_checks` (the required check names),
  `head_sha` and `renotify_marker`. `breadcrumbs` is the JSON-quoted,
  redacted, capped (five names, 80 characters each) check-name list.
- `"mechanical_repair_unarmed"` — the `repair_mechanical_conflict` review
  recipe (#2917) force-pushed a repair merge commit but did NOT arm
  auto-merge, because the merged head failed the same fence. A merge keeps
  the reviewed commits as ancestors, so a recorded large-tier approval still
  passes Step 4.0; the usual cause is clean mode, where the merge is a commit
  after the last clean round (Step 4.0b, `commits_after_clean_round`). Same
  extra keys and release line as `"changelog_repair_unarmed"`; it carries no
  `conflicted_paths` (that key is only on the `pr.action_*` events).
- `"repair_job_slow"` — a detached conflict-repair job (#4269) of either
  repair recipe has run longer than its slow age: the sum of the client's
  `repair_timeout_seconds` and `verify_timeout_seconds` for
  `repair_mechanical_conflict`, 600 s for `repair_changelog_conflict`. Also
  sent, at once, for an orphaned job: the job process is gone but the command
  it was running is still alive. Signal only (ADR-0014): nothing is killed,
  and it is sent once per job. `correlation_id` is the `ticket_id`. Extra keys
  beside `client`, `ticket_id`, `recipe`, `session_id` and `lane`: `pid` (the
  job process), `elapsed_seconds`, `orphaned` (bool), `log` (the job's log
  path) and `breadcrumbs`, which give `tail -f <slot>/command.log` and
  `kill -INT <pid>` (orphaned: `kill -TERM -- -<command pgid>`).
- `"session_unresponsive"` — signal-only distress from the liveness sweep
  (ADR-0014): a roster-present DAEMON session crossed the top staleness
  bucket with no sentinel emitted and no pending subagent at the transcript
  tail. Fires once per evidence key (see **Liveness dead-session page**
  below), one push notification per page, and mutates nothing — the session
  keeps running; the orchestrator decides.
  `breadcrumbs` carries stale minutes, stage, and elapsed seconds. For a
  session with no surface, Claude session id, transcript, or local liveness
  handle (#2417), the page carries `staleness_source: "session_age"` and the
  breadcrumb reads `session age <N>m at stage <stage>; elapsed <S>s; no
  surface, no Claude session id, no transcript, no local liveness handle
  (unobservable — never started or unmonitorable); no sentinel; session left
  running` instead of `transcript flat ...`. The worktree-scoped spawn-stamp
  and transcript-tail checks are skipped for it, so only this reason is
  reachable. **Suppressed** (#2135) when the session's ticket task is `BLOCKED_ON_USER`
  with `disposition="stopped_without_sentinel"` and that task's `session_id`
  is this session's — a state only reachable once an operator has armed
  `park_on_abandoned_exit_enabled`. That row already paged via its own
  `session.needs_attention`, so a recurring distress fire is noise. The
  suppression is signal-only and evaluated per tick: bucket latching and
  `session.liveness_changed` are unaffected, every other disposition (and a
  session with no task) still pages, and a requeue re-enables it.
- `"fix_loop_await_deadline_exceeded"` — the same liveness-sweep distress
  path, for the case its sibling above excludes: the session's quietness IS
  explained by an outstanding subagent spawn, but that spawn has been
  unresolved longer than `fix_loop_await_deadline_minutes` (default 30).
  Before #2012 an outstanding spawn suppressed the signal unconditionally and
  forever; the suppression is now age-bounded, and this value is what
  distinguishes "a dispatch that produced no subagent" from a session that
  simply went quiet. Signal-only exactly as `session_unresponsive` is — the
  deadline stops suppressing a signal, it never dispositions anything
  (ADR-0014). `breadcrumbs` carries stale minutes, stage, elapsed seconds, how
  long the spawn has been unresolved, and the deadline it blew.
- `"dangling_tool_use"` — the same liveness-sweep distress path, for the
  case where the session's quietness IS explained by an unresolved,
  non-subagent tool_use at the transcript tail (e.g. `Bash`) with no
  matching `tool_result` — most commonly an interactive permission prompt
  no headless session can answer (#1482). `Agent`/`Task` tool_use is
  explicitly excluded (#1969: `PostToolUse:Agent` fires at launch-return,
  not completion, so a transcript-pairing check would false-fire against a
  still-outstanding subagent spawn — that case is
  `fix_loop_await_deadline_exceeded`'s domain instead). Signal-only exactly
  as its siblings are — nothing is disposed (ADR-0014). `breadcrumbs`
  carries stale minutes, stage, elapsed seconds, the unresolved tool's
  name, and a truncated, secret-redacted command snippet when available.
- `"unconsumed_queue_notification"` — the same liveness-sweep distress path,
  for the case where the transcript's last record is a
  `{"type": "queue-operation", "operation": "enqueue"}` notification that no
  later turn consumed — typically a backgrounded Bash call's completion
  landing on a headless session that nothing will ever resume (#2251:
  `/prep-pr` backgrounded a quality gate and the finalize stage wedged).
  Gated exactly like `dangling_tool_use` (no outstanding subagent spawn) and
  takes priority over it: when this matches, the `dangling_tool_use` scan is
  skipped. Signal-only exactly as its siblings are — nothing is disposed
  (ADR-0014). `breadcrumbs` carries stale minutes, stage, elapsed seconds, and
  the notification text, truncated and secret-redacted.
- `"routed_result_session_stranded"` — reconcile's stranded routed-result
  sweep (#2524, `cw.reconcile.routed_result_sessions`): a live DAEMON session
  whose staged result a #2458 partial route already routed (the ticket's row
  advanced), still in the daemon roster, with no `RUNNING`/
  `BLOCKED_ON_USER`/`AWAITING_OPERATOR_SIGNOFF` row bound to it and a
  transcript in the 30m/45m liveness bucket for the advanced row's stage. The
  payload carries the canonical keys plus `stage` (the advanced row's stage),
  `stale_minutes` and `lane` (the advanced row's lane, `"default"` when the
  ticket has no row); `crashed` is `false`. `breadcrumbs` names the ticket,
  the row's `stage/status` (or "no queue row"), the stale minutes and the
  exact close command, `cw spawn close --confirmed-dead <session-id>` (or
  `cw doctor --reap`). Emitted **once per session**: the paired
  `session.reap_proposed` stamps `reap_proposed_at`, and a session already
  stamped is not paged again; a failed page write leaves it unstamped, so it
  is paged on the next tick. No desktop push notification is fired: an
  operator decision (other in-lock reconcile pages do push), not a lock
  constraint. Signal-only under every `reap_policy` (ADR-0014): it mutates
  nothing but that latch. Since #2715 the shipped release runs just before
  this sweep and closes the subset whose emitted `shipped` result has its own
  OPEN or MERGED PR and a readable, session-bound, old drain stamp, so such a
  session is closed (`session.completed` with `pr_url`) instead of paged.
  The release stamps `reap_reason: routed_result_stranded`, so the
  queue-events poller broadcasts `queue.session_reaped` for it as for the
  doctor close; it fires no push either.
- `"running_row_session_lost"` — reconcile's lost-session sweep (#2715,
  `cw.reconcile.lost_session_rows`) parked a RUNNING row bound to a
  `session_id` that resolves to no Session record (the `sessions.json` write
  failed after launch, see `spawn_post_launch_failed`). The row is now
  BLOCKED_ON_USER with this disposition, keeps its `session_id` and `pr_url`,
  and is not charged an unproductive attempt; a `task.transition` precedes
  this page. Exactly the canonical nine keys: `session_id` is the row's
  dangling id, `session_name` is `""`, `claude_session_id` is `null`, `lane`
  is the row's lane, `crashed` is `false`. `breadcrumbs` says nothing was
  deleted, names the missing id, notes that the leaked-worker sweep stops a
  live worker with no cw session once it is older than the grace window and
  in a cw worktree base, and names the release (verify the worktree holds
  no unsaved work, then `cw dev-queue requeue`). Escalation-eligible (fires
  after 45 minutes) and never auto-requeued. No push notification (parity
  with `routed_result_session_stranded`). At most three rows park per tick;
  when `sessions.json` holds no session and more than three bound rows would
  park, none park and a WARNING is logged.
- `"running_row_no_session"` — the same sweep found a RUNNING row with no
  `session_id` at least `SPAWN_GRACE_SECONDS` (30 s) after its claim (or a
  claim of unknown age). Page only: nothing about the row changes, and it is
  latched once in `advisory_note` as `?no_session` (a fresh claim pages
  again). Canonical nine keys; `session_id` is the synthetic
  `no-session:<client>/<ticket>#<attempts>`, unique per claim episode so
  `--dedup-terminal` keeps each one; `session_name` is `""` and
  `claude_session_id` `null`. `breadcrumbs` gives the attempt, the claim age
  and any live same-ticket sessions, and suggests `cw list` and
  `cw dev-queue tasks`; it names `cw doctor --reap` (class 2) only when no
  same-ticket session is live. A slow worktree phase or an unstamped worker
  can look like this (reconcile adopts the row once the evidence ties,
  #2591), so a rare false page is possible. No push notification.
- `"unowned_running_row"` — reconcile's unowned-running sweep (#3328,
  `cw.reconcile.unowned_running`) parked an unbound RUNNING row (no
  `session_id`) that no worker owns: the row's launch marker proves the
  claiming process gone, the daemon roster is readable and lists no worker
  homed on the worktree, the client configures only claude-native executors,
  and the worktree's `cw-context.json` ties the row to no session (it is
  missing, records no attempt or another attempt, names another ticket or
  client, or names a session absent from `sessions.json`). Under
  `signal_only` (or a lane with no resolvable `reap_policy`) the row is now
  BLOCKED_ON_USER with this disposition, keeps its `pr_url`, keeps
  `session_id` unset, and is not charged an unproductive attempt; a
  `session.reap_proposed` (`park_blocked_on_user`) and then a
  `task.transition` precede this page. Nothing is stopped, reverted or
  deleted. Under `auto` the row is reverted PENDING instead and no page is
  written (the proposal and the transition are the audit); `auto` never
  reverts on an empty roster, since `claude agents --json` cannot be re-read
  under the lock. Exactly the canonical nine keys: `session_id` is the
  synthetic `no-owner:<client>/<ticket>#<attempts>`, `session_name` is `""`,
  `claude_session_id` is `null`, `crashed` is `false`, `lane` is the row's
  lane. `breadcrumbs` names the claiming pid, the worktree and the context
  state, and the release: `cw dev-queue requeue <ticket> -c <client>` (it
  refuses while a recorded live session exists or the daemon roster is
  unreadable) or `cw doctor --reap` (class 5). Never escalated or
  auto-requeued; `cw orchestrate run` does not authorize it. At most three
  rows act per tick, oldest claim first. No push notification.
- `"unowned_running_unconfirmed"` — the same sweep cannot confirm who owns an
  unbound RUNNING row, for one cause: `duplicate` (another RUNNING row for
  the ticket), `bound_elsewhere`, `conflicting_session`, `stale_session`
  (the context's session started before this claim), `naive_datetime` or
  `unreadable_context` (the context exists but cannot be read as a JSON
  object), each paged when the marker proves the claiming process gone, or
  when the row has no marker and its claim is at least `SPAWN_GRACE_SECONDS`
  old; or `non_native` or `roster_unproven`, paged only when the claiming
  process is gone and no context ties. Page only, under both policies: the
  status, `session_id` and lane slot are unchanged, and `cw dev-queue wait`
  keeps polling. After the page lands the row is latched in `advisory_note`
  as `?unowned_unconfirmed: <cause>: <clause>`, a static clause with no
  count; the 20-character prefix fills the `cw dev-queue tasks` REASON cell.
  One page per claim and cause: a changed live count never pages again, a
  different cause does, and an adoption or any transition clears the note.
  The `running_row_no_session` page skips a latched row, so the two never
  alternate. Canonical nine keys; `session_id` is the synthetic
  `unconfirmed:<client>/<ticket>#<attempts>:<cause>`, `session_name` is `""`,
  `claude_session_id` is `null`, `crashed` is `false`. `breadcrumbs` states
  the evidence and, once you confirm no worker runs for the row, the release
  `cw dev-queue cancel <ticket> -c <client>` then
  `cw dev-queue requeue <ticket> -c <client> --from-cancelled`. It
  deliberately names no doctor reap, whose class 2 releases a sessionless
  RUNNING row even while a worker is live. No push notification.
- `"silently_idle"` — *historical (ADR-0014)*: the idle watchdog's park.
  No longer produced; may exist on old rows/logs.
- `"needs_salvage"` — *historical (ADR-0014)*: the git-state salvage LOW
  path's park. No longer produced; may exist on old rows/logs.
- `"dirty_worktree"` — the worktree has unsaved work: uncommitted changes,
  or commits not on the branch's own remote ref (`worktree_has_unsaved_work`
  / `unsaved_work_reason` in `cw.worktree`). Produced by two paths: dispatch's
  pre-spawn stale-worktree guard (`dispatch/claim.py`, a `StaleWorktreeError`
  on a tree it will not remove) and reconcile's phantom-reaped / TIMED_OUT /
  COMPLETED-silent reverts. The owning task is routed to BLOCKED_ON_USER
  instead of being re-dispatched to avoid clobbering in-flight work. `breadcrumbs`
  is `<worktree path>: <reason>` — e.g. `…/dev-2114: 2 uncommitted path(s)` or
  `…: 3 commit(s) not on origin/dev/2114` — from both the dispatch path
  (`dispatch/claim.py`, #2114) and the reconcile phantom-reaped / TIMED_OUT /
  COMPLETED-silent revert paths (#2118).
  The orchestrator reads the reason, then commits and pushes the changes, or
  discards them only after `git -C <worktree> log origin/<branch>..HEAD`,
  `git -C <worktree> status --porcelain --untracked-files=all` and
  `git -C <worktree> diff HEAD` show they are duplicates of landed work or junk,
  then runs `cw dev-queue requeue` on the task. `cw doctor --reap` deliberately leaves
  this park alone (reverting it re-derives the identical park). The
  pre-spawn park does not charge `unproductive_attempts` (no session ran).
  A `breadcrumbs` reason prefixed `dirty check unavailable:` (#2662) names a per-row cause the dirty check could not resolve (`checked-out branch could not be resolved (detached HEAD or not a git worktree)`, or `client '<name>' is not in clients.yaml`) rather than unsaved work; the owning task is parked the same way, and `cw orchestrate watch` does not render `dirty_worktree` breadcrumbs, so read the cause with `cw event tail`.
- `"attempt_cap_blocked"` — the dispatch claim path refused to claim a
  PENDING row whose `unproductive_attempts` reached its attempt ceiling, and
  parked it BLOCKED_ON_USER before any spawn (#786/#1257). Session-less by
  construction: `session_id`/`session_name`/`breadcrumbs` are empty and
  `claude_session_id` is `null`, since no session was started this attempt.
  Carries one extra payload field beyond the canonical nine —
  `attempt_ceiling` (int), the *resolved* ceiling that fired (#1751). Read
  that, not `global_attempt_ceiling`: the row's lane may have overridden it,
  and a lane with `attempt_ceiling: false` never produces this park at all.
  Orchestrator recovery is §7's "Attempt-cap reset" in
  `docs/dispatch-runbook.md`.
- `"spawn_post_launch_failed"` — a worker is live but its record is not
  (#2502): a spawn step failed after the worker launched. Two emitters share
  one shape (`cw.spawn.emit_spawn_post_launch_attention`): `spawn_create_impl`,
  when its transcript lookup, parent lookup or `sessions.json` write fails
  after `daemon.spawn_bg` returned (it then raises `WorkerLaunchedError`), and
  the dispatch claim path, when its dev-queue stamp, `session.spawned` event or
  console line fails after `executor.spawn` returned. A third emitter,
  `_spawn_fire_and_forget` in `cw.executor.core` (codex and opencode,
  #2592), uses the same shape when reading the launched process's start time
  or storing its liveness handle fails after launch (it then raises
  `WorkerLaunchedError` with `surface_ref` `None`).
  A worker that never
  appears in the roster (`SpawnUnregisteredError`) is not this case; it stays a
  spawn failure. The dispatch row is kept RUNNING, never reverted to PENDING,
  and the failure counts toward neither the spawn-error backoff nor the lane
  circuit breaker. The fix-loop handoff (`cw.reconcile.fix_dispatch`) and the
  `address_review` recipe also record the launched session and page instead of
  reporting a failed spawn. `session_id` is the launched cw session's id.
  `breadcrumbs` reads `worker live (session <id>[, surface <short id>]):
  <error>`, with the error collapsed to one line, redacted, then truncated to
  500 characters plus `…`. Only the `spawn_create_impl` emission sets
  `session_name` and `claude_session_id`; the dispatch emission leaves them
  `""`/`null`. The fire-and-forget emission (#2592) is the one exception to
  that "only": it also sets `session_name`, and leaves `claude_session_id`
  `null`; its breadcrumb reads `worker live (session <id>): <backend> pid
  <pid> ...`, with no surface. When the state write failed, the session id is absent from
  `sessions.json`: the leaked-worker sweep stops the unrecorded worker once it
  is past the 180 s grace (`LEAKED_WORKER_GRACE_SECONDS`, #2670) and homed in a
  configured client's cw worktree base, about three minutes after launch, not
  on the next tick; a worker that fails either test is spared and stays until
  `claude stop <short_id>`. The row stays RUNNING bound to that id, and
  `cw dev-queue tasks` shows the `?session_mismatch` advisory. For a fix-loop
  handoff (#2590) the row is instead held: it records the launched worker's
  surface (`fix_dispatch_launched_worker`) and stays RUNNING, keeping its lane
  slot, with no new REVIEW round claimed, until a readable daemon roster no
  longer lists that surface. The next reconcile tick stops the worker through
  the leaked-worker sweep once the worker is older than the 180 s grace
  (#2670) and then confirms it gone, so the hold clears within about three
  minutes of launch, not on the next tick; if the roster is unreadable or the stop fails the row
  stays held and `fix_dispatch_worker_unconfirmed` pages. `cancel` followed by
  `requeue --from-cancelled` does not release a held fix-loop row (the hold
  follows `fix_dispatch_session_id`, not the row's status); only
  `claude stop <surface_ref>` (the roster still lists the worker) or repairing
  the roster file (roster unreadable) does. For a dispatch claim whose
  dev-queue stamp failed (not a fix-loop handoff), the worker keeps running
  and the row stays RUNNING with no `session_id`; reconcile then adopts the
  row (`task.session_adopted`) once the recorded session's `cw-context.json`
  ties it to this claim and the session did not predate the claim, and until
  it does the orchestrator inspects the worker and, if none is running, releases
  the row with `cw dev-queue cancel <ticket> -c <client>` followed by
  `cw dev-queue requeue <ticket> -c <client> --from-cancelled` (plain
  `cw dev-queue requeue` refuses a RUNNING row). When reconcile cannot tie
  such a row it pages `unowned_running_unconfirmed`, and when the claiming
  process is gone and no worker is homed on the worktree it parks the row
  (`signal_only`) or reverts it (`auto`) as `unowned_running_row` (#3328; see
  those two entries). When the `sessions.json`
  write failed on a dispatch claim, the next reconcile tick parks the row
  BLOCKED_ON_USER as `running_row_session_lost` (#2715), keeping its
  `session_id`, and a plain requeue then releases it. No push
  notification is fired (`fire_push_notification` is not called).
  A fire-and-forget launch (#2592) does NOT stop the process. The session
  stays ACTIVE (no `surface_ref`, no liveness handle) and bound to the RUNNING
  row, so no second worker is spawned. The handle store is retried once
  immediately.
  **opencode recovery is two steps.** First stop the process named
  in the breadcrumb (`<backend> pid <pid>`; it leads its own process group, so
  `kill -- -<pid>` also stops its children; check the pid still names the
  worker before killing). Then run `cw spawn close <session-id>`.
  `cw spawn close` alone does not stop a fire-and-forget process: it only
  stops a worker that has a `surface_ref`, and otherwise cancels the dev-queue
  row and marks the session COMPLETED. Requeueing before the process is
  stopped starts a second worker on the same worktree.
  **Known limitation:** opencode runs without a handle are not
  auto-harvested. They hold their lane slot until the operator acts, and
  doctor wedge class 9 lists them as advisory only. Its recipe for an
  opencode session names the same two steps: stop the process, then run
  `cw spawn close <session-id>` (#2663).
  **codex is different.** The detached `cw codex run` job completes its own
  session when it finishes, and a handle is only needed for crash harvest. Do
  nothing while the pid is alive and making progress. If the pid is gone or
  hung, stop it, then run `cw spawn close <session-id>`. Stopping a healthy
  codex job kills an in-flight review, and `cw spawn close` would then cancel
  the row. Nothing auto-recovers a handle-less codex job that dies without
  completing: doctor wedge class 9 excludes codex, the #2417 age ladder only
  signals, and the serve-boot orphan pass skips sessions whose worktree
  `cw-context.json` says `headless: false`, which is what the codex pre-flight
  writes.
- `"dependency_ref_not_own_repo"` — a worker `dependency_unmerged` park named
  its upstream PR as `blocker.depends_on_pr_ref` in a repo other than the
  holder's own client repo (#3634). Emitted once per refused row by
  `register_stale_dispatch_watched_prs` (`cw.reconcile.stale_dispatch_watch`),
  after it restamped the row to a no-id `awaiting_operator` park (it keeps its
  lane slot and nothing releases it) and registered no watch. The canonical
  nine fields come from the row: `session_id` is the worker park's bound
  session, `session_name` is `""`, `claude_session_id` is `null`, `crashed` is
  `false`, `lane` is the row's lane; `correlation_id` is the ticket id.
  `breadcrumbs` reads `worker-supplied dependency ref <owner/repo#N> is not in
  this client's repo <own slug>; a worker may arm an auto-release only for its
  own repo. Hold it with: cw dev-queue hold <ticket> --until-pr-merged
  <owner/repo#N> -c <client>`. That operator hold is the release: an operator
  hold accepts any repo.
- `"fix_dispatch_worker_unconfirmed"` — a fix-loop worker that launched but
  was never recorded (#2590) is not yet confirmed stopped, so its row is held:
  `breadcrumbs` names the one action that releases it,
  `claude stop <surface_ref>` while the daemon roster still lists the surface,
  or repairing the roster file when it cannot be read (roster unreadable;
  stopping the worker does not release the row in that case). The row stays
  RUNNING and keeps its lane slot and `fix_dispatch_session_id`, whatever its
  status, until a readable roster no longer lists the surface; the next
  reconcile tick then clears `fix_dispatch_launched_worker`, logs
  `fix_dispatch_worker_confirmed_stopped` at WARNING, and unparks the row for a
  fresh REVIEW round. The page fires once the launch is 5 minutes old, then
  every 60 minutes while the row stays held. `session_id` is the launched cw
  session's id, `session_name` is `""`, `claude_session_id` is `null`, and
  `crashed` is `false`. `cancel` followed by `requeue --from-cancelled` does
  not release it, and there is no force-release flag. If
  `claude stop <surface_ref>` fails or the entry stays in the roster, the
  entry itself is stale: repair the roster file as in the unreadable case (fix
  the corrupt content or remove the stale entry; do not delete the whole
  roster, it lists every live worker). No push notification is fired
  (`fire_push_notification` is not called).
- `"plan_parked"` — A headless worker completed its plan stage with open
  ambiguities or unverified premises (`ambiguities_pending_resolution` or
  `premises_pending_verification` sentinel status). The task is BLOCKED_ON_USER.
  The orchestrator inspects the session result (`cw session result <id>`) and
  either resolves the ambiguities against the ticket's sources of truth and
  re-dispatches, or closes the ticket (escalating only a product/scope fork to
  a human). It closes the ticket only when its acceptance criteria are
  verified satisfied (citing the merged PR/commit in the close comment) or it
  is verified duplicate/obsolete (citing the superseding ticket). See #923.
  `breadcrumbs` is empty, except for a codex PLAN decision park that is not on the
  ticket (#4601): it then gives the `cw plan-comment <T> -c <C> --decision-park`
  command that prints the park, for the orchestrator to post. `cw orchestrate
  watch` renders it as `reason=<breadcrumbs>`.
- `"stopped_without_sentinel"` — the Stop hook observed an **abandoned exit**
  (#2135): the worker recorded a `park_comment_marker` in its worktree's
  `.claude/cw-context.json` (via `cw signal-park`, after its park comment
  posted) matching this session, ticket and the RUNNING row's stage, the Stop
  fired with no pending background tasks and no sentinel, and no
  `AUTO_DEV_RESULT` framing text — not even an unpaired open marker — appears
  in the transcript at or after the marker's `posted_at`. The marker is the
  worker's own recorded claim, not an observation by cw that a tracker comment
  exists. **Gated, default off:** the
  park requires `park_on_abandoned_exit_enabled: true` in `orchestrator.yaml`
  *and* a `park_on_abandoned_exit` map enabling it on the row's lane (or the
  ticket), whose lane the client must also declare. With the switch off this
  disposition is never emitted and a
  sentinel-less Stop defers exactly as it did before #2135. Unlike its
  signal-only
  siblings above, this one **does mutate the task row**: `RUNNING →
  BLOCKED_ON_USER` with `disposition="stopped_without_sentinel"`, no
  `blocked_reason`, and no `unproductive_attempts` charge (the park post is
  positive evidence of progress). That same mutation first emits a
  `task.transition` from `transition_task_status` (`old_status: "running"` →
  `new_status: "blocked_on_user"`, `unproductive_charge: false`) while
  `dev_queue_lock` is held, and then this event once the lock is released.
  The payload is the canonical nine fields including `lane`. The **session is
  left ACTIVE** and the worker is not stopped, so a late sentinel still
  rescues the row (#918); only a `RUNNING` row transitions, so a repeat Stop
  is idempotent. Evidence-driven, never a timer (ADR-0014). See
  `docs/session-disposition.md` §6c.
- `"usage_limited_mid_turn"` — the reconcile mid-turn usage-limit sweep
  (`cw.reconcile.usage_limit_mid_turn`, #2324) found a DAEMON session **still
  in the daemon roster**, owning a RUNNING row, whose transcript's last
  content-bearing record is an assistant message matching `USAGE_LIMIT_RE`
  (e.g. `You've hit your weekly limit · resets Sep 26, 11pm`) with no sentinel
  anywhere in the transcript — the worker's turn ended on the account usage
  limit. `breadcrumbs` names the reset instant (ISO 8601) the client's
  `usage_limited_until` lockout was armed to — the message's parsed reset, or
  `usage_limit_backoff_seconds` from now when it did not parse — and whether
  the row will re-enter the queue on its own. A `dispatch.usage_limit_armed`
  for the same client precedes it, and it travels with a `session.reap_proposed`
  (`proposed_action: "revert_task"`, `reason: "usage_limit_mid_turn"`).
  Unlike the signal-only liveness reasons above, this one **does
  disposition the row**, on transcript evidence rather than elapsed time
  (ADR-0014), gated by the lane's `reap_policy` exactly like the phantom sweep
  (ADR-0006). The act spans the daemon, `sessions.json`, the dev queue and
  the event inbox, which cannot commit together, so it runs from a
  **write-ahead intent**: a gate with no side effects re-checks that the tail
  still ends on the limit message and the row is still RUNNING under this
  session (keyed on `(ticket_id, client, session_id)`) with no act already in
  flight — if not, nothing is written, emitted or mutated — and then, under
  the same `dev_queue_lock`, records `TicketTask.usage_limit_act`
  (`session_id`, `branch: "auto" | "park"` from the lane's `reap_policy`,
  `started_at`, the parsed `reset_at` and the resolved `until`; dev-queue
  schema v40). That one row write is the decision. The same tick, and every
  later tick that finds the intent, resumes it, doing only the steps not yet
  done: arm the lockout unless the sidecar already covers `until`; emit this
  event, the `session.reap_proposed` and (auto) a `session.completed`
  (`crashed: false`, `reason: "usage_limited_mid_turn"`) unless the intent is
  marked audited — this event and the `session.completed` carry
  `act_started_at`, and all of them are at-least-once, so a crash before the
  audit mark can repeat them; under `auto`, while the surface is still live,
  re-read the tail right before closing the session — new content **abandons**
  the act (the intent is cleared, the session and row are left as they are) —
  then persist the session `COMPLETED` with `completed_reason: "usage_limited"`
  unless it is already terminal, and queue the surface stop to run post-lock
  with no lock held (the sweep never calls `stop` itself; #2549). The row stays
  `RUNNING` under its intent until a later tick finds the surface gone from the
  captured roster and the fail-closed `roster.json` read; an unreadable roster
  or a surface still listed is retried next tick. Then transition the row,
  which clears the intent in the same write: `auto` goes `RUNNING → PENDING` with `session_id`
  cleared and `next_eligible_at` at `until`, so the existing claim gate
  releases it at the reset; `park` (any policy other than `auto`, including
  the `signal_only` default) goes `RUNNING → BLOCKED_ON_USER` with
  `disposition="usage_limited_mid_turn"` and `session_id` left set, and the
  session and its surface are untouched for the orchestrator to clear. A step that
  fails is logged and retried next tick. Any other transition of the row
  clears the intent and ends the act. While the intent is set the phantom
  sweep, the COMPLETED/TIMED_OUT-session backstops and the liveness sweep's
  `session_unresponsive` page all leave the row and its session alone, so an
  interrupted act is never charged. Neither branch charges
  `unproductive_attempts` — a whole turn ran.
- `"usage_limit_act_stalled"` — an `auto` mid-turn usage-limit act (see
  `"usage_limited_mid_turn"` above; `cw.reconcile.usage_limit_mid_turn`,
  #3397) is still waiting for its stop to be confirmed: this tick's
  close-and-stop step returned pending (the surface is still listed in the
  daemon roster, or the roster is unreadable) and at least
  `ACT_STALLED_AFTER_SECONDS` (900 s) have passed since the act's decision
  (`UsageLimitAct.started_at`). It never fires for an act that finished, was
  abandoned or is `park`, nor on a tick that failed earlier at the lockout or
  audit step. The payload is the canonical nine fields (`crashed: false`,
  `lane` set, `correlation_id` the `ticket_id`) plus `act_started_at`, and
  `breadcrumbs` is exactly
  `"act started {age_seconds}s ago; stop still pending, surface {surface_ref} still listed or roster unreadable; row stays RUNNING under its act"`,
  with the age measured from the decision, not from the stop request. It fires **once per act**: the event is recorded first and
  then latched by stamping `UsageLimitAct.escalated_at` on the row's intent,
  which every transition clears along with the intent. A crash or failed
  write between the two repeats the page once (at-least-once, like the act's
  audit events); a failed event write leaves the act unstamped and the next
  tick retries. **Signal only (ADR-0014):** the age gates the page, never a
  disposition — `escalated_at` is a signal-dedup latch, and the row stays
  `RUNNING` and bound under its act, the session and roster are untouched,
  and no push notification is sent. Resolve it by stopping the worker (the
  next tick then confirms the stop and finishes the act) or by
  re-dispositioning the row. `cw orchestrate watch` keys its dedupe latch on
  `(session.needs_attention, client, ticket_id, paused_status)`, so this page
  is distinct from the act's own `"usage_limited_mid_turn"` page; it does not
  render `reason=<breadcrumbs>` for this status (it is not in
  `BREADCRUMB_PAUSED_STATUSES`), so the breadcrumb is visible in
  `cw event tail` only.
- `"worktree_probe_unavailable"` — the reconcile dirty-check pre-pass (`cw.reconcile.dirty_checks.DirtyChecks.settle_outages`, #2662) could not run a session's worktree dirty check for a host-global or transient reason, so it deferred that session's row to the next tick instead of reading it clean or parking it. **Client-scoped, not session-scoped:** `session_name` is empty, `ticket_id`, `claude_session_id` and `lane` are `null`, `crashed` is `false`, and `session_id` is the synthetic `worktree-probe:<kind>@<iso8601>` (the firing instant is folded in for the same `--dedup-terminal` reason as `dispatch_loop_stale`). `client` is the client of the first session that hit this kind on the tick, deliberately: the cause is host-wide, so one event per kind is emitted and it is attributed to that one client. `breadcrumbs` is exactly `"<kind>: <detail>"`, where `<kind>` is `client` (`clients.yaml` unreadable, unparseable, invalid, or no clients configured) or `git` (a missing or non-running `git`, any `OSError`, an unrecognized non-zero exit of `git branch --show-current` such as a dubious-ownership or bad-config failure, or a stray `CwError` or undecodable git output (`UnicodeDecodeError`) from the unsaved-work probe), and `<detail>` is the original exception type, a colon, then the first line of its message (at most 200 characters; for an unrecognized `git` exit the message is `git branch --show-current exited <rc>: <first stderr line, at most 120 characters>`), for example `git: BranchLookupError: git branch --show-current exited 128: fatal: detected dubious ownership in repository at '/x'`. The number of affected sessions is deliberately not reported. **Edge-triggered, per process:** one event when a kind first appears after a tick without it, silence while it persists, and one more after a tick in which no session hit it. A persistent per-row cause of the `git` kind (for example undecodable git output in one worktree) defers that row every tick while the event fires once per process. A tick whose dirty-check pass stopped at the per-tick cap or budget never ends an episode: it announces a newly seen kind but drops none. A tick whose pre-pass returned early because the state could not be read settles nothing, so it neither ends nor starts an episode. Known residual: when the phantom pre-pass (`prepass_phantom_ids`) yields an empty set because of a roster error or a daemon outage, that pass observes nothing but is not treated as unobserved, so a latched kind can be dropped and the same persistent outage re-announced once the roster recovers; this is event noise only, since nothing is parked or reverted and no push is sent. A short-lived `cw doctor --reap` process emits its own. The event mutates nothing: the deferred row stays RUNNING and bound, and no push notification is sent. `cw orchestrate watch` renders `reason=<breadcrumbs>` for this status, but its dedupe latch keys the page on `(session.needs_attention, client, "*", worktree_probe_unavailable)` and this event carries no `renotify_marker` and nothing clears that key, so the first outage per client pages and every later episode for the same client (including a different `<kind>`) is dropped by the latch; all episodes remain visible in `cw event tail`. `cw board` renders this event as the client-header ATTENTION badge of the attributed client for its 24-hour event-feed window (`_EVENT_FEED_WINDOW` in `cw.board`), because it is a `session.needs_attention` event with `ticket_id: null`. The cause is host-wide and the attributed client is only the first one affected, so do not read the badge as client-specific; `cw event tail` shows the cause in `breadcrumbs`.
- `"roster_skip_streak"` — `_reconcile_locked` found the tick's lockless roster snapshot stale or missing (`RosterUnavailableError.skips_tick`, #2550) on `ROSTER_SKIP_ATTENTION_THRESHOLD` (3) consecutive ticks, so every roster-dependent sweep (phantom, concierge, terminal backstops) was skipped each time (`cw.reconcile.roster_skip_streak`, #3335). **Fleet-wide, not client- or session-scoped:** `client` and `session_name` are empty, `ticket_id`, `claude_session_id` and `lane` are `null`, `crashed` is `false`, and `session_id` is the synthetic `roster-skip:<count>@<iso8601>`. `breadcrumbs` is `"<count> consecutive ticks skipped the roster-dependent sweeps (last cause: <cause>)"`, where `<cause>` is `missing` or `stale age=<seconds>s`. **Edge-triggered, per process:** fires once on reaching the threshold, stays silent while the streak persists, and re-arms after a tick that used the roster. A failed roster read (`reason="failed"`) is not a skip: it keeps the daemon-outage path and ends the streak. The count is in-process only (not persisted), so a short-lived `cw doctor --reap` holds its own and in practice only the long-lived dispatch loop reaches it. A failed emit (`CwError`/`OSError`) is logged and retried on the next skipped tick. The event mutates nothing and sends no push notification. `cw orchestrate watch` filters it out (its `client` is `""`); `cw event tail` shows it, and so do operator-channel connections without a subscription (a subscribed `cw-operator` session does not receive client-less pages, #3979).
- `"freshness_gate_blocked"` — A client's consecutive freshness-gate-block
  latch (`ClientConcurrencyOverride.consecutive_freshness_blocks`, RFC 0007
  §W2) reached `freshness_block_attention_threshold`. Client-scoped, not
  session-scoped: `session_id`/`session_name` are empty strings, `client` is
  set, `ticket_id` is `null`. `breadcrumbs` carries the freshness_detail
  reason (e.g. `"main_behind_origin"`). Surfaces via `board.py`'s
  client-header badge only — invisible to the per-ticket row badge and to
  `cw orchestrate status` (no `ticket_id` to key off of).
- `"dispatch_loop_stale"` — the dispatch loop's proactive staleness watchdog
  (`cw.dispatch.lanes._notify_stale_clients_with_pending`, #1875) observed a
  client whose last `dispatch.tick` is older than `TICK_STALE_SECONDS` while
  it still has pending work and carries no live executor-blocked marker —
  i.e. the same predicate `cw doctor`'s `loop-liveness` check reports
  on-demand, now emitted proactively. **Client-scoped, not session-scoped:**
  `session_name` is empty, `ticket_id` and `claude_session_id` are `null`,
  and `session_id` is the synthetic
  `dispatch-loop-stale:<client>@<iso8601>`. The firing instant is folded into
  `session_id` for the same reason `lane_circuit_paused` does it:
  `_terminal_dedup_key` is `(event_type, session_id, paused_status,
  renotify_marker)` and this page carries no `renotify_marker`, so a
  stable id would collapse every recurrence under `cw event tail
  --dedup-terminal`. `breadcrumbs` carries `"pending=<int> age_s=<int>
  skip=<skip_reason> occupied=<int> running=<int>/<cap>
  orphan_sessions=<none | <id> (<ticket>), ...>"` (#2694): `skip=`,
  `occupied=` and `running=` come from the last tick (a `cap_full` or
  `lane_cap_blocked` stall names itself there); `orphan_sessions=` names the
  ceiling-counted sessions no occupied row owns (at most 5, then `(+K
  more)`). Unreadable state degrades to the first two fields.
  Recurs every `dispatch_stale_notify_interval_minutes` (default 15) while
  the condition persists, gated by
  `ClientConcurrencyOverride.dispatch_stale_notify_next_eligible_at`; the
  stamp clears the moment the client recovers, so the next episode pages
  immediately. The scan is deliberately fleet-wide, never narrowed by the
  loop's `--client` scope — that is what makes a `cw dev-queue serve -c X`
  process still page for the siblings it is starving.
  **Surfacing is armed-monitor / event-bus only, by design this ticket:**
  no `board.py` badge at all, no `cw dev-queue status` badge, no
  `cw orchestrate status` row. This is a narrower surface than
  `"freshness_gate_blocked"` above, which at least gets a `board.py`
  client-header badge. Orchestrator recovery is §7's "Dispatch-loop staleness
  page" in `docs/dispatch-runbook.md`.
- `"salvage_skip_escalated"` — *historical (ADR-0014)*: the salvage-skip
  latch escalation. No longer produced; may exist in old logs.
- `"blocked"` — fires from two sources sharing the literal: Rule 5's
  `blocked` status (a hard stage-execution blocker; `breadcrumbs` carries
  `blocker.reason`, e.g. `"plan_unreviewable"` per the #1097 incident) and
  Rule 6's unparseable/missing-sentinel fallback (`breadcrumbs` empty,
  `disposition="abandoned"`). See #1117.
- `"awaiting_operator_availability"` — Rule 5's `blocked` status carries a
  blocker reason in `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`
  (`push_auth_failed`, `operator_unavailable`, `dependency_unmerged`, `confirm_backend_unavailable`) — an operator/dependency
  unavailability, not a broken leg (RFC 0011 A1). Overrides the generic
  `"blocked"` paused_status for this park only; `breadcrumbs` still carries
  the specific `blocker.reason` verbatim. The task is BLOCKED_ON_USER.
  See #1155. Exception (#2321): a `dependency_unmerged` blocker carrying a
  valid `depends_on_pr` is parked as disposition `dependency_hold` and frees
  its lane slot; it still reports this `paused_status`.
- `"host_tmp_exhausted"` — the claim-time disk-pressure gate found a mount
  that holds worker scratch space below its free-inode floor (#2470): either
  the client's worktree-base mount (home of every worker's `.cw/tmp` TMPDIR)
  or, since #2682, the shared `~/.cw/tmp` fallback mount (probed only when it
  is on a different filesystem from the worktree base). Sessionless and
  ticketless (`session_id=""`, `ticket_id=None`) but per-client: `client` is
  the real client name. Edge-triggered per client — fires on the first
  exhausted probe and re-arms only after a healthy one — and fires even when
  `disk_pressure_gate_enabled` is `false`. Because the fallback mount is shared
  by every client, one inode-exhausted fallback mount latches every client at
  once, each with its own event. `breadcrumbs` carries
  `free_inodes=<n> min_free_inodes=<n> inode_mount=<worktree|worker_tmp_fallback>`,
  naming the mount that gated.
- `"sentinel_stage_mismatch_dead_session"` — the local dead-process harvest
  (`cw.reconcile.local`, #2490) synthesized a result for a session whose
  PID is gone (an opencode worker, or a legacy aider one) and the shared staged-advance
  guard refused it with `sentinel.stage_mismatch`. The process is dead, so no
  matching-stage result will ever follow: the worker's real outcome (e.g. a
  `blocked` finalize sentinel) was **not** applied and the row is unchanged,
  still `RUNNING`. Fires once per session in the normal case, **at-least-once**
  in general: the page is emitted first, and only after that write succeeds is
  the refusal latched on `session.last_result` (the same
  `sentinel_stage_mismatch_refused` / `sentinel_advance_refused` markers the
  phantom/stalled sweeps use). A failed page write leaves the session
  un-latched, so the next tick re-offers it and pages again; a crash between the
  page and the state save does the same. The harvest sweep skips a latched
  session only while its row is still bound to it: any dev-queue row with the
  session's ticket id and the same session id in an occupied status (the
  router's own match, so a duplicate row for the ticket id is not mistaken for
  the session's row); once the row moved on (requeued, cancelled, session id
  cleared or replaced by a newer session) the dead session is offered again and
  completes normally.
  `breadcrumbs` names the backend, the status, stage, blocker reason and
  recovery hint the dead worker reported, the row's **live** stage (read under
  the queue lock when the guard refused), and the recovery command
  `cw spawn close --confirmed-dead --requeue <session-id>` (the close cancels the
  `RUNNING` row, `--requeue` puts it back to `PENDING` at its current stage).
  The orchestrator inspects the worktree log (`.cw/opencode.log`) first.
  Also emitted by the phantom sweep (`cw.reconcile.phantom`, #2513) for an
  exited worker (absent from the daemon roster) whose routed sentinel the
  guard refused: the same 9 fields and recovery command, with "exited worker"
  in place of the backend in `breadcrumbs`. Paged once, before the existing
  refusal latch, at-least-once as above; nothing is closed, requeued or reaped
  automatically, and the later `sentinel_mismatch_veto_cap_exhausted`
  escalation is unchanged.
- `"sentinel_stage_mismatch_live_session"` — the idle or stalled sweep
  (`cw.reconcile.idle`, `cw.reconcile.stalled`, #2513) refused a result from a
  worker that is still in the daemon roster: the shared staged-advance guard
  emitted `sentinel.stage_mismatch`, the result was **not** applied and the row
  is unchanged. Same 9 fields as the dead-session page. `breadcrumbs` names the
  status, stage, blocker reason and recovery hint reported, the row's live
  stage, and says the worker may yet report a result for the row's current
  stage; its recovery command is `cw spawn close --requeue <session-id>` (no
  `--confirmed-dead`, and the word "dead" never appears). **At-least-once**:
  the page is emitted before the sweep's existing refusal latch and the latch is
  stamped only once the page write succeeded, so a failed write is re-paged
  next tick. A session latched before this page existed is never re-offered and
  never paged. Nothing is closed, requeued or reaped automatically.
- `"merge_gate_blocked"` — Rule 5: the merge/CI gate rejected the PR
  (optionally `blocker.reason` in `breadcrumbs`, e.g.
  `"prior_pipeline_pr_open"` per issue #777). See #1117. A gate-block park
  (this status, or a `prior_pipeline_pr_open` blocker under any status) then
  appends its backoff note `occurrence=N next_eligible_at=<ISO>` (#2717), e.g.
  `"prior_pipeline_pr_open occurrence=2 next_eligible_at=2026-07-16T12:02:00+00:00"`.
  `N` is the count of consecutive gate-block parks with the same status,
  reason, blocking PR, stage and branch HEAD (unbounded); `<ISO>` is the UTC
  instant, whole seconds, before which the claim screen will not re-claim the
  row. With no blocker the note stands alone, so `breadcrumbs` is never empty
  for this status.
- `"scope_exceeded"` — Rule 5: the session's changes exceeded the
  configured scope limit. `breadcrumbs` empty (validator forbids a
  `blocker` for this status). See #1117.
- `"forbidden_area"` — Rule 5: the session touched a forbidden-area file.
  `breadcrumbs` empty (validator forbids a `blocker` for this status).
  See #1117.
- `"merge_pending"` — Rule 3b: PR is open, awaiting CI/merge gate; not a
  failure. `breadcrumbs` empty; `pr_url` is preserved on the task
  separately. See #1117.
- `"approval_gate"` — Rule 1: a non-small-tier scope-gated approval status
  (`plan_pending_approval` or `review_pending_approval`) parked the task to
  BLOCKED_ON_USER. Deliberately distinct from `"plan_parked"`, which covers
  the unrelated v4 ambiguities/premises park. `breadcrumbs` is empty, except that
  a `plan_pending_approval` park whose plan did not reach the ticket says `plan is
  not on the ticket: <draft path>`: the session reported a failed post, or a codex
  PLAN session reported no comment (#4601). The
  orchestrator reviews the session's scope/plan and approves or redirects
  (see the gate recipes in `config/CONFIG_REFERENCE.md`), except for a
  `scope_hint: large` park, which is the operator's own opted-in human gate:
  the orchestrator notifies the human instead of approving it. See #1302.
- `"review_health_gate"` — a REVIEW-stage sentinel reported
  `health.recommendation == "EXIT_FOR_HUMAN_REVIEW"`: the review that just ran
  did not vouch for its own coverage (e.g. a reviewer document with
  `status="degraded"`). The task is BLOCKED_ON_USER with
  `disposition="review_health_gate"`, at its unchanged REVIEW stage.
  Deliberately REVIEW-scoped: the removed local executor's git-synthesis
  (#3995) hardcoded the same recommendation on its IMPL success path as an
  honest "I am not a reviewer" default (#1580), which is not a degraded-review signal and must
  keep auto-advancing. `breadcrumbs` empty — the per-reviewer rationale
  instead reaches the orchestrator via the sentinel's `friction_highlights` and
  `health.agent_health_summary` (#2094), plus the on-disk diagnostics bundle
  each reviewer document is persisted to on every run
  (`src/cw/codex_review/_roles.py`). Orchestrator recovery is to re-run review —
  `cw dev-queue requeue` (or `cw dev-queue drain`, which selects this
  disposition); `cw dev-queue approve` deliberately fails closed here, because
  there is nothing shippable to authorize until review is re-run. See #1702.
  Since #4253 every role's `status="degraded"` document triggers this park;
  the #1856/#2174 exemption for three roles was removed with cw's
  `--sandbox` flag.
- `"codex_must_fix_mechanically_rejected"` — Rule 5: a `blocked` sentinel whose
  `blocker.reason` is `codex_must_fix_mechanically_rejected`. Review produced a
  MUST_FIX finding, but `review_findings`' validation dropped it before
  adjudication (its file/line anchor was invalid, or its evidence quote was
  absent from the diff), so it was never weighed on its merits — previously
  this fell through to a silently clean `stage_complete`. The task is
  BLOCKED_ON_USER with `disposition="codex_must_fix_mechanically_rejected"`,
  at its unchanged stage. Unlike `"review_health_gate"` above, `breadcrumbs` is
  **non-empty**: it carries the verbatim `blocker.reason`, since this park
  genuinely originates from a populated `blocker` dict. Rule 5's only
  reason-keyed disposition override — every other `blocker_reason` gets the
  generic `_hold_aware_disposition` stamp. Deliberately **not** a
  `HOLD_DISPOSITIONS` member and deliberately **not** fix-loop-eligible: a
  finding rejected because its anchor could not be trusted must never be handed
  to a fix agent. Orchestrator recovery is to read the rejected finding in the
  rendered verdict, under "MUST_FIX — mechanically rejected" (on a one-session
  lane, in `blocker.details` (`cw dev-queue show <T> -c <C>`) or the worktree's
  `.claude/review-verdict.md`; on a per-role or manifest lane, on the
  posted comment, a Claude-built verdict included), and re-run review —
  `cw dev-queue requeue`, or `cw dev-queue drain`, which selects this
  disposition. See #1714.
- `"finalize_regress_repeat"` — a companion signal (`src/cw/dispatch/
  regress_repeat.py`), fired ALONGSIDE whichever of the paused_status values
  above the ordinary park already emitted this pass -- never a replacement for
  it. A FINALIZE self-heal regress (#770) reverts a ticket to `Stage.IMPL`;
  if that IMPL leg produces no new commit, the round trip lands back at
  REVIEW with an unchanged branch head, and REVIEW's scope-gated gates
  re-evaluate from a blank slate, re-parking the ticket with an identical
  disposition -- burning an attempt each cycle with no operator-visible
  signal that this is a *repeat*, not a fresh park (the #1644/#1702/#1710
  incidents). This event is that signal. `breadcrumbs` is a composite
  diagnostic string, not a verbatim `blocker.reason`:
  `"attempts=<int> branch_head=<repr> pr_url=<repr> disposition=<repr>"`.
  Fires only when this pass genuinely re-parked the task (`task.status` is
  `BLOCKED_ON_USER` or `AWAITING_OPERATOR_SIGNOFF`) with the branch head
  unchanged since the regress -- never when the round trip resolved (the
  task advanced past REVIEW) or when a real commit landed. See #1717.

`correlation_id` is the `ticket_id` when resolvable, `null` otherwise.
A push notification is fired for most emissions (via `fire_push_notification`)
— **except** `"freshness_gate_blocked"`, `"salvage_skip_escalated"`,
`"dispatch_loop_stale"`, `"stopped_without_sentinel"`,
`"spawn_post_launch_failed"`, `"fix_dispatch_worker_unconfirmed"`,
`"worktree_probe_unavailable"`, and `"roster_skip_streak"`, which deliberately do not push. (`stopped_without_sentinel` is emitted from the short-lived
`cw signal-stop` hook process, whose backgrounded push thread would be
dropped when it exits.) The liveness sweep's distress fire — and therefore
its push — is skipped entirely for a row parked with
`stopped_without_sentinel`. This mirrors the existing `gh_check_blocked`
paused_status (verified: its `_emit_phantom_terminal_events` call site,
`cw.reconcile.phantom._events`, does not call `fire_push_notification`
either). The liveness sweep pushes once per page: a re-evaluation whose
evidence key is unchanged emits neither the event nor the push (#2153).

**Liveness dead-session page (#2153):** the liveness sweep's distress page
(`session_unresponsive`, `fix_loop_await_deadline_exceeded`,
`dangling_tool_use`, `unconsumed_queue_notification`) fires **once per
evidence key**, not once per interval. The key is
`<paused_status>|<staleness-basis transcript timestamp or none>|<owned row
status or none>`, stamped onto `Session.liveness_attention_evidence_key` with
the page and cleared when the bucket leaves `stale_45m`.
`OrchestratorConfig.liveness_attention_renotify_interval_minutes` is a
**re-evaluation cadence**: a session latched at `stale_45m` is re-evaluated
every interval, and a re-evaluation pages again only when the key changed (the
reason changed, a newer content-bearing transcript record landed without
reviving the session, or the owned queue row changed status). A trailing
metadata record (`cost-state`, `ai-title`) cannot move the key. A
`session_age` page's timestamp leg is always `none`.

The wording is "evidence suggests dead; confirm first": `breadcrumbs` is the
historical text above, byte-identical, followed by a suffix that opens
`; evidence suggests this session is dead (confirm before closing)`, then
`; last record <type> at <ts>[ (API error: <snippet>)]; flat <H.h>h` (or just
`; flat <H.h>h` when the session's own transcript yields no record, or
`; unobserved for <H.h>h (session age, no transcript)` for a `session_age`
page), and closes `; if you have confirmed the session is dead, run: cw spawn
close --confirmed-dead <session_id>[ then: cw dev-queue requeue <ticket> -c
<client> --from-cancelled]`. cw never asserts `--confirmed-dead` itself and no
timer acts on the page.

Additive payload keys on this sweep's page (every pre-#2153 key keeps its
name and type):

- `last_record_type` (`str | null`) — the final record's `type`; null with no
  summary, for `session_age`, or when that record has no `type`.
- `last_record_ts` (ISO-8601 `str | null`) — that record's timestamp; null
  likewise, or when the record has none.
- `last_record_is_error` (`bool | null`) — true iff the last content-bearing
  record is an assistant `API Error` record; null with no summary or for
  `session_age`.
- `close_command` (`str`) — always present.
- `requeue_command` (`str | null`) — always present; null when the session
  has no ticket, or is a fix session. A fix session (bound to its queue row by
  `fix_dispatch_session_id`, #4001) names that row's `ticket_id` and `stage`,
  but the page omits the requeue remedy: closing the fix session releases the
  live RUNNING row through the fix_dispatch completion watcher, and a requeue
  would be wrong.
- `evidence_key` (`str`) — the key this page fired on.

Two measurement bases: `last_record_*` describe the final record of the
session's **own** transcript file (`_locate_session_transcript`), while
`stale_minutes` and the suffix's flat hours use the widened staleness basis
(the max over that file and sibling transcripts in the project dir). They
can therefore name different files. `renotify_marker` is still set on every
liveness page; because pages are once per evidence key, no two pages for one
death share a marker, so `cw event tail --dedup-terminal` keeps each.

A page whose ticket row sits in a hold disposition (`HOLD_DISPOSITIONS`) is
digest-batched on the operator channel (see below): its 3-key digest entry
(`ticket_id`, `client`, `breadcrumbs` from the row's `blocked_reason`) does
not carry `close_command`/`requeue_command` or the page's suffix.

**Operator-channel forward may be buffered (RFC 0011 A6, #1162):** the event
itself is always recorded exactly as above, on every emission — the
recording behavior on this page is unchanged. Its forward onto the
`cw-operator` SSE channel (`cw.cw_operator_events`), however, is buffered
into a single digest push instead of forwarded immediately when the event
resolves to a ticket currently parked in a hold-class disposition
(`awaiting_operator`/`finalize_gate_held` — distinct from the
`"awaiting_operator_availability"` `paused_status` value above, a different
namespace). Every other `paused_status` still forwards immediately,
unbatched. See `docs/operator-channel.md`'s "Digest coalescing" section for
the full buffer/window/flush contract. This rule now also applies to a fix
session's page, because it carries the review row's `ticket_id` (#4001);
unlikely in practice, since a row with a live fix session is normally
`RUNNING`.

### `session.message_sent`

**Emitter:** `cw session send` (`cw.cli.session_send`)
**Payload:**
```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "message_id": "<str>",
  "author": "<str>"
}
```
**Semantics:** An operator queued a message into a session's inbound mailbox
(#2212). Emitted for the durable **append**, not for delivery: it fires
whether or not the resume trigger could wake the session, because queuing —
not delivery — is `cw session send`'s reliability bar. A successful respawn
additionally writes a `session_resumed` record to the *history* bus
(`cw.history`), which is a different bus with a different record type; seeing
this event without that one means the message is queued and still waiting.

`author` is audit-only — it is never compared for authorization, and defaults
to the local OS username rather than a resolved GitHub login. The message
body is deliberately **not** in the payload: the event bus is a fleet-wide
coordination stream, and the body lives in the session's own
`inboxes/<session_id>/inbox.jsonl`. No `correlation_id` is set.

cw does not interrupt a session that is live and mid-task, so this event alone
means queued, not delivered. Such a session can read the message itself through
the `cw session-channel proxy` MCP server, when the user has loaded it (#4606).
There is no acknowledgement event: the session's mailbox cursor
(`inboxes/<session_id>/cursor.json`) is the only record that it handled the
message. A session whose owning task is
`BLOCKED_ON_USER` for a park a message cannot clear (a mechanical disposition
such as `merge_gate_blocked`, or no recorded disposition) is likewise queued
but not respawned, with a reason naming the disposition (#2287); see ADR-0017.

### `session.result_emitted`

**Emitter:** `emit_result_locked` (`cw.result`) and the audit-aware reconcile
result-mutation seams
**Payload:**
```json
{
  "session_id": "<str>",
  "ticket_id": "<str|null>",
  "client": "<str>",
  "lane": "<str|null>",
  "stage": "<str|null>",
  "last_result_source": "<str>",
  "status": "<str>",
  "payload_digest": "<64-char hex sha256>",
  "actor": "<str>",
  "recorded_at": "<ISO8601>"
}
```
**Semantics:** Fires on every accepted result write, regardless of backend
(`cw result emit`, the Stop-hook harvest, an executor-direct write, or a
reconcile harvest) -- GitHub #2439. Does not fire on a first-writer-wins
refusal (RFC 0012 S2): a refused write mutates nothing, so there is nothing to
audit.

**Best-effort, fail open (#2465):** the audit append never decides whether a
result persists. Once a result validates and wins first-writer-wins
arbitration, an `OSError` from the event inbox is logged
(`session.result_emitted audit append failed for session=...`) and the
normalized `last_result` is still saved -- in `cw result emit`, the Stop-hook
harvest, executor-direct writes, and the reconcile result-write paths alike.
The consequence is a missing audit record, never a missing result. A failure
to persist session (or queue) state itself is a separate failure and is never
swallowed by the audit fail-open (the Stop-hook harvest still logs it as a
state read/write failure and exits); fail-open covers only the audit append.

**Reading for no-result analysis (#2840):** `cw event session-outcomes` and the
advisory `session-outcomes` doctor check read this event (with
`session.spawned`, `session.completed`, `session.reap_proposed` and the other
terminal events) to split spawned worker sessions into those with a result and
the no-result causes. They are read-only consumers, not routing consumers, so
the audit-only rule above holds. Because the audit append is best-effort (#2465),
a missing record can make a session look result-less; the breakdown can
over-count `completed_no_result`. The cause table is in
`docs/dispatch-runbook.md`, "Reading the no-result session breakdown (#2840)".

`payload_digest` is a sha256 hex digest of the normalized sentinel actually
written to `session.last_result` (`result_obj.model_dump(mode="json")`), not
the raw incoming payload. `actor` is the local OS username, audit-only --
never compared for authorization, same convention as `session.message_sent`'s
`author` field above. `correlation_id` is the ticket id derived from the
session name (`cw.reconcile._shared.ticket_id_for_session`), or `None` when
the session name carries none.

**Audit-only by construction (R2):** this event carries no
routing/consumption semantics whatsoever. No reconcile, dispatch, or
attention-monitor consumer reads it, and it must never be added to a
routing/completion consumer's `event_types` filter -- `tests/test_result.py`
enforces this with a grep sweep over `src/cw/reconcile/` and
`src/cw/dispatch/`. It exists purely so an operator can answer "who wrote
this session's result, and when" from the event stream rather than
reconstructing it from logs. Cross-reference ADR-0003's Amendment (#2439)
and `docs/headless-contract.md` §11.6.

### `session.salvage_skipped` — historical (ADR-0014)

**Emitter:** none since the process-kill-timeout removal (was the stalled
sweep's park-marker skip path); documented for reading old logs.
**Payload:**
```json
{
  "session_id": "<str>",
  "ticket_id": "<str | null>",
  "reason": "park_marker_blocks_salvage",
  "paused_status": "silently_idle"
}
```
**Semantics:** Emitted when a stalled headless session is skipped during the
salvage pass because it carries a park marker (`last_result.paused_status ==
"silently_idle"`). The session is intentionally parked BLOCKED_ON_USER and
must not be auto-retried; the orchestrator clears or closes it once the
session is verified dead (absent from the daemon roster, transcript flat, no
live process).
`reason` is an open enum — consumers MUST tolerate unknown values.
`correlation_id` is the `ticket_id` when resolvable, `null` otherwise.

### `session.reap_proposed`

**Emitter:** `_emit_reap_proposed` in `cw.reconcile`
**Payload v3:**
```json
{
  "session_id": "<str>",
  "session_name": "<str>",
  "client": "<str>",
  "ticket_id": "<str | null>",
  "lane": "<str>",
  "proposed_action": "revert_task | crash_complete | park_blocked_on_user | close_routed_result_session",
  "reason": "<ReapReason value | null>",
  "evidence": {
    "elapsed_seconds": "<float>",
    "in_roster": "<bool>",
    "transcript_age_seconds": "<float | null>",
    "transcript_mtime_age_seconds": "<float | null>"
  }
}
```
**Semantics:** Emitted by `_emit_reap_proposed` after each detect phase in
`_reconcile_locked`, before the corresponding act phase. Satisfies ADR-0006
invariant 3 (propose before act). Only emitted for `REVERT_TASK`,
`CRASH_COMPLETE`, `PARK_BLOCKED_ON_USER`, and the proposal-only
`CLOSE_ROUTED_RESULT_SESSION` (#2524) proposed actions; counter
increments, salvage completions, and skip-parked candidates do not produce
this event.

`close_routed_result_session` (reason `routed_result_stranded`) is emitted by
reconcile's stranded routed-result sweep alongside its once-only
`session.needs_attention` page. It is proposal-only: nothing in reconcile acts
on it under any `reap_policy`, and `cw orchestrate run`'s reap drain logs it
and never authorizes it; the orchestrator session closes the session once it
has liveness evidence (the routed result is on record, the transcript is
flat, no live process is working in the worktree), by running
`cw doctor --reap --yes --routed-session-id <id>` (the non-TTY form) or
`cw spawn close --confirmed-dead <id>`. The named `cw doctor` close (#2708)
does not wait for the staleness bucket, so the `routed_result_stranded`
`reap_reason` it stamps may land on a session whose transcript is still
fresh: the command enforces the routed result on record, no occupied row, no
draining subagent-spawn stamp and a worker stopped and confirmed gone from
the roster, but not the transcript-flat or no-live-process conditions, which
remain the orchestrator's check. Because it
stamps the shared `reap_proposed_at` latch, it is the preceding proposal for
ADR-0006 purposes if that session later becomes a phantom: the phantom
sweep's own `crash_complete` proposal for it is deduped, not re-emitted.

`evidence.transcript_age_seconds` is the content-aware staleness
`_liveness_veto_candidate` evaluated (last content-bearing `user`/`assistant`
entry, `_transcript_age_seconds`) — not raw file mtime.
`evidence.transcript_mtime_age_seconds` is the raw `stat().st_mtime` age,
provided separately for diagnostics; the two can diverge by orders of
magnitude when a trailing metadata-only record (`ai-title`/`mode`/
`queue-operation`/etc.) lands after the last real turn (#1427).

Dedup: `session.reap_proposed_at` is stamped on the session object at
emission time. Subsequent reconcile ticks skip sessions already stamped,
preventing duplicate events across ticks for the same session.

`correlation_id` is the `ticket_id` when resolvable, else the `session_id`.

`dependency_hold_pr_closed_unmerged` (#2321, reason `stale_gate`) is emitted by
the serve tick's `release_stale_gated_tasks`, not by `_reconcile_locked`, when a
`dependency_hold` row's blocking PR is observed CLOSED without merging. It is
proposal-only: nothing releases the row. `evidence` is `{"blocked_on_pr": <int>}`
instead of the timing keys above, plus `"blocked_on_repo": "<owner/repo>"` only
for a cross-repo hold (#3634). It is emitted once per episode, latched by the
row's `stale_gate_detected_at` (cleared by any transition or a `hold` update),
and `session_id` is null for an operator hold. A MERGED PR emits the existing
`release_stale_gate_variant_b` action instead.

`lane` is the owning task's lane name, or `"default"` for candidates not
associated with a task (phantom sessions without a matching queue entry).

**NO_OWNER proposal (#3328).** The unowned-running sweep
(`cw.reconcile.unowned_running_acts`) also emits this event, inside
`dev_queue_lock` after its in-lock re-reads and immediately before it parks
or reverts an unbound RUNNING row that no worker owns (the
`unowned_running_row` page). There is no Session, so `session_id` is `""` and
`session_name` is `null` (as for `terminal_sibling`); `client`, `ticket_id`
and `lane` are the stored row's; `reason` is `"unowned_running_row"`;
`proposed_action` is `park_blocked_on_user` (`signal_only`, or a lane with no
resolvable policy) or `revert_task` (`auto`). Its `evidence` replaces the
shape above:

- `evidence.roster_readable`: `true`.
- `evidence.worktree_path`: the row's worktree path.
- `evidence.context_state`: `missing`, `no_attempt`, `attempt_mismatch`,
  `other_claim` or `session_absent`.
- `evidence.launch_owner_pid`: the launch marker's pid.
- `evidence.launch_owner_alive`: `false`.
- `evidence.claim_age_seconds`: a float, or `null` when `claimed_at` is
  missing or naive. Informational only, never a trigger.

`correlation_id` is the `ticket_id`. `reap_proposed_at` is not stamped (there
is no Session); the row's transition out of RUNNING is the dedup. A failed
write skips the act, which is retried next tick (ADR-0006 invariant 3).
`cw orchestrate run`'s reap drain finds no session for `""` and skips the
proposal as already resolved, so it acts on nothing: a `signal_only` park is
released only by `cw dev-queue requeue` or `cw doctor --reap` (class 5).

**Consumer note:** This event is written to the orchestrator event inbox
(`events/inbox.jsonl`) as a state-snapshot delta. It does NOT appear in the
channel-server queue-events channel; the queue-events channel only carries
actionable queue mutations.

### `task.transition`

A `TicketTask` changed status. This is the push-channel signal the orchestrator
previously hand-polled `dev_queue.json` for (RFC 0008 W1, closes #978).

**Emitter:** `transition_task_status` in `cw.dev_queue` — the single
status-authority function. Because every status write routes through it, this
event fires for **all** mutation paths (dispatch claim/complete, approve,
requeue, cancel, reconcile revert/park, etc.), not just operator commands.
**Semantics:** Emitted on every *real* status change — the emit is suppressed
when `new_status == old_status` (a re-assert of the same status stays silent).
`old_status`/`new_status` are `QueueItemStatus` values. `disposition`/`pr_url`/
`blocked_reason` reflect the task state *after* the transition (stamped on
terminal moves, cleared on PENDING/CANCELLED). `blocked_reason` (GitHub #1511)
is the `blocker.reason` off a well-formed blocked/merge_gate_blocked
AutoDevResult, `None` when the task isn't blocked or was blocked with no
blocker reason. `session_id` is the value on the task at emit time (some
callers clear it immediately *after* the transition, so it is typically still
populated here). `correlation_id` is the `ticket_id`.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "lane": "default",
  "stage": "finalize",
  "old_status": "running",
  "new_status": "completed",
  "disposition": "shipped",
  "session_id": "ab12cd34",
  "pr_url": "https://github.com/owner/repo/pull/42",
  "blocked_reason": null
}
```

### `task.stage_changed`

A `TicketTask` moved to a different pipeline stage (RFC 0008 W1, closes #978).

**Emitter:** `_emit_stage_change` in `cw.dev_queue` — a single shared
chokepoint called from `_advance_task_pointer` (`direction="advance"`),
`_stage_regress` (`direction="regress"`), and `_apply_requeue_stage`'s
forward/same-stage tail (`direction="advance"`). All three stage-pointer
mutation sites route through this one helper, so exactly one event fires per
real stage move.
**Semantics:** Guarded on `old_stage != new_stage` — a same-stage requeue
(e.g. `requeue --stage <current>`) stays silent. `direction` is a **closed**
enum: `"advance"` or `"regress"`, matching the producing function names.
`correlation_id` is the `ticket_id`.

**Ordering (UNSPECIFIED):** A stage advance/regress also transitions the task's
status to PENDING, so a single mutation emits **both** a `task.stage_changed`
and a `task.transition`. Their relative emission order within that mutation is
**unspecified** — consumers should rely on event *presence* plus
`correlation_id` (the shared `ticket_id`) to correlate them, never on ordering.
No order is pinned for future W3 consumers.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "old_stage": "plan",
  "new_stage": "impl",
  "direction": "advance"
}
```

### `task.deleted`

A `TicketTask` row was removed from the dev queue by an operator (RFC 0008 W1,
closes #978 — a row deleted mid-run previously produced no event).

**Emitter:** `remove_ticket` (`reason="operator_remove"`) and `clear_tickets`
(`reason="operator_clear"`) in `cw.dev_queue`.
**Semantics:** One event per removed **row**, not per API call — a
`remove --all` or a `clear` that removes N tasks emits N events, each carrying
that row's own `ticket_id`/`stage`/`status_at_deletion`. `status_at_deletion`
is the `QueueItemStatus` the task held when removed. `reason` is an **open**
enum — consumers MUST tolerate unknown values (the two values above are the
only ones emitted today). `correlation_id` is the `ticket_id`.

```json
{
  "ticket_id": "CW-42",
  "client": "my-client",
  "stage": "review",
  "status_at_deletion": "blocked_on_user",
  "reason": "operator_remove"
}
```

**Known legacy gap — the `ticket.*` CLI family:** The operator-command events
`ticket.enqueued`, `ticket.moved`, `ticket.reprioritized`, `ticket.approved`,
`ticket.requeued`, and `ticket.unblocked` are emitted from the CLI layer with
`correlation_id=None`
(the `ticket_id` lives only in their payloads). The three `task.*` producers
above deliberately set `correlation_id=ticket_id`; the older `ticket.*` family
was **not** retrofitted in this change to avoid touching unrelated emit sites.
Consumers that need to correlate a `ticket.*` event to a ticket must read
`payload["ticket_id"]`, not `correlation_id`.

### `task.session_adopted`

Reconcile bound a RUNNING row that had no `session_id` to the session its
claim launched (#2591). This is the row a #2502 post-launch failure leaves
when dispatch's dev-queue stamp failed: the worker runs, but no completion can
find the row.

**Emitter:** `run_unowned_running_recovery` (`cw.reconcile.unowned_running`),
on every reconcile tick, before the TIMED_OUT backstop.
**Semantics:** One event per adopted row, recorded after `dev_queue_lock`
releases and the bind is saved. A failed write is logged and swallowed: the
bind is already durable and the event is audit-only. `correlation_id` is the
`ticket_id`. Not in the default operator-forward set; no push notification.

A row is adopted only when the worktree's `cw-context.json` names the row's
client, ticket and current `attempt`, its `session_id` is a recorded session
that no other row owns, of the same client and named for the same ticket, and
that session did not start before the row's `claimed_at` (a naive timestamp
on either side is never adopted; a row with no `claimed_at` skips this
check). The bind writes exactly the fields dispatch's own spawn stamp writes,
except `stage_base_ref` (those fields clear the launch marker), and it also
clears an `?unowned_unconfirmed` note (#3328). It is not gated by
`reap_policy`: it reverts, stops and parks nothing. A row that cannot be tied
this way is never adopted; the same sweep may instead park or revert it
(`unowned_running_row`) or page it (`unowned_running_unconfirmed`). A
live worker with no recorded session is never adopted; the leaked-worker
sweep stops it once it is older than the grace window and homed in a cw
worktree base (#2670), and spares it otherwise.

| key | type | source |
|---|---|---|
| `client` | str | the row's `client` |
| `ticket_id` | str | the row's `ticket_id` |
| `lane` | str | the row's `lane` |
| `session_id` | str | the adopted session's id (the context's `session_id`) |
| `session_name` | str | the adopted session's name |
| `attempt` | int | the context's `attempt`, equal to the row's `attempts` |
| `claimed_at` | str or null | the row's `claimed_at` (ISO 8601), `null` for a row claimed before schema v44 |

```json
{
  "client": "my-client",
  "ticket_id": "CW-42",
  "lane": "default",
  "session_id": "d3c1a9e0",
  "session_name": "my-client/auto-dev/CW-42",
  "attempt": 1,
  "claimed_at": "2026-10-07T09:00:00+00:00"
}
```

### `session.liveness_changed`

**Emitter:** `record_session_liveness_changes` (`cw.reconcile.liveness`)
**Payload:**
```json
{
  "session_id": "<str>",
  "ticket_id": "<str | null>",
  "client": "<str | null>",
  "stage": "harden | plan | impl | review | finalize",
  "old_bucket": "live | stale_15m | stale_30m | stale_45m",
  "new_bucket": "live | stale_15m | stale_30m | stale_45m",
  "stale_minutes": "<float>",
  "staleness_source": "transcript | session_age"
}
```
**Semantics:** Emitted whenever a live DAEMON session's
`Session.liveness_bucket` crosses to a new value — an edge-detect latch (no
per-observation counter, unlike `idle_observation_count`): the sweep runs
every reconcile tick but only emits, and only mutates
`Session.liveness_bucket`, when the newly-classified bucket differs from
what is already persisted. Pure observation: this sweep never dispositions
a session or mutates the dev queue. `ticket_id` and `stage` are likewise
populated for a fix session (`<client>/fix-<ticket>`), attributed to its queue
row through `fix_dispatch_session_id` (#4001).

Gating mirrors the idle-watchdog sweep's 3-condition gate (DAEMON origin +
`_LIVE_STATUSES` + `surface_ref` present in the daemon's live roster) but
deliberately omits its `_has_terminal_sentinel` check — a session that
already emitted a sentinel this tick can still cross a staleness bucket
before its task routes. A session whose transcript cannot be located is
skipped for the tick (fail-open; no bucket assigned without positive
staleness evidence).

**One exception to that gate (#2417).** A DAEMON session in a live status with
no `surface_ref`, no `claude_session_id`, no `local_liveness` handle, and a
purpose other than `ORCHESTRATE` has no transcript to locate, and used to be
skipped indefinitely (reading as `live` while holding its lane slot). It is
now classified by its age since `started_at` through the same ladder and the
same per-stage floor (REVIEW defaults to 15 minutes, so that floor is the
grace period; no new setting). The transcript-age helpers, including the
sibling-transcript glob, are never consulted for it, so another worker's
`*.jsonl` in a reused worktree cannot make it look alive. Elapsed age is
evidence of unobservability, not proof of death, and the act stays
signal-only. A session with a `local_liveness` handle stays with the local
process-liveness path and is not classified here.

`staleness_source` (additive; also on `session.needs_attention` from this
sweep) says what `stale_minutes` measures: `transcript` for transcript-mtime
age (every pre-#2417 emission), `session_age` for minutes since `started_at`.
Consumers MUST tolerate unknown values.

`stage` is resolved via the owning `TicketTask.stage` (looked up through
`task_by_ticket`), **not** `Session.stage` (RFC 0005 A1, dormant). `stage`
falls back to `DEFAULT_STAGE` when no owning task is found.

Classification uses floor-suppression
(`OrchestratorConfig.liveness_buckets_minutes`, default `[15, 30, 45]`
minutes, and the per-stage `liveness_first_bucket_by_stage` override): a
stage's effective floor is the entry point below which a session is always
`live`, regardless of the global thresholds. Per-stage floors may raise the
entry point above a global threshold, in which case that threshold's rung
is entirely swallowed and simply never emitted for that stage — labels
always keep their global-threshold identity (`stale_15m`/`stale_30m`/
`stale_45m` never get renamed or reassigned to a different minute value);
only the entry point moves. For example, an IMPL session with a 35-minute
floor (default global stale_30m threshold is 30) ascends straight from
`live` (<35m) to `stale_15m` (>=35m, <45m) — it never emits `stale_30m`,
since 30 < 35 is unreachable once the floor has already been crossed.
`stale_45m` needs no such guard: it is always the top rung, so crossing it
is correct regardless of where the floor sits.

The IMPL 35-minute floor (and the 15/30/45-minute global ladder) are derived
from empirical stage-timing baselines (wiki `cw-stage-timing-baselines-2026-07-05`,
n=739 legs): p95 intra-session gap ≤1m in every stage; IMPL p99 gap 31m vs
REVIEW p95 9m; real session deaths cluster ≥60m. The IMPL floor sits above its
p99 gap so normal idling doesn't cross into `stale_15m`.

`stale_minutes` mirrors the existing `elapsed_seconds` convention (float,
not integer) used elsewhere in this file, derived from
`_transcript_age_seconds` divided by 60 (or, when `staleness_source` is
`session_age`, from the seconds since `started_at`).

`correlation_id` is the `ticket_id` when resolvable, `null` otherwise.

### `guard.busy_wait_blocked`

**No longer emitted (#4596):** the `cw guard-busy-wait` hook that emitted this
was removed. The type stays so event history written before then still loads.
**Payload:**
```json
{
  "client": "<str | null>",
  "lane": "<str | null>",
  "reason": "bare_noop | bare_sleep | repeat_threshold | process_scan_wait",
  "command_hash": "<str>",
  "repeat_threshold": "<int | null>",
  "window_seconds": "<int | null>"
}
```
**Semantics:** One event per Bash call the guard blocked. `reason` names the
rule: `bare_noop` for a bare `true`/`:`, `bare_sleep` for a bare `sleep N`,
`repeat_threshold` for the same command repeated past the configured count, and
`process_scan_wait` (#3029) for a `while`/`until` loop that called `pgrep` or
`pidof`. `repeat_threshold` and `window_seconds` are `null` for the other three
reasons. `command_hash` is a truncated SHA-256 of the whitespace-normalized
command, not its text.

`correlation_id` is the worker's cw `session_id`, or `null`.

### `guard.background_tool_refused`

**No longer emitted (#4596):** the `cw background-tool-guard-pre` hook that
emitted this was removed. The type stays so event history written before then
still loads.
**Payload:**
```json
{
  "tool_name": "Bash | Monitor",
  "client": "<str | null>",
  "lane": "<str | null>",
  "ticket_id": "<str | null>",
  "agent_id": "<str>"
}
```
**Semantics:** One event per backgrounded Bash call (`run_in_background: true`)
or Monitor call the guard refused in a headless worker. `tool_name` names the
tool. `agent_id` is the calling subagent's id, and is omitted when the payload
had none.

`correlation_id` is the worker's cw `session_id`, or `null`.

### `concierge.recovered`

**Emitter:** `run_concierge_recoveries` (`cw.reconcile.concierge`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "recipe": "false_park_requeue | park_marker_poison_clear | cancelled_row_restore",
  "evidence": "<dict>"
}
```
**Semantics:** RFC 0008 capstone (#1015). Emitted **before** the corresponding
mutation for every recovery the mechanical recovery reactor performs — the
event is durably recorded even if the subsequent task/session write fails,
so the decision trace survives a partial write. Audit-trail only: **not**
forwarded to the operator-attention channel by default (see
`operator.escalation` below, and Q3 in the design notes) — an operator does
not need paging for a mechanical, non-destructive recovery.

Gated entirely behind `OrchestratorConfig.concierge_enabled` (default
`false`) and, per-recipe, `OrchestratorConfig.concierge_recoveries`. See
[`config/CONFIG_REFERENCE.md`](../config/CONFIG_REFERENCE.md) and
[`docs/dispatch-runbook.md`](dispatch-runbook.md)'s "Concierge & Watchdog"
section for the 3 recipes' preconditions.

`evidence` is recipe-specific (e.g. `disposition`/`attempts`/`session_id` for
`false_park_requeue`; `paused_status`/`consecutive_salvage_skips`/
`session_id` for `park_marker_poison_clear`; `worktree_path`/`default_branch`
for `cancelled_row_restore`).

`correlation_id` is the `ticket_id`.

### `concierge.recovery_backoff_armed`

**Emitter:** `_act_on_false_park_candidates` (`cw.reconcile.concierge.false_park`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "recovery_count": "<int>",
  "next_eligible_at": "<ISO 8601 timestamp>",
  "session_id": "<str | null>"
}
```
**Semantics:** GitHub #1030. Emitted from recipe 1 (`false_park_requeue`)
when the candidate's session shows the dead-on-arrival signature — its
transcript's last write lands within seconds of spawn (active lifespan
< 120s), meaning the *previous* mechanical recovery churned against the
account session limit rather than helping. **The PENDING requeue always
proceeds** on this detect — nothing about the current cycle's action is
suppressed or vetoed (contrast `session.park_vetoed` above, which
accompanies zero mutation). This event only records that
`TicketTask.false_park_recovery_count` and
`false_park_recovery_next_eligible_at` were stamped, deferring the *next*
false-park detection cycle for this ticket by an exponentially increasing
window (5 minutes initially, doubling up to a 1-hour cap). Once that window
elapses, the recipe's detect phase considers the row again as normal.

Emitted before the unconditional `concierge.recovered` event, in the same
act-phase pass, for the same candidate.

Missing evidence (no session record for the ticket, or an unlocatable
transcript) never arms this backoff — only positive evidence of an instant
death does; a row with missing evidence keeps churning under the #1015
escalation latch's existing backstop instead.

`correlation_id` is the `ticket_id`.

### `concierge.hook_context_conflict_refused`

**Emitter:** `_act_on_false_park_candidates` (`cw.reconcile.concierge.false_park`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "recipe": "false_park_requeue",
  "session_id": "<str | null>"
}
```
**Semantics:** GitHub #1674. Emitted from recipe 1 (`false_park_requeue`)
when the row's currently-resolved session is the exact session already
recorded on `TicketTask.hook_context_conflict_session_id` — the session whose
still-live `.claude/cw-context.json` made the last spawn attempt raise
`HookContextConflictError` — and that session's status is still non-terminal.
**The PENDING requeue is skipped entirely** on this detect: unlike
`concierge.recovery_backoff_armed` above (which defers only the *next* cycle
and still requeues now), respawning here cannot succeed until the session is
closed, so requeuing would burn another `attempts` increment for nothing. No
task or session field is mutated — the row keeps its disposition and stays
escalation-eligible exactly like a ceiling-refused row.

Audit-only: **not** forwarded to the operator-attention channel, matching its
`concierge.*` siblings. Deliberately **not** latched either (contrast
`operator.escalation`'s one-shot `escalation_fired_at`) — it re-fires on
every reconcile pass for as long as the row stays parked against the same
conflicting session, which costs one event line and keeps the evidence
current.

Clears when the conflicting session goes terminal — `cw spawn close
--confirmed-dead <id>` flips its status without changing its id, so the
refusal predicate goes False on the next cycle — or when a newer session
supersedes it by id. Any successful spawn also wipes the recorded id.

`correlation_id` is the `ticket_id`.

### `operator.escalation`

**Emitter:** `run_escalation_sweep` (`cw.reconcile.escalation`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "status": "blocked_on_user | awaiting_operator_signoff | failed",
  "disposition": "<str | null>",
  "lane": "<str>",
  "stage": "harden | plan | impl | review | finalize",
  "parked_at": "<ISO 8601 timestamp>",
  "elapsed_minutes": "<float>",
  "trigger": "timer"
}
```
**Semantics:** This event is a synthetic timer. It does **not** mean a worker
requested help: it fires purely because `ESCALATION_PARK_MINUTES` (45)
elapsed since the ticket entered the escalation-eligible set, with no
worker-side signal of any kind. Read it as "this parked row has gone
unattended for 45 minutes", not "an agent is asking for a human".

`trigger` (#1680) records why the event fired. Currently the only value
emitted is `timer` (the flat 45-minute clock elapsed). A worker-initiated
value is not implemented and is not named here; consumers must tolerate
additional values appearing in future. The field is additive and the event
name is unchanged.

RFC 0008 capstone (#1015). Fires exactly once per parked
episode: a task entering the escalation-eligible set gets
`TicketTask.escalation_parked_at` stamped (no event yet); once
`now - escalation_parked_at >= 45` minutes (`ESCALATION_PARK_MINUTES`, a flat
threshold — NOT per-stage, unlike the liveness sweep above), this event
fires and `escalation_fired_at` is stamped so it never re-fires for the same
episode. Both fields clear together via the `transition_task_status` seam
(`cw.dev_queue`) when the row leaves the eligible set, so a fresh parked
episode always starts the clock over.

The escalation-eligible set is a two-branch formula, not a single
disposition list: a `BLOCKED_ON_USER` row is eligible only for disposition
∈ {`ambiguities_pending_resolution`, `plan_pending_approval`,
`review_pending_approval`, `stalled_retry_cap_parked`}, while
`AWAITING_OPERATOR_SIGNOFF`/`FAILED` rows are eligible regardless of
disposition. `premises_pending_verification` is deliberately excluded.

Runs **unconditionally** every reconcile tick (not gated by
`concierge_enabled`) and is also directly callable from `cw watchdog tick`
(see `docs/dispatch-runbook.md`) — it needs no `sessions_lock`, so it fires
even when the dispatch loop itself is down.

Added to the operator-channel's default forward set (unlike
`concierge.recovered` above) — this is the operator-facing "parked row has
gone unattended" signal, derived from the timer alone.

`correlation_id` is the `ticket_id`.

### `sentinel.stage_mismatch`

**Emitter:** `_route_staged_decision` (`cw.dispatch`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "session_id": "<str | null>",
  "expected_stage": "harden | plan | impl | review | finalize",
  "sentinel_stage_reached": "<str>"
}
```
**Semantics:** GitHub #1019 (the #986 incident: a late/replayed sentinel from a
previous leg was routed against whatever stage the row currently held).
`_route_staged_decision` is the single advance authority shared by the
consume path (`apply_staged_decision`) and reconcile's emitted-sentinel
router (`_apply_sentinel_to_task`, including the #918 late-sentinel rescue
arm) — the guard runs once there rather than being duplicated in either
caller. `expected_stage` is `task.stage` at the moment of the check;
`sentinel_stage_reached` is the sentinel's raw `stage_reached` value, mapped
against `expected_stage` via `_STAGE_REACHED_TO_STAGE`. A `Stage.HARDEN` task
always mismatches by construction — HARDEN has no legitimate
`stage_reached` counterpart (RFC 0005 A1, dormant stage).

A missing or `None` `stage_reached` (e.g. a `BlockedResult`-derived payload,
which has no such field) bypasses the guard entirely and never fires this
event — Rule 1-6 routing proceeds unchanged.

On mismatch this is a true no-op: no status transition, and callers that
gate on `_route_staged_decision`'s `False` return skip `save_dev_queue`
entirely. The row stays in whatever status it holds (`RUNNING`,
`BLOCKED_ON_USER`, or `AWAITING_OPERATOR_SIGNOFF`) and remains routable by
the next legitimate sentinel or operator action.

When the refused sentinel came from the local dead-process harvest (#2490),
the session is provably dead, so no later sentinel can arrive. A single
`session.needs_attention` with
`paused_status=sentinel_stage_mismatch_dead_session` is emitted, and only after
it the refusal is latched on the session (so this event no longer repeats every
tick); a failed page write leaves the session un-latched and it is retried.
The idle, stalled and phantom sweeps do the same since #2513: the phantom
sweep pages `sentinel_stage_mismatch_dead_session` (the worker has exited), and
the idle and stalled sweeps page `sentinel_stage_mismatch_live_session` (the
worker is still in the daemon roster).

`correlation_id` is the `ticket_id`.

### `sentinel.race_miss`

**Emitter:** `_apply_sentinel_to_task` (`cw.reconcile._shared`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str | null>",
  "session_id": "<str>",
  "excluded_status": "<str | null>"
}
```
**Semantics:** GitHub #1692. `_apply_sentinel_to_task`'s task lookup matches a
same-ticket/session task, but that task's status is already outside
`OCCUPIED_LANE_STATUSES` — a concurrent caller (most plausibly a reconcile
idle/phantom sweep salvaging the same emitted sentinel via
`ROUTE_EMITTED_SENTINEL`) already landed the task terminal while this call's
own lookup was blocked on `dev_queue_lock()`. `excluded_status` is the raced
task's status at the moment of the miss (e.g. `failed`, `completed`). `client`
is the raced task's `client` field, matching the sibling
`sentinel.blocked_result_requeued` payload below.

Round-2 (#1692): this event fires **only** when `excluded_status` is
genuinely terminal (`COMPLETED`, `FAILED`, or `CANCELLED` — the same
`_GENUINELY_TERMINAL_QUEUE_STATUSES` set that gates `task_already_terminal`
on `SentinelRouteOutcome`). A non-terminal excluded match (`PENDING`) is
redispatch-eligible, not a race, and emits nothing — only the `WARNING` log
line fires for it.

Sibling to `sentinel.stage_mismatch` above (same emitter family, same
"a `routed=False` refusal needs a durable trace, not just a log line"
purpose), but a distinct cause and a distinct caller obligation: a
stage-mismatch refusal must leave the session untouched (a still-advancing
worker may legitimately produce a later, matching-stage sentinel), while a
raced-to-terminal task will never be given another leg by any dispatch path
under this exact `session_id` — so the Stop-hook call site
(`cw.cli.stop_hook`) completes the now-leaked session on this cause instead
of leaving it orphaned; cw does not end a session on elapsed time. This
event is therefore a diagnostic trail of *why* the session was auto-healed,
not an operator page — like `sentinel.stage_mismatch`, deliberately NOT added to
`_DEFAULT_OPERATOR_EVENT_TYPES`.

The two reconcile-driven callers of `_apply_sentinel_to_task`
(`cw.reconcile.idle._mutations`, `cw.reconcile.phantom._mutations`) and the
LOCAL-DAEMON git-harvest reaper (`cw.reconcile.local`) still leave their
session untouched on this same race (their own existing behavior, unchanged
by this ticket) — tracked for a follow-up fix in issue #2140. This event
fires from all four call sites; only the Stop-hook one currently acts on
`task_already_terminal`.

`correlation_id` is the `ticket_id`.

### `session.stop_continued`

**Emitter:** `maybe_continue_headless_turn` (`cw.cli.stop_hook.continuation`)
**Payload:**
- `session_id`, `session_name`, `client`: the Stop-hook session's identity
- `ticket_id`: the dev-queue row's ticket
- `claude_session_id`: the Stop-hook payload's `session_id`
- `stage`, `lane`: the row's stage and lane at the moment of the continuation
- `continuation`: the 1-based count after the increment
- `cap`: `MAX_STOP_CONTINUATIONS` (2)

`correlation_id` is the `ticket_id`.

The event means the continuation was **decided and persisted**: the row's
`stop_continuations` was incremented in the dev queue before the `block`
decision was printed on stdout. It does not mean Claude Code delivered or
honoured the block. A crash between the persist and the print records one
continuation that was never delivered. See `docs/session-disposition.md`
§6f for when a continuation is sent.

Non-paging audit record. Deliberately not an operator-forward default
(`_DEFAULT_OPERATOR_EVENT_TYPES`).

### `session.stop_hook_early_return`

**Emitter:** `record_stop_early_return` (`cw.cli.stop_hook.early_return`),
called from `signal_stop` (`cw.cli.stop_hook.command`) (#4034)
**Payload** (closed key set; every key is always present):
```json
{
  "reason": "<str>",
  "session_id": "<str>",
  "session_name": "<str | null>",
  "client": "<str | null>",
  "ticket_id": "<str | null>",
  "claude_session_id": "<str | null>",
  "session_status": "<str | null>",
  "background_task_count": 0,
  "cwd": "<str>"
}
```
- `reason`: one of the reasons below.
- `session_id`: the cw session id from `cw-context.json`.
- `session_name`, `session_status`: the session as it was when the
  hook decided; null only for `session_not_found`.
- `client`, `ticket_id`: from `cw-context.json`; null when absent or not a
  string.
- `claude_session_id`: the Stop-hook payload's `session_id`, or null.
- `background_task_count`: `len(background_tasks)` from the hook payload, 0
  when it carries none. Idle teammates are counted.
- `cwd`: the hook payload's `cwd`.

`correlation_id` is the `ticket_id`, else the `session_id`.

Reasons (the log level is the pinned logger `cw.cli.stop_hook`'s; "event"
means persisted for a known session):

- `gate_job_running` (INFO, event): a headless session with nothing staged
  still has a live gate job (`.claude/scripts/gate_job.py`) in its worktree,
  so the hook blocks the turn from ending and names the oldest job's poll
  command. It is checked before `background_tasks_pending`, whatever
  `background_task_count` is, and is not capped by the continuation counter
  (#4267).
- `background_tasks_pending` (INFO, event): the pre-lock deferral while
  `background_tasks` is non-empty and nothing is staged. Session identity comes from
  a lockless `sessions.json` read. Not recorded when the result is already
  routed and only finished teammates remain (#4597): that Stop completes the
  session.
- `session_not_found` (WARNING, event) means the hook names a missing session.
- `session_settled` (INFO, event) means the
  session is already COMPLETED, TIMED_OUT or IDLE.
- `stale_claude_session` (INFO, event): the hook came from a Claude process
  other than the session's own worker. That is a stale worker's late hook
  (#285), a `claude -p` reviewer, or any Claude Stop hook in a worktree that a
  codex or opencode session owns (#4595). It is checked before the spawn-stamp
  writes and the gate-job block, and nothing is changed.
- `routed_background_tasks_pending` (INFO, event): a staged result routed
  while `background_tasks` was still pending (#2458). A list holding only
  finished teammates is not pending (#4597).
- `landed_terminal` (INFO, event), `parked_abandoned` (INFO, event),
  `stage_mismatch_refused` (WARNING, event), `sentinel_unroutable` (WARNING,
  event), `no_sentinel_deferred` (INFO, event): the `rescued is None` bails,
  in that precedence. Each keeps its own existing page or daemon stop.

Five identity-less reasons are logged only, never persisted, because no cw
session id is known yet: `stdin_unreadable`, `cwd_missing`,
`context_unreadable` and `context_session_id_invalid` (WARNING), and
`context_missing` (DEBUG, the expected case for a non-cw session).

Volume: at most one row per Stop-hook firing of a DAEMON session, which
happens once per turn boundary. There is no dedupe; the inbox's own
auto-prune retention (`event_inbox_retention_bytes` /
`event_inbox_retention_count`) bounds growth. Recording is fail-open: a
failed write is logged at WARNING and never blocks the hook or skips its page
or stop. See `docs/session-disposition.md` §6h.

Non-paging audit record. Deliberately not an operator-forward default
(`_DEFAULT_OPERATOR_EVENT_TYPES`).

### `worktree.setup`

**Emitter:** `record_setup` (`cw.worktree_setup`), called from
`cw worktree setup` (#4389). Dispatch's own setup records none.
**Payload** (every key is always present):
- `client`: the client name.
- `worktree`: the worktree's resolved root, or the current directory when it is
  not in a git worktree.
- `outcome`: `started` before the commands run, then `ready` or `failed`. A
  refusal writes only `failed`. A `started` with nothing after it was
  interrupted or is still running; it is not a failure.
- `exit_status`: the command's exit status (0 `ready`, 1 `failed`, 3 refused),
  null for `started`.
- `detail`: the failure or refusal message, else null. Never command output.

There is no `correlation_id`. Recording is best effort: a failed write is logged
at WARNING, the command prints `"recorded": false`, and its exit status is
unchanged. `cw worktree setup --status` and `cw doctor` read these events; one
that auto-prune has archived is no longer seen.

Non-paging audit record. Deliberately not an operator-forward default
(`_DEFAULT_OPERATOR_EVENT_TYPES`).

### `dispatch.scope_routing_decision`

**Emitter:** `_route_scope_gated_approval`, `_route_stage_success`,
`_walk_stage_pointer_forward` (`cw.dispatch.routing`); `_approve_ticket_locked`
(`cw.dev_queue.approval_audit`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "scope_hint": "<str | null>",
  "sentinel_tier": "<str | null>",
  "resolved_tier": "<str | null>",
  "rule": "Rule 1 | Rule 3 | stage_walk | gate_release",
  "disposition": "<str | null>",
  "approver_kind": "operator | recipe | null",
  "reviewed_sha": "<str | null>",
  "review_approval_before": {
    "approved_at": "<ISO timestamp | null>",
    "approver_kind": "operator | recipe | null",
    "reviewed_sha": "<str | null>"
  },
  "review_approval_after": {
    "approved_at": "<ISO timestamp | null>",
    "approver_kind": "operator | recipe | null",
    "reviewed_sha": "<str | null>"
  }
}
```
`approver_kind` and `reviewed_sha` (GitHub #2767) are present only on the
`"gate_release"` emissions. They carry the review approval that this
`_approve_ticket_locked` call stamped on the row (`operator` for
`cw dev-queue approve`, `recipe` for a gate recipe), and both are null when the
call stamped none: a PLAN approve and the `finalize_hold_branch` and
`plan_requeued` branches (the `signoff_branch` re-route carries what it just
stamped; the later approve that clears the signoff gate emits no event).
`reviewed_sha` is also null when the review sentinel carried no reviewed head.
`review_approval_before` and `review_approval_after` preserve the complete
approval record around the mutation, including its timestamp. The gate-release
event for a REVIEW approval is written before the queue row, so a failed audit
write refuses the approval rather than leaving a durable review approval without
its audit trail.
`_stage_regress` clears the row's record, so this event is the record of who
approved which reviewed head that survives a regress. The three
`cw.dispatch.routing` emitters do not carry these keys.
**Semantics:** GitHub #1617. An operator/queue-set `scope_hint` of `"large"`
is meant to force an approval gate at the REVIEW->FINALIZE boundary
regardless of which sentinel status a worker emits, but nothing recorded
*why* a gate did or did not fire -- diagnosing a historical bypass required a
forensic sweep across raw dev-queue state. This event closes that gap:
emitted at every scope-gate-relevant routing decision, capturing the
sentinel's own self-reported `scope.tier`, `task.scope_hint`, the tier
`_resolve_scope_tier` actually resolved (escalate-only: either input being
`"large"` wins), which of the four call sites made the decision, and the
resulting disposition.

`rule` identifies the call site: `"Rule 1"` (`_route_scope_gated_approval`,
the scope-gated-approval statuses' pre-existing reference implementation),
`"Rule 3"` (`_route_stage_success`, the `stage_complete`/`shipped` bypass this
ticket closes), `"stage_walk"` (`_walk_stage_pointer_forward`'s REVIEW rung,
the second bypass this ticket closes -- a sentinel whose mapped stage lands
past REVIEW in one hop, e.g. the Checkpoint-3a-headless-auto-continue shape),
or `"gate_release"` (`_approve_ticket_locked`, `cw dev-queue approve` -- see
below).

For the three `cw.dispatch.routing` sites, `disposition` is `task.disposition`
read immediately after the site's mutation -- so it is the literal
sentinel-status-derived value on Rule 1's approval-gate park (e.g.
`"review_pending_approval"`), `"approval_gate"` (the `_APPROVAL_GATE_REASON`
constant) on Rule 3/stage_walk's new scope_hint-gate park,
`"finalize_gate_held"`/`"signoff_gate"` on the two pre-existing REVIEW gates,
or `null` on an ordinary unparked advance (a non-terminal
`transition_task_status` call clears disposition). For the `"gate_release"`
site, `disposition` is instead a literal naming which of
`_approve_ticket_locked`'s four branches fired --
`"finalize_hold_branch"` | `"signoff_branch"` | `"plan_requeued"` | `"advanced"` --
because that function's force-hold branch performs **no mutation at all**
(the row stays parked exactly as it is), so `task.disposition` would not
reflect it there.

`_approve_ticket_locked` is deliberately **excluded** from the scope_hint
park-decision gate itself (D4): it is a gate-release site, and applying the
gate there would re-park the exact ticket the operator is releasing. It is
still covered by this audit event, sourcing `sentinel_tier`/`resolved_tier`
from the owning session's `last_result` (that site has no `last_result`
parameter of its own, unlike the three `routing.py` sites).

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`
(`orchestrator_config/operator_forward.py`) -- this is an audit/diagnostic trail, not an
operator alert, and it fires on effectively every stage transition for every
ticket (Rule 1 and Rule 3 both emit unconditionally on every call, not only
when a gate fires) -- far higher volume than any currently-forwarded member.

`correlation_id` is the `ticket_id`.

### `requeue.review_delivery_degraded`

**Emitter:** `requeue_ticket` in `cw.dev_queue.requeue` (deliverability
resolved by `_review_reentry_deliverable`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "reason": "<str>",
  "backend": "<str>",
  "tracker": "<str | null>"
}
```
**Semantics:** GitHub #1730. Emitted when a requeue lands the ticket at
`Stage.REVIEW` — genuinely a review-stage re-entry of a previously-parked
ticket, the moment an operator's tracker send-back comment is supposed to
reach the reviewer — but the resolved REVIEW-stage executor backend cannot
deliver operator tracker comments: `codex` paired with any tracker other
than `github-issues`, or a backend with no comment-delivery path at all
(`claude-native` always delivers). Namespaced by its owning module
(`dev_queue/requeue/`), same convention as `dispatch.scope_routing_decision`.
This DEGRADES rather than blocks — `requeue_ticket` proceeds with the
requeue regardless (`_apply_requeue_stage` in `requeue/stage_gate.py` documents the asymmetry: impl hard-exits on
a missing plan, review/finalize degrade; #1730/#1717 comment 6 rejected a
hard-fail guard here) — making this event the *only* signal that the
operator's send-back never reached the reviewer. `backend`/`tracker` are
always populated (even when deliverable, since the caller resolves them
unconditionally) so they thread verbatim into this payload without a second,
possibly-drifting resolution call. `correlation_id` is the `ticket_id`.
Unlike `dispatch.scope_routing_decision`, this **is** in
`_DEFAULT_OPERATOR_EVENT_TYPES` — an automated pipeline action proceeding
with no operator confirmation of delivery is attention-worthy, and it has no
companion "delivery succeeded" event to pair with (self-contained).

### `review.verdict_comment_skipped`

**Emitter:** `emit_verdict_comment_skipped` in `cw.codex_review_signals`,
called by the producer only when no outbox entry was created: from
`_post_daemon_verdict_comment` in `cw.codex_review_persist` (both Step 4b call
sites in `cw.codex_background`). Codex PLAN and FINALIZE no longer call it: their
turns post their own comments, so `kind: plan` appears only in events from before
#4601 and `kind: pr_link` only in events from before #4604. A codex REVIEW lane
that runs one session per round (#4603, #4702) enqueues no verdict, codex-built or
Claude-built. This also applies to an engine skill without a manifest (#4712).
The session reports delivery errors in `post_failure_reason`.
Only a per-role or manifest lane emits this event. Since RFC 0019 O3 (#3707) the
comment is enqueued and delivered by the outbox drain; this event is the
producer-side "nothing enqueued" record. Before O3 it also covered the
tracker-IO turn (#3057), now retired. Historically it was emitted whenever a
non-GitHub tracker received no inline post. Its `reason` is closed:
`outbox_enqueue_failed`, `plan_refused`, `body_too_long`, `free_text_ticket`,
`already_posted`. `entry_id` is the existing entry for `already_posted` and
`null` otherwise. `already_posted` means an entry with this marker already
exists (pending or terminal); the event does not carry its state.
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "tracker": "<str>",
  "backend": "codex",
  "kind": "verdict | unparseable | plan | pr_link",
  "reason": "outbox_enqueue_failed | plan_refused | body_too_long | free_text_ticket | already_posted",
  "artifact_path": "<str | null>",
  "reviewed_sha": "<str | null>",
  "session_id": "<str>",
  "entry_id": "<str | null>"
}
```
**Semantics:** A codex verdict (`kind: verdict` or `unparseable`), PLAN or park
comment (`kind: plan`, before #4601 only), or FINALIZE PR-link comment (`kind: pr_link`) was not
enqueued. `outbox_enqueue_failed` covers a validation, storage, or operating
system failure; `plan_refused` covers planner refusal; `body_too_long` covers
the outbox body caps; `free_text_ticket` means FINALIZE had no usable ticket;
and `already_posted` means an entry with the marker was already enqueued.
`entry_id` is null unless an existing entry is available for
`already_posted`. `artifact_path`, `reviewed_sha`, and `session_id` retain the
producer context for the verdict or plan operation. The producer slug and
marker identify the enqueued content; the outbox delivery events report its
eventual state. `correlation_id` is the `ticket_id`. In
`_DEFAULT_OPERATOR_EVENT_TYPES`, this producer-side non-enqueue event remains
forwarded; the historical unverified event is no longer in the default set.

### `review.verdict_comment_unverified` — historical (RFC 0019 O3, #3707)

**Emitter:** none since O3. The emitter (`emit_verdict_comment_unverified`) was
called from the tracker-IO path, which O3 retired. Delivery uncertainty is
reported by the outbox's `outbox.entry_unverified` event. Until O3 the member was
in `_DEFAULT_OPERATOR_EVENT_TYPES`; it is not now. The payload below is kept for
reading old logs. It was emitted when the tracker-IO turn's outcome is `POSSIBLE` or `CONFIRMED` but not verified
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "tracker": "<str>",
  "backend": "codex",
  "kind": "verdict | unparseable | plan | pr_link",
  "reason": "<TrackerIoReason>",
  "artifact_path": "<str | null>",
  "reviewed_sha": "<str | null>",
  "session_id": "<str>",
  "public_state": "possible | confirmed",
  "posted": [{"index": 1, "comment_id": "<str>", "url": "<str>"}],
  "marker_survived": "<bool | null>"
}
```
**Semantics:** GitHub #3057 (RFC 0018 A2). The `review.verdict_comment_skipped`
keys, plus what the tracker-IO turn may have made public. `public_state` is
`possible` when the turn timed out (`turn_timeout`), exited nonzero
(`turn_exit_nonzero`; a `-c mcp_servers.<name>` override naming a server no
config layer defines makes codex abort at config load, which looks the same)
or left an unparseable result (`result_unparseable`); `turn_exception` means
the turn raised after launch; `posted` is then empty.
It is `confirmed` when the agent returned comment ids but its report failed
verification: `ticket_mismatch` (the echoed ticket id, or a returned URL, does
not name the ticket), `ids_count_mismatch`, `ids_out_of_order`,
`id_malformed`, `id_duplicate`, `url_mismatch` (a URL that does not contain
its comment id), `readback_mismatch` or `readback_missing`; also
`tool_unavailable` or `turn_reported_failure` when ids came back anyway.

The verification is **self-attested**: the ids, URLs and read-back windows
are model-echoed and are not proof of delivery; cw Python never reads the
tracker (ADR-0013). The read-back covers only the first and last 200
characters of each stored comment, so content appended or altered in the
middle of a part cannot be detected, and a tracker-side markdown
normalisation can produce `readback_mismatch` on a faithful post.
`marker_survived` records whether every stored tail still ends with
`<!-- cw-agent-authored -->` (`null` with no parts); it is never enforced.

cw never retries a post. On this event the operator reads the ticket for a
duplicate or stray comment before any re-run. Emitted after Step 4 and
best-effort: it never holds the row or changes the persisted result (the
durable worktree artifact is already written). A verified post emits `review.verdict_comment_posted` (below) instead of this event and
logs its ids at info. `correlation_id` is the `ticket_id`. In
`_DEFAULT_OPERATOR_EVENT_TYPES`.

### `review.verdict_comment_posted` — historical (RFC 0019 O3, #3707)

**Emitter:** none since O3 (`emit_verdict_comment_posted` was removed with the
tracker-IO path). The outbox's `outbox.entry_delivered` event is the audit
record now. The payload below is kept for reading old logs. It was emitted after a tracker-IO turn's self-attested verification succeeded
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "tracker": "<str>",
  "backend": "codex",
  "kind": "verdict | unparseable | plan | pr_link",
  "posted": [{"index": 1, "comment_id": "<str>", "url": "<str>"}],
  "reviewed_sha": "<str | null>",
  "session_id": "<str>",
  "posted_at": "<ISO-8601 str>",
  "content_sha256": "<hex str>",
  "artifact_path": "<str | null>"
}
```
**Semantics:** GitHub #3057 (RFC 0018 A2). This append-only audit record
contains the ticket, model-reported part/comment ids, client, session,
reviewed SHA, posting timestamp and a hash of the marked, redacted bodies as
sent (one body hashes to itself; several bodies join with a newline before
hashing; a GitHub post hashes the marked comment body it posted). The hash
was of the pre-redaction text before #3353, so events older than that change
carry the old definition with no discriminator. The event records cw's
verification result; it is not independent proof of
delivery. It is not forwarded by default. `correlation_id` is the `ticket_id`.

### `review.operator_context_undelivered` — historical (RFC 0019 T2, #3712)

**Emitter:** none since T2 (`undelivered_operator_context` was removed: a
review now binds comments from the ticket snapshot on every tracker, and a
snapshot problem is `ticket.snapshot_degraded`). The payload below is kept for
reading old logs. It was emitted by `_run_codex_review_and_complete` in
`cw.codex_background`, right after the executor-blocked marker is saved and before Step 3.
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "tracker": "<str>",
  "backend": "codex",
  "undelivered": ["operator_comments", "voided_findings", "settle_markers"],
  "operator_constraints_source": "row | tracker_unreadable",
  "row_constraints": 0,
  "row_dispositions": 0,
  "session_id": "<str>"
}
```
**Semantics:** GitHub #3055 (RFC 0018 S3, Case B). A codex review is starting
on a client whose tracker is not GitHub, or is unset (`tracker: "unset"`), so
the review-context loaders cannot read the ticket's comments: the operator's
free-text comments, the voided-findings block (#1814) and settle markers do not
reach the reviewer. The loaders stay pure; this run-level event is the signal,
once per session. `row_constraints` counts every `operator_constraints` entry
on the row (operator and plan-derived) and `row_dispositions` the row's
`finding_dispositions`; those do reach the review. `operator_constraints_source`
is `row` when the row carries constraint entries and `tracker_unreadable`
otherwise (the five values are those of `Review.operator_constraints_source`).
Best-effort: a failed write logs one warning and never aborts the review.
`correlation_id` is the `ticket_id`. It left `_DEFAULT_OPERATOR_EVENT_TYPES`
at T2. Relation to `requeue.review_delivery_degraded`: that event covers a REVIEW
**re-entry** by requeue (the send-back comment never reaches the reviewer);
this one covers the **first entry** of every codex review on such a tracker.
A requeued codex review on a Linear client emits both.

### `outbox.entry_delivered`

**Emitter:** `cw.outbox_drain` (`cw outbox drain`, run by hand or launched by
the dispatch tick), after it settles an entry `delivered`
**Payload:**
```json
{
  "client": "<str>",
  "ticket": "<str>",
  "role": "tickets | knowledge | code_host | chat",
  "marker": "<str>",
  "producer": "<str>",
  "entry_id": "<32 hex>",
  "reason": "<OutboxReason value>",
  "posted": [{"index": 1, "url": "<str>"}],
  "held": false
}
```
**Semantics:** GitHub #3706 (RFC 0019 O2). The drain posted every missing part
of the entry and each read back (`reason: posted`), or one comment listing
already carried every part's `<!-- cw-outbox:<marker>:<i>/<n> -->` line
(`reason: marker_already_present`, `posted: []`). `posted` lists the parts
posted in this run, 1-based. The payload never carries body text. Audit only:
not forwarded by default. `correlation_id` is the `ticket`. Every outbox event
is best-effort: a failed write logs one warning and never changes the entry.

### `outbox.entry_unverified`

**Emitter:** `cw.outbox_drain`, on every settle to `unverified`, including a
re-check that stays `unverified`
**Payload:**
```json
{
  "client": "<str>",
  "ticket": "<str>",
  "role": "tickets | knowledge | code_host | chat",
  "marker": "<str>",
  "producer": "<str>",
  "entry_id": "<32 hex>",
  "reason": "readback_unverified | readback_mismatch",
  "posted": [{"index": 1, "url": "<str>"}],
  "held": false
}
```
**Semantics:** GitHub #3706. A part may be public but is not confirmed: a part
failed after an earlier one was posted or was already present, `gh` timed out
or could not run (outcome unknown), it printed no comment URL, the read-back
never found the comment (`readback_unverified`), or the read-back text differed
(`readback_mismatch`). An entry claimed from `unverified` is never returned to
`pending` (that would re-post blind). The next drain re-checks it against one
listing and posts only the parts whose marker line is missing. A binding-level
fault (see `outbox.entry_pending`) re-settling an `unverified` entry emits this
once per entry per episode. Forwarded by default. `correlation_id` is the
`ticket`.

### `outbox.entry_skipped`

**Emitter:** `cw.outbox_drain`, after its claims, for each entry the store
settled `failed/body_unreadable` during this run
**Payload:**
```json
{
  "client": "<str>",
  "ticket": "<str>",
  "role": "tickets | knowledge | code_host | chat",
  "marker": "<str>",
  "producer": "<str>",
  "entry_id": "<32 hex>",
  "reason": "body_unreadable",
  "posted": [{"index": 1, "url": "<str>"}],
  "held": false
}
```
**Semantics:** GitHub #3706. The entry's body file was missing or did not match
its record when it was claimed, so the store settled it terminal and the drain
does not retry it. Forwarded by default. `correlation_id` is the `ticket`.

### `outbox.entry_pending`

**Emitter:** `cw.outbox_drain`, when it releases an entry back to `pending`
**Payload:**
```json
{
  "client": "<str>",
  "ticket": "<str>",
  "role": "tickets | knowledge | code_host | chat",
  "marker": "<str>",
  "producer": "<str>",
  "entry_id": "<32 hex>",
  "reason": "binding_unreachable | transient_failure",
  "posted": [{"index": 1, "url": "<str>"}],
  "held": true
}
```
**Semantics:** GitHub #3706. Two causes, told apart by `held`:

- **Binding-level marker release** (`held: false`). The client has no usable
  tickets binding for the entry's role (absent, neither `cli: gh` nor a codex
  MCP realization, or a role other than `tickets`: `binding_unreachable`; O2b
  files one gate record per (client, binding) episode for every such cause,
  tracked by `gate_filed` on the marker), or `gh` could not read the ticket's
  comment listing (`transient_failure`). The drain writes the per-role marker
  `outbox/<client>/drain.unreachable.<role>` and handles the rest of that role
  in the run without `gh`. The event is emitted once per entry per episode;
  `cw outbox drain --force` clears the marker and starts a new episode, and a
  run that delivers an entry of the role clears it too.
- **Per-entry held release** (`held: true`, `transient_failure`). One entry
  failed on its own (its first part was refused with nothing public, or its
  body could not be read). The entry is added to `outbox/<client>/drain.held`
  and is skipped by every later drain and by the tick until
  `cw outbox drain --force` retries it. One event per hold. It never blocks
  another ticket's entries and never sets a marker.

No timer retries either case (ADR-0014). Forwarded by default.
`correlation_id` is the `ticket`.

**Relation to the `review.verdict_comment_*` events (#3468 decision record,
settled by RFC 0019 O3, #3707).** Option (a) was decided: the two emitters
(`review.verdict_comment_posted` and `review.verdict_comment_unverified`) are
retired and `review.verdict_comment_skipped` stays for producer-side "nothing was
enqueued" cases only. Delivery is the outbox's `outbox.entry_*` events. The
verdict metadata (`kind`, `reviewed_sha`, `session_id`, `artifact_path`) lives in
the producer slug (`codex-verdict`, plus `codex-plan` before #4601 and `codex-pr-link` before #4604), the marker
naming and the skipped event. `OutboxEntry` gained no field and no sidecar file
was added.

### `session.park_vetoed` — historical (ADR-0014)

**Emitter:** none since the process-kill-timeout removal (was
`_act_on_stalled_candidates` in `cw.reconcile.stalled` — the parks this
vetoed no longer exist); documented for reading old logs.
**Payload:**
```json
{
  "ticket_id": "<str | null>",
  "client": "<str | null>",
  "session_id": "<str>",
  "stage": "harden | plan | impl | review | finalize",
  "reason": "wall_clock_budget | stalled_retry_cap_parked",
  "stale_minutes": "<float>",
  "consecutive_vetoes": "<int>"
}
```
**Semantics:** GitHub #976, #1277, #1445. Emitted instead of the normal
wall-clock-budget REVERT_TASK/park when the session's freshly-classified
transcript-staleness liveness bucket (`_classify_liveness_bucket`, same
per-stage-floor ladder as `session.liveness_changed`) is still `live` at the
moment the pending park would fire — the session is demonstrably still making
progress, so the park is suppressed. `reason` names the park that was vetoed:
`wall_clock_budget` (the ordinary wall-clock revert) or
`stalled_retry_cap_parked` (the retry-cap park; the veto applies to **both**
sites since #1277). The task stays `RUNNING` and the session stays
`ACTIVE`/`IDLE` — but the session's `consecutive_park_vetoes` latch **is**
incremented (`consecutive_vetoes` in the payload is the post-increment value);
that is the only state this event mutates.

The veto is **bounded** (#1445): it is granted only while
`consecutive_park_vetoes < OrchestratorConfig.park_veto_cap` (default 2). Once
the count reaches the cap the veto stops firing and the pending park proceeds,
and — at parity across both cap-fire sites — an immediate `session.needs_attention`
is emitted (the retry-cap park via its own emission with
`paused_status=stalled_retry_cap_parked`; the wall-clock-budget SIGNAL_ONLY
reroute via a dedicated escalation loop with `paused_status=wall_clock_budget`,
non-destructive: no daemon-stop / worktree removal). The counter resets for free
per pipeline episode, since each episode constructs a brand-new `Session`.

`correlation_id` is the `ticket_id`.

### `session.sentinel_stage_mismatch_vetoed`

**Emitter:** `_act_on_phantom_candidates` in `cw.reconcile.phantom`
**Payload:**
```json
{
  "ticket_id": "<str | null>",
  "client": "<str | null>",
  "session_id": "<str>",
  "stale_minutes": "<float | null>",
  "new_veto_count": "<int>"
}
```
**Semantics:** GitHub #1281, #1449, #2405. For clients with
`sentinel_mismatch_veto_enabled: true`, emitted instead of the phantom
sweep's already_refused → `CRASH_COMPLETE` fall-through (GitHub #1149's
`already_refused` latch: a session whose most recent tick refused a
stage-mismatched sentinel) while
`consecutive_sentinel_mismatch_vetoes < OrchestratorConfig.sentinel_mismatch_veto_cap`
— regardless of transcript state. The #1281 incident: a session was
crash-completed 56 seconds before its valid `AUTO_DEV_RESULT` sentinel
landed, burning the task's final retry attempt on a session that was in fact
still making progress. The task stays `RUNNING` and the session stays
`ACTIVE`/`IDLE` — but the session's `consecutive_sentinel_mismatch_vetoes`
latch **is** incremented; that is the only state this event mutates.

GitHub #2405 (ADR-0014 audit) makes the attempt cap the veto's **only** gate
for opted-in clients. Clients with the rollout disabled retain the previous
transcript-liveness fallback and emit shadow telemetry.
Before #2405 the veto also required a fresh transcript
(`_transcript_age_seconds` below `TRANSCRIPT_LIVENESS_WINDOW_SECONDS`), and a
stale or unlocatable transcript fell straight through to `CRASH_COMPLETE` —
a transcript-age comparison deciding a transition, which ADR-0014 forbids.
`stale_minutes` is now purely diagnostic: the transcript staleness read on
this tick when the transcript is locatable, `null` otherwise; it never gates
the veto.

Unlike `session.park_vetoed`, this veto has exactly one trigger path (the
already_refused latch), so its payload carries no `reason` field — there is
only one reason it can fire.

The veto is **bounded** (#1449): it is granted only while
`consecutive_sentinel_mismatch_vetoes < OrchestratorConfig.sentinel_mismatch_veto_cap`
(default 2). Once the count reaches the cap the veto stops firing and the pending
`CRASH_COMPLETE` proceeds; under the default `SIGNAL_ONLY` policy a clean phantom
routes silently to `BLOCKED_ON_USER` **and** — at parity with the retry-cap park
— an immediate `session.needs_attention` is emitted
(`paused_status=sentinel_mismatch_veto_cap_exhausted`, carrying `new_veto_count`,
non-destructive: no daemon-stop / worktree removal). That escalation is
edge-triggered: the counter is bumped past the cap (`cap + 1`) when it fires, so
a session that stays a phantom past its cap does not re-escalate every tick. The
counter resets for free per pipeline episode, since each episode constructs a
brand-new `Session`.

`correlation_id` is the `ticket_id`.

### `session.sentinel_liveness_vetoed` — historical (ADR-0014)

**Emitter:** none since GitHub #2405 (the catch-all now shares
`_requeue_blocked_result_under_cap` with the other `BlockedResult` branches —
see `sentinel.blocked_result_requeued`); documented for reading old logs.
Was `_route_blocked_result_to_task` in `cw.reconcile._shared`.
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "session_id": "<str>",
  "transcript_age_seconds": "<float>",
  "blocker_reason": "<str>"
}
```
**Semantics:** GitHub #1406. Emitted instead of landing a RUNNING task
terminal `FAILED` when an unparseable/unrecognized-reason `BlockedResult`
(the catch-all: `status_unknown`, `multiple_result_blocks`, or any
unrecognized `blocker.reason` — not the deterministic-parse-failure or
`validation_failed` branches, which are instead bounded by the evidence-based
attempt cap described in `sentinel.blocked_result_requeued` below, GitHub
#2401) arrives but the session's transcript is still actively advancing
(`0 <= transcript_age_seconds < TRANSCRIPT_LIVENESS_WINDOW_SECONDS`, 300s).
Sibling closure to #1281's `session.sentinel_stage_mismatch_vetoed` (same
incident shape, a different route to it): a malformed sentinel frame is
evidence the *frame* was broken, not that the run is over. Unlike the other
two vetoes, this one re-queues the task to PENDING and clears
`target.session_id` rather than leaving it RUNNING against the same session
— a fresh session is dispatched on retry, so there is no persisted veto
counter/cap bounding repeat vetoes against the same session.
`transcript_age_seconds` is the measured staleness at veto time;
`blocker_reason` is the sentinel's verbatim (unrecognized) `blocker.reason`.
`correlation_id` is the `ticket_id`. Not in `_DEFAULT_OPERATOR_EVENT_TYPES`.

Retired by GitHub #2405 (ADR-0014 audit): the veto let a transcript-age
comparison decide `FAILED` vs. `PENDING`. The catch-all is now bounded by the
same evidence-based attempt cap as the other branches and emits
`sentinel.blocked_result_requeued` on a sub-cap re-queue instead.

### `sentinel.blocked_result_requeued`

**Emitter:** `_requeue_blocked_result_under_cap` in `cw.reconcile._shared`
(called from `_route_blocked_result_to_task` for the deterministic-parse,
`validation_failed`, and — since #2405 — unrecognized-reason catch-all
branches)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "session_id": "<str>",
  "blocker_reason": "<str>",
  "attempts": "<int>",
  "attempt_cap": "<int>"
}
```
**Semantics:** GitHub #2401, #2405. This closes the #2077 incident: a live worker's
`schema_version_unsupported` `BlockedResult` landed its task terminal FAILED
on the first occurrence, with no diagnostic, while the worker was still
running — bypassing the #1406 liveness veto above, which only ever covered
the unrecognized-reason catch-all. Emitted whenever a deterministic-parse,
`validation_failed`, or catch-all `BlockedResult` re-queues a RUNNING task to PENDING
(clearing `target.session_id`) because `target.attempts` is still under
`_VALIDATION_FAILED_MAX_ATTEMPTS` (shared with `validation_failed`, not
renamed) for clients with `blocked_result_requeue_enabled: true`. The cap is
evidence-based — a repeated identical rejection count,
never a transcript-age or clock comparison (ADR-0014). GitHub #2405 folded
the unrecognized-reason catch-all (`status_unknown`,
`multiple_result_blocks`, any unrecognized `blocker.reason`) into this same
mechanism, retiring its former transcript-liveness veto
(`session.sentinel_liveness_vetoed`, now historical); `blocker_reason`
distinguishes which branch re-queued. Once `attempts` reaches the cap, the
branch instead lands terminal FAILED/abandoned and persists the rejected
sentinel to `TicketTask.last_blocked_result` (closing the #1266 gap for
every branch); a re-queue rejects nothing, so this event is the durable
trace for the non-terminal outcome. `blocker_reason` is the sentinel's
verbatim `blocker.reason`; `attempts` is `target.attempts` at decision time.
`correlation_id` is the `ticket_id`.

### `gate.auto_approved`

**Emitter:** `_act_auto_approve_review` / `_act_auto_adopt_plan` (`cw.reconcile.gate_recipes`, both dispatched by `run_gate_recipes`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "lane": "<str>",
  "session_id": "<str>",
  "recipe": "auto_approve_clean_review | auto_adopt_clean_plan",
  "predicate_snapshot": "<dict>",
  "approved_at": "<ISO 8601 timestamp>"
}
```
**Semantics:** RFC 0009 P1+P2 (#1065). Emitted before the approve mutation
when a gate recipe auto-clears a clean review/plan gate with no human review —
the event is durably recorded even if the subsequent `_approve_ticket_locked`
write fails, so the decision trace survives a partial write. Like
`concierge.recovered`, it is an audit record and is **not** forwarded to the
operator-attention channel by default (since v1.63.0): the recipes release
Large gates whose only "reason" was size, and paging the operator for each of
those is exactly the noise they exist to remove. Add it to
`operator_channel_forward.event_types` to be notified anyway. The corrections
`gate.auto_approve_failed` and `gate.auto_approve_held` still forward by
default — those are rows a person must look at.

`predicate_snapshot` is recipe-specific. For `auto_approve_clean_review` it
holds `must_fix_initial: int` and `deferred: int` (audit only, not part of the
predicate), and `recommendation: str`, `forbidden_touched: bool` and
`agents_run: int` (the predicate). For `auto_adopt_clean_plan` it holds the
plan's `tier`, `files`, `lines_estimate`, `forbidden_touched: bool`,
`plan_draft_fingerprint: str` and `plan_reviewed: bool`, plus the two signoff
marker-version strings `plan_spec_reviewed` and `plan_soundness_reviewed`
(`null` when the plan is unreviewed).

The approval also appends `{recipe, from_stage, session_id, predicate_snapshot,
released_at}` to the row's `gate_releases` in the same save, with the same
`predicate_snapshot` and `released_at` equal to `approved_at`. cw posts no
comment; the next worker reads the list from `queue_metadata.gate_releases`.

`correlation_id` is the `ticket_id`.

### `gate.auto_approve_failed`

**Emitter:** `_act_auto_approve_review` / `_act_auto_adopt_plan` (`cw.reconcile.gate_recipes`, both dispatched by `run_gate_recipes`)
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "lane": "<str>",
  "session_id": "<str>",
  "recipe": "auto_approve_clean_review | auto_adopt_clean_plan",
  "error": "<stringified CwError>"
}
```
**Semantics:** RFC 0009 P1+P2 (#1065). Companion correction to
`gate.auto_approved`. Emitted when the act-phase `_approve_ticket_locked`
mutation raises `CwError` after `gate.auto_approved` was already recorded —
so the durable event stream carries a correction, not a standing
false-positive "approved" record. Forwarded to the operator-attention
channel by default: the row stays parked with its page suppressed, so this
is how the orchestrator learns the row needs triage. Stamps
`TicketTask.gate_recipe_failed_at` as a one-shot latch so a persisting
failure doesn't re-detect and re-emit both events every reconcile tick; the
latch clears itself once the condition resolves.

`correlation_id` is the `ticket_id`.

### `gate.auto_approve_held`

**Emitter:** `_emit_approve_held` (`cw.reconcile.gate_recipes`), called by
`_act_auto_approve_review` and, for a stage stop (#4420), `_act_auto_adopt_plan`
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "lane": "<str>",
  "session_id": "<str>",
  "recipe": "auto_approve_clean_review | auto_adopt_clean_plan"
}
```
**Semantics:** RFC 0011 A3 (#1160). Second companion correction to
`gate.auto_approved`, alongside `gate.auto_approve_failed`. Emitted when the
act-phase `_approve_ticket_locked` call *declines* to approve — because the row
carries an armed proactive finalize hold (`--hold-finalize` /
`finalize_gate: manual`) and this caller is automatic, not the human
`cw dev-queue approve`. Distinct from `gate.auto_approve_failed`: nothing
raised and nothing is broken, the gate deliberately held, and no
`TicketTask.gate_recipe_failed_at` latch is stamped. The ticket is left exactly
as parked (`BLOCKED_ON_USER` / `finalize_gate_held`), is not reported as
approved, and records nothing on `gate_releases`. Forwarded to the operator-attention
channel by default, for the same reason as `gate.auto_approve_failed`: the
row needs the operator who armed the hold (a gate the human opted into,
ADR-0020).

The plan recipe emits it when a stop before the stage after plan (`impl_gate`,
or `review_gate` on a pipeline without impl) was added between detect and act. The row stays parked as it was. A stop that is
already set is skipped at detect, so it emits nothing.

Note: a *persistently* armed hold (as opposed to one armed inside the
detect→act race window) re-emits this pair on every reconcile tick — there is
deliberately no anti-noise latch, since reusing the failure latch would
conflate a deliberate hold with a broken mutation.

`correlation_id` is the `ticket_id`.

### `pr.action_taken`

**Emitter:** `_act_address_review` (`cw.reconcile.review_recipes`, dispatched by `run_review_recipes`, which runs it only for the dispatch loop's `reconcile()` — operator commands that call `reconcile()` do not fire this recipe)
**Payload:**
```json
{
  "client": "<str>",
  "lane": "<str>",
  "recipe": "address_review",
  "ticket_id": "<str>",
  "pr_url": "<str>",
  "attention_state": "changes_requested",
  "session_id": "<str | null>",
  "evidence_snapshot": { "review_decision": "<str>" }
}
```
**Semantics:** RFC 0010 P2 (#1097). Emitted before a review recipe dispatches
an `/address-review` session in response to a PR whose review came back
`changes_requested`. The event is recorded durably inside `dev_queue_lock()`
and BEFORE the `spawn_create_impl` dispatch (which runs after the lock
releases), so the decision trace survives even if the subsequent spawn fails.
The act phase does not stamp the recipe's one-shot latch
(`address_review_fired_at`, or `auto_fix_ci_fired_at` for the `auto_fix_ci`
recipe, which emits this same event): the post-lock dispatch commits it after
its outcome (#2507). A kill, `KeyboardInterrupt` or `SystemExit` between the
event and the commit leaves the latch armed, so the next start re-emits
`pr.action_taken` for the same episode and dispatches again; one duplicate
event per interruption is expected. Once a `(client, ticket_id, recipe)` has
`review_recipe_repeat_fire_threshold` of these events inside
`review_recipe_repeat_fire_window_minutes`, the recipe stops dispatching that
job (and emits no further `pr.action_taken` for it) until the window slides.
Unlike `concierge.recovered`
(audit-only), this **is** forwarded to the operator-attention channel by
default — an automated PR action with no human review is attention-worthy.

`session_id` is the ORIGINATING candidate's session (which may be null); the
event fires before the new `/address-review` session exists, so it cannot carry
that session's id. `evidence_snapshot.review_decision` is the PR field that
licensed the `changes_requested` classification.

`correlation_id` is the `ticket_id`.

**`repair_changelog_conflict` (#2771).** This recipe emits `pr.action_taken`
from its post-lock job, not inside `dev_queue_lock()`, and only AFTER its
force-push succeeded, so for this recipe the event is proof that a push
happened. Its payload adds two additive keys: `conflict_kind`
(`"changelog_only_candidate"`) and an `evidence_snapshot` of
`{merge_state_status, mergeable, expected_sha, new_sha, auto_merge_was_armed}`,
where `expected_sha` is the force-push pre-image (the old head, the recovery
point; no backup ref is pushed), `new_sha` the pushed head and
`auto_merge_was_armed` the armed state read before the push on the last attempt (an armed PR is
disarmed immediately before the push and re-armed, pinned to `new_sha`, only
behind the review-approval and tip fence). Every earlier exit emits
`pr.action_failed` only; a push that timed out emits `pr.action_failed`
(`push_outcome_unknown`), never `pr.action_taken`. No new event type.

**`repair_mechanical_conflict` (#2917).** Same contract as above (emitted
post-lock, only after the force-push succeeded), with `recipe`
`repair_mechanical_conflict`, `conflict_kind` `"mechanical_paths_candidate"`
and an `evidence_snapshot` of `{merge_state_status, mergeable,
conflicted_paths, expected_sha, new_sha, auto_merge_was_armed}`.
`conflicted_paths` is the sorted conflict set `git merge-tree` derived (null
until it is derived); `expected_sha` is the pre-merge head (the recovery
point) and `new_sha` the pushed merge commit. The
`session.needs_attention` unarmed page keeps its existing shape and has no
`conflicted_paths`.

### `pr.action_failed`

**Emitter:** `_act_address_review` (`cw.reconcile.review_recipes`) for the precondition anomalies; `_dispatch_address_review` / `_dispatch_auto_fix_ci`, run by `dispatch_deferred_review_jobs` after `reconcile()` releases `sessions_lock`, for dispatch failures
**Payload:** same keys as `pr.action_taken`, plus:
```json
{
  "error": "<stringified failure reason>"
}
```
**Semantics:** RFC 0010 P2 (#1097). Companion correction to `pr.action_taken`.
Emitted in three cases: (1) the `spawn_create_impl` dispatch raises `CwError`
after `pr.action_taken` was already recorded; (2) a precondition anomaly
blocks the action before dispatch — an unparseable/missing `pr_url`, an
unresolvable client, or a missing/absent worktree (in the anomaly case no
`pr.action_taken` precedes it); or (3) (#1229) a deferred dispatch job raises
any other exception (an `OSError`, a state-store error, a daemon error) — then
`error` is `"<ExceptionType>: <message>"` and the traceback is logged. Each job
is isolated: a failing job never stops its sibling jobs or the rest of the
reconcile pass. Either way the durable event stream carries a
correction, not just a non-durable log line. Forwarded to the
operator-attention channel by default alongside `pr.action_taken`. Unlike the
gate-recipe failure path, this emits no latch and performs no mutation.

**`repair_changelog_conflict` (#2771).** Every non-success exit of this recipe
emits exactly one `pr.action_failed` carrying the additive key `disposition`
(plus `conflict_kind` and the `evidence_snapshot` above, holding whatever of
`expected_sha`, `new_sha` and `auto_merge_was_armed` is known at that exit;
`expected_sha` is null for `fetch_failed`, for `pr_head_mismatch` raised before
the fetch (an unparseable `pr_url`), and for the generic crash correction
emitted without a `disposition`). `auto_merge_was_armed` is the armed state
read on the LAST attempt: a retry after a successful disarm reads `false`.
Most exits precede the push
and have no `pr.action_taken` before them (a standalone correction);
`rearm_failed`, `post_push_failed` and a post-push `disarm_failed` follow it.
The row's status is not changed. Disposition vocabulary
(`cw.repair_disposition.RepairDisposition`):

- `non_changelog_conflict` — another file conflicts too (the list is in `error`).
  For a client with a `mechanical_conflict_repair` entry this is also what the
  CHANGELOG recipe emits, once, for a mechanical-only conflict it takes first
  (see the `repair_mechanical_conflict` paragraph below).
- `conflict_unexplained` — GitHub says CONFLICTING but no conflicted file was
  derived, or a detector git call failed.
- `changelog_unparseable` — a CHANGELOG copy could not be read or parsed.
- `changelog_released_section_touched` — the branch edited the preamble or a
  released section.
- `changelog_ambiguous` — the branch's bullets cannot be placed unambiguously.
- `rebase_failed` — the scratch-tree rebase or commit failed (aborted).
- `verify_failed` — the non-CHANGELOG diff changed across the rebase (or, for
  `repair_mechanical_conflict`, the out-of-glob diff across the merge).
- `gate_failed` — `check_changelog_frozen.py` failed on the rebuilt file, or
  the `git fetch --tags` before it did (the gate runs `--require-tags`, and only
  when the script is present in the client repo).
- `push_rejected` — the leased force-push was refused (retried, transient).
- `push_outcome_unknown` — the push timed out, or the detached repair job
  ended after reaching the push step (#4269); it may have landed.
- `rearm_failed` — pushed, but `arm-automerge` failed: repaired, NOT armed.
- `arm_script_missing` — no `prep_pr_finalize.py`; nothing was touched.
- `pr_head_mismatch` — the PR head is not the branch at the fetched sha, or the
  PR is not `OPEN`, or its base is not the default branch.
- `fetch_failed` — the fetch failed (retried, transient).
- `scratch_worktree_failed` — the scratch tree could not be created (transient).
- `disarm_failed` — auto-merge could not be verified unarmed: before the push
  nothing was pushed (transient); after it the text says `PUSHED` and that
  auto-merge may still be `ARMED`.
- `post_push_failed` — a step after the push crashed; the PR is repaired.
- `unarmed_review_fence` — never on this event: it rides the
  `session.needs_attention` page whose `paused_status` is
  `changelog_repair_unarmed`.

`correlation_id` is the `ticket_id`.

**`repair_mechanical_conflict` (#2917).** The same one-`pr.action_failed`-per-
exit contract, from the same vocabulary, with `conflicted_paths` in the
`evidence_snapshot` (null for `fetch_failed`, `pr_head_mismatch` and a
`conflict_unexplained` raised by a git failure inside the conflict-set
derivation itself; set before the conflict check, so an
`out_of_scope_conflict` carries it, as does a `conflict_unexplained` for an
empty derived set, as `[]`).

When a client has a `mechanical_conflict_repair` entry and the lane or ticket
also enables `repair_changelog_conflict`, the CHANGELOG recipe acts first each
tick and this recipe skips that row (its latch is not bumped). A
mechanical-only conflict is therefore taken by the CHANGELOG recipe first and
parked `non_changelog_conflict` (one `pr.action_failed`, recipe
`repair_changelog_conflict`); this recipe runs on a later tick. That is
expected and benign: the row then continues under this recipe, and a consumer
alerting on `pr.action_failed` should expect that one `non_changelog_conflict`
for the row before the repair. A transient CHANGELOG failure (`fetch_failed`,
`scratch_worktree_failed`, `push_rejected`, `disarm_failed`) leaves its latch
open, so the CHANGELOG recipe keeps the row on each following tick, up to its
3-attempt cap, and delays this recipe by as many ticks.

It shares `conflict_unexplained`, `verify_failed` (here: the out-of-glob diff
changed across the merge, the repair command rewrote history so the repaired
head does not descend from the reviewed tip or the default branch, or the
verify command moved HEAD off the verified merge commit), `push_rejected`, `push_outcome_unknown`,
`rearm_failed`, `arm_script_missing`, `pr_head_mismatch`, `fetch_failed`,
`scratch_worktree_failed`, `disarm_failed` and `post_push_failed` with the
CHANGELOG recipe, and adds:

- `out_of_scope_conflict` — a conflicted path is outside the declared globs,
  in the derived set or among the merge's unmerged paths (the paths, first
  20 then `(+N more)`, are in `error`).
- `merge_failed` — the scratch merge, staging or merge commit failed, or the
  client has no `mechanical_conflict_repair` entry (also the catch-all for an
  unexpected I/O or cw error before the push).
- `repair_failed` — the repair command exited non-zero or could not
  launch; `error` carries the command's `argv[0]` (never the full argv) and
  the last 300 characters of its merged stdout and stderr.
- `repair_incomplete` — conflict markers remain in a formerly conflicted path.
- `repair_out_of_scope` — the repair command edited a tracked file outside
  the globs in the working tree (a change it staged itself surfaces as
  `verify_failed`).
- `check_failed` — the verify command failed; same `error` shape as
  `repair_failed`.
- `unarmed_review_fence` — as above, never on this event: it rides the
  `session.needs_attention` page whose `paused_status` is
  `mechanical_repair_unarmed`.

Because `repair_failed` and `check_failed` carry tool output, `error` on this
event (and the `mechanical_repair_parked` log line) may contain whatever the
operator's commands print.

**The detached repair job (#4269).** Both recipes run their repair in a
detached job process, so four more values can appear, for either recipe:

- `row_changed` — just before the disarm and push, the job re-read the queue
  and the row was gone, no longer `COMPLETED`, or its PR or base had changed;
  or the config, queue or fence inputs could not be re-read (`error` then says
  `could not reload`). Nothing was disarmed or pushed. Transient: the latch is
  not saturated, and a later act re-validates the row.
- `recipe_disabled` — the recipe was switched off while the job ran (the
  master switch, a lane or ticket `review_recipes` `false`, or, for
  `repair_mechanical_conflict`, the client's entry removed). Nothing was
  disarmed or pushed. Transient: re-enabling allows the remaining attempts.
- `repair_job_lost` — the job ended without a result: killed, crashed, or
  interrupted by `SIGTERM`/`SIGHUP` (host or cgroup teardown) before the push
  step. `error` says nothing was disarmed or pushed and names the job's log.
  Transient.
- `repair_job_cancelled` — the operator sent the job `SIGINT` before the push
  step. Not retried.

A job that ends without a result, or is interrupted, AFTER it reached the push
step emits `push_outcome_unknown` instead: `error` says the push may have
landed, gives `expected_sha` and the repaired head (both also in
`evidence_snapshot`), and warns that auto-merge may have been disarmed and is
NOT re-armed. That one is never retried.

### `review.finding_voided`

**No longer emitted (#4654).** cw reads no void from a ticket comment any more. A
finding the row settles emits `review.finding_disposition_suppressed` instead, on
both review lanes. `cw review history` still reads events of this type that an
older cw recorded, and the payload below is kept for that.
**Payload:**
```json
{
  "file": "<str>",
  "severity": "MUST_FIX | SHOULD_FIX | DEBT | NIT | PRINCIPLE",
  "summary": "<str>",
  "operator_comment_id": "<str>",
  "voided_at": "<str>",
  "original_rationale": "<str>"
}
```
**Semantics:** GitHub #1814. One event per re-derived review finding that an older
cw suppressed because its content fingerprint matched a void recorded in a ticket
comment (see
[ADR-0015](adr/0015-voided-finding-suppression-is-content-anchored.md), superseded).
`operator_comment_id` is `"<author>@<created_at>"` of the settling comment;
`voided_at` and `original_rationale` come from the same record.

`correlation_id` is the `ticket_id`.

### `review.treadmill_detected`

**Emitter:** `_emit_treadmill_diagnostic` (`cw.codex_fix_loop.convergence`),
reached from `_track_open_findings` on every in-loop fix cycle.
**Payload:**
```json
{
  "file": "<str>",
  "severity": "MUST_FIX",
  "summary": "<str>",
  "fingerprint": ["<file>", "<normalized summary>"],
  "previous_reviewed_sha": "<str>"
}
```
**Semantics:** GitHub #1837. One event per newly-appearing MUST_FIX finding the
fix loop's admission gate refused: the finding is on code the latest fix cycle
did not touch, and it carried neither a `transitive_impact_evidence` quote
found verbatim in the delta nor a `release_critical_exception` whose evidence
is present in the current worktree. The finding is promoted into
`ReviewVerdict.debt` instead of joining the open-findings set.

The event is mandatory: this is the one place a
MUST_FIX stops blocking without any reviewer or coordinating session
adjudicating it in that pass, so the refusal needs a durable record of its
own. `fingerprint` is `review_debt.fingerprint_v1`'s `(file, normalized
summary)` pair — `null` only for a `file="N/A"` finding, which cannot be
fingerprinted at all. `previous_reviewed_sha` is the head the refused cycle's
delta was taken from, so an operator can reconstruct exactly what the gate
compared against.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`
(`orchestrator_config/operator_forward.py`), for the same reason: a gate refusal is the
expected steady-state outcome on any branch with pre-existing debt, and the
debt itself is already surfaced in the rendered verdict (the posted comment or,
on a one-session lane, `.claude/review-verdict.md`, and `blocker.details` on a
park).

`correlation_id` is the `ticket_id`.

### `review.fix_loop_divergence_detected`

**Emitter:** `emit_divergence_event` (`cw.codex_fix_loop.divergence`),
reached from `run_review_with_fix_loop` (`cw.codex_fix_loop`) at most once per
run, immediately before the loop parks with `blocker.reason =
"fix_loop_diverging"`.
**Payload:**
```json
{
  "pre_loop_head_sha": "<str>",
  "cycles": [
    {
      "cycle": 1,
      "must_fix_before": 1,
      "must_fix_after": 2,
      "originally_resolved": 0,
      "net_lines_added": 100,
      "cumulative_net_lines_added": 100,
      "loop_attributed": 0
    }
  ],
  "cumulative_net_lines_added": 200,
  "stall_streak": 1,
  "threshold": 150,
  "anchor_lines": null,
  "loop_generated_findings": [
    {"file": "fix1.py", "line_start": 1, "summary": "<str>"}
  ]
}
```
**Semantics:** GitHub #2394. The fix loop made no net progress on the originally-found
(cycle-0) MUST_FIX findings for the configured number of consecutive cycles
(`codex_fix_loop_stall_cycles`, default 1 since #2633; a lane can override it)
while its cumulative fix
churn (added + removed lines across the cycles' commits, via `git diff
--numstat`) exceeded the effective `threshold`: `min(max(150, 0.5 × the pre-loop
branch diff), max(40, 8 × anchor_lines))` when `anchor_lines` is set, else
`max(150, 0.5 × the pre-loop branch diff)` (#2666). `threshold` is the bar
applied; `anchor_lines` is the summed line count of the original findings'
anchors (`null` when the relative term did not apply: a file-level or
unanchored original finding, or the growth-guard switch off). `threshold` and
`anchor_lines` are additive keys (#2666); `loop_attributed` per cycle is additive (#2665).
Both conditions are required. The loop parks before reaching its cycle cap instead
of spending the remaining cycles growing the diff further.

`pre_loop_head_sha` is the cycle-0 reviewed head, so an operator can reset to
it and discard every fix cycle's commits. `cycles` has one entry per fix cycle
that ran. Resolving a finding the loop itself introduced does not count as
progress. Net progress (#2665) is `originally_resolved - loop_attributed`:
`loop_attributed` counts the cycle's new findings (neither original nor already
open) that cite a symbol the loop added since `pre_loop_head_sha` (a `def`,
`class` or module-level name, matched as a backticked span, a `name(` call or a
bare underscored token in the finding's text) or point at lines the loop added.
A reworded original that cites the loop's own helper therefore does not reset
`stall_streak`. `cumulative_net_lines_added` never resets. Only `stall_streak`
resets when a cycle's net progress is positive. `loop_generated_findings` uses
the same attribution, so it now also lists findings that cite a loop-added
symbol by name.

`loop_generated_findings` (#2633) lists the open MUST_FIX findings that are not
originally-found and point at code the loop itself added since
`pre_loop_head_sha` (an added line, or a file the loop created). It is the
same list the park appends to `blocker.details`, and is `[]` when detection's
`git diff` fails (a WARNING is logged instead).

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`
(`orchestrator_config/operator_forward.py`), matching `review.treadmill_detected`. The park
itself already reaches the operator through the `BLOCKED_ON_USER`
`task.transition` every fix-loop park emits, whatever its `blocker.reason`, and
the same per-cycle breakdown is appended to `blocker.details`.

`correlation_id` is the `ticket_id`.

### `review.finding_disposition_suppressed`

**Emitter:** `suppress_adjudicated_findings`
(`cw.review_finding_dispositions`), reached from
`synthesize_codex_review_result` (`cw.codex_review._verdict`) — so both
`run_review` and the fix loop's per-cycle `_rereview` go through it.
**Payload:**
```json
{
  "file": "<str>",
  "summary": "<str>",
  "severity": "<str>",
  "outcome": "REJECTED",
  "rationale": "<str>",
  "recorded_at": "<str>",
  "match_kind": "exact" | "claim",
  "similarity": "<float>",
  "matched_key": "<str>"
}
```
**Semantics:** GitHub #1838. One event per re-derived review finding suppressed
because it matched a `REJECTED` entry in the ticket's cross-round adjudication
ledger (`TicketTask.finding_dispositions`, schema v31). The finding is stamped
`disposition="rejected"` and leaves `must_fix`/`blocking`.

`match_kind` (#2210) says which tier matched. `"exact"` is the original
identity — the finding's own ledger key equals the recorded one, which since
review round 3 means a **byte-identical** summary (the key is
`file::normalized summary::<sha256 of the verbatim summary>`, ADR-0016
invariant 12) — and always carries `similarity: 1.0`. `"claim"` is the fuzzy same-file tier,
which applies **only when armed** on the task's lane
(`codex_claim_suppression_enabled` plus `codex_review_tiers:
{claim_suppression: true}`); while it is off it emits
`review.finding_claim_shadowed` below instead of suppressing anything.
`matched_key` is the ledger key that won — including its trailing 64-hex
digest — which for a claim match is NOT the finding's own key.

Mandatory, because nobody adjudicates the finding in the pass that suppresses it:
without the event it vanishes from one review to the next with nothing local
explaining why. The Claude lane's `cw review check-voided` emits it too (#4654).
`outcome` is
always `"REJECTED"`: an `ACCEPTED` ledger entry reaches the reviewer prompt but
never the mechanical gate, so it emits nothing.

Because the suppression does not expire, it is also surfaced in the rendered
verdict (the posted comment or, on a one-session lane,
`.claude/review-verdict.md`, and `blocker.details` on a park): the stamped
`AcceptedFinding.disposition_detail` names the
file, the `recorded_at` date, the operator's original rationale, and the
re-adjudicate-if-the-code-changed caveat, which
`_disposition_annotation`/`_render_findings` (`cw.codex_review._verdict`)
already render inline. This event is the durable half of that record; the
rendered verdict is the human-visible half.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`
(`orchestrator_config/operator_forward.py`), matching both siblings above: a suppression is the
expected steady-state outcome once an operator has settled a finding, and it is
already visible in the rendered verdict.

`correlation_id` is the `ticket_id`.

### `review.finding_claim_shadowed`

**Emitter:** `suppress_adjudicated_findings`
(`cw.review_finding_dispositions`), on the same hop as
`review.finding_disposition_suppressed` above.
**Payload:**
```json
{
  "file": "<str>",
  "summary": "<str>",
  "severity": "MUST_FIX",
  "similarity": "<float>",
  "matched_key": "<str>",
  "matched_recorded_at": "<str>",
  "matched_rationale": "<str>",
  "reviewed_sha": "<str>"
}
```
**Semantics:** GitHub #2210. The ledger's fuzzy **claim** tier matched a
re-derived finding against a `REJECTED` entry, but the per-lane gate was
closed — so nothing was suppressed and the finding stayed blocking. This event
is the counterfactual record: reading these is how an operator judges the
matcher's thresholds against real rewordings before arming a lane (ADR-0016).

Deliberately a distinct type rather than a reuse of
`review.finding_disposition_suppressed`: one type could not say whether a finding
was actually suppressed or only *would* have been, and that distinction is the
entire content of this event.

It is recorded **even when the master switch is off**, for any ticket that has
a ledger at all. That is a deliberate deviation from
`docs/release-playbook.md`'s "a `False` master short-circuits the module"
convention — the measurement is the point of the default-off period. A fresh
install with no ledger still emits nothing.

It fires on **every pass** that re-derives the finding, so a fix loop produces
one per cycle. Group on `(correlation_id, file, summary)` and count distinct
`reviewed_sha` values: each fix cycle commits and so has its own SHA, while
equal SHAs are repeats within one reviewed commit (a requeue with no new
commit, say). A failed write is logged at WARNING and never alters the verdict
or aborts the pass — the shadow is observational.

**Querying:** `cw event tail --type review.finding_claim_shadowed --json` reads
only the **live** inbox. Auto-prune archives older events to
`events/inbox.<YYYY-MM-DD>.jsonl` under `events_dir()`. Those archives are
deleted once older than `event_archive_retention_days` (default 30, #4026), so
read them while they last, or raise `event_inbox_retention_count`.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`, matching its
three siblings above: it is an analysis record an operator goes looking for,
not an interrupt.

`correlation_id` is the `ticket_id`.

### `review.finding_settled`

**Emitter:** `cw review settle` (`cw.cli.review.commands`); also `cw review converge operator-settle` (#2787), which emits the same event with the same eight payload keys, except that `key` is the finding identity `<severity>::<file>::<normalized summary>` (not the digest-suffixed disposition key) and `file` may be the literal `N/A` for a finding with no diff anchor. It is not a new event type. With `--outcome defer` (#3039) the `outcome` is `"DEFERRED"` and `key` is `engine::<fingerprint>`. Also `cw dev-queue approve --override-must-fix` on a clean-mode client whose ledger it converges past a dirty Claude confirm round (#2834): one event per overridden identity, the same payload as `operator-settle` with `outcome: "DEFERRED"` and `correlation_id=ticket_id`, recorded right after `ticket.approved` and before the row and ledger saves (an event failure leaves both unwritten). `actor` is `""` there when the operator login is unresolved.
**Payload:**
```json
{
  "key": "<file>::<normalized summary>::<sha256 of the verbatim summary>",
  "file": "<str>",
  "summary": "<str>",
  "outcome": "REJECTED",
  "reason": "<str>",
  "actor": "<gh login>",
  "recorded_at": "<ISO-8601 UTC>",
  "reviewed_sha": "<str>"
}
```
**Semantics:** GitHub #2210. An operator minted a durable cross-round ledger
entry for one finding. The **mirror** of
`review.finding_disposition_suppressed` above: that event records a suppression
*firing*, this one records it being *created*.

Mandatory for the same reason both of its siblings are. A settle is the one act
that can silence a real defect permanently and invisibly — the ledger has no
expiry, and rollback (#2232) is itself an operator act with its own event — so
the record of who did it, when,
and against which reviewed sha cannot live only in a ticket comment that can be
edited afterwards. The same four facts are also written onto the durable
`FindingDisposition` itself (`actor`, `recorded_at`, `summary`,
`reviewed_sha`); the event is the queryable copy.

**One event per settled finding**, counted over the *collapsed* ledger: two
payload entries with the same file and byte-identical summary are one settled
finding and one event, the same arithmetic the marker uses. Two summaries that
merely normalize alike are two findings (the key binds the verbatim text) and
two events.

**Emitted before the row write and the marker** (ADR-0016 invariant 10). Every
event for the settle records first; only then does the command merge the
ledger onto the ticket's cw dev-queue row (#2701, the durable suppression the
next review pass reads first on every tracker) and render the marker to stdout
and `--out`. If any emit fails the whole settle is refused — no row write, no
marker, no `--out` file, non-zero exit, a message naming the finding and the
failure — so a durable suppression can never exist without its audit record.
The converse can: if the third of five events fails, the first two are
recorded with nothing written, which is accepted noise. This is deliberately
the opposite ordering to #1617's save-then-emit rule, which governs a *state
mutation* whose event must not claim something that did not land; here the
event **is** the safety mechanism.

**The row write can fail after the events, and what follows depends on the
client's tracker** (#2701). Before any event, a lock-free pre-flight checks the
row exists:

- **No row, any tracker other than `github-issues`** (or an unresolvable one):
  refused in the pre-flight, so nothing is recorded — no event, no marker, no
  `--out`.
- **The row write fails after the events** (bounded dev-queue lock timeout,
  `OSError`, a row that vanished since the pre-flight), on any tracker other
  than `github-issues`: the events already exist with no effect (the accepted
  noise above), and the settle exits non-zero with no marker and no `--out`, its
  message saying the events were recorded and the row write failed.
- **GitHub degraded mode.** On a client whose `tracking.primary.system` is
  exactly `github-issues`, a missing row or a failed row write degrades to
  mirror-only instead: the events are recorded, the marker prints with a stderr
  WARNING that the row was NOT recorded, and the GitHub review pass reads the
  marker back off the thread and folds it into the row on its next pass. The
  event therefore records a settle whose durable effect, until that pass, is the
  posted marker.

`cw review settle` refuses to run inside a dispatch worker — only on positive
evidence of one: the nearest `.claude/cw-context.json` reports
`headless: true`, or `$TMPDIR` lies inside such a worktree (see ADR-0016
invariant 8 and ADR-0020 invariant 4) — so no event of this type can
originate from a worker. Every other context (the orchestrator's main
checkout, a directory outside a repo, a worktree with no or an unreadable
context file) proceeds. A refused run — blank `--reason`, unresolvable gh
identity, an entry with no reviewed sha, the worker refusal, or a failed
audit emit — emits no marker and writes nothing.

A record that never went through this command is not applied by the reader at
all (ADR-0016 invariant 9), so the absence of a `review.finding_settled` event
for a suppression now means the suppression did not happen — not that it
happened unaudited.

**Querying:** `cw event tail --type review.finding_settled --json`. Same
archive caveat as `review.finding_claim_shadowed` above.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`: the operator
running the command already knows it happened; this is an audit record read
after the fact, not an interrupt.

`correlation_id` is always the `ticket_id`: `cw review settle --ticket <id>` is
required as of #2701, because the settle is recorded on that ticket's dev-queue
row. (Before #2701 `--ticket` was optional and the event carried a `null`
correlation id without it: the payload the blocking comment renders carries no
ticket id, so the command could not infer one.)

An entry whose `outcome` is `REVERSED` emits
`review.finding_disposition_reverted` below **instead of** this event, so a
count of `review.finding_settled` is a count of decisions recorded, never of
decisions withdrawn.

A **defer** (`cw review converge operator-settle --outcome defer`, GitHub #3039,
RFC 0017) records an operator's decision to accept a repo review engine
MUST_FIX finding for the rest of the run. It writes an operator-origin
`defer` entry on the convergence ledger, matched by the engine fingerprint
alone, and emits this same event with `outcome: "DEFERRED"` (the event
vocabulary is uppercase, like `REJECTED`) and `key: "engine::<fingerprint>"`.
The `reason` and `actor` are the operator's. A defer of a `coverage.*` or
`acceptance.*` finding is recorded but inert: `engine_route` still refuses the
`defer`, so the finding re-opens each round. The ordering, worker refusal and
default-event rules above apply unchanged.

### `review.debt_filed`

**Emitter:** `cw.review_debt_filing` (`_file.py`), called from `cw review adjudicate` and `cw review debt file`.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id>",
  "client": "<client>",
  "branch": "<git branch>",
  "key": "<debt key: 64-hex digest, engine:<fingerprint>, or engine:h:<32 hex> for a fingerprint outside the marker-safe charset>",
  "tracker": "github-issues",
  "tracker_id": "<issue number, as a string>",
  "url": "<issue url>",
  "mode": "filed"
}
```
**Semantics:** #3041 (RFC 0017 (pending merge) D-7). cw created the review-debt
ticket for one deferred finding on the tracker, and it fires right after the
create or append succeeds, once per finding the library lists. Since the
roll-up change several findings of one queue ticket share one issue, so several
`review.debt_filed` events carry the same `tracker_id` and `url` (an append to an
existing roll-up fires the event for the appended findings only; `url` is then a
sibling record's URL, or `#<n>` when the row holds none). `mode` is always
`"filed"`. A ticket that already existed is not this event: a marker-recovered
match is `review.debt_deduped` below.

The event is recorded outside any lock, after the create and before the row
write. If the event cannot be recorded, the failure is logged at WARNING and
surfaced through the audit-warning friction line; filing continues and the
row record is still persisted.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`: this is an audit
record read after the fact, not an interrupt.

`correlation_id` is the queue `ticket_id`.

### `review.debt_deduped`

**Emitter:** `cw.review_debt_filing` (`_file.py`), called from `cw review adjudicate` and `cw review debt file`.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id>",
  "client": "<client>",
  "branch": "<git branch>",
  "key": "<debt key>",
  "tracker": "github-issues",
  "tracker_id": "<existing issue number, as a string>",
  "via": "row"
}
```
**Semantics:** #3041. One entry was not filed because a ticket for its key
already exists; fires once per such entry. `tracker_id` is the existing ticket.
`tracker_id` may be a roll-up issue shared by many keys. `via` is `"row"` when the `review_debt` record on the dev-queue row matched and
that ticket is still OPEN (one `gh issue view --json state` read; since #3044 a
CLOSED recorded ticket is a miss and files a new one, while an unknown state
still dedupes), or `"marker"` when the `<!-- cw-review-debt: <key> -->` marker matched
an OPEN `review-debt` issue for the same queue ticket (a legacy per-finding issue
or an item of a roll-up), in which case a recovered
`filed` record is also written. A CLOSED match is a miss and files a new ticket.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`.

`correlation_id` is the queue `ticket_id`.

### `review.debt_filing_failed`

**Emitter:** `cw.review_debt_filing` (`_file.py`), called from `cw review adjudicate` and `cw review debt file`.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id>",
  "client": "<client>",
  "branch": "<git branch>",
  "key": "<debt key>",
  "tracker": "github-issues",
  "tracker_id": null,
  "failure": "network",
  "detail": "<redacted first stderr line, at most 200 chars>"
}
```
**Semantics:** #3041. One entry stayed unticketed because filing failed. Fires
once per failed entry, not once per run; the per-run count is carried only by
the `friction: debt_filing_failed: <n>` stderr line. `failure` is one of
`network`, `auth`, `label`, `other`, `lookup_failed`, `visibility_undetermined`
or `budget_exhausted`. `tracker_id` is always `null`. A failure never changes
`cw review adjudicate`'s verdict or exit code; `cw review debt file` exits 1.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`.

`correlation_id` is the queue `ticket_id`.

### `review.debt_emitted`

**Emitter:** `cw.review_debt_filing` (`_emit.py`), called from `cw review adjudicate` and `cw review debt emit`.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id>",
  "client": "<client>",
  "branch": "<git branch>",
  "key": "<debt key>",
  "tracker": "linear",
  "tracker_id": null,
  "path": "<payload file path>",
  "cause": "mcp"
}
```
**Semantics:** #3041. A redacted ticket payload file was newly written for one
entry and a `mode: emitted` row recorded, for a worker (or the orchestrator) to
file. Fires once per newly written file; a pre-existing file left untouched
fires nothing. `cause` is `"mcp"` for a Linear client, or
`"auto_create_issues_false"` for a GitHub client whose
`tracking.primary.auto_create_issues` is not `true`. `tracker_id` is always
`null`: no ticket exists yet.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`.

`correlation_id` is the queue `ticket_id`.

### `review.debt_verify_failed`

**Emitter:** `cw.review_debt_filing` (`_verify.py`), called from `cw review debt record`.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id>",
  "client": "<client>",
  "branch": "<git branch>",
  "tracker": "linear",
  "count": 2,
  "failures": [{"key": "<debt key, or null>", "reason": "malformed_id"}]
}
```
**Semantics:** #3041. A worker's reported MCP ticket IDs failed verification.
Fires once per failed `record` run (verification is all-or-nothing and nothing
is recorded), not once per failure; `count` is `len(failures)`. `reason` is one
of `unreadable_ids_file`, `not_json`, `wrong_shape`, `malformed_id`,
`prefix_not_allowed`, `no_prefix_for_client`, `missing_key`, `extra_key`,
`duplicate_key` or `url_mismatch`; `key` is `null` when the failure is not
attributable to one entry. There is no top-level `key` or `tracker_id`.
Verification checks the shape of the IDs only, since cw has no Linear client.
The command exits 1 and the stage exits `blocked` with
`blocker.reason: "review_debt_unfiled"`.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`.

`correlation_id` is the queue `ticket_id`.

### `review.debt_closed`

**Emitter:** `cw.review_debt_filing` (`_close.py`), called from the
`cw dev-queue serve` dispatch tick (`_run_debt_close_sweep_guarded` in
`cw.dispatch.loop`).
**Payload:**
```json
{
  "ticket_id": "<queue ticket id parsed from the issue body, or null>",
  "client": "<client>",
  "key": "<debt key from the body's key marker, or null (also null for a roll-up, which holds many keys)>",
  "tracker": "github-issues",
  "tracker_id": "<issue number, as a string>",
  "url": "https://github.com/<owner>/<repo>/issues/<n>",
  "pr_url": "<the newest PR marker URL, the one the comment names>"
}
```
**Semantics:** #3044 (RFC 0017 III2). The close sweep closed one open
`review-debt` issue as not planned, because every PR its
`<!-- cw-review-debt-pr: <url> -->` markers link was CLOSED without merging.
The close and its comment are one `gh issue close --comment --reason "not planned"`
call. Same shape as `review.debt_filed` without `branch` and `mode`. `ticket_id`
is the queue ticket parsed from the body's first line (`Deferred during review
of #<n> on branch ...`) and is `null` when that line does not parse. `key` is
the full key, not the 12 characters the comment shows. `url` is derived from
the PR's repo slug, which the sweep checked matches the client's repo.

A failed close whose re-read finds the issue already CLOSED (a race) counts as
closed but records no event: the event describes what cw did. The write is
best-effort: a failure is logged at WARNING and the sweep continues.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`: an audit record, not an interrupt.

`correlation_id` is the parsed queue ticket, or `null`.

### `review.debt_close_failed`

**Emitter:** `cw.review_debt_filing` (`_close.py`), called from the
`cw dev-queue serve` dispatch tick.
**Payload:**
```json
{
  "ticket_id": "<queue ticket id parsed from the issue body, or null>",
  "client": "<client>",
  "key": "<debt key, or null>",
  "tracker": "github-issues",
  "tracker_id": "<issue number, as a string>",
  "url": "https://github.com/<owner>/<repo>/issues/<n>",
  "pr_url": "<the newest PR marker URL>",
  "kind": "network"
}
```
**Semantics:** #3044. The sweep tried to close an eligible debt issue, the
`gh issue close` call failed, and one `gh issue view --json state` re-read did
not find it CLOSED, so the issue stays open and the next sweep retries it. The
seven keys match `review.debt_closed`; `kind` is the failure kind of the close
call, one of `network`, `auth`, `label` or `other`, and is never `null`. No
`gh` stderr text is copied into the payload.

Rate-limited: the sweep keeps an in-process memo of (client, issue, kind) and
records the event only the first time a tuple fails, so a close that keeps
failing the same way on every sweep records one event per `serve` process.
A failure of a different kind records a new event. The write is best-effort.

Not added to `_DEFAULT_OPERATOR_EVENT_TYPES`: the next sweep retries.

`correlation_id` is the parsed queue ticket, or `null`.

### `review.debt_enqueued`

**Emitter:** `cw.dev_queue.review_debt_enqueue`, the `PR_MERGED` consumer run
from the `cw dev-queue serve` dispatch loop (#3045, RFC 0017 D-8).
**Payload:**
```json
{
  "client": "<client>",
  "ticket_id": "<parent queue ticket id>",
  "debt_ticket_id": "<debt ticket id, as enqueued>",
  "lane": "<the configured debt lane>",
  "key": "<debt record key; for a roll-up issue, the key of the record kept for its ID>",
  "pr_number": 123
}
```
**Semantics:** a merged PR's debt ticket was inserted as a PENDING row in the debt
lane at stage `plan`, priority 0, with `ever_spawned=False`. Both this event and the
`ticket.enqueued` for the row are recorded under the dev-queue lock, right after the save,
so an inserted row lacks them only if a crash or failed write lands in that narrow gap. The
`ticket.enqueued` event is the row's own audit event, with
`correlation_id` null, as the CLI emits). A merge with no qualifying records emits
nothing.

`correlation_id` is the parent queue ticket.

Not in `_DEFAULT_OPERATOR_EVENT_TYPES`: a queued row is visible in `cw dev-queue status`.

### `review.debt_enqueue_skipped`

**Emitter:** the same consumer as `review.debt_enqueued`.
**Payload:** the six keys of `review.debt_enqueued`, plus `reason`:
```json
{
  "client": "<client>",
  "ticket_id": "<parent queue ticket id>",
  "debt_ticket_id": "<debt ticket id, or null for no_parent_row>",
  "lane": "<the configured debt lane>",
  "key": "<debt record key, or null for no_parent_row>",
  "pr_number": 123,
  "reason": "one_level | row_exists | no_parent_row | lane_undeclared | pr_mismatch | unknown_client"
}
```
**Semantics:**
- `one_level`: the parent row's lane, read at merge time, equals the debt lane. The debt
  ticket is filed but not queued.
- `row_exists`: a row for `(client, ticket_id)` already exists at any status or stage. This
  is the replay path after a crash, and it is never an error.
- `no_parent_row`: no row for `(client, ticket_id)` carries the merged PR's URL. Emitted once
  per merge for a toggle-on client, with null debt fields, because the debt records are
  unknowable.
- `lane_undeclared`: the lane or stage no longer validates. The error goes to the log, and
  the cursor still advances.
- `pr_mismatch`: a record's `pr_url` names a different PR, or does not parse.
- `unknown_client`: the merged row's client is not in `clients.yaml`. Emitted once per merge
  with a WARNING log, with null `debt_ticket_id`, `key` and `lane`. The cursor still advances.

A debt ticket ID that fails `TicketTask` validation is logged and dropped with no event.
A retryable error (a lock timeout or an `OSError`) emits no skip; the event is retried.

Not in `_DEFAULT_OPERATOR_EVENT_TYPES`: a skip is informational, and the next merge retries
nothing it did not consume.

`correlation_id` is the parent queue ticket.

### `review.confirm_escalated`

**Emitter:** `cw review converge record-round`
(`cw.cli.review.converge_confirm.announce_confirm_park`, GitHub #3042, RFC 0017
I3), and the codex review lane's confirm round after an engine pass
(`cw.codex_engine_confirm.engine_confirm_park`, GitHub #3216, RFC 0018 A4). On
the codex lane `client` is never null (it is the run's `client.name`) and the
`correlation_id` is the ticket id; an `OSError` from the event write is logged
once as `codex_review_signal_failed` and the park still returns, instead of the
claude-native `friction: confirm_escalated_event_failed` stderr line (a
background run has no stderr).
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str> | null",
  "reason": "confirm_must_fix",
  "round": 3,
  "reviewed_sha": "<sha the parked confirm round reviewed>",
  "identities": ["MUST_FIX::<file>::<normalized summary>"]
}
```
**Semantics:** The independent confirm round recorded right after a repo review
engine pass raised a new MUST_FIX, or a never-deferrable `coverage.*` /
`acceptance.*` SHOULD_FIX, so the ledger stopped with decision
`stop_confirm_must_fix` (stop reason `confirm_must_fix`) instead of dispatching a
fix cycle. The round was routed in code by `route_engine_confirm`, never
adjudicated. `reason` is the ledger's stop reason, `round` and `reviewed_sha`
are the parked confirm round's, and `identities` is the `audit_key()` of every
stop identity, in finding order. `ticket_id` and `client` are the
`-c`/`--ticket` overrides over the cw-context identity; with neither,
`ticket_id` is the ledger's and `client` is `null` (present, never omitted).
There is no timestamp key: the event envelope carries its own.

**Emitted after the ledger save**, best-effort: the save is the commit point,
so an event always describes a recorded park. An `OSError` from the event store
prints `friction: confirm_escalated_event_failed: <exception class>` and the
command still exits 0. `correlation_id` is the payload's `ticket_id`.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`: the park itself
(`blocker.reason: "review_confirm_must_fix"`) is the operator's interrupt; this
is the queryable audit record of it. Released by `cw dev-queue approve
--override-must-fix` then `requeue --stage finalize`, or `requeue --stage impl
--regress`.

**Querying:** `cw event tail --type review.confirm_escalated --json`.

### `review.finding_disposition_reverted`

**Emitters:** `cw review settle` (`cw.cli.review.commands`), for a payload
entry whose `outcome` is `REVERSED`; and the review pass itself
(`cw.codex_review._context.core._emit_thread_reversal_events`) for a `REVERSED`
record arriving through the ticket thread's marker. Both go through
`cw.review_finding_dispositions.disposition_event_type` /
`disposition_event_payload`, so the type and payload cannot drift apart.
**Payload:**
```json
{
  "key": "<file>::<normalized summary>::<sha256 of the verbatim summary>",
  "file": "<str>",
  "summary": "<str>",
  "outcome": "REVERSED",
  "reason": "<str>",
  "actor": "<gh login>",
  "recorded_at": "<ISO-8601 UTC>",
  "reviewed_sha": "<str>"
}
```
**Semantics:** GitHub #2232. An operator **withdrew** a ledger entry they had
previously settled. ADR-0016 named a per-record rollback as a precondition for
ever arming the ledger's fuzzy claim tier; this is that rollback's audit
record.

Rollback reuses `cw review settle` rather than adding a command, so there is no
second write path into the ledger: the marker's newest-`recorded_at`-wins merge
resolves the same key to the reversal. Every guard the settle path already has
applies unchanged — the dispatch-worker refusal, the resolved `actor`, the
audit-before-effect ordering, and the all-events-then-one-write atomicity.

**Its own type rather than a `review.finding_settled` with a different
`outcome`.** That is this region's convention (`..._disposition_suppressed` and
`..._claim_shadowed` share one emitting function and are still two types): an
operator asking "what have I withdrawn" runs one `--type` query instead of
filtering settles on payload content. The payload is byte-identically shaped,
and carries `outcome` anyway, so a consumer that wants both loses nothing.

**Querying:** `cw event tail --type review.finding_disposition_reverted --json`.
Same archive caveat as `review.finding_claim_shadowed` above.

Deliberately **not** in `_DEFAULT_OPERATOR_EVENT_TYPES`, for the same reason
`review.finding_settled` is not: the operator who ran the command already knows.

`correlation_id` follows `review.finding_settled`'s rule exactly — always the
`ticket_id`, since `--ticket` is required (#2701). From the review-pass emitter
it is always the ticket id too, which that path always has.

**The review-pass emitter fires only on a state change** — a `REVERSED` record
absent from the durable ledger before the merge, or replacing a different
record under the same key. The marker is re-parsed on every pass, so a
withdrawal already on the row produces no further events. Unlike the command,
it **warns rather than raising** on a failed write: the operator's decision
already exists durably on the ticket thread, so there is nothing to hold back,
and parking a review run over an event-store `OSError` would trade a safe
outcome for a stalled one. Only `REVERSED` is emitted from that path; an
`ACCEPTED`/`REJECTED` record synced in from the thread is #2210's unchanged
behaviour and produces no event.

### `review.finding_disposition_stale`

**Emitter:** `suppress_adjudicated_findings`
(`cw.review_finding_dispositions`).
**Payload:**
```json
{
  "key": "<file>::<normalized summary>::<sha256 of the verbatim summary>",
  "file": "<str>",
  "summary": "<str>",
  "outcome": "<str>",
  "reason": "<str>",
  "actor": "<gh login>",
  "recorded_at": "<ISO-8601 UTC>",
  "reviewed_sha": "<the sha the RECORD was settled against>",
  "current_sha": "<the sha THIS pass reviewed>"
}
```
The settle/revert payload above plus `current_sha`. Full parity is the point:
someone triaging a drifted suppression is asking who silenced this finding and
why, and the two shas alone answer neither. `file` and `summary` are the
finding as it came back THIS round rather than the record's stored copy — on a
claim-tier match those differ, and the live text is what the reader is looking
at.

**Semantics:** GitHub #2232. A ledger record matched a re-derived finding, and
was **not applied**, because the file changed between the sha the record was
settled against and the sha this pass reviewed. The finding kept blocking.

The ledger's identity is deliberately not evidence-anchored (an evidence anchor
lapses the moment code moves, which is the memory loss #1838 exists to remove),
so the accepted cost is a suppression that can outlive the code it was granted
for. This event is how that cost stops being silent.

**Surfacing, not expiry.** The record is not deleted, not rewritten, and not
marked spent: it still applies on any later pass where that file has not moved.
The orchestrator decides whether to re-settle it against the current code or
withdraw it with `review.finding_disposition_reverted` above. Silent expiry is
precisely the invisible mechanical act ADR-0016 exists to refuse.

**Advisory, so a failed write warns rather than aborting** — the asymmetry with
`review.finding_settled`, which refuses the whole settle on a failed emit, is
deliberate and runs the same direction both times. There the audited act
*creates* a durable suppression, so an unrecorded one is invisible; here the
act is *declining* to suppress, which is already the safe outcome and is
already visible twice over — in the rendered verdict (the posted comment or, on
a one-session lane, `.claude/review-verdict.md`, and `blocker.details` on a
park) under "Settled findings re-raised (the code moved)", and in the finding
that kept blocking.

Fails toward surfacing: an unresolvable ref (a rebase or force-push orphaning
the settled sha) or an unreadable worktree is reported as drift rather than
assumed clean.

**Querying:** `cw event tail --type review.finding_disposition_stale --json`.
Same archive caveat as `review.finding_claim_shadowed` above.

Deliberately **not** in `_DEFAULT_OPERATOR_EVENT_TYPES`: per-finding, per-pass
volume, in the same class as `review.finding_claim_shadowed`, and the rendered
verdict already carries the operator-facing version.

`correlation_id` is the ticket id, always — this event is emitted from inside a
review pass, which has one.

### `review.fixed_disposition_downgraded`

**Emitter:** `verify_fixed_dispositions` (`cw.review_adjudication`), reached
only from `cw review verify-fixes` (`cw.cli.review`) — the Claude-native
backend's `auto-dev-review.md` Step 3c. The codex backend never calls it.
**Payload:**
```json
{
  "file": "<str>",
  "line_start": "<int | null>",
  "line_end": "<int | null>",
  "severity": "MUST_FIX | SHOULD_FIX | DEBT | NIT | PRINCIPLE",
  "summary": "<str>",
  "reviewers": ["<str>"],
  "disposition_detail": "<str>"
}
```
**Semantics:** GitHub #2009. One event per `"fixed"` disposition that
`verify_fixed_dispositions` walked back to `"dropped"` because the fix-cycle
diff never touched the finding's cited location. Before this event the
downgrade's only records were a WARNING log line and the bare
`ReviewVerdict.downgraded_disposition_count` on the verdict artifact; the
event is its durable, per-finding audit record, emitted inline for the same
"recording is not separable from the mutation" reason as
`review.finding_voided` above. The run-level count also reaches the terminal
sentinel as `review.downgraded_disposition_count`
([headless-contract.md](headless-contract.md) Note A15).

Distinct from `review.finding_voided` rather than a reuse of it: a downgrade
corrects a false fix *claim*, a void suppresses a *finding*, and one type
could not say which mechanism fired.

Deliberately **not** in `_DEFAULT_OPERATOR_EVENT_TYPES`: record-only, like
the downgrade itself — it never re-opens a gate, and Step 3c already surfaces
each downgrade in `friction_highlights`.

**Querying:** `cw event tail --type review.fixed_disposition_downgraded --json`.

`correlation_id` is the `ticket_id` from the `cw review verify-fixes` payload
(required).

### `review.attestation_recorded`

**Emitter:** `record_review_attestation` (`cw.dev_queue.review_attestation`),
reached from the REVIEW clean auto-advance (`_stage_advance_unchecked`, Rule 1
and Rule 3) and from `_record_review_approval` (`approve`, the
`auto_approve_clean_review` recipe, and the refresh-only override re-stamp and
review-less release).
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "head_sha": "<40-hex>",
  "engine": "<str | null>",
  "reviewer_backend": "claude-native | codex | opencode",
  "counts": {"must_fix": 0, "should_fix": 0, "debt": 0, "nit": 0, "principle": 0},
  "verdict": "PASS",
  "refresh": false
}
```
**Semantics:** GitHub #3040 (RFC 0017 II1). A head-pinned review sign-off
attestation was written to the row, or a refresh-only call changed its
`overrides` (`refresh: true`; a refresh that changes nothing emits no event).
`refresh: true` also fires when `cw review debt` records land and fill a
deferral's ticket link (#3094, the debt-record refresh).
`counts` are the unresolved, non-deferred findings outstanding at `head_sha`.
Identity fields come from the row and the attestation, never from the
sentinel. A skipped write is not an event: it is one INFO log line on the
logger `cw.dev_queue.review_attestation` with a reason token
([headless-contract.md](headless-contract.md) §13). Emitted before the
caller saves the queue, so a crash between the two can repeat the event for
the same `(ticket_id, head_sha)`; consumers key on that pair.

### `review.attestation_cleared`

**Emitter:** `_clear_review_approval` (`cw.dev_queue.lifecycle`), the single
revoke helper behind `_stage_regress` and a same-stage REVIEW requeue.
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "head_sha": "<40-hex>",
  "engine": "<str | null>",
  "reviewer_backend": "claude-native | codex | opencode",
  "path": "stage_regress | same_stage_requeue",
  "stage_after": "<stage>"
}
```
**Semantics:** GitHub #3040. The attestation was cleared together with the
review approval. Emitted only when an attestation was present. `stage_after`
is the stage the row holds after the revoke: on `path = stage_regress` it is
the regress target (the row's stage is assigned before the revoke runs), on
`path = same_stage_requeue` it is `review`.

### `review.attestation_rejected`

**Emitter:** `record_review_attestation` (`cw.dev_queue.review_attestation`).
**Payload:**
```json
{
  "ticket_id": "<str>",
  "client": "<str>",
  "head_sha": "<40-hex>",
  "reason": "attestation_oversized",
  "finding_count": "<int>",
  "size_bytes": "<int>",
  "max_findings": 200,
  "max_bytes": 65536
}
```
**Semantics:** GitHub #3040. A candidate attestation exceeded
`MAX_ATTESTATION_FINDINGS` or `MAX_ATTESTATION_BYTES` and was not written (it
is never truncated). A WARNING log line with the same values precedes it.

None of the three is in `_DEFAULT_OPERATOR_EVENT_TYPES`: they are audit
records, not pages. `correlation_id` is the ticket id.

### `watched_pr.collision`

**Emitter:** `register_or_adopt_watched_pr` (`cw.dev_queue.crud`).
**Payload:**
```json
{
  "client": "<str>",
  "repo": "<str>",
  "pr_number": "<int>",
  "colliding_client": "<str>",
  "colliding_source": "<str>"
}
```
**Semantics:** GitHub #1927. A `stale_dispatch` park's `WatchedPr` registration
found an active watch for the same `(repo, pr_number)` already owned by a
DIFFERENT, non-`None` client. `register_watched_pr`'s existing
`(repo, pr_number, active)` dedup has no `client` dimension, so a bare `False`
return from it is indistinguishable from "already handled" — for this
producer specifically, it can mean a second client's park can never be
attributed a merged-PR fact and will hold its lane slot `BLOCKED_ON_USER`
indefinitely. `register_or_adopt_watched_pr` refuses that silent outcome:
when the existing watch is client-less (the common case — a pre-existing
webhook/cli watch), it adopts it in place instead (no event, `client` is
simply set); this event fires only for the genuine collision, where the
existing watch already belongs to someone else.

`correlation_id` is `client`.

`colliding_source` can be `dependency_hold` since #2321 (the `WatchedPr.source`
value for a `cw dev-queue hold` or a worker `dependency_unmerged` park with
`depends_on_pr`). The hold verb refuses a colliding hold on a read-only
pre-check inside its lock, before any mutation, and that refusal emits no
event. The hold verb emits this event only in the narrow race where another
client registers the same repo and PR after the pre-check and before the
verb's own registration; the verb then exits non-zero and the row stays held.
The serve-tick registration emits it on every tick while a collision persists.
A `WatchedPr` retired by #3654 (dismissed once its PR is terminal and no row
references it) no longer collides; a still-referenced terminal watch keeps
colliding.

Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`
(`orchestrator_config/operator_forward.py`): the condition requires two dev-queue clients
mapped to the same repo colliding on the same PR number, which the codebase's
`(client, repo)` injectivity premise (#1269) treats as configuration drift
rather than a steady-state outcome. The event exists as the durable,
queryable record (`cw event tail`/`cw event wait`); opting it into the
default push-notification forward-set is a separate policy call left for a
follow-up if this proves to fire in practice.

### `worktree.fast_forwarded`

**Emitter:** `_ff_reused_worktree` (`cw.worktree`), reached from
`create_worktree(..., refresh=ReuseRefreshOptions(...))` — the dispatch claim path and
`dispatch_fix_agent`.
**Payload:**
```json
{
  "client": "<str>",
  "ticket_id": "<str | null>",
  "branch": "<str>",
  "worktree_path": "<str>",
  "old_sha": "<str, full 40-char SHA>",
  "new_sha": "<str, full 40-char SHA>"
}
```
**Semantics:** GitHub #2213. The reuse refresh can move a reused per-ticket
worktree's `HEAD` on its own (a strict `git merge --ff-only` to a freshly
fetched `origin/<branch>`), so an operator asking "why is my worktree at a
different commit than I left it?" gets a durable answer here instead of only a
debug log: which client and ticket, which worktree, and the exact before/after
commits.

**Emitted only when `HEAD` actually moved** (`new_sha != old_sha` after a
successful `merge --ff-only`). Nothing is emitted on the no-op paths: the
worktree already current, ahead of origin, or diverged from it; a fast-forward
git refused; a worktree occupied by a live session or worker (the refusal is
raised, nothing is touched); or one not refreshed (dirty, failed fetch, wrong
branch, or a branch absent from origin that has commits of its own). A record
per turn would be noise. A merge that succeeds but leaves `HEAD` where it was
("Already up to date") also emits nothing.

**Branch absent from origin is no longer an unconditional no-emit case
(#2328):** a never-pushed branch with NO commits beyond
`origin/<default_branch>` is exactly as stale as a pushed one that fell
behind, so it is fast-forwarded to `origin/<default_branch>` through the same
path as the pushed-branch case above, and CAN emit this event. Only a
never-pushed branch that has commits of its own beyond `origin/<default_branch>`
keeps the old no-emit behavior.

The event is written after the fast-forward has completed and is best-effort:
an `OSError` from the write (full disk, unwritable inbox) is logged at
`WARNING` and never turns the completed fast-forward into "not refreshed" or
raises. A lost line is the failure mode, not a wrong outcome.

`correlation_id` is the `ticket_id` when the caller supplied one (the claim
path passes the task's ticket id; `dispatch_fix_agent` passes its own), else
absent (`ticket_id` is `null` in the payload).

Audit-only: **not** forwarded to the operator-attention channel. It is not in
`_DEFAULT_OPERATOR_EVENT_TYPES` (`orchestrator_config/operator_forward.py`, an allowlist), so
the default is exclusion; a mechanical, strictly-forward move is not an
operator alert. It exists as the durable, queryable record
(`cw event tail --type worktree.fast_forwarded`).

### Operator-attention channel (RFC 0008 W3, #1002)

A server-side filter (`cw.cw_operator_events`) forwards a declarative subset
of this bus — `task.transition` (only for terminal/attention-worthy
`new_status` values: `blocked_on_user`, `awaiting_operator_signoff`,
`completed`, `failed`, `cancelled` by default), `task.deleted`,
`session.needs_attention`, all seven `pr.*` types (the five PR-lifecycle
events plus `pr.action_taken`/`pr.action_failed`), `session.liveness_changed`
(only at `new_bucket >= stale_30m`), `operator.escalation`,
`gate.auto_approve_failed`, and `gate.auto_approve_held` — onto a distinct
`cw-operator` SSE topic on the existing `cw_queue_events_server`, consumed
with cursor name `"operator-channel-bridge"`. `concierge.recovered`,
`concierge.recovery_backoff_armed` and
`concierge.hook_context_conflict_refused` are deliberately excluded
(audit-only), as is `worktree.fast_forwarded`. The outbox drain's
`outbox.entry_unverified`, `outbox.entry_skipped` and `outbox.entry_pending`
(#3706) are forwarded by default; `outbox.entry_delivered` is audit-only.

Since #3976 the default set also holds every type `cw orchestrate watch`
pages on (`WATCHED_TYPES` in `cw.models.enums`), so `session.timed_out`,
`session.reap_proposed`, `session.stage_timed_out_retried` and
`session.phantom_reverted` forward too. A repeat of a watched page is
suppressed by the watch's latch until a resolving event (`task.transition`,
`ticket.requeued`, `task.deleted`, `lane.resumed`, a client-wide
`dispatch.tick`) clears it, and each watched push carries the row's
`next_command`. Every 30 s the bridge also runs the watch's stuck-pending scan
and pushes an ephemeral `task.pending_stuck`, which is not a registered event
type and is never written to this inbox.
See [`docs/operator-channel.md`](operator-channel.md) for the filter
reference, the parity rules, subscription instructions, and degradation
contract.

## CLI

### Record an event

```bash
cw event record pr.registered --payload '{"pr": 42, "repo": "owner/repo"}'
cw event record pr.ci_failed --payload '{"pr": 42, "repo": "owner/repo", "run_id": "r1", "failed_checks": ["lint"]}' \
    --correlation-id "corr-abc"
```

`cw event record` accepts only the producer-facing subset of event types:
`ticket.enqueued`, `session.spawned`, `session.completed`,
`session.timed_out`, `stage.entered`, `stage.errored`, `pr.registered`,
`pr.ci_failed`, `pr.review_received`, `pr.mergeable`, `pr.merged`. The
orchestrator-internal types (`task.*`, `dispatch.*`, reconcile events, etc.)
are emitted only from inside cw and cannot be recorded from the CLI.

### Tail events

```bash
# All events
cw event tail

# From a consumer cursor (advances cursor after reading)
cw event tail --since daemon

# Since an ISO timestamp
cw event tail --since 2025-01-01T00:00:00Z

# Filter by type (repeatable)
cw event tail --type pr.ci_failed --type pr.review_received

# Filter by payload.client (repeatable; comma-separated also accepted)
cw event tail --client my-client

# Collapse repeated terminal re-fires (timed_out, reap_proposed,
# needs_attention, stage_timed_out_retried) for the same session
cw event tail --dedup-terminal

# Collapse consecutive same-type repeats into `TYPE xN over Mm` summary lines
cw event tail --collapse-repeats

# Return only the most recent N matching events (filter-then-limit)
cw event tail --limit 20
cw event tail -n 20

# Machine-readable JSON output
cw event tail --json
```

One-shot `--since <consumer>` with an unknown consumer initializes the cursor
at the end of the inbox (no history replay) instead of replaying everything.

`--limit`/`-n` bounds the already-filtered set to the most recent N events; it
is not supported with `--follow`, which streams unboundedly. The default
(non-`--json`) output format is compact: nested dict/list-of-dict payload
fields — e.g. `dispatch.tick`'s `lanes` and `lane_occupants` — are omitted,
while scalar fields and scalar-lists are kept regardless of length (the
filter is shape-based, not size-based). `--json` is unaffected and always
emits the full event, nested fields included.

`--collapse-repeats` merges consecutive events of the same type sharing an
identical compact payload into a single `TYPE xN over Mm` summary line; a
run interrupted by an unrelated event re-opens rather than merging across
the gap. It is not supported with `--follow` (see below) — collapsing
requires buffering a run until it closes, which would delay events past
the immediate-flush contract. It composes with `--dedup-terminal` and
`--limit`, applied last in the pipeline (filter → limit → dedup-terminal →
collapse-repeats). `--json` is unaffected: passing `--collapse-repeats`
with `--json` is a no-op, one JSON line per original event.

### Follow mode

Add `--follow` (or `-f`) to stream new events in real time instead of exiting
after the first read.  Output is line-buffered — each event flushes immediately,
so piping to `jq --unbuffered` or `grep` works without stalling.

```bash
# Stream all new events (blocks until SIGINT)
cw event tail --follow

# Combine with --since, --type, --json
cw event tail --since 2026-07-15T00:00:00Z --type session.completed --json --follow
cw event tail --since daemon --type pr.mergeable --follow
```

Behaviour notes:
- Polls the inbox every 50 ms; events are visible within 100 ms of being written.
- `--since <consumer>` in follow mode loads the consumer's saved cursor as the
  starting position but does **not** advance it — cursor advance is one-shot only.
- If the consumer cursor is not found (unknown consumer or rotated inbox), a
  warning is printed to stderr and replay starts from the beginning of the inbox.
- Exits with code 130 on SIGINT (`Ctrl-C`), 0 on broken pipe.
- Out of scope: persistent cursor advance on `--follow`; `--since now` semantics
  (`now` is treated as a consumer name — use an ISO timestamp instead).

### Wait for an event

`cw event wait` blocks until a matching event arrives — the scripting
primitive for "tell me when ticket X does anything":

```bash
# Block until any event correlates to ticket CW-42 (correlation_id match)
cw event wait --ticket CW-42

# Wait for a specific session to complete, with a 10-minute ceiling
cw event wait --session ab12cd34 --type session.completed --timeout 600

# Wait for the next attention-worthy signal on a client
cw event wait --client my-client --type session.needs_attention,session.timed_out

# Stream every match instead of exiting on the first
cw event wait --ticket CW-42 --follow
```

Behaviour notes:
- Reads from the **beginning** of the inbox, so events recorded before the
  command started also match — safe to start after the fact.
- Outputs one JSON line per match. Exits 0 on match (or `--follow`
  exhaustion); non-zero on timeout (default ceiling 3600 s).
- `--ticket` matches the event's `correlation_id`; `--session` and `--client`
  match the payload's `session_id` / `client` fields. `--type` is repeatable
  and accepts comma-separated values.

### Prune events

`events/inbox.jsonl` grows unbounded by default. `cw event prune` truncates
it by age or by count (issue #856):

```bash
# Keep only the newest 500 events; archive the rest (default)
cw event prune --keep 500

# Archive everything created before a cutoff timestamp
cw event prune --before 2026-01-01T00:00:00Z

# Hard-drop instead of archiving
cw event prune --keep 500 --delete

# Machine-readable output
cw event prune --keep 500 --json
```

Behaviour notes:
- `--before` and `--keep` are mutually exclusive; exactly one is required.
- By default (no `--delete`), pruned events are appended to
  `events/inbox.<YYYY-MM-DD>.jsonl` (plain JSONL, no compression) before being
  dropped from `inbox.jsonl`. Repeated prunes on the same day append to the
  same archive file.
- Archives are not kept forever: the dispatch loop deletes any
  `inbox.<YYYY-MM-DD>.jsonl` dated more than `event_archive_retention_days`
  (default 30; `0` keeps them) before today, at most once an hour (#4026).
  `cw doctor`'s `event-archives` check reports their count, size, oldest date
  and the last sweep.
- `--delete` discards pruned events outright — nothing is written.
- The read, rewrite, and archive-append happen under a single acquisition of
  the inbox lock, so a concurrent `record_event`/`read_events` call sees
  either the pre-prune or post-prune inbox, never a partial state.
- No audit event is emitted for a prune (avoids a self-deadlock: the inbox
  lock is not reentrant).
- `--json` emits exactly this schema:

  ```json
  {
    "archived_count": 3,
    "deleted_count": 0,
    "archive_path": "/home/user/.local/share/cw/events/inbox.2026-07-07.jsonl",
    "kept_count": 2
  }
  ```

  `archive_path` is `null` when nothing was archived (empty inbox, or
  `--delete` was passed).

## Python API

```python
from cw.events import record_event, read_events, advance_cursor
from cw.models import OrchestratorEventType

# Record
event = record_event(
    OrchestratorEventType.PR_REGISTERED,
    {"pr": 42, "repo": "owner/repo"},
    correlation_id="corr-123",
)

# Read all events newer than the daemon's cursor
events = read_events(consumer="daemon")

# Advance the cursor after processing
if events:
    advance_cursor("daemon", events[-1].id)
```

## Naming note

The existing `cw.history.EventType` covers session lifecycle events
(SESSION_STARTED, SESSION_BACKGROUNDED, etc.) and is stored per-client in
`~/.local/share/cw/history/<client>.jsonl`.

The new `OrchestratorEventType` (in `cw.models`) covers orchestrator-level
signals (PR lifecycle, ticket queue, cross-session coordination) and is stored
in the shared `inbox.jsonl` above.

## Out of scope (downstream)

Emitter wiring inside `/auto-dev` and `/review-monitor` skills (in the
`global-claude` repo) is handled separately — those skills will call
`cw event record` as part of their workflows once upgraded.
