"""cw-operator channel wiring: URL, meta, instructions and proxy config.

The proxy that uses it is :func:`cw.operator_proxy.run_proxy` (#3979).
"""

from __future__ import annotations

import functools
import os
from typing import Any

from cw import _events_channel_base
from cw.models import OrchestratorEventType

# Same host/port as cw-queue-events -- the operator channel is a distinct SSE
# topic on the EXISTING queue-events server (RFC 0008 W3, #1002), not a new
# server/port.
_DEFAULT_BASE_URL = "http://127.0.0.1:8789"
# The env var the proxy reads its base URL from. Public so ``cw
# orchestrator-start`` (#3170) writes and probes the same value the proxy
# will connect to.
BASE_URL_ENV = "CW_OPERATOR_EVENTS_BASE_URL"
# Intentionally not imported from cw_operator_events to avoid triggering
# module-level I/O (_event_offset init) at import time.
# cw.models has no such side effects, so OrchestratorEventType is imported
# directly above rather than duplicated as a raw string.
_NOTIFICATION_TYPE = "cw-operator-event"


def resolve_base_url() -> str:
    """Return the base URL the proxy will connect to: the env var, else the default."""
    return os.environ.get(BASE_URL_ENV, _DEFAULT_BASE_URL)


def _build_meta(data: dict[str, Any]) -> dict[str, str]:
    """Build the meta dict for notifications/claude/channel params."""
    meta: dict[str, str] = {
        "event_type": str(data.get("event", "")),
        "correlation_id": str(data.get("correlation_id") or ""),
        "client": str(data.get("client") or ""),
    }
    return {k: v for k, v in meta.items() if v}


_CHANNEL_INSTRUCTIONS = (
    "Operator-attention events from the cw orchestrator event bus. The server's "
    "operator_channel_forward setting selects what is pushed. By default:\n"
    "- task.transition into blocked_on_user, awaiting_operator_signoff, "
    "completed, failed or cancelled; task.deleted\n"
    "- what `cw orchestrate watch` pages on: session.needs_attention, "
    "operator.escalation, session.timed_out, session.reap_proposed, "
    "session.stage_timed_out_retried, session.phantom_reverted, and "
    "session.liveness_changed at stale_30m or worse. A repeat of the same page "
    "is not pushed again until it is resolved. Each of these carries "
    "next_command: the row's first next command, or null\n"
    "- task.pending_stuck: a PENDING row held 15 minutes by something that will "
    "not clear itself (code, detail, pending_minutes, next_command); pushed once "
    "per code and carries client\n"
    "- pr.registered, pr.ci_failed, pr.review_received, pr.mergeable, pr.merged, "
    "pr.action_taken, pr.action_failed\n"
    "- ticket.approval_failed, ticket.snapshot_author_conflict, "
    "gate.auto_approve_failed, gate.auto_approve_held, gate.ssh_key_bypassed, "
    "gate.disk_pressure_bypassed\n"
    "- requeue.review_delivery_degraded, review.verdict_comment_skipped, "
    "outbox.entry_unverified, outbox.entry_skipped, outbox.entry_pending\n"
    "Not pushed: other event types, anything the server broadcast before this "
    "connection, and anything outside this session's subscription.\n"
    "The server filters by this session's subscription: one client, optionally "
    "narrowed to lanes and tickets. Events with no client are not forwarded "
    f"({OrchestratorEventType.PR_REGISTERED.value} is the exception). The "
    "session.needs_attention of a held ticket (parked waiting on the operator "
    "or a finalize gate) is not pushed on its own; it is batched into a later "
    "session.needs_attention.digest, which holds only the entries in your "
    "scope. peer_marks on a push names other sessions working on that ticket "
    "or PR.\n"
    "Tools: subscribe (change scope), status (scope, parked and stuck rows, "
    "overlapping sessions), mark and unmark (tell others what you are working "
    "on). None changes a dev-queue row.\n"
    "Live only: call status and run `cw dev-queue tasks"
    f"{_events_channel_base.CLIENT_FLAG_PLACEHOLDER}` at start, again after "
    f"{_events_channel_base.UPSTREAM_RECONNECTED}, and whenever you need to know "
    "which tickets are held. After subscribing to another client, pass that "
    "client with -c.\n"
)

# filter_by_client is off: the server filters per connection (#3979), so the
# proxy forwards everything it is sent. The operator proxy itself is
# cw.operator_proxy.run_proxy, which adds the subscription extension.
CONFIG = _events_channel_base.ChannelProxyConfig(
    server_name="cw-operator",
    default_base_url=_DEFAULT_BASE_URL,
    base_url_env=BASE_URL_ENV,
    client_id_env="CW_OPERATOR_EVENTS_CLIENT_ID",
    sse_path="/sse/operator/",
    notification_type=_NOTIFICATION_TYPE,
    build_meta=_build_meta,
    filter_by_client=False,
    instructions=_CHANNEL_INSTRUCTIONS,
)

_extract_payload = functools.partial(
    _events_channel_base.extract_payload, notification_type=_NOTIFICATION_TYPE
)
_build_outbound_notification = functools.partial(
    _events_channel_base.build_outbound_notification, build_meta=_build_meta
)
_relay_upstream = functools.partial(_events_channel_base.relay_upstream, config=CONFIG)
