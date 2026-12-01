# Event channel wire contract

The `cw-pr-events`, `cw-queue-events` and `cw-operator` channels deliver live
notifications over SSE from a per-channel log. `cw-pr-events` and
`cw-queue-events` also replay missed ones; `cw-operator` is live only (#3972).
The stdio proxies ask for that replay on their first connect only (see "Proxy
reconnect").
This page pins what a consumer sees on the wire and what it may rely on.

## Envelope

Every item is the on-disk record the event bus wrote for that event:
`{notification_type, message, title, offset}`. The same dict is the live
notification's `params.data`, and it is the replayed item too. Live and replay
are byte-identical for the same offset.

- `message` is a channel-specific JSON string. Parse it to get the payload.
- `offset` is an integer assigned by the server under the log's `file_lock`.
  It is the only source of ordering and identity; consumers must not infer it
  from timestamps, contents, or a local counter.

Observed live notification (values redacted, shape kept):

```json wire-example
{
  "jsonrpc": "2.0",
  "method": "notifications/message",
  "params": {
    "level": "info",
    "logger": "cw-pr-events",
    "data": {
      "notification_type": "pr",
      "message": "<redacted JSON string>",
      "title": "<redacted>",
      "offset": 0
    }
  }
}
```

## Identity

An item's identity is `(params.logger, params.data.offset)`. Each channel has its
own log and its own offset space: `cw-pr-events`, `cw-queue-events` and
`cw-operator` never share offsets.

## Cursor and acknowledgement

- A cursor is the **next offset to read**. On `cw-pr-events` and
  `cw-queue-events`, replay on subscribe selects records with `offset >= cursor`.
- `cw-operator` never replays: a subscriber gets only what is broadcast after it
  connects. `/operator/ack` still records a cursor, which does not affect
  delivery.
- A consumer that has durably accepted offset `N` acknowledges `N + 1`:
  `POST /ack` (PR and queue channels) or `POST /operator/ack` (operator channel),
  body `{"client_id": "<id>", "offset": N + 1}`.
- The ack endpoints validate the offset against the log. A duplicate or
  regressing ack is a `200` no-op that returns the effective cursor, so the
  cursor is monotonic. An offset beyond the next-offset frontier is a `400` with
  state unchanged (#3172; see `dispatch-runbook.md` §10.5).
- Sending a notification is not evidence that the consumer completed anything.
  Only the consumer's own durable acceptance justifies an ack.

## Delivery guarantees

- At-least-once on `cw-pr-events` and `cw-queue-events`. After a crash between
  durable acceptance and the ack, the replayed item is identical to the live one
  it replaces. Dedupe on identity.
- `cw-operator` never replays, so a missed item is not sent again. It is not
  duplicate-free either: its bridge can broadcast an event or digest a second
  time, under a new offset.
- Live delivery to each subscriber is in offset order. Fan-out happens inside
  the same critical section that assigns the offset.

## Proxy reconnect

The stdio proxy in front of an SSE channel server (#3975) keeps one upstream
connection and retries it when the link fails. Its behaviour:

- Backoff: 1 s, doubling to 30 s, no jitter, unlimited retries. A connection
  that stayed up at least 60 s resets the count. Each attempt has a 10 s connect
  deadline, cleared once connected.
- Notices: one loss notice when the link goes down, and one recovery notice on
  the next successful connect. Each is sent as an error-level log push and then a
  channel push, with `event` `upstream_disconnected` or `upstream_reconnected`. The
  notices wait for the client's `initialized`.
- Live only: the first connect attempt of a proxy process subscribes with
  `client_id`, so the `cw-pr-events` and `cw-queue-events` servers still replay
  their log then (#3972 removes that). Every later attempt omits it, so the
  connection is live only, including when the first attempt failed. There is no
  cursor resume: events from the gap are not replayed and may not have been
  sent, and the recovery notice says so. This holds for all three channels.
- A failing item (one the proxy cannot extract, filter or build) is logged with
  its traceback and skipped. It is not a link failure and does not reconnect.
- Stdin: the proxy exits when the client closes stdin, even while upstream is up.
- Acks: the proxy never POSTs an ack. Sending a notification is not evidence
  that the consumer completed anything.

## Limits

- Deleting a channel's log restarts its offsets at `0`. Identity is only
  guaranteed within one log generation.
- Offset uniqueness is guaranteed per single writer process. The lock is
  thread-scoped, not process-scoped. Two processes appending to one log (for
  example a lingering server during a crash-restart overlap) can reuse an offset
  (see `_last_offset_from_reverse_scan` in `src/cw/event_bus.py`). Dedupe on
  `(logger, offset)` could then drop a distinct event.
- Retention and log rotation are out of scope (#1991). Replay reads the whole
  log per subscribe (#1990).
