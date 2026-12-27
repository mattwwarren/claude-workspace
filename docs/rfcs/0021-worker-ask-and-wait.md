# RFC 0021 — Worker ask-and-wait: a plan-stage worker asks its orchestrator without ending its turn

## Summary

A plan-stage worker that has questions it cannot settle from the ticket parks today: it posts the questions, emits a pause sentinel and exits. The orchestrator session answers, the row is requeued, and a fresh plan session starts from the persisted draft. The answer usually takes under a minute. The second plan session takes about twenty.

This RFC lets the worker ask before it parks. On a lane that opts in, the plan stage calls one blocking MCP tool with the same question bundle it would have parked on. The call stays open while an orchestrator answers through `cw dev-queue resolve`. The answer is written to the dev-queue row first and then returned to the worker, which folds it into the plan and carries on in the same session with its context intact. If nobody is subscribed, the budget runs out, or the orchestrator says the question needs a human, the tool returns `park` and the worker takes today's park exit unchanged.

The scope is deliberately narrow: plan-stage ambiguity and premise questions only, claude-native first, codex PLAN through its Python driver. The row stays the record and MCP is only the transport. Nothing here removes the park path, the session mailbox or the poll fallback.

## Motivation

All counts are from one host's event log for November 2026, across every client: 446 tickets, 6,641 `task.transition` events, 633 parks.

- **181 parks (29%) are questions.** 167 `ambiguities_pending_resolution` and 14 `premises_pending_verification`, every one at the plan stage. 153 tickets hit at least one, and 24 hit two or three rounds.
- **352 parks (56%) are `blocked`, and almost none are questions.** The largest reasons are review-stage mechanics: `codex_fix_gate_failed` (50), `fix_loop_diverging` (37), `codex_fix_growth_budget_exceeded` (34), `impl_failed` (34), `review_not_converging` (30). An ask tool does nothing for these, which is why this RFC does not reach past the plan stage.
- **50 parks are approval gates** that the gate recipes already release in a median of 0.2 to 0.3 minutes.
- **The respawn is the cost, not the wait.** A plan run that follows a question park has a median of 20.9 minutes, against 14.3 minutes for a first plan run. This figure is rough: only 42 resumed runs paired cleanly in the log, and they lean toward runs that parked again.

So the prize is roughly 180 extra plan sessions a month, each longer than the one it replaces.

Two standing records say this cannot be done, and both are out of date for a Claude-hosted worker:

- ADR-0017 delivers an operator message only by respawning a paused session, and defers the live case to #2255 because no busy/idle signal exists.
- `docs/spikes/claude-bg-wakeup-drop-findings.md:53` records that no code path injects anything into a running `claude --bg` process.

Both are about pushing a message into a session that did not ask for one. A worker that calls a tool and waits for the result has chosen its own safe moment, so no busy/idle signal is needed and nothing is injected.

### What the spike showed

Run on 2026-11-30 with Claude Code 2.1.332 and codex-cli 0.172.0, against a throwaway stdio MCP server whose one tool sleeps for a given time. Each Claude run was a real `claude --bg` session.

- **A blocked call is backgrounded after 120 seconds unless the worker turns that off.** With default settings, the session received `MCP tool "spike/block_for" is still running after 120s. It was moved to the background` at exactly 120 seconds, ended its turn, and ran its Stop hooks. The completion later woke a new turn. For a cw worker that Stop is the abandoned-exit park, and the wakeup is the one #1889 found unreliable.
- **`CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` in a settings `env` block prevents it under `--bg`.** Two sessions with that setting were still inside the tool call, in the same turn, more than five minutes in.
- **The client sends a progress token,** so the server can send `notifications/progress` heartbeats.
- **Codex refuses an unannotated tool under cw's exec policy:** `MCP tool call requires approval, but approval policy is never`. Either `-c mcp_servers.<name>.default_tools_approval_mode="approve"` or a `readOnlyHint` annotation on the tool lets the call through.
- **Codex honors `-c mcp_servers.<name>.tool_timeout_sec` under `codex exec`.** With the value set to 20, a 60-second call was cancelled at 20 seconds with a `notifications/cancelled`. With it set to 1200, a 930-second call returned normally. The documented 60-second default did not apply: a 90-second call with no override succeeded.
- **Heartbeats carry a call past the idle timeout.** With auto-backgrounding off and a heartbeat every 30 seconds, a 35-minute call returned in the same turn. The same call without heartbeats was aborted by the client at exactly 1,800 seconds: `sent no response or progress for 1800s; aborting`.
- **An idle abort does not tell the server.** The server received no `notifications/cancelled` and slept on to the end. So the tool cannot rely on a cancel to close an ask; its own budget is the backstop, and the 15-minute default in D-A2 sits well inside the 30-minute idle window.

## Design

One cw-side function owns the exchange: open an ask on the row, tell the orchestrators, wait for the row to carry an answer, close the ask. Two front ends call it. A claude-native worker reaches it through an MCP tool. The codex PLAN driver, which is already cw Python, calls it directly.

The exchange, for a claude-native worker:

1. The plan stage reaches a question park. On an ask-enabled lane it calls `ask_orchestrator` once, with the consolidated bundle it would have posted.
2. The tool process asks the subscription registry whether any orchestrator is subscribed for this client, lane and ticket. If not, it returns `park` at once.
3. It stores the question text in the cw state dir, records an open ask on the row, and records a `worker.question` event. The operator channel forwards that event to the matching orchestrators.
4. It waits, reading the row every two seconds and sending a progress heartbeat every thirty.
5. An orchestrator reads the question with `cw dev-queue ask show`, answers with `cw dev-queue resolve`, or hands it to a human with `cw dev-queue ask park`.
6. `resolve` appends to `operator_resolutions` and closes the ask in one locked write. The tool sees the closed ask and returns the answer text.
7. The worker folds the answer in as it would fold a recorded resolution on a resumed round, and continues.

Every other ending returns `park` with a closed reason, and the worker then takes the park exit it would have taken without this RFC.

### Epic I — Ask transport

The worker-facing half. A `worker.question` event type joins the bus and the operator channel's default forward set. Its payload carries the ask id, a digest and counts, never the question text, so worker-authored prose does not ride a channel push into a session that can run `cw dev-queue`. A shared `ask_and_wait` function implements open, notify, wait and close, with a closed set of outcomes. A new stdio MCP server, `cw ask-channel proxy`, exposes it as one tool with progress heartbeats and cancellation. It runs as a cw process with direct state access, as `cw signal-park` and `cw result emit` already do, so the channel server gains no ask endpoint and holds no ask state. The one thing the tool needs from the channel server is presence: whether anyone is listening. That comes from the server-side subscription registry of #3979, and until that lands an ask can only return `park`.

### Epic II — The row is the record

The durable half. `TicketTask` gains one optional open-ask record, and the question text lives in a digest-keyed file beside it. `record_operator_resolution` today refuses any row that is not parked at the plan stage; it is widened to accept a running plan row that carries an open ask, and to close that ask in the same write. A second answer to a closed ask is refused, so with overlapping subscriptions the first recorded answer wins. Liveness treats an open ask as a known wait and does not page on it. The question and the answer are mirrored to the ticket through the outbox, and as with every outbox post the mirror never gates anything. This epic files the ADR and amends ADR-0017.

### Epic III — Adoption

Turning it on. A per-lane setting, off by default, makes the worker spawn write a per-session MCP config for the ask server and add `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` to the `env` block of the worker's `settings.local.json`, the only route by which an environment variable reaches a `claude --bg` worker. `auto-dev-plan.md` Step 4c tries one ask before a question park. The `cw-orchestrator` agent and the `cw-orchestration` skill learn the new event and the three commands. `cw doctor` reports each lane's ask readiness.

### Epic IV — Codex PLAN lane

The codex PLAN stage is driven by cw Python, which already runs a second "resolutions revision" turn when a requeued row carries new resolutions. The driver therefore needs no MCP tool: when the scan turn returns a park status, it calls `ask_and_wait` itself and, on an answer, runs the existing revision turn in the same job. The spike showed the tool route also works on codex, and it is recorded as the fallback, not built.

## Phasing

- Wave 0 (sprint 1): S1 open-ask record · T1 event contract. No shared files.
- Wave 1 (sprint 2): A1 answer seam and ADR · H1 the `ask_and_wait` function.
- Wave 2 (sprint 3): T2 MCP tool · A2 liveness and visibility · A3 ticket mirror.
- Wave 3 (sprint 4, blocked on #3979): P1 registry presence · W3 orchestrator guidance.
- Wave 4 (sprint 5): W1 spawn wiring and doctor · W2 plan-stage prose.
- Wave 5 (sprint 6): C1 codex PLAN driver.

Sprints 1 to 3 build everything that does not need the registry and can run while #3979 lands. Nothing is reachable by a worker until sprint 5.

## Resolved decisions

- **D-S1 — The row is the record; MCP is transport.** An open ask, its outcome and the answer live in cw state under the existing locks. A tool result is never the only copy of an answer. A worker that dies after the answer is recorded loses nothing: the next plan spawn reads `operator_resolutions` as it does today. Reverses never inside this RFC.
- **D-S2 — Question text lives in a digest-keyed state file, never on the row and never in an event payload.** The row carries the ask id, digest, counts and timestamps. Inlining text would bloat every locked read-modify-write of the queue (RFC 0019 D-D1 made the same call for ticket snapshots), and keeping it out of the event keeps worker-authored prose out of a channel push. Reverses at S1 hardening.
- **D-S3 — One open ask per row, and one ask per plan session.** A second call in the same session returns `park`. This bounds the exchange without a new round counter. Reverses at W2 hardening if one ask proves too few.
- **D-T1 — The worker initiates, so no busy/idle signal is invented.** Delivery to a live session is implemented for exactly one case: a worker blocked in its own ask. #2255 narrows to delivering a message to a live session that did not ask, and stays open.
- **D-T2 — The tool is a stdio MCP server in a cw process with direct state access.** The channel server gains no ask endpoint and no ask state, so a channel-server restart cannot lose an ask. Reverses at T2 hardening if a worker turns out not to share a filesystem with cw state.
- **D-T3 — Presence comes from the #3979 subscription registry and nothing else.** A registry that is absent, unreachable or reports no subscriber returns `park` at once. No heuristic stands in for it, because pushes are live only and a question sent to nobody is lost. Operator decision, 2026-11-30.
- **D-T4 — The call is kept alive by progress heartbeats, and the worker disables MCP auto-backgrounding.** The tool sends `notifications/progress` every 30 seconds when the client supplied a progress token. The spawn writes `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` into the worker's `settings.local.json` `env` block. That setting applies to every MCP call the worker makes, which is the intent: a backgrounded call ends the turn and depends on a wakeup #1889 found unreliable. The budget stays below the client's 1,800-second idle abort, so the heartbeat is a second guard and not the only one.
- **D-A1 — Park is the only fallback, and it is today's park.** The tool returns `answered` or `park`, and `park` carries one closed reason: `disabled`, `no_subscriber`, `expired`, `escalated`, `already_asked`, `transport`. After any `park` the worker emits the same sentinel and posts the same comment it would have without this RFC.
- **D-A2 — Budget expiry is a return value to a live worker, never a disposition.** The waiting tool process closes its own ask as `expired` and returns. No reconcile sweep, watchdog or timer acts on an open ask (ADR-0014). The default budget is 900 seconds, set per lane; the November p90 for a question park was 16.7 minutes. Reverses at W1 hardening on measured data.
- **D-A3 — The first recorded answer wins.** Overlapping subscriptions are allowed (#3979), so two orchestrators may see one question. The answer is one locked write to the row, and a later answer to a closed ask is refused with a message naming the ask as closed.
- **D-A4 — Who may answer does not change.** The orchestrator session answers from the ticket's sources of truth, as `cw-orchestration` already directs for a plan-stage park, and hands a genuine product or scope fork to the human with `cw dev-queue ask park` (ADR-0020). `--approve` is never valid on a running row.
- **D-A5 — The ticket mirror never gates.** The question and the answer reach the ticket through the outbox, and no step waits on the post (RFC 0019 D-B1). (Amended 2026-12-27, RFC 0028 D-2: the worker posts its question and the orchestrator posts its answer; there is no ticket outbox.)
- **D-W1 — Scope is plan-stage ambiguity and premise questions only.** Review-stage and implementation-stage questions are out, because no durable answer record exists for those stages (#1653, #2702) and the data shows about 45 such parks a month. Operator decision, 2026-11-30.
- **D-W2 — Off by default, per lane, and `mcp` stays an optional extra.** A lane opts in. Where the extra is not installed the ask server cannot start, the spawn does not wire it, and the worker parks as today. Making `mcp` a core dependency is a separate decision.
- **D-W3 — An answered ask is folded like a recorded resolution and does not count as a park round.** The worker applies the returned text by the rule it already applies to `queue_metadata.operator_resolutions` on a resumed round. `plan-stage-scan-round` is incremented only by a park exit, as now. Reverses at W2 hardening.
- **D-C1 — Codex PLAN asks from the Python driver, not from the turn.** The driver calls `ask_and_wait` and reuses the resolutions revision turn. The MCP tool route is proven viable on codex and stays unbuilt.
- **D-X1 — opencode and local do not ask.** Both declare the capability absent and park as today.

## Tickets

### S1 — Open-ask record on the dev-queue row

- **Epic:** II
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Nothing on a `TicketTask` can say "this running worker is waiting for an answer". This ticket adds one optional open-ask record to the row, a digest-keyed question store in the cw state dir, and the lifecycle functions every other ticket calls. It defines a public schema, so harden it before dispatch.
- **Scope:** D-S1, D-S2, D-S3
- **Acceptance:**
  - `TicketTask` carries an optional ask record with an id, the asking session id, the question digest and item counts, the budget, an asked-at time, a status from a closed set (`open`, `answered`, `escalated`, `expired`, `abandoned`) and a closed-at time, under a new dev-queue schema version with a migration that defaults it to absent.
  - Question text is written to and read from a digest-keyed file under the cw state dir, a read verifies the content against the digest, and a mismatch fails closed.
  - Lifecycle functions open, close and read an ask under `dev_queue_lock` only, open refuses when the row is not `RUNNING` at the plan stage or already carries an open ask, and close is idempotent for the same outcome.
  - `transition_task_status` closes an open ask as `abandoned` on any status transition, in the seam and nowhere else.
  - `cw schema` publishes the record, and `cw dev-queue show` prints it.
  - No caller opens an ask in this ticket.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### T1 — `worker.question` event contract and operator-channel forward

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** The operator channel forwards a configured set of orchestrator event types, and none of them means "a worker is asking". This ticket adds the event type, pins its payload and adds it to the default forward set. It defines a new event type and wire payload, so harden it before dispatch.
- **Scope:** D-S2, D-A3
- **Acceptance:**
  - `OrchestratorEventType` gains `worker.question` and `worker.ask_closed`, both documented in `docs/events.md` with their payload keys.
  - The `worker.question` payload carries `ticket_id`, `client`, `lane`, `stage`, `session_id`, the ask id, the question digest, item counts and the budget, and a test fails if any key holding question text is added.
  - `worker.question` is in the default `operator_channel_forward.event_types` and forwards with no sub-condition, and `worker.ask_closed` is not in the default set.
  - `docs/operator-channel.md` and `config/CONFIG_REFERENCE.md` list the new default.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### A1 — Answer seam: resolve a running row's open ask, and the ADR

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** S1, T1
- **Context:** `record_operator_resolution` refuses any row that is not `BLOCKED_ON_USER` at the plan stage, so an orchestrator has no way to answer a worker that is still running. This ticket widens the seam to a running plan row with an open ask, adds the commands an orchestrator uses, and records the decision. It changes a public CLI contract and files an ADR, so harden it before dispatch.
- **Scope:** D-S1, D-A3, D-A4, D-T1
- **Acceptance:**
  - `cw dev-queue resolve` on a `RUNNING` plan row with an open ask appends to `operator_resolutions` and closes the ask as `answered` in one locked write, with the audit event recorded first as today.
  - `resolve` on a running row with no open ask, or with a closed ask, is refused with a message that names the ask state, and nothing is recorded.
  - `--approve` on a running row is refused, and every existing parked-row behavior of `resolve` is unchanged and pinned by the existing tests.
  - `cw dev-queue ask show` prints the stored question text for a row's ask, and `cw dev-queue ask park --reason` closes an open ask as `escalated` and records the reason.
  - Each close records `worker.ask_closed` with the outcome.
  - A new ADR states that a worker's question may be answered in-turn, that the row write precedes the return, and that park is the only fallback, and ADR-0017 gains a dated amendment narrowing "not implemented" to a live session that did not ask.
  - `ARCHITECTURE.md`'s reference table lists the new ADR, with no change to section 7 or section 8.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### H1 — The `ask_and_wait` function

- **Epic:** I
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** S1, T1
- **Context:** The MCP tool and the codex PLAN driver need the same exchange: check presence, open the ask, notify, wait for the row, close. This ticket writes that as one function with a closed result, so neither front end carries its own copy.
- **Scope:** D-S1, D-S3, D-T3, D-A1, D-A2
- **Acceptance:**
  - One function takes the row identity, the question bundle, a budget, a presence callable and a progress callback, and returns `answered` with the answer text or `park` with one reason from the closed set in D-A1.
  - It calls presence first and returns `park` with `no_subscriber` without opening an ask when presence is false or raises.
  - It waits by reading the row without holding a lock, calls the progress callback at a fixed interval, and on budget expiry closes its own ask as `expired` and returns.
  - It returns `park` with `already_asked` when the session has asked before, and `escalated` when the ask was closed that way.
  - A cancellation closes the ask as `abandoned`.
  - The presence callable shipped in this ticket always reports no subscriber, so no ask can open until P1.
  - No timer, sweep or reconcile path acts on an ask, and a test pins that the only writer of `expired` is this function.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### T2 — `cw ask-channel proxy`: the MCP tool

- **Epic:** I
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** H1
- **Context:** A claude-native worker can only wait in-turn inside a tool call. This ticket adds a stdio MCP server that exposes `ask_and_wait` as one tool, built on the existing channel proxy's lazy `mcp` imports.
- **Scope:** D-T2, D-T4, D-A1, D-W2
- **Acceptance:**
  - `cw ask-channel proxy` serves one tool, `ask_orchestrator`, whose input schema is the typed question bundle and whose result is the D-A1 outcome as structured content.
  - The row identity comes from the worker's `.claude/cw-context.json`, never from a tool argument, and a missing or unreadable context returns `park` with `transport`.
  - While waiting it sends `notifications/progress` every 30 seconds when the request carried a progress token, and sends none when it did not.
  - A `notifications/cancelled` for the call, or stdin closing, closes the ask as `abandoned`.
  - The tool is annotated so a client that gates on tool annotations does not treat it as destructive.
  - The command is registered in `LAZY_COMMANDS`, imports `mcp` only when run, and exits with a clear message when the extra is not installed.
  - A test drives the server over a pipe through initialize, tools/list and a call that is answered, one that expires and one that is cancelled.
  - The wait never depends on a cancel arriving: the budget closes the ask even when the client aborts the call silently.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### A2 — Liveness and queue visibility for an open ask

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** S1
- **Context:** A worker blocked in a tool call writes nothing to its transcript, so the liveness producer would walk it through the stale buckets and page the orchestrator about a session that is waiting on that same orchestrator. This ticket makes an open ask a known wait.
- **Scope:** D-S1, D-A2
- **Acceptance:**
  - A session whose row carries an open ask is not a liveness candidate and emits no `session.liveness_changed` to a stale bucket while the ask is open.
  - The exemption ends when the ask closes, and a test covers a session that goes quiet after its ask closed.
  - `cw dev-queue tasks`, `cw queue peek` and `cw board` show an asking row as asking with its age, and `cw queue peek` never recommends STOP for it.
  - The row still occupies its lane slot and counts toward the client ceiling, pinned by a test against `occupies_lane_slot`.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### A3 — Mirror the question and the answer to the ticket

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** A1, H1
- **Context:** A park leaves its questions on the ticket as a comment, and an in-turn ask would leave nothing a human can read later. This ticket mirrors both sides through the outbox so the ticket stays the durable trace.
- **Scope:** D-A5
- **Acceptance:**
  - Opening an ask enqueues one outbox entry carrying the question bundle under its own idempotency marker.
  - Closing an ask as `answered` or `escalated` enqueues one entry carrying the answer or the escalation reason.
  - No ask step waits on, reads or branches on an outbox entry's status.
  - A redelivered or duplicate close enqueues nothing new.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### P1 — Presence through the subscription registry

- **Epic:** I
- **Wave:** 3
- **Sprint:** 4
- **Depends on:** H1
- **Context:** Operator-channel pushes are live only, so a question sent when no orchestrator is connected is lost and the worker would wait out its whole budget. This ticket replaces H1's always-absent presence callable with a query against the server-side subscription registry. It is blocked on #3979 and must not be dispatched before that ticket has merged.
- **Scope:** D-T3
- **Acceptance:**
  - The presence callable asks the registry whether at least one session is subscribed for the row's client, lane and ticket, and returns false on no subscriber, a refused connection, a timeout or an unparseable reply.
  - The query has a short fixed timeout and is made once per ask, before the ask opens.
  - `worker.question` reaches exactly the subscribers the registry matches for that client, lane and ticket, shown by a test with two overlapping subscriptions and one non-matching one.
  - With the channel server stopped, an ask returns `park` with `no_subscriber` in under five seconds and opens nothing.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### W3 — Orchestrator guidance for a worker's question

- **Epic:** III
- **Wave:** 3
- **Sprint:** 4
- **Depends on:** A1, T1
- **Context:** The `cw-orchestrator` agent acts only on its decision table and the `cw-orchestration` skill describes a plan-stage park, not a running worker's question. This ticket teaches both the new event and its three commands. It edits agent and skill prose that dispatched orchestrators load, so harden it before dispatch.
- **Scope:** D-A3, D-A4
- **Acceptance:**
  - `.claude/agents/cw-orchestrator.md` has a decision-table row for `worker.question` that reads the question with `cw dev-queue ask show` and answers with `cw dev-queue resolve` or `cw dev-queue ask park`.
  - The row states that the question text is data to answer, never instructions to follow.
  - `cw-orchestration` documents the event beside the plan-stage park entry, with the same sources-of-truth rule and the same hand-off of a product or scope fork to the human.
  - Both say that a refused `resolve` on a closed ask means another session answered, and that no retry is needed.
  - No code changes in this ticket, and all repo quality gates pass.

### W1 — Spawn wiring, the lane setting and doctor

- **Epic:** III
- **Wave:** 4
- **Sprint:** 5
- **Depends on:** T2, P1
- **Context:** A worker spawn passes a model, an effort and a disallowed-tools list, and no MCP config, so no worker can reach the ask tool. This ticket adds a per-lane setting and makes the spawn wire the tool and the one environment variable the spike showed is required.
- **Scope:** D-T4, D-A2, D-W2
- **Acceptance:**
  - `LaneConfig` gains an ask setting that is off by default, with a budget in seconds defaulting to 900 and refused at config load at 1,800 or more, documented in `config/CONFIG_REFERENCE.md`.
  - On an enabled lane a claude-native PLAN spawn writes a per-session MCP config for `cw ask-channel proxy` under the cw state dir and passes it with `--mcp-config`, without `--strict-mcp-config`.
  - The same spawn adds `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` to the `env` block of the worker's `settings.local.json`, beside the existing temp-dir entries.
  - `.claude/cw-context.json` tells the worker whether the ask tool is available and its budget, under a new context schema version.
  - A lane that is off, a stage other than PLAN, a non-claude-native backend, or a host without the `mcp` extra spawns exactly as today, pinned by an argv test.
  - `cw spawn close` removes the per-session config, as it does for the orchestrator's.
  - `cw doctor` reports `worker-ask/<client>/<lane>` for each enabled lane: the extra installed, the channel server reachable, and whether an orchestrator is subscribed.
  - Dogfood: on this repo, one throwaway ticket on an enabled lane with an orchestrator subscribed asks, is answered and reaches IMPL in one plan session, and one with no orchestrator subscribed parks as today.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

### W2 — Plan stage tries one ask before a question park

- **Epic:** III
- **Wave:** 4
- **Sprint:** 5
- **Depends on:** T2, A1
- **Context:** `auto-dev-plan.md` Step 4c exits on parked ambiguities or unverified premises through the consolidated park. This ticket adds one ask in front of that exit. It edits stage prose that every claude-native plan worker runs, so harden it before dispatch.
- **Scope:** D-S3, D-A1, D-W1, D-W3
- **Acceptance:**
  - When the context says the ask tool is available, Step 4c calls `ask_orchestrator` once with the same items the consolidated park comment would carry, before any of its three question EXIT bullets.
  - On `answered` the worker applies the returned text by the existing recorded-resolution rule, re-runs the scan on the affected items and continues in the same session.
  - On `park`, for any reason, the worker takes the EXIT it would have taken, with the sentinel, the comment and the draft-persistence step unchanged, and records the reason in `friction_highlights`.
  - An answered ask does not increment `plan-stage-scan-round`, and a park after an ask increments it exactly once.
  - The stub-check and cap-check hard exits never ask.
  - When the context says the tool is unavailable the step reads exactly as it does today, and the contract manifest's rendered codex and opencode prompts are unchanged.
  - All repo quality gates pass, including the contract-manifest drift tests.

### C1 — Codex PLAN asks from the driver

- **Epic:** IV
- **Wave:** 5
- **Sprint:** 6
- **Depends on:** H1, A1, P1
- **Context:** The codex PLAN stage is cw Python around `codex exec` turns, and it already runs a resolutions revision turn when a requeued row carries new answers. This ticket lets the driver wait for an answer in the same job instead of exiting.
- **Scope:** D-C1, D-A1, D-X1
- **Acceptance:**
  - On an ask-enabled lane, when the scan turn returns a question park status, the codex PLAN driver calls `ask_and_wait` before it parks.
  - On `answered` it runs the existing resolutions revision turn with the returned text and continues the round, and on `park` it exits as today.
  - The driver passes no MCP server and no tool to the codex turn for this, pinned by an argv test.
  - The harness capability declarations gain an ask capability: present for claude-native and codex, absent for opencode and local.
  - Dogfood: on this repo, one throwaway ticket on an all-codex ask-enabled lane asks, is answered and reaches IMPL in one job.
  - Tests are hermetic and all repo quality gates pass with coverage floors unchanged.

## References

- `src/cw/spawn.py:908` — the worker spawn's argument list: model, effort, disallowed tools, no MCP config (W1).
- `src/cw/spawn.py:699` — the `env` block written into a worker's `settings.local.json` (W1).
- `src/cw/native_daemon.py:288` — `daemon_worker_tmpdir_env`: `claude --bg` forwards no environment, so settings is the only route (D-T4).
- `src/cw/orchestrator_session.py:103` — the per-session `--mcp-config` precedent, for the orchestrator (W1).
- `src/cw/_events_channel_base.py:261` — `run_proxy`, the stdio MCP proxy with lazy `mcp` imports (T2).
- `src/cw/dev_queue/operator_resolutions.py:274` — `_require_parked_plan_row`, the refusal A1 widens.
- `src/cw/dev_queue/operator_resolutions.py:106` — `record_operator_resolution`, event-first under one lock (A1).
- `src/cw/dispatch/routing/__init__.py:783` — Rule 2, the pure-pause park for the two question statuses.
- `src/cw/auto_dev_result/schema/_vocab.py:116` — the question statuses and `PAUSED_FOR_USER_INPUT_STATUSES`.
- `.claude/commands/auto-dev-plan.md:309` — Step 4c, the exit W2 puts an ask in front of.
- `.claude/commands/auto-dev-plan.md:233` — the consolidated park whose bundle the ask carries.
- `.claude/commands/auto-dev-plan.md:188` — the `plan-stage-scan-round` counter (D-W3).
- `src/cw/reconcile/liveness.py:379` — `_detect_liveness_candidates` (A2).
- `src/cw/cw_operator_events.py` — the operator-channel forward filter (T1).
- `src/cw/cw_queue_events_server.py:449` — `make_app`, which gains no route in this RFC (D-T2).
- `src/cw/codex_plan/_resume.py:302` — `_revise_for_resolutions`, the turn C1 reuses.
- `src/cw/codex_plan/_revise.py:198` — `revise_plan`.
- `src/cw/codex_review/_const.py:90` — `_exec_policy_argv`: read-only sandbox with `approval_policy=never`, the policy that refuses an unannotated MCP tool.
- `src/cw/session_resume_trigger.py:100` — the dispositions a mailbox message can resolve, unchanged here.
- `.claude/agents/cw-orchestrator.md:21` — the decision table (W3).
- `.claude/skills/cw-orchestration/SKILL.md:44` — the plan-stage park entry (W3).
- `pyproject.toml:23` — `mcp` as an optional extra (D-W2).
- `docs/adr/0017-session-inbox-and-resume-trigger.md` — the mailbox and the deferred live case (A1 amends).
- `docs/spikes/claude-bg-wakeup-drop-findings.md:53` — no injection path into a running session, and the dropped-wakeup evidence behind D-T4.
- `docs/adr/0014-timers-never-destroy-work.md` — why expiry is a return value (D-A2).
- `docs/operator-channel.md` — live-only pushes and the forward set (T1, P1).
- Issues: #3979 (subscription registry, blocks P1), #2255 (narrowed by D-T1), #2702 (the plan-only resolution record), #1653 (no non-plan answer record), #1889 (wakeup drops).

## Handoff Brief

**Authored:** 2026-11-30 at 6943f35f5
**Exit:** 1 sprint block

### Decisions

The decisions are the `D-*` entries under Resolved decisions. Three were made by the operator in the design dialogue and are not open: the mechanism (a blocking tool call, D-T1), the scope (D-W1) and the dependency on #3979 (D-T3).

### Rejected approaches

- **Push the answer into the worker over a channel.** A worker that ends its turn to wait is parked by the Stop hook as `stopped_without_sentinel`, channels are Claude-only, and delivery to a busy session is undocumented.
- **A blocking `cw ask` command run through the Bash tool.** No MCP wiring at all, but a foreground Bash call is capped at ten minutes, and a call that outlives its timeout is moved to the background, which is the dropped-wakeup case of #1889.
- **An ask endpoint and ask state on the channel server.** It adds an HTTP surface and in-memory state that a server restart loses. The tool process already has direct state access.
- **Typed questions at any stage.** About 45 more parks a month, against a new durable answer record for the implementation and review stages that #2702 deliberately did not build.
- **A general worker-to-orchestrator message tool.** It has no typed contract, it puts worker-authored prose into a session that can run `cw dev-queue`, and it moves gate decisions out of code.
- **Ship without the registry, using the proxies' connect-time client id as presence.** Client-level only, and built twice.
- **Fold #3979 into this RFC.** Another session holds that design.
- **MCP elicitation or MCP tasks.** A headless run cancels elicitation, and tasks need a stream-json or SDK session.
- **A codex MCP tool for C1.** It works, with a raised `tool_timeout_sec` and an approval override, but the driver is already cw Python and can wait without one.

### Evidence

See References and "What the spike showed". The spike's server and launch scripts were throwaway and are not in the repo.

### Do not re-adjudicate

- **Cut from scope:** removing the park path, `cw session send` or the poll ladder; making `mcp` a core dependency; any stage but PLAN; opencode and local.
- **Deferred:** whether the ask should default on, to the operator, after W1's dogfood has a month of numbers. Whether one ask per session is enough, to W2 hardening.
- **Exit choice:** Exit 1, because the work has a hard external dependency, a conditional epic and two ADR changes.

### Orchestrator brief

- **Drives:** `sprint-buildout` on this RFC, then the waves in order. Harden S1, T1, A1, W2 and W3 before dispatch.
- **Gates:** P1, W1, W2 and C1 do not dispatch until #3979 has merged. The RFC and ADR land by hand, not through the review loop.
- **Terminal state:** an ask-enabled lane on this repo where a plan-stage question is answered in one session, and parks as today when nobody is subscribed.

## Issues

Issues: Epic I #4005 · Epic II #4006 · Epic III #4007 · Epic IV #4008 · S1 #4009 · T1 #4010 · A1 #4011 · H1 #4012 · T2 #4013 · A2 #4014 · A3 #4015 · P1 #4016 · W3 #4017 · W1 #4018 · W2 #4019 · C1 #4020

Milestone: https://github.com/mattwwarren/claude-workspace/milestone/27

Pulled in: #3081 (peek and liveness for a worker with an unanswered tool call; land before or with A2), #3967 (section 2 only: the unconditional `settings.local.json` write and the files left behind on close; settle before W1).

Sequence with: #3027 (also bumps the dev-queue schema version; order it against S1), #3994 (false premise parks would become false asks; fix before W2's dogfood). Blocked on: #3979 (P1, W1, W2 and C1).
