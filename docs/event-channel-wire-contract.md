# Event channel wire contract

The `cw-pr-events`, `cw-queue-events` and `cw-operator` channels deliver live
notifications over SSE from a per-channel log. All three are live only (#3972):
a connection receives what is broadcast after it connects, and nothing before.
There is no replay, no cursor and no acknowledgement endpoint.
This page pins what a consumer sees on the wire and what it may rely on.

## Envelope

Every item is the on-disk record the event bus wrote for that event:
`{notification_type, message, title, offset}`. The same dict is the live
notification's `params.data`.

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

## Subscription and delivery

- A connection receives only the records broadcast after it connects. Nothing
  before the connect is sent, whatever the consumer asks for.
- `client_id` on the SSE URL is ignored by all three servers. The stdio proxies
  do not send it.
- `cw-operator` only (#3979): `?connection_id=<id>` on `/sse/operator/` names
  the connection's entry in the subscription registry. It selects no backlog:
  the connection is still live only. Without it the stream is unfiltered.
- The servers keep no per-consumer delivery state. There is no acknowledgement
  endpoint and no cursor file. The `cw-operator` subscription registry is the
  one per-consumer state: an in-memory scope and marks per connection, dropped
  when the connection ends. A consumer that needs an old record reads
  current state at its source (`cw dev-queue`, the PR, the ticket).
- A `cw-operator` connection with an id is sent nothing until its first
  registration is answered; records broadcast meanwhile are held, then
  filtered against the result. Because the server filters per connection, the
  offsets one connection sees are not contiguous. A push to it can differ from
  the record on disk: `peer_marks` may be added, and a
  `session.needs_attention.digest` keeps only the entries in scope, with
  `count` and `title` recomputed.
- Sending a notification is not evidence that the consumer completed anything.

## Delivery guarantees

- Live delivery to each subscriber is in offset order. Fan-out happens inside
  the same critical section that assigns the offset.
- No redelivery. A record broadcast while a connection is down is not sent again
  on reconnect.
- Duplicates are possible. A bridge can broadcast an event or digest a second
  time, under a new offset. Dedupe on content where it matters.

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
- Every attempt dials the same `sse_path`. The `cw-pr-events` and
  `cw-queue-events` proxies send no query string; the `cw-operator` proxy sends
  only its fixed `connection_id`, which selects no backlog. Every connection is
  live only, including when the first attempt failed.
- The `cw-operator` proxy registers its subscription on every connect, after
  `initialized` and before the recovery notice and the first relayed item.
- The recovery notice says that events from the gap were not replayed and may not
  have been sent. The gap is neither promised nor denied:
  - A session that connects after a broadcast is never sent it. It is not pushed
    later.
  - A bridge or poller that catches up after a server restart may broadcast gap
    events as ordinary live pushes to the sessions connected at that moment. So a
    pushed item may be old, and its offset is not a sign of recency.
- A failing item (one the proxy cannot extract, filter or build) is logged with
  its traceback and skipped. It is not a link failure and does not reconnect.
- Stdin: the proxy exits when the client closes stdin, even while upstream is up.
- Acks: the proxy never POSTs an ack, because no endpoint exists.

## Limits

- Deleting a channel's log restarts its offsets at `0`. Identity is only
  guaranteed within one log generation.
- Offset uniqueness is guaranteed per single writer process. The lock is
  thread-scoped, not process-scoped. Two processes appending to one log (for
  example a lingering server during a crash-restart overlap) can reuse an offset
  (see `_last_offset_from_reverse_scan` in `src/cw/event_bus.py`). Dedupe on
  `(logger, offset)` could then drop a distinct event.
- Retention and log rotation are out of scope (#1991).
- Legacy `channel-cursors.json`, `queue-channel-cursors.json` and
  `operator-channel-cursors.json` files under the state directory are ignored by
  the servers and may be deleted.
