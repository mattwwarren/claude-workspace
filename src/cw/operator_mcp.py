"""Scoped ticket tools and opt-in Claude channel for an operator binding.

The existing operator SSE stream supplies *hints*. Every notification comes
from re-reading durable state under the current grant, never the SSE content.
The optional MCP SDK loads only through the continuity proxy command.
"""

from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING, Any

import anyio
from mcp import types
from mcp.client import sse
from mcp.server import Server, stdio

from cw._events_channel_base import (
    build_outbound_notification,
    extract_payload,
    serve_handshake_only,
)
from cw._sse_util import _send_or_close
from cw._util import exponential_backoff_seconds
from cw.cw_operator_events_channel import resolve_base_url
from cw.exceptions import CwError
from cw.models import OrchestratorEventType as Event
from cw.models import QueueItemStatus as Status

if TYPE_CHECKING:
    from cw.operator_continuity import Operator

logger = logging.getLogger(__name__)
_HEALTHY_SECONDS = 60
_REFUSALS = frozenset(
    {
        "unauthorized",
        "authority_changed",
        "ticket_scope_mismatch",
        "invalid_request",
        "request_conflict",
        "stale_revision",
        "action_not_permitted",
        "missing_workspace",
    }
)
_ACTIONS = ("enqueue", "retry_role")
_FIELDS = {
    "ticket_view": ("ticket",),
    "ticket_action": ("ticket", "action", "revision", "request_id"),
}


def _tool(name: str, fields: tuple[str, ...]) -> types.Tool:
    properties: dict[str, Any] = {key: {"type": "string"} for key in fields}
    if "action" in fields:
        properties["action"]["enum"] = list(_ACTIONS)
    return types.Tool(
        name=name,
        description=(
            "Inspect this ticket and its current revision."
            if name == "ticket_view"
            else "Use the inspected revision. Reuse request_id on response loss."
        ),
        input_schema={
            "type": "object",
            "properties": properties,
            "required": list(fields),
            "additionalProperties": False,
        },
    )


def _invoke(operator: Operator, name: str, args: dict[str, Any]) -> dict[str, Any]:
    fields = _FIELDS.get(name)
    if (
        not fields
        or set(fields) != args.keys()
        or not all(isinstance(value, str) for value in args.values())
        or args.get("action", "enqueue") not in _ACTIONS
    ):
        return {"error": "invalid_arguments"}
    if name == "ticket_view":
        return operator.view(args["ticket"])
    return operator.action(**args)


def _server(operator: Operator, *, push: bool) -> Server[Any]:
    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[_tool(name, fields) for name, fields in _FIELDS.items()]
        )

    async def call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        try:
            result = await anyio.to_thread.run_sync(
                _invoke, operator, params.name, params.arguments or {}
            )
            content = json.dumps(result)
        except CwError as exc:
            code = str(exc)
            result = {"error": code if code in _REFUSALS else "refused"}
            content = json.dumps(result)
        except (ValueError, OSError, RuntimeError, TypeError):
            # MCP otherwise returns the exception string, potentially containing
            # local paths or private provider diagnostics.
            logger.warning("Operator tool failed")
            result = {"error": "unavailable"}
            content = json.dumps(result)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=content)],
            is_error="error" in result,
        )

    return Server(
        "cw-operator",
        instructions=(
            "Idle delivery requires an enabled Claude channel. Inspect interrupts "
            "with ticket_view before acting."
            if push
            else "Idle delivery unsupported. Use ticket_view for manual inspection."
        ),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def _relevant(item: Any, operator: Operator) -> bool:
    try:
        payload = extract_payload(item, "cw-operator-event")
    except (TypeError, AttributeError):
        return False
    if not isinstance(payload, dict):
        return False

    def matches(row: Any) -> bool:
        return (
            isinstance(row, dict)
            and row.get("client") == operator.client
            and row.get("ticket_id") == operator.ticket
        )

    event = payload.get("event")
    if event == "session.needs_attention.digest":
        entries = payload.get("entries")
        return isinstance(entries, list) and any(map(matches, entries))
    if not matches(payload):
        return False
    if event == Event.TASK_TRANSITION:
        return payload.get("new_status") in (
            Status.BLOCKED_ON_USER,
            Status.AWAITING_OPERATOR_SIGNOFF,
            Status.COMPLETED,
            Status.FAILED,
            Status.CANCELLED,
        )
    return event in (Event.SESSION_NEEDS_ATTENTION, Event.OPERATOR_ESCALATION)


async def _deliver(operator: Operator, write: Any) -> None:
    async def send(data: dict[str, Any]) -> bool:
        compact = {k: data[k] for k in ("client", "ticket", "revision", "reason")}
        message = build_outbound_notification(
            compact, lambda _: {"event_type": "ticket.interrupt"}
        )
        # A stalled peer must not hold off handoff indefinitely.
        with anyio.fail_after(5):
            return await _send_or_close(write, message)

    def send_locked(data: dict[str, Any]) -> bool:
        return bool(anyio.from_thread.run(send, data))

    try:
        await anyio.to_thread.run_sync(operator.deliver, send_locked)
    except CwError:
        # A revoked grant cannot deliver. It does not break the transport.
        logger.warning("Operator delivery refused")


async def _connection(url: str, operator: Operator, write: Any) -> None:
    try:
        with anyio.fail_after(10) as scope:
            async with sse.sse_client(url, sse_read_timeout=math.inf) as (read, _):
                scope.deadline = math.inf
                # Subscribe first. Events concurrent with the snapshot remain
                # queued and are deduplicated by the same delivery latch.
                await _deliver(operator, write)
                async for item in read:
                    if _relevant(item, operator):
                        await _deliver(operator, write)
    except Exception as exc:
        # SDKs can raise nested task group errors containing URLs and headers.
        msg = "Operator stream unavailable. Reconnecting."
        raise ConnectionError(msg) from exc


async def _subscribe(operator: Operator, write: Any, ready: anyio.Event) -> None:
    await ready.wait()
    url = f"{resolve_base_url()}/sse/operator/"
    failures = 0
    while True:
        started = anyio.current_time()
        try:
            await _connection(url, operator, write)
        except ConnectionError as exc:
            logger.warning("%s", exc)
        failures = (
            1 if anyio.current_time() - started >= _HEALTHY_SECONDS else failures + 1
        )
        await anyio.sleep(
            exponential_backoff_seconds(failures, initial_seconds=1, cap_seconds=30)
        )


def run_proxy(operator: Operator, *, adapter: str = "tools") -> None:
    """Serve stdio until EOF. Only an explicitly enabled channel subscribes."""
    push = adapter == "claude"
    server = _server(operator, push=push)

    async def main() -> None:
        async with stdio.stdio_server() as (read, write):
            if not push:
                await server.run(read, write, server.create_initialization_options())
                return
            ready = anyio.Event()

            async def initialized(_ctx: Any, _params: Any) -> None:
                ready.set()

            server.add_notification_handler(
                "notifications/initialized", types.NotificationParams, initialized
            )
            options = server.create_initialization_options(
                experimental_capabilities={"claude/channel": {}}
            )
            async with anyio.create_task_group() as group:
                group.start_soon(_subscribe, operator, write, ready)
                await serve_handshake_only(server, read, write, options)
                group.cancel_scope.cancel()

    anyio.run(main)
