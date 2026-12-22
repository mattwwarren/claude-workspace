# Operator exit and live delivery, 2026-12 (RFC 0026 B4)

This document says, for Claude Code, Codex and OpenCode, what happens to queued
work when the operating session ends, and which push paths can reach an idle
operator. It is the evidence record for #4421.

Every live cell is `untested`. An implementing worker cannot send to an operator
session (`src/cw/cli/watch_delivery.py::watch_target` refuses inside a dispatch
worker), so an operating session runs the [rehearsal](#rehearsal-checklist) and
fills the cells in. #4421 stays open until then, and A3, A4 and A5 must not treat
B4 as complete before the live cells are recorded.

Until a harness passes both exit cells of the `run` or `serve` row, use
agent-issued ticks there: `cw dev-queue run --once -c "$client"` from the session.

## Scope and evidence

- Written on 2026-12-22 against cw 1.132.1 at commit 31538e76c, on Linux.
- Versions on that host, read with `--version`: Claude Code 2.1.354 and Codex
  0.179.0. The `opencode` command was not found.
- **Hermetic** evidence is a test or the code itself. It appears only in the
  "Limit by construction" column and in [Limits](#limits-by-construction).
- **Live** evidence is a run against a real harness session. No live outcome here
  is inferred from code or from another harness.

## Definitions

- **Live outcome.** `worked`, `attempted_failed`, `unsupported` or `untested`.
  `unsupported` needs a live run that shows it. A limit proven by code alone
  stays in its own column and the outcome stays `untested`.
- **Delivery ack.** Whether anything confirmed receipt, such as a queue
  acknowledgment. In the exit matrix it is `n/a` once a cell is run.
- **Operator response.** In the delivery matrix, the idle session completes a
  turn, with no typed input, that names the alert. In the exit matrix, the next
  operator recovers the active result. An ack is not a response, and `worked`
  requires a response.
- **Normal exit.** The operator quits the harness through its own exit command.
  The hermetic tests model the loop's end as SIGTERM.
- **Unexpected exit.** The harness process or its terminal dies. The hermetic
  tests model it as SIGHUP and SIGKILL.

A cell that has been run starts its ack with `yes`, `no` or `n/a`, starts its
response with `yes` or `no`, and starts its evidence with
`live YYYY-MM-DD, cw <commit>, ` followed by the rest of the record. Write only
the first eight characters of an event id, because the privacy test refuses a
full UUID.

## Operator-exit matrix

The three paths are:

- **Agent-issued ticks.** The recommended recipe. The session runs one tick at a
  time.
- **`run` or `serve` in the session.** A continuous loop as a child of the
  operating session.
- **Supervised `serve`.** `serve --supervised` under tmux or `nohup`. It is a
  service that outlives the operator by design, so it does not meet the
  no-new-work-after-exit contract.

| Harness | Path | Scenario | Live outcome | Delivery ack | Operator response | Limit by construction | Fallback | Evidence or command to run |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Claude Code | Agent-issued ticks | Normal exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then quit the harness |
| Claude Code | Agent-issued ticks | Unexpected exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then kill the harness process |
| Claude Code | `run` or `serve` in the session | Normal exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then quit the harness |
| Claude Code | `run` or `serve` in the session | Unexpected exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then kill the harness process |
| Claude Code | Supervised `serve` | Normal exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then quit the harness |
| Claude Code | Supervised `serve` | Unexpected exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then kill the harness process |
| Codex | Agent-issued ticks | Normal exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then quit the harness |
| Codex | Agent-issued ticks | Unexpected exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then kill the harness process |
| Codex | `run` or `serve` in the session | Normal exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then quit the harness |
| Codex | `run` or `serve` in the session | Unexpected exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then kill the harness process |
| Codex | Supervised `serve` | Normal exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then quit the harness |
| Codex | Supervised `serve` | Unexpected exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then kill the harness process |
| OpenCode | Agent-issued ticks | Normal exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then quit the harness |
| OpenCode | Agent-issued ticks | Unexpected exit | untested | untested | untested | L1 | [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run --once -c "$client" --max-parallel 1`, then kill the harness process |
| OpenCode | `run` or `serve` in the session | Normal exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then quit the harness |
| OpenCode | `run` or `serve` in the session | Unexpected exit | untested | untested | untested | L2 | Agent-issued ticks. [Read](#read-the-preserved-result) then [route](#route-it-without-claiming) | `cw dev-queue run -c "$client" --max-parallel 1`, then kill the harness process |
| OpenCode | Supervised `serve` | Normal exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then quit the harness |
| OpenCode | Supervised `serve` | Unexpected exit | untested | untested | untested | L3 | Stop the supervisor before the operator exits | In a tmux pane outside the harness, `cw dev-queue serve --supervised -c "$client" --max-parallel 1`, then kill the harness process |

Workers are expected to survive the exit. Codex and OpenCode workers and local
runs start in their own process session
(`src/cw/executor_launch.py::_launch_logged_subprocess`,
`src/cw/codex_runner.py::RealCodexJobRunner`). Claude workers belong to the
Claude daemon, which only a live run can confirm.

`tests/test_operator_exit.py` covers the state either exit leaves behind: one
active row with a recorded result, one pending row and no loop. A second tick
does not start a second worker for a running row
(`tests/test_dispatch.py::TestNoDoubleDispatch::test_no_double_dispatch`).

## Delivery matrix

The paths are:

- **`claude --bg` plus development channel.** What `cw orchestrator-start`
  launches by default. #4031 item 1 reports that a background session drops the
  channel flag. That is unconfirmed for this command.
- **Interactive attach to `cw-operator`.** An ordinary `claude` session started
  as in [Attaching one session by hand](operator-channel.md#attaching-one-session-by-hand).
- **Plugin monitor.** `cw orchestrator-start --delivery plugin-monitor`.
- **Monitor-tool watch.** `cw orchestrate watch` armed under the Monitor tool.
- **`cw-pr-events`.** The PR channel proxy, fed by the repository's workflow.
- **Codex watch** and **OpenCode watch.** `cw orchestrate watch` with a target, as
  in [Codex and OpenCode](operator-channel.md#codex-and-opencode).

| Harness | Path | Scenario | Live outcome | Delivery ack | Operator response | Limit by construction | Fallback | Evidence or command to run |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Claude Code | `claude --bg` plus development channel | Attention page | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client"`, then park a ticket |
| Claude Code | `claude --bg` plus development channel | PR update | untested | untested | untested | L8 | `gh pr view` | `cw orchestrator-start -c "$client"`, then change the PR |
| Claude Code | `claude --bg` plus development channel | Subscriber disconnect and reconnect | untested | untested | untested | L7 | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client"`, then stop and restart the subscriber |
| Claude Code | `claude --bg` plus development channel | Channel-server restart | untested | untested | untested | L7 | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client"`, then restart the channel server |
| Claude Code | `claude --bg` plus development channel | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client"`, then `kill -HUP <supervisor pid>` |
| Claude Code | Interactive attach to `cw-operator` | Attention page | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `claude --mcp-config <inline config> --dangerously-load-development-channels=server:cw-operator`, then park a ticket |
| Claude Code | Interactive attach to `cw-operator` | PR update | untested | untested | untested | L8 | `gh pr view` | `claude --mcp-config <inline config> --dangerously-load-development-channels=server:cw-operator`, then change the PR |
| Claude Code | Interactive attach to `cw-operator` | Subscriber disconnect and reconnect | untested | untested | untested | L7 | `cw dev-queue tasks -c "$client"` | `claude --mcp-config <inline config> --dangerously-load-development-channels=server:cw-operator`, then stop and restart the subscriber |
| Claude Code | Interactive attach to `cw-operator` | Channel-server restart | untested | untested | untested | L7 | `cw dev-queue tasks -c "$client"` | `claude --mcp-config <inline config> --dangerously-load-development-channels=server:cw-operator`, then restart the channel server |
| Claude Code | Interactive attach to `cw-operator` | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `claude --mcp-config <inline config> --dangerously-load-development-channels=server:cw-operator`, then `kill -HUP <supervisor pid>` |
| Claude Code | Plugin monitor | Attention page | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, then park a ticket |
| Claude Code | Plugin monitor | PR update | untested | untested | untested | L4 | `gh pr view` | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, then change the PR |
| Claude Code | Plugin monitor | Subscriber disconnect and reconnect | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, then stop and restart the subscriber |
| Claude Code | Plugin monitor | Channel-server restart | untested | untested | untested | L10 | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, then restart the channel server |
| Claude Code | Plugin monitor | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, then `kill -HUP <supervisor pid>` |
| Claude Code | Monitor-tool watch | Attention page | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes`, then park a ticket |
| Claude Code | Monitor-tool watch | PR update | untested | untested | untested | L4 | `gh pr view` | `cw orchestrate watch -c "$client" --all-lanes`, then change the PR |
| Claude Code | Monitor-tool watch | Subscriber disconnect and reconnect | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes`, then stop and restart the subscriber |
| Claude Code | Monitor-tool watch | Channel-server restart | untested | untested | untested | L10 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes`, then restart the channel server |
| Claude Code | Monitor-tool watch | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes`, then `kill -HUP <supervisor pid>` |
| Claude Code | `cw-pr-events` | Attention page | untested | untested | untested | L9 | Another path, or `cw dev-queue tasks -c "$client"` | `cw pr-channel serve --port 18788`, with the proxy in the session, then park a ticket |
| Claude Code | `cw-pr-events` | PR update | untested | untested | untested | L9 | `gh pr view` | `cw pr-channel serve --port 18788`, with the proxy in the session, then change the PR |
| Claude Code | `cw-pr-events` | Subscriber disconnect and reconnect | untested | untested | untested | L7, L9 | `gh pr view` | `cw pr-channel serve --port 18788`, with the proxy in the session, then stop and restart the subscriber |
| Claude Code | `cw-pr-events` | Channel-server restart | untested | untested | untested | L7, L9 | `gh pr view` | `cw pr-channel serve --port 18788`, with the proxy in the session, then restart the channel server |
| Claude Code | `cw-pr-events` | Dispatch-supervisor restart | untested | untested | untested | L9 | `gh pr view` | `cw pr-channel serve --port 18788`, with the proxy in the session, then `kill -HUP <supervisor pid>` |
| Codex | Codex watch | Attention page | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, then park a ticket |
| Codex | Codex watch | PR update | untested | untested | untested | L4 | `gh pr view` | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, then change the PR |
| Codex | Codex watch | Subscriber disconnect and reconnect | untested | untested | untested | L6 | Check the destination, then restart with the same scope | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, then stop and restart the subscriber |
| Codex | Codex watch | Channel-server restart | untested | untested | untested | L10 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, then restart the channel server |
| Codex | Codex watch | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, then `kill -HUP <supervisor pid>` |
| OpenCode | OpenCode watch | Attention page | untested | untested | untested | L5 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, then park a ticket |
| OpenCode | OpenCode watch | PR update | untested | untested | untested | L4 | `gh pr view` | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, then change the PR |
| OpenCode | OpenCode watch | Subscriber disconnect and reconnect | untested | untested | untested | L6 | Check the destination, then restart with the same scope | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, then stop and restart the subscriber |
| OpenCode | OpenCode watch | Channel-server restart | untested | untested | untested | L10 | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, then restart the channel server |
| OpenCode | OpenCode watch | Dispatch-supervisor restart | untested | untested | untested | none known | `cw dev-queue tasks -c "$client"` | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, then `kill -HUP <supervisor pid>` |

## Limits by construction

These follow from code or a hermetic test. They are not live outcomes.

| Id | Limit | Evidence |
| --- | --- | --- |
| L1 | `run --once` returns after one tick, so nothing claims between ticks. The tick itself can claim pending work unless every lane is paused | `src/cw/dispatch/loop.py::run_dispatch_loop`, `tests/test_operator_exit.py::test_recovery_tick_without_a_pause_claims_the_pending_row` |
| L2 | A continuous loop claims pending work for as long as its process lives. When SIGTERM, SIGHUP or SIGKILL ends it, the lock is free for the next operator | `src/cw/config.py::dispatch_loop_lock`, `tests/test_dispatch_loop_lock.py::test_operator_exit_signal_leaves_no_stale_lock`, `tests/test_dispatch_loop_lock.py::test_sigkill_leaves_no_stale_lock` |
| L3 | A supervised loop under tmux or `nohup` keeps claiming after the operator exits. From a plain terminal, SIGHUP asks the supervisor for a restart, so closing the window may start one more child (inferred, to be rehearsed) | `src/cw/dispatch_supervisor.py::_on_sighup`, `tests/test_dispatch_supervisor.py::test_operator_sighup_overrides_identity_memo_and_min_interval` |
| L4 | The attention watch pushes no PR updates, on any harness or through the plugin monitor | `src/cw/models/enums/event_types.py::WATCHED_TYPES`, `tests/test_cli_orchestrate_watch.py::test_pr_events_are_never_sent_to_a_target` |
| L5 | The watch paths carry alert text only. They provide no MCP ticket tools and no subscription handoff | `src/cw/orchestrator_session.py::monitor_launch_args`, `src/cw/cli/watch_delivery.py::attention_message` |
| L6 | A watch target has no automatic reconnect. A failed send exits 1 and leaves the batch unsaved, so a restart sends it again. If the first send did arrive, the alert is duplicated | `tests/test_cli_orchestrate_watch.py::test_failed_send_exits_and_a_restart_sends_the_alert_once`, `tests/test_attention_stream.py::test_failed_delivery_replays_on_restart` |
| L7 | Channels are live only. The proxy reconnects by itself, but a push broadcast while it was disconnected is never replayed | `src/cw/event_bus.py::EventBus`, `tests/test_event_bus.py::test_subscribe_after_history_receives_nothing_until_a_broadcast`, `tests/test__events_channel_lifecycle.py::test_upstream_goes_away_and_comes_back` |
| L8 | cw learns of a PR state change from a tick's hydration or from the `pr-channel` webhook. A ticks-only recipe with no webhook sees none between ticks | `src/cw/pr_hydrate/__init__.py::hydrate_pr_states`, `src/cw/cw_pr_events_server.py::handle_post_pr_event` |
| L9 | `cw-pr-events` carries only what is posted to its server. It has no attention pages and no changes found by a tick, and a post made while the server is down is lost | `src/cw/cw_pr_events_server.py::handle_post_pr_event`, `src/cw/cw_pr_events_channel.py::_CHANNEL_INSTRUCTIONS` |
| L10 | The watch reads the local event log and uses no channel server | `src/cw/attention_stream.py::AttentionStream` |

An accepted send changes no queue row
(`tests/test_cli_orchestrate_watch.py::test_acknowledged_send_leaves_the_row_unchanged`).
The adapters' own protocol checks are in `tests/test_operator_codex.py` and
`tests/test_operator_opencode.py`.

## Documented caveats

Two caveats on `cw-operator` sessions started by `cw orchestrator-start` come
from cw's docs, not from code or a test here:

- **Idle session.** The Claude daemon stops a finished or waiting session that is
  left unattached for about an hour, and its pushes stop with it. Stay attached,
  or pin it with Ctrl+T in `claude agents`. Source: "Idle stop" under
  [Per-session subscription](operator-channel.md#per-session-subscription-orchestrator)
  and the dispatch runbook's
  [monitoring section](dispatch-runbook.md#after-you-enqueue--monitor-with-the-skills-not-raw-status)
  (#4309).
- **Restarted session.** A stopped and restarted orchestrator session does not
  keep the development-channel flag, so it receives no more pushes. Start a new
  one. Source: "Restart" under the same two sections.

The rehearsal checks both, because neither has a live record here.

## Fallbacks

### Read state

- `cw dev-queue tasks -c "$client"` for the rows.
- The `status` tool, in a session that has the `cw-operator` proxy.
- `cw event tail -c "$client"` for the event log.
- `gh pr view` for a PR.

Read state when a session starts, after `upstream_reconnected`, and after
restarting a watch.

### Read the preserved result

`cw dev-queue wait "$ticket" -c "$client" --timeout 30` reads the result recorded
on the session and leaves the row where it is. Keep the short `--timeout`: the
default is 6 hours. The row may still say RUNNING. That is not the usual end of a
headless Claude worker, whose Stop hook routes the row itself
(`tests/test_cli.py::TestSignalStop::test_signal_stop_no_op_marks_task_completed_directly`).
It happens when the completion event has not been consumed.

`wait` prints a recorded result only when it is an exit result:

- A terminal result such as `no_op` or `shipped` is printed, and `wait` exits
  with that result's code.
- `stage_complete` is not an exit result. `wait` prints no result, only a timeout
  (exit 124), or an `ATTENTION` line (exit 3) when the transcript is stale and
  the worker is not in the daemon roster. Either way, go on to
  [Route it without claiming](#route-it-without-claiming).
- A fix-loop handoff, or a plan or review approval result, on a RUNNING row is
  not an exit result either. `wait` names it in a progress line on stderr and
  times out. An approval result exits 5, reported as not routed, only when the
  wait has run for 300 seconds, so this short timeout ends first.

### Route it without claiming

No pending ticket is claimed, but the tick can still start a push-capable review
fix worker. A full tick reaches `reconcile()`, which dispatches every recorded
fix-loop handoff (`pending_fix_dispatch` on a RUNNING row). This ignores lane
pauses and `review_recipes_enabled`, ignores `-c` and so covers every client, and
skips lane and host-capacity admission. At most three start per tick
(`src/cw/reconcile/fix_dispatch.py::run_fix_dispatch`,
`tests/test_operator_exit.py::test_recovery_tick_starts_a_recorded_fix_worker_despite_the_pause`).

`tests/test_operator_exit.py` pins steps 3 and 4.

1. Stop any loop on the state directory. The tick is refused while one runs.
2. List the lanes and their pause state with `cw lane ls "$client"`, and record
   the rows of **all** clients with `cw dev-queue tasks --json`. A RUNNING row
   with a `pending_fix_dispatch` can get a fix worker in step 4. If you do not
   want that worker, stop here.
3. Run `cw lane pause "$client" <lane>` for **every** lane that is not already
   paused, whether or not it has pending rows. A client with no declared lanes
   has one lane, `default`. Leave already-paused lanes as they are.
4. Run `cw dev-queue run --once -c "$client"`.
5. Run `cw dev-queue tasks --json` again and confirm that no row gained a new
   `session_id` or a new `fix_dispatch_session_id`. A fix worker shows only in
   the second field.
6. When new work is wanted, resume only the lanes paused in step 3.

Why every lane: routing can return the row itself to PENDING before the same tick
claims work, and debt auto-enqueue or a stale-gate release can add or release a
row in a lane that had nothing pending.

Limits of this procedure:

- `cw lane pause` refuses a lane the client does not declare. A row in such a
  lane is not claimed while the lane stays undeclared, so do not add lanes
  between the pause and the tick.
- Pausing a lane that the circuit breaker paused replaces that pause and cancels
  its auto-resume.
- A breaker pause whose cool-down has elapsed can be lifted by the tick itself.
  The lane claims nothing in that tick but is unpaused afterwards. Check
  `cw lane ls "$client"` before starting a loop.
- A result first recorded when reconcile harvests a dead local worker is consumed
  on the next tick at the earliest. Run `--once` again and record what happened.
- A crashed worker with no result still needs reconcile.
- `approve` and `requeue` can settle a lagging row, but they also approve or
  requeue it. They are not recovery commands.

### What the recovery tick also does

It is a full tick, not a read-only step:

- At start: disposes of codex sessions left by the old in-process reviewer, and
  clears executor-blocked markers.
- Consumes every pending completion, for all clients.
- Registers watches for stale dispatches, hydrates PR state, scans shipped PRs
  for red CI, closes review-debt issues when that sweep is enabled, releases
  stale gates and enqueues review debt. The last two can release or add rows.
- Drains the outbox. Reconciles, which can reap or revert rows and run enabled
  review recipes, and those can start workers or push. Reconcile also starts fix
  workers for recorded fix-loop handoffs, for all clients, whether or not any
  recipe is enabled. Fast-forwards local main when it is safely behind.
  `--no-auto-ff` turns that off.
- Housekeeping: the stale-client watchdog, session pruning, temporary-file
  retention and the event-archive sweep.

## Adjacent bugs

An operating session posts these. This change closes nothing.

**#3993** is retired in code. Text to post:

> Checked during #4421 at 31538e76c. The replay this describes can no longer
> happen: #3972 made every channel live only. `EventBus` has no subscriber
> cursors, no ack and no replay on subscribe, and `tests/test_event_bus.py` pins
> that. A new subscription receives only what is broadcast after it connects. I
> think this can be closed.

**#3992** is retired in code. Text to post:

> Checked during #4421 at 31538e76c. The operator proxy no longer filters by
> client (`filter_by_client=False`). The server filters each digest's entries per
> connection (`_shape_digest` in `src/cw/subscription_matching.py`), and
> `tests/test_subscription_matching.py` pins it. Client-less pages are not sent to
> a scoped session, and the dispatch runbook says to read them with
> `cw event tail`. I think this can be closed.

**#4031** item 2 is fixed in code. Item 1 is open and unconfirmed. Text to post:

> Checked during #4421 at 31538e76c. Item 2 (the prompt consumed as a flag value)
> is fixed: the channel flag is now one `=`-joined token (#4317), so it cannot take
> the prompt. Item 1 (`claude --bg` drops the channel flag) is neither confirmed
> nor ruled out by the code. It needs a real `cw orchestrator-start`, which is a
> cell in the #4421 rehearsal. The result will be posted here.

If the rehearsal shows that pushes are dropped, post that result on #4031 and set
the cell to `unsupported` with the evidence. B4 changes no launch behavior.

## Rehearsal checklist

For an operating session, never a dispatched worker.

### Setup

- [ ] Isolate it: a dedicated OS user, container or VM with its own harness
  logins. XDG variables alone are not enough. The orchestrator config, the daemon
  roster, `~/.cw/wt` and the `~/.cw/tmp` retention sweep resolve from `HOME`, and
  daemon workers do not inherit the launcher's environment.
- [ ] Start `cw queue-channel serve --port 18789` and
  `cw pr-channel serve --port 18788`. Set `CW_QUEUE_EVENTS_BASE_URL` and
  `CW_OPERATOR_EVENTS_BASE_URL` to the first and `CW_PR_EVENTS_BASE_URL` to the
  second. `cw orchestrator-start` reads `CW_OPERATOR_EVENTS_BASE_URL` at launch.
- [ ] Prepare a disposable repository and PR, cap 1, one active and one pending
  ticket, no enabled review recipes, and no row with a `pending_fix_dispatch`.
- [ ] `cw up` (#4358) has not landed, so start each server separately.

### Cells

- [ ] Operator exit, per harness, normal then unexpected. Kill only the process
  the rehearsal started. Record whether the worker finished, whether the pending
  row stayed pending, and how the result was recovered.
- [ ] Attention page, per path. Leave the session idle, then let a ticket need
  attention.
- [ ] PR update, per path. With `serve` running and every lane of the client
  paused, its ticks hydrate PR state. With no loop, follow
  [Route it without claiming](#route-it-without-claiming).
- [ ] Subscriber disconnect, then reconnect. Record what was replayed, lost or
  duplicated.
- [ ] Channel-server restart. On a watch path, confirm that alerts still arrive.
- [ ] Dispatch-supervisor restart: record the lane state, then
  `kill -HUP <supervisor pid>`. `run --once` is refused while `serve` holds the
  state directory. Before any recovery tick, stop the supervisor with
  `kill -TERM <supervisor pid>` or Ctrl-C in its own terminal and confirm it has
  exited. SIGINT sent to the supervisor pid alone only stops restarts and leaves
  the child looping. SIGTERM sends the child SIGINT and kills it after 120
  seconds, so it can end a tick early.
- [ ] Closed terminal with a supervised loop outside tmux. Record whether a new
  child claimed the pending row.
- [ ] `claude --bg` plus development channel (#4031 item 1).
- [ ] The two [documented caveats](#documented-caveats): a session left unattached
  for more than an hour, and one that was stopped and restarted.

### Evidence for each cell

- [ ] Date, cw commit, harness version and exact command.
- [ ] The first eight characters of the triggering event id.
- [ ] Delivery ack: when, and what acknowledged, or none.
- [ ] Operator response, recorded separately: the time and an excerpt of the turn
  that names the alert, or none.
- [ ] Row statuses before and after.
- [ ] Duplicates: `session.spawned` events per ticket and stage, PRs, pushes and
  tracker comments, before and after each restart.
- [ ] Outcome.

### Finish

- [ ] Stop only the processes the rehearsal started, by pid.
- [ ] Record the live results on #4421 before the ticket is closed.
