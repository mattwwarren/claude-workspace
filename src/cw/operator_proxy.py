"""The cw-operator stdio proxy: subscription, tools and marks (#3979).

The proxy relays the queue-events server's ``/sse/operator`` stream, which
the server now filters per connection. Each proxy process generates one
``connection_id`` and registers a scope (one client, optionally narrowed to
lanes and tickets) after every connect, before the session is told it may
reconcile. Marks are never re-sent after a reconnect.

Initial scope, in order:

1. A dispatched worker (positive headless evidence) subscribes to nothing,
   and ``subscribe`` is refused. Deliberate, so its lines stay at WARNING.
2. ``--client-id`` or ``CW_OPERATOR_EVENTS_CLIENT_ID``, sent as is.
3. Else the client inferred from the working directory. Any failure to infer
   one is a resolution failure of a cross-client isolation boundary
   (ARCHITECTURE.md §7 principle 12): nothing is forwarded, the failure is
   logged at ERROR and ``subscription_empty`` is pushed at error level.

The session gets four tools: ``subscribe``, ``status``, ``mark`` and
``unmark``. None of them changes a dev-queue row. ``mcp`` and ``anyio`` are
imported at module top, as :mod:`cw.operator_mcp` does: this module is only
imported from inside ``cw operator-channel proxy``, so the core CLI still
does not require the ``[mcp]`` extra.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import anyio
from mcp import types
from pydantic import ValidationError

from cw._events_channel_base import run_proxy as run_channel_proxy
from cw._log_redaction import short_connection_ids_in_logs
from cw.client_resolution import ClientInferenceError, infer_client
from cw.config import load_clients
from cw.cw_operator_events_channel import CONFIG, resolve_base_url
from cw.models.subscription import MarkRequest, SubscriptionRequest
from cw.operator_client import (
    BAD_REPLY,
    SERVER_UNREACHABLE,
    SERVER_UNSUPPORTED,
    RegistryClient,
    RegistryError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw._events_channel_base import Notify
    from cw.operator_client import RegistryApi

logger = logging.getLogger(__name__)

CLIENT_ID_ENV: Final = "CW_OPERATOR_EVENTS_CLIENT_ID"
SOURCE_FLAG: Final = "from --client-id or CW_OPERATOR_EVENTS_CLIENT_ID"
SOURCE_CWD: Final = "inferred from the working directory"
WORKER_REASON: Final = "this is a dispatched worker session, which does not subscribe"

SUBSCRIPTION_UNSUPPORTED: Final = "subscription_unsupported"
SUBSCRIPTION_REJECTED: Final = "subscription_rejected"
SUBSCRIPTION_EMPTY: Final = "subscription_empty"

INVALID_ARGUMENTS: Final = "invalid_arguments"
WORKER_SESSION: Final = "worker_session"
UNKNOWN_CONNECTION: Final = "unknown_connection"

# Server answers that reject a registration but leave the connection usable.
_REJECTION_STATUSES = frozenset({400, 422, 503})
_LOCAL_CODES = frozenset({BAD_REPLY, SERVER_UNREACHABLE, SERVER_UNSUPPORTED})

_CLIENT_NOTE = (
    "The subscription was sent again. Marks from before the reconnect were "
    "dropped; mark again."
)
_EMPTY_NOTE = (
    "This session is subscribed to nothing. Marks from before the reconnect "
    "were dropped; mark again."
)

_TOOL_DESCRIPTIONS: Final = {
    "subscribe": (
        "Replace this session's subscription on the cw-operator channel. "
        "`client` is a configured cw client. `lanes` and `tickets` narrow it; "
        "with neither, the whole client. The new scope replaces the old one (it "
        "does not add to it). An unknown client or lane is refused and the "
        "previous scope stays. Returns the subscription the server now holds. "
        "Changes no dev-queue row."
    ),
    "status": (
        "Show this session's subscription; the rows in its scope that are parked "
        "(including held ones) or stuck right now, each with its next cw command "
        "when there is one; and other sessions whose scope or marks overlap "
        "yours. Read-only; changes no dev-queue row. Can take several seconds on "
        "a large queue. An error result means the state is unknown, not that "
        "nothing is parked."
    ),
    "mark": (
        "Tell other sessions you are working on a ticket or a PR. Pass exactly "
        "one of `ticket` (an id, with or without a leading #) or `pr` (a PR "
        "number in your subscribed client). Advisory only: it blocks nothing, "
        "approves nothing and changes no dev-queue row. Other sessions see it in "
        "their `status` and on pushes about that ticket or PR. Marks are dropped "
        "when this session's connection drops. Returns your marks."
    ),
    "unmark": (
        "Remove your own mark from a ticket or a PR. Pass exactly one of "
        "`ticket` or `pr`. Removing a mark you do not hold is not an error. It "
        "cannot remove another session's mark. Returns your marks."
    ),
}

_STRING_ARRAY: Final = {"type": "array", "items": {"type": "string"}}
_MARK_PROPERTIES: Final = {
    "ticket": {"type": "string"},
    "pr": {"type": "integer", "minimum": 1},
}
_TOOL_SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    "subscribe": {
        "type": "object",
        "properties": {
            "client": {"type": "string"},
            "lanes": _STRING_ARRAY,
            "tickets": _STRING_ARRAY,
        },
        "required": ["client"],
        "additionalProperties": False,
    },
    "status": {"type": "object", "properties": {}, "additionalProperties": False},
    "mark": {
        "type": "object",
        "properties": _MARK_PROPERTIES,
        "additionalProperties": False,
    },
    "unmark": {
        "type": "object",
        "properties": _MARK_PROPERTIES,
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class InitialScope:
    """The scope a proxy registers at start, and where it came from."""

    client: str | None
    source: str | None = None
    reason: str | None = None
    worker: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def unresolved(self) -> bool:
        """True when no client could be resolved (not a worker's deliberate empty)."""
        return self.client is None and not self.worker


_UNRESOLVED_LOG = "cw-operator: initial client unresolved, forwarding nothing: %s"


def _unresolved(reason: str) -> InitialScope:
    return InitialScope(client=None, reason=reason)


def resolve_initial_scope(flag: str | None, *, dispatch_worker: bool) -> InitialScope:
    """The initial scope; see the module docstring for the order."""
    if dispatch_worker:
        logger.warning("cw-operator: subscribed to nothing: %s", WORKER_REASON)
        return InitialScope(client=None, reason=WORKER_REASON, worker=True)
    chosen = flag or os.environ.get(CLIENT_ID_ENV)
    if chosen:
        return InitialScope(client=chosen, source=SOURCE_FLAG)
    # Every failure below is a resolution failure of the isolation boundary
    # (§7 principle 12), so each is logged at ERROR. load_clients lets a raw
    # yaml.YAMLError through, so everything else is caught too.
    cwd = Path.cwd().resolve()
    try:
        clients = load_clients()
    except Exception as exc:
        reason = f"could not read clients.yaml: {type(exc).__name__}: {exc}"
        logger.exception(_UNRESOLVED_LOG, reason)
        return _unresolved(reason)
    refusal: str | None = None
    try:
        inferred = infer_client([cwd], clients)
    except ClientInferenceError as exc:
        refusal = exc.args[0] if exc.args else type(exc).__name__
    except Exception as exc:
        reason = f"could not infer a client: {type(exc).__name__}: {exc}"
        logger.exception(_UNRESOLVED_LOG, reason)
        return _unresolved(reason)
    if refusal is not None:
        # An expected refusal ("pass -c"): no traceback, still ERROR.
        logger.error(_UNRESOLVED_LOG, refusal)
        return _unresolved(refusal)
    for warning in inferred.warnings:
        logger.warning("cw-operator: %s", warning)
    return InitialScope(
        client=inferred.name, source=SOURCE_CWD, warnings=inferred.warnings
    )


def _validation_detail(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or 'arguments'}: {err['msg']}"
        for err in exc.errors()
    )


def _error(code: str, detail: str) -> dict[str, Any]:
    return {"error": code, "detail": detail}


class OperatorProxySession:
    """One proxy process's subscription state: the :class:`ProxyExtension`."""

    def __init__(
        self,
        initial: InitialScope,
        *,
        base_url: str,
        registry_client: Callable[[str, str], RegistryApi],
        connection_id: str | None = None,
    ) -> None:
        self.connection_id = connection_id or uuid.uuid4().hex
        self._initial = initial
        self._base_url = base_url
        self._api = registry_client(base_url, self.connection_id)
        self._client = initial.client
        self._lanes: list[str] = []
        self._tickets: list[str] = []
        self._rejection: tuple[str, str] | None = None
        self._relays = True
        self._note: str | None = None
        self._empty_sent = False
        self._lock: anyio.Lock | None = None

    # -- ProxyExtension -----------------------------------------------------

    def sse_query(self) -> str:
        return f"?connection_id={self.connection_id}"

    def scope_client(self) -> str | None:
        return self._client

    def relays(self) -> bool:
        return self._relays

    def reconnect_note(self) -> str | None:
        return self._note

    def scope_sentence(self) -> str:
        initial = self._initial
        if initial.worker:
            return (
                "Scope: subscribed to nothing (this is a dispatched worker "
                "session), so nothing is forwarded, and `subscribe` is refused."
            )
        if initial.client is None:
            return (
                f"Scope: subscribed to nothing at start ({initial.reason}), so "
                "nothing is forwarded until you call `subscribe`."
            )
        sentence = (
            "Scope: the server filters for this session by the subscription it "
            f"holds; at start that is client {initial.client!r} ({initial.source}). "
            "`status` shows the current one."
        )
        return "\n".join((sentence, *initial.warnings))

    def server_handlers(self) -> dict[str, Any]:
        async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(
                tools=[
                    types.Tool(
                        name=name,
                        description=_TOOL_DESCRIPTIONS[name],
                        input_schema=_TOOL_SCHEMAS[name],
                    )
                    for name in _TOOL_DESCRIPTIONS
                ]
            )

        async def call_tool(
            _ctx: Any, params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            result = await self.call(params.name, dict(params.arguments or {}))
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(result))],
                is_error="error" in result,
            )

        return {"on_list_tools": list_tools, "on_call_tool": call_tool}

    async def connected(self, notify: Notify) -> bool:
        async with self._registration_lock():
            request = SubscriptionRequest(
                client=self._client, lanes=self._lanes, tickets=self._tickets
            )
            try:
                view = await self._run(self._api.put_scope, request)
            except RegistryError as exc:
                return await self._registration_failed(exc, notify)
            self._relays = True
            self._rejection = None
            logger.info(
                "cw-operator: registered %s (client %r)",
                self.connection_id[:8],
                view.client,
            )
            if view.client is None:
                self._note = _EMPTY_NOTE
                return await self._push_empty(notify)
            self._note = _CLIENT_NOTE
            return True

    # -- registration -------------------------------------------------------

    def _registration_lock(self) -> anyio.Lock:
        if self._lock is None:
            self._lock = anyio.Lock()
        return self._lock

    @staticmethod
    async def _run(call: Callable[..., Any], *args: Any) -> Any:
        return await anyio.to_thread.run_sync(call, *args, abandon_on_cancel=True)

    async def _registration_failed(self, exc: RegistryError, notify: Notify) -> bool:
        """Map a failed PUT onto the gate and pushes; re-raise to reconnect."""
        self._note = None
        if exc.code == SERVER_UNSUPPORTED:
            self._relays = False
            logger.warning(
                "cw-operator: %s at %s has no subscription routes (%s, client %r)",
                "the channel server",
                self._base_url,
                self.connection_id[:8],
                self._client,
            )
            if not await notify(self._unsupported_data(), "error"):
                return False
            if self._initial.unresolved:
                return await self._push_empty(notify)
            return True
        if exc.code in _LOCAL_CODES or exc.status not in _REJECTION_STATUSES:
            raise exc
        # The server holds an empty scope now; a later subscribe must deliver.
        self._relays = True
        self._rejection = (exc.code, exc.detail)
        logger.warning(
            "cw-operator: registration of %s (client %r) rejected: %s: %s",
            self.connection_id[:8],
            self._client,
            exc.code,
            exc.detail,
        )
        return await notify(self._rejected_data(exc), "error")

    def _client_flag(self) -> str:
        return f" -c {self._client}" if self._client else ""

    def _unsupported_data(self) -> dict[str, Any]:
        return {
            "event": SUBSCRIPTION_UNSUPPORTED,
            "client": self._client,
            "message": (
                f"cw-operator: the channel server at {self._base_url} has no "
                "subscription routes (it is an older cw). No operator events are "
                "forwarded to this session until `cw queue-channel serve` is "
                "restarted; the proxy then registers on its own. Read current "
                f"state at its source: `cw dev-queue tasks{self._client_flag()}`."
            ),
        }

    def _rejected_data(self, exc: RegistryError) -> dict[str, Any]:
        return {
            "event": SUBSCRIPTION_REJECTED,
            "client": self._client,
            "error": exc.code,
            "detail": exc.detail,
            "message": (
                "cw-operator: connected to the channel server, but it rejected "
                f"this session's subscription to client {self._client!r} "
                f"({exc.code}: {exc.detail}). Nothing is forwarded to this "
                "session. Call subscribe with a valid client and lanes."
            ),
        }

    async def _push_empty(self, notify: Notify) -> bool:
        """``subscription_empty``, once per process."""
        if self._empty_sent:
            return True
        self._empty_sent = True
        prefix = (
            "cw-operator: this session is subscribed to nothing, so no operator "
            "events are forwarded. Reason: "
        )
        if self._initial.worker:
            message = f"{prefix}{WORKER_REASON}."
            level = "warning"
        else:
            message = (
                f"{prefix}{self._initial.reason}. Call subscribe(client, lanes?, "
                "tickets?) to choose a scope."
            )
            level = "error"
        data = {
            "event": SUBSCRIPTION_EMPTY,
            "client": None,
            "reason": self._initial.reason,
            "message": message,
        }
        return await notify(data, level)

    # -- tools --------------------------------------------------------------

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one tool; a failure is an ``{"error", "detail"}`` result."""
        try:
            return await self._dispatch(name, args)
        except RegistryError as exc:
            return self._registry_error(exc)
        except (ValueError, OSError, RuntimeError, TypeError) as exc:
            # Never hand back exception text: it can carry local paths.
            logger.warning("cw-operator: tool %s failed: %s", name, type(exc).__name__)
            return _error(BAD_REPLY, "the tool failed; see the cw-operator proxy log")

    def _registry_error(self, exc: RegistryError) -> dict[str, Any]:
        if exc.code == UNKNOWN_CONNECTION:
            return _error(exc.code, "not connected; the proxy is retrying")
        return _error(exc.code, exc.detail)

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "subscribe":
            return await self._subscribe(args)
        if name == "status":
            if args:
                return _error(INVALID_ARGUMENTS, "status takes no arguments")
            view = await self._run(self._api.status)
            view.note = self._status_note()
            return dict(view.model_dump(mode="json"))
        if name in {"mark", "unmark"}:
            try:
                request = MarkRequest.model_validate(args)
            except ValidationError as exc:
                return _error(INVALID_ARGUMENTS, _validation_detail(exc))
            call = self._api.mark if name == "mark" else self._api.unmark
            marks = await self._run(call, request)
            return {"marks": [mark.model_dump(mode="json") for mark in marks]}
        return _error(INVALID_ARGUMENTS, f"no tool named {name!r}")

    async def _subscribe(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._initial.worker:
            return _error(
                WORKER_SESSION,
                "this is a dispatched worker session, which does not subscribe",
            )
        if not isinstance(args.get("client"), str):
            return _error(INVALID_ARGUMENTS, "client: a client name is required")
        try:
            request = SubscriptionRequest.model_validate(args)
        except ValidationError as exc:
            return _error(INVALID_ARGUMENTS, _validation_detail(exc))
        async with self._registration_lock():
            view = await self._run(self._api.put_scope, request)
            self._client = request.client
            self._lanes = list(request.lanes)
            self._tickets = list(request.tickets)
            self._rejection = None
            self._note = _CLIENT_NOTE
        return dict(view.model_dump(mode="json"))

    def _status_note(self) -> str | None:
        if self._rejection is not None:
            code, detail = self._rejection
            return (
                f"The last registration was rejected ({code}: {detail}). "
                "`subscription` is what the server holds now and `rows` covers "
                "only that. Call subscribe with a valid client and lanes."
            )
        if self._initial.worker:
            return (
                "Subscribed to nothing: this is a dispatched worker session, which "
                "does not subscribe. `rows` is empty because there is no scope, "
                "not because nothing is parked."
            )
        if self._client is None:
            return (
                f"Subscribed to nothing: {self._initial.reason}. No events are "
                "forwarded, and `rows` is empty because there is no scope, not "
                "because nothing is parked. Call subscribe."
            )
        return None


def run_proxy(
    client_id: str | None = None,
    *,
    dispatch_worker: bool,
    registry_client: Callable[[str, str], RegistryApi] = RegistryClient,
) -> None:
    """Start the cw-operator stdio proxy; returns when the client closes stdin.

    *registry_client* builds the registry client from ``(base_url,
    connection_id)``; tests inject a fake so none reaches a live server.
    """
    initial = resolve_initial_scope(client_id, dispatch_worker=dispatch_worker)
    session = OperatorProxySession(
        initial, base_url=resolve_base_url(), registry_client=registry_client
    )
    # The session's SSE query and registry paths carry its connection id, which
    # the HTTP library and the supervisor would otherwise print in full (#3979).
    with short_connection_ids_in_logs():
        run_channel_proxy(initial.client, config=CONFIG, extension=session)
