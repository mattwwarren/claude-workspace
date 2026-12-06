"""MCP stdio proxy: forwards cw-operator SSE notifications to Claude."""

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
# module-level I/O (_cursors.update/_event_offset init) at import time.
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


def _always_relay(payload: dict[str, Any]) -> bool:
    # Why: pr.registered's payload has no "client" key (a pre-existing
    # producer gap this ticket is the first to surface as a forwarding
    # gap; fixing the producer is out of scope -- #1002). Always relay it
    # even when this proxy is scoped to one client via --client-id: a
    # scoped operator silently missing PR registrations is worse than
    # rare cross-client noise on this one low-volume event type.
    return payload.get("event") == OrchestratorEventType.PR_REGISTERED.value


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
    "Not pushed: other event types, and anything the server broadcast before "
    "this connection.\n"
    "The session.needs_attention of a held ticket (parked waiting on the "
    "operator or a finalize gate) is not pushed on its own; it is batched into "
    "a later session.needs_attention.digest. A connection scoped to one client "
    "does not receive that digest, or any event with no client (pr.registered "
    "is the exception).\n"
    "Live only: run `cw dev-queue tasks"
    f"{_events_channel_base.CLIENT_FLAG_PLACEHOLDER}` at start, again after "
    f"{_events_channel_base.UPSTREAM_RECONNECTED}, and whenever you need to know "
    "which tickets are held.\n"
)

_CONFIG = _events_channel_base.ChannelProxyConfig(
    server_name="cw-operator",
    default_base_url=_DEFAULT_BASE_URL,
    base_url_env=BASE_URL_ENV,
    client_id_env="CW_OPERATOR_EVENTS_CLIENT_ID",
    sse_path="/sse/operator/",
    notification_type=_NOTIFICATION_TYPE,
    build_meta=_build_meta,
    always_relay=_always_relay,
    instructions=_CHANNEL_INSTRUCTIONS,
)

_extract_payload = functools.partial(
    _events_channel_base.extract_payload, notification_type=_NOTIFICATION_TYPE
)
_build_outbound_notification = functools.partial(
    _events_channel_base.build_outbound_notification, build_meta=_build_meta
)
_relay_upstream = functools.partial(_events_channel_base.relay_upstream, config=_CONFIG)
run_proxy = functools.partial(_events_channel_base.run_proxy, config=_CONFIG)


if __name__ == "__main__":
    run_proxy()
