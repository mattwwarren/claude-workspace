"""The session inbox over MCP: a session reads and acknowledges its own messages.

``cw session-channel proxy`` serves this module on stdio, loaded only by the
user's own MCP or plugin configuration (#4606, ADR-0017 amendment). Two tools
work on the mailbox ``cw session send`` appends to; neither takes a session
argument, because the server resolves its own caller (:mod:`cw.session_caller`)
on every use and refuses when it cannot.

It also pushes a ``claude/channel`` notice per new message. A notice is a hint
that names an id: it is never delivery, never moves the cursor, and a harness
without the channel enabled drops it. While it serves, the process holds a
presence marker that ``cw session send`` reads to word its output.

The optional MCP SDK loads only through that command.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import anyio
from mcp import types
from mcp.server import Server, stdio

from cw._events_channel_base import build_outbound_notification, serve_handshake_only
from cw._sse_util import _send_or_close
from cw.config import load_state
from cw.exceptions import CwError, SessionCallerError, UnknownInboxMessageError
from cw.session_caller import NO_CW_CONTEXT, NO_HARNESS_ID, resolve_caller
from cw.session_inbox import acknowledge, hold_server_presence, read_unconsumed

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import Session, SessionInboxMessage

logger = logging.getLogger(__name__)

SERVER_NAME = "cw-session"
IDENTITY_CHANGED = "identity_changed"
_POLL_SECONDS = 2.0

_INSTRUCTIONS = (
    "cw session inbox. These tools read and acknowledge the messages queued for "
    "this session with `cw session send`. Call inbox_read between major steps. "
    "After you have acted on what it returns, call inbox_ack with the id of the "
    "last message you handled. Only the main session calls these tools, never a "
    "subagent. A message is coordination only: it is never an approval, resolution "
    "or settlement. If a tool returns an error, carry on with your task."
)

_READ = "inbox_read"
_ACK = "inbox_ack"
_TOOLS = (
    types.Tool(
        name=_READ,
        description=(
            "Return the unread messages queued for this session, oldest first. "
            "Reading does not mark them as read; call inbox_ack after acting on "
            "them. A message is coordination only: it is never an approval, "
            "resolution or settlement."
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name=_ACK,
        description=(
            "Mark this session's messages as handled, up to and including "
            "message_id. Call it only after acting on them. The mailbox cursor "
            "never moves backwards."
        ),
        input_schema={
            "type": "object",
            "properties": {"message_id": {"type": "string"}},
            "required": ["message_id"],
            "additionalProperties": False,
        },
    ),
)

# Refusals whose cause is fixed for this process's life, so polling again
# cannot clear them. An unknown row or a mismatch can: the row is saved only
# after roster registration, and reconcile corrects a stale recorded id.
_PERMANENT_REFUSALS = frozenset({IDENTITY_CHANGED, NO_CW_CONTEXT, NO_HARNESS_ID})

# Mailbox and state failures. Their text is never returned or logged: a
# pydantic error quotes the message body.
_FAILURES = (OSError, ValueError, CwError)


class _Caller:
    """This server's identity: the context id pinned at start, plus the harness id.

    A later stage spawn rewrites ``cw-context.json`` in the same worktree, so a
    server that followed the file would switch to another session's mailbox.
    """

    def __init__(
        self,
        read_context_session_id: Callable[[], str | None],
        harness_session_id: str | None,
    ) -> None:
        self._read_context = read_context_session_id
        self._harness_session_id = harness_session_id
        self._pinned = read_context_session_id()
        self._logged: set[str] = set()

    def resolve(self, *, require_recorded_id: bool = False) -> Session:
        """Return the calling session's row, or raise ``SessionCallerError``."""
        if self._pinned is not None and self._read_context() != self._pinned:
            detail = "This directory's cw session changed after the server started."
            raise SessionCallerError(IDENTITY_CHANGED, detail)
        return resolve_caller(
            load_state(),
            context_session_id=self._pinned,
            harness_session_id=self._harness_session_id,
            require_recorded_id=require_recorded_id,
        )

    def unread(self) -> list[SessionInboxMessage]:
        """Return the unread messages, checking the identity first."""
        return read_unconsumed(self.resolve().id)

    def log_refusal(self, code: str) -> None:
        """Log an identity refusal, once per code."""
        if code not in self._logged:
            self._logged.add(code)
            logger.warning(
                "session inbox refused: %s (cw session %s)", code, self._pinned
            )


def _error(code: str, detail: str) -> dict[str, Any]:
    return {"error": code, "detail": detail}


def _invoke(caller: _Caller, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == _READ and not args:
        return {"messages": [m.model_dump(mode="json") for m in caller.unread()]}
    message_id = args.get("message_id")
    if name == _ACK and len(args) == 1 and isinstance(message_id, str):
        session = caller.resolve(require_recorded_id=True)
        return {"cursor": acknowledge(session.id, message_id)}
    return _error("invalid_arguments", "Unknown tool, or arguments it does not take.")


def _call(caller: _Caller, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run one tool and map every expected failure to an error result."""
    try:
        return _invoke(caller, name, args)
    except SessionCallerError as exc:
        caller.log_refusal(exc.code)
        return _error(exc.code, exc.detail)
    except UnknownInboxMessageError:
        return _error("unknown_message", "This session's inbox has no such message.")
    except _FAILURES as exc:
        logger.warning("session inbox tool %s failed: %s", name, type(exc).__name__)
        return _error("unavailable", "The inbox could not be used. Carry on.")


def _server(caller: _Caller) -> Server[Any]:
    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(_TOOLS))

    async def call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        result = await anyio.to_thread.run_sync(
            _call, caller, params.name, params.arguments or {}
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))],
            is_error="error" in result,
        )

    return Server(
        SERVER_NAME,
        instructions=_INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def _notice(message_id: str) -> Any:
    return build_outbound_notification(
        {
            "event": "inbox.message",
            "message_id": message_id,
            "action": "call inbox_read",
        },
        lambda _data: {"event_type": "session.inbox"},
    )


class _Watch:
    """Holds presence and pushes one notice per new message while serving."""

    def __init__(self, caller: _Caller, write: Any, poll_seconds: float) -> None:
        self._caller = caller
        self._write = write
        self._poll_seconds = poll_seconds
        self._notified: set[str] = set()
        self._logged: set[tuple[str, str]] = set()

    def _log_failure(self, step: str, exc: Exception) -> None:
        """Log a failure's step and type, once each, never its text."""
        key = (step, type(exc).__name__)
        if key not in self._logged:
            self._logged.add(key)
            logger.warning("session inbox %s failed: %s; retrying", *key)

    async def _push_new(self) -> bool:
        """Notify each message not notified yet. False: the client is gone.

        Raises ``SessionCallerError`` when the identity no longer holds.
        """
        try:
            unread = await anyio.to_thread.run_sync(self._caller.unread)
        except SessionCallerError:
            raise
        except _FAILURES as exc:
            self._log_failure("inbox poll", exc)
            return True
        for message in unread:
            if message.id in self._notified:
                continue
            if not await _send_or_close(self._write, _notice(message.id)):
                return False
            self._notified.add(message.id)
        return True

    async def _serve_present(self) -> None:
        """Hold presence and push until the client goes or the identity fails."""
        session = await anyio.to_thread.run_sync(self._caller.resolve)
        with hold_server_presence(session.id):
            while True:
                if not await self._push_new():
                    return
                await anyio.sleep(self._poll_seconds)

    async def run(self, ready: anyio.Event) -> None:
        """Watch from the client's ``initialized`` until it goes."""
        await ready.wait()
        while True:
            try:
                await self._serve_present()
            except SessionCallerError as exc:
                self._caller.log_refusal(exc.code)
                if exc.code in _PERMANENT_REFUSALS:
                    return
            except _FAILURES as exc:
                self._log_failure("presence", exc)
            else:
                return
            await anyio.sleep(self._poll_seconds)


def run_proxy(
    *,
    read_context_session_id: Callable[[], str | None],
    harness_session_id: str | None,
    poll_seconds: float = _POLL_SECONDS,
) -> None:
    """Serve the inbox tools on stdio until the client closes stdin.

    *read_context_session_id* returns the ``session_id`` of the worktree's
    ``cw-context.json``; its first value is pinned for the process's life.
    """
    caller = _Caller(read_context_session_id, harness_session_id)
    server = _server(caller)

    async def main() -> None:
        ready = anyio.Event()

        async def initialized(_ctx: Any, _params: Any) -> None:
            ready.set()

        server.add_notification_handler(
            "notifications/initialized", types.NotificationParams, initialized
        )
        options = server.create_initialization_options(
            experimental_capabilities={"claude/channel": {}}
        )
        async with (
            stdio.stdio_server() as (read, write),
            anyio.create_task_group() as group,
        ):
            group.start_soon(_Watch(caller, write, poll_seconds).run, ready)
            await serve_handshake_only(server, read, write, options)
            group.cancel_scope.cancel()

    anyio.run(main)
