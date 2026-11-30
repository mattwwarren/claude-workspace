"""Shared MCP stdio channel-proxy base for cw's SSE-to-Claude event proxies.

Extracted from cw_queue_events_channel.py, cw_pr_events_channel.py, and
cw_operator_events_channel.py (#1305), which had ~90% identical
payload-extraction / notification-building / relay / proxy-lifecycle logic.
Constraints preserved here:

1. Every ``mcp.*``/``anyio`` import stays function-local (never hoisted to
   module top level) so this module -- like its predecessors -- has no hard
   dependency on the optional ``[mcp]`` extra at import time. The stdlib-only
   cw helpers imported at top level (``cw._util``, ``cw._sse_util``) are safe.
2. This module has no reference whatsoever to cw_queue_events_server,
   cw_pr_events_server, or cw_operator_events (avoids triggering their
   module-level I/O at import time) and no dependency on any other cw.*
   domain model -- each shim keeps its own literal constants and, where
   needed (operator's OrchestratorEventType), its own domain imports.

The proxy supervises one upstream SSE connection: it reconnects with backoff
(#3975) and exits when the stdio client closes stdin (#3970).
"""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import socket
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from cw._sse_util import _send_or_close
from cw._util import exponential_backoff_seconds

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

logger = logging.getLogger(__name__)

# Reconnect schedule (#3975). Delays are 1, 2, 4, 8, 16, 30, 30... with no jitter.
_RECONNECT_INITIAL_SECONDS = 1
_RECONNECT_CAP_SECONDS = 30
# A connection that stayed up at least this long resets the backoff counter.
_RECONNECT_HEALTHY_SECONDS = 60.0
# Deadline for one connect attempt, through the endpoint event. Cleared once
# connected, so a healthy quiet stream is never cut by it.
_CONNECT_TIMEOUT_SECONDS = 10.0

_CLIENT_FLAG_PLACEHOLDER = "{client_flag}"
_LINK_SENTENCE = (
    "The proxy also pushes upstream_disconnected when it cannot reach the "
    "channel server and upstream_reconnected when it is back."
)


def build_server_notification(
    logger_name: str, notification: dict[str, Any], *, level: str = "info"
) -> Any:
    """Build the SessionMessage an SSE channel server's drain emits per event.

    Shared by the three server ``_drain`` closures (pr/queue/operator), which
    are ``pragma: no cover`` — this is the one covered site that pins the
    ``SessionMessage(message=JSONRPCNotification(...))`` shape the mcp package
    expects (it changed once already: 1.x wrapped it in a ``JSONRPCMessage``
    RootModel, 2.x takes the notification directly).
    """
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": level, "logger": logger_name, "data": notification},
        )
    )


@dataclass(frozen=True)
class ChannelProxyConfig:
    """Per-channel wiring for the shared stdio MCP proxy.

    ``build_meta`` and ``always_relay`` are pure in-process callables, never
    loaded from YAML/JSON/CLI input and never serialized -- hence a frozen
    dataclass rather than the repo's pydantic ``*Config`` idiom (matches the
    existing frozen-dataclass config carriers in doctor.py/dispatch.py).
    """

    server_name: str
    default_base_url: str
    base_url_env: str
    client_id_env: str
    sse_path: str
    notification_type: str
    build_meta: Callable[[dict[str, Any]], dict[str, str]]
    filter_by_client: bool = True
    always_relay: Callable[[dict[str, Any]], bool] | None = None
    instructions: str = ""
    # live_only: the server does not replay on connect (the operator channel).
    # It changes only the recovery notice's wording, never what is forwarded.
    live_only: bool = False
    # filter_by_repo/resolve_repo are the repo axis, independent of
    # filter_by_client's ``client`` payload axis. Unlike either per-event
    # filter, a configured resolve_repo that FAILS for a given client is a
    # hard isolation boundary: it forwards nothing at all (ARCHITECTURE.md
    # §7 principle 12), not everything.
    filter_by_repo: bool = False
    resolve_repo: Callable[[str], str | None] | None = None

    def __post_init__(self) -> None:
        if self.filter_by_repo != (self.resolve_repo is not None):
            msg = (
                "filter_by_repo and resolve_repo must be set together: "
                f"filter_by_repo={self.filter_by_repo!r}, "
                f"resolve_repo={'set' if self.resolve_repo is not None else None!r}"
            )
            raise ValueError(msg)


def extract_payload(session_msg: Any, notification_type: str) -> dict[str, Any] | None:
    """Extract the event dict from an upstream SSE msg.

    Returns None for messages that aren't a matching-typed event (type
    guard, not error).
    """
    from mcp.types import JSONRPCNotification

    message = session_msg.message
    if not isinstance(message, JSONRPCNotification):
        return None
    params = message.params or {}
    data = params.get("data")
    if data is None:
        return None
    if data.get("notification_type") != notification_type:
        return None
    raw = data.get("message")
    if raw is None:
        return None
    try:
        return cast("dict[str, Any]", json.loads(raw))
    except (json.JSONDecodeError, TypeError):
        return None


def build_outbound_notification(
    data: dict[str, Any], build_meta: Callable[[dict[str, Any]], dict[str, str]]
) -> Any:
    """Build a SessionMessage to emit on the stdio MCP connection."""
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/claude/channel",
            params={"content": json.dumps(data), "meta": build_meta(data)},
        )
    )


async def _send_repo_resolution_failure(
    stdio_write: Any, client_id: str | None, config: ChannelProxyConfig
) -> bool:
    """Surface a fail-closed repo-resolution failure on the stdio side.

    Returns False when the stdio client has already gone.
    """
    return await _send_or_close(
        stdio_write,
        build_server_notification(
            config.server_name,
            {
                "event": "repo_resolution_failed",
                "client": client_id,
                "message": (
                    f"repo resolution failed for client {client_id!r}; "
                    "forwarding no events for this client (fail closed). See "
                    "server logs for the resolution step that failed. Pass "
                    "--all-repos for unfiltered forwarding."
                ),
            },
            level="error",
        ),
    )


def _prepare_outbound(
    item: Any,
    *,
    config: ChannelProxyConfig,
    client_id: str | None,
    repo: str | None,
) -> Any | None:
    """Filter and build one upstream item. None means it is not forwarded.

    May raise on a malformed payload; the relay guards each item (#3975).
    """
    payload = extract_payload(item, config.notification_type)
    if payload is None:
        return None
    if config.always_relay is not None and config.always_relay(payload):
        return build_outbound_notification(payload, config.build_meta)
    # Proxy-side client filter: skip events for other clients
    if config.filter_by_client and client_id and payload.get("client") != client_id:
        return None
    # Proxy-side repo filter: skip events for other repos (#2146)
    if (
        config.filter_by_repo
        and repo
        and str(payload.get("repo", "")).casefold() != repo.casefold()
    ):
        return None
    return build_outbound_notification(payload, config.build_meta)


async def relay_upstream(
    sse_read: Any,
    stdio_write: Any,
    client_id: str | None = None,
    *,
    config: ChannelProxyConfig,
    repo: str | None = None,
    block_all: bool = False,
) -> bool:
    """Read from SSE stream, write matching-type notifications to stdio.

    ``block_all`` is the fail-closed signal from :func:`_resolve_effective_repo`
    and is checked before every per-event filter: it means repo resolution was
    attempted for *client_id* and failed, so nothing is forwarded at all.

    Returns False when the stdio client has gone (the caller stops), True when
    the upstream stream ended.
    """
    if block_all:
        if not await _send_repo_resolution_failure(stdio_write, client_id, config):
            return False
        async for _item in sse_read:
            pass
        return True
    async for item in sse_read:
        if isinstance(item, Exception):
            logger.debug("sse read error: %s", item)
            continue
        try:
            outbound = _prepare_outbound(
                item, config=config, client_id=client_id, repo=repo
            )
        except Exception:
            # One bad item is not a link failure: log it and keep relaying (#3975).
            logger.exception(
                "%s: skipping an upstream item that could not be relayed",
                config.server_name,
            )
            continue
        if outbound is None:
            continue
        if not await _send_or_close(stdio_write, outbound):
            return False
    return True


def _resolve_effective_repo(
    filter_client: str | None, config: ChannelProxyConfig, *, all_repos: bool
) -> tuple[str | None, bool]:
    """Resolve ``(repo, block_all)`` for *filter_client*.

    ``block_all`` is True only when a client id WAS given, ``config.resolve_repo``
    IS configured for this channel, and it returned None (genuine resolution
    failure) -- the fail-closed case: forward nothing (see ARCHITECTURE.md
    §7 principle 12). In every other case -- ``all_repos``, no ``resolve_repo``
    configured for this channel, or no client id given at all -- ``block_all``
    is False; these are the legitimate pass-through/unfiltered cases and must
    never be conflated with a genuine failure.
    """
    if all_repos or config.resolve_repo is None or not filter_client:
        return None, False
    try:
        resolved = config.resolve_repo(filter_client)
    except Exception:
        # resolve_repo is a cross-tenant isolation boundary (#2146): any
        # failure must fail closed (block_all=True), never crash run_proxy
        # and never silently forward nothing *or* everything.
        logger.exception(
            "repo resolution raised for client %r; forwarding no events "
            "for this client (fail closed)",
            filter_client,
        )
        return None, True
    if not resolved:
        return None, True
    return resolved, False


async def serve_handshake_only(
    mcp_server: Any, stdio_read: Any, stdio_write: Any, init_options: Any
) -> None:
    """Serve *mcp_server* in the ``initialize`` handshake era only (#3968).

    Why not ``mcp_server.run``: it also serves the modern era, picked from the
    client's first request. Claude Code opens with ``server/discover``, and it
    delivers no channel notifications on a modern connection. ``serve_loop``
    refuses that probe, so the client falls back to ``initialize``, where
    ``claude/channel`` is declared. It does not enter the server lifespan, so
    this does.
    """
    from mcp.server.runner import serve_loop

    async with mcp_server.lifespan(mcp_server) as lifespan_state:
        await serve_loop(
            mcp_server,
            stdio_read,
            stdio_write,
            lifespan_state=lifespan_state,
            init_options=init_options,
        )


def _item_identity(item: Any) -> tuple[int, int] | None:
    """``(offset, hash(message))`` of one upstream item, or None.

    None for anything without an int offset and a str message. Never raises:
    it runs before the relay's per-item guard.
    """
    from mcp.types import JSONRPCNotification

    message = getattr(item, "message", None)
    if not isinstance(message, JSONRPCNotification):
        return None
    params = message.params
    if not isinstance(params, dict):
        return None
    data = params.get("data")
    if not isinstance(data, dict):
        return None
    offset = data.get("offset")
    raw = data.get("message")
    if isinstance(offset, bool) or not isinstance(offset, int):
        return None
    if not isinstance(raw, str):
        return None
    return (offset, hash(raw))


async def _drop_redelivered(
    sse_read: Any, seen: set[tuple[int, int]]
) -> AsyncIterator[Any]:
    """Pass items through, skipping any identity this process already handled.

    The server never advances a cursor (#3993), so every reconnect replays the
    whole log. The identity is recorded only when the consumer asks for the
    next item, i.e. after it forwarded, filtered or skipped-and-logged this
    one. Nothing is recorded if the send found the client gone or the task was
    cancelled mid-item, so such an item is relayed again if replayed.
    """
    async for item in sse_read:
        identity = _item_identity(item)
        if identity is not None and identity in seen:
            continue
        yield item
        if identity is not None:
            seen.add(identity)


def _describe_error(exc: BaseException) -> str:
    """``Type: message`` of the first leaf of a possibly nested exception group."""
    leaf: BaseException = exc
    while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
        leaf = leaf.exceptions[0]
    return f"{type(leaf).__name__}: {leaf}"


@dataclass
class _LinkState:
    """Mutable link status for one proxy process, shared across attempts."""

    down: bool = False
    connected_at: float | None = None


async def _notify_link(
    stdio_write: Any,
    config: ChannelProxyConfig,
    client_id: str | None,
    *,
    event: str,
    message: str,
) -> bool:
    """Send one link notice: an error-level log push, then a channel push.

    Returns False when the stdio client has gone.
    """
    data: dict[str, Any] = {"event": event, "client": client_id, "message": message}
    meta: dict[str, str] = {"event_type": event}
    if client_id:
        meta["client"] = client_id
    if not await _send_or_close(
        stdio_write,
        build_server_notification(config.server_name, data, level="error"),
    ):
        return False
    return await _send_or_close(
        stdio_write,
        build_outbound_notification(data, lambda _data: meta),
    )


def _disconnected_message(config: ChannelProxyConfig, base_url: str) -> str:
    return (
        f"{config.server_name}: not connected to the channel server at "
        f"{base_url}{config.sse_path}; no events are arriving. Retrying with backoff."
    )


def _reconnected_message(config: ChannelProxyConfig) -> str:
    if config.live_only:
        return (
            f"{config.server_name}: connected to the channel server. Events from "
            "the gap are not replayed and may be missing; read current state at "
            "its source."
        )
    return (
        f"{config.server_name}: connected to the channel server. It replays this "
        "log from your cursor; events already delivered in this session are not "
        "repeated. Events the server never received while down are not included."
    )


async def _relay_one_connection(
    *,
    sse_url: str,
    config: ChannelProxyConfig,
    client_id: str | None,
    repo: str | None,
    seen: set[tuple[int, int]],
    link: _LinkState,
    stdio_write: Any,
) -> bool:
    """One upstream attempt. False means the stdio client is gone."""
    import anyio
    from mcp.client.sse import sse_client

    link.connected_at = None
    with anyio.fail_after(_CONNECT_TIMEOUT_SECONDS) as scope:
        async with sse_client(sse_url) as (sse_read, _sse_write):
            # Connected: the deadline covered only the connect; a quiet stream
            # is governed by the library's own read timeout.
            scope.deadline = math.inf
            link.connected_at = anyio.current_time()
            if link.down:
                link.down = False
                logger.warning("%s: upstream reconnected", config.server_name)
                if not await _notify_link(
                    stdio_write,
                    config,
                    client_id,
                    event="upstream_reconnected",
                    message=_reconnected_message(config),
                ):
                    return False
            return await relay_upstream(
                _drop_redelivered(sse_read, seen),
                stdio_write,
                client_id,
                config=config,
                repo=repo,
            )


def _backoff_after_failure(failures: int) -> int:
    return exponential_backoff_seconds(
        failures,
        initial_seconds=_RECONNECT_INITIAL_SECONDS,
        cap_seconds=_RECONNECT_CAP_SECONDS,
    )


async def _supervise_upstream(
    *,
    base_url: str,
    sse_url: str,
    config: ChannelProxyConfig,
    client_id: str | None,
    repo: str | None,
    block_all: bool,
    stdio_write: Any,
    client_ready: Any,
) -> None:
    """Keep one upstream connection alive until the stdio client goes.

    The relay's ``block_all`` path runs once over an already-closed stream: it
    sends the single repo-resolution notice and never connects.
    """
    import anyio

    if block_all:
        await client_ready.wait()
        empty_send, empty_read = anyio.create_memory_object_stream[Any](0)
        empty_send.close()
        async with empty_read:
            await relay_upstream(
                empty_read,
                stdio_write,
                client_id,
                config=config,
                repo=repo,
                block_all=True,
            )
        return

    link = _LinkState()
    seen: set[tuple[int, int]] = set()
    failures = 0
    while True:
        try:
            if not await _relay_one_connection(
                sse_url=sse_url,
                config=config,
                client_id=client_id,
                repo=repo,
                seen=seen,
                link=link,
                stdio_write=stdio_write,
            ):
                logger.debug(
                    "%s: stdio client closed; stopping upstream relay",
                    config.server_name,
                )
                return
            reason = "stream ended"
        except (Exception, BaseExceptionGroup) as exc:
            # anyio raises BaseExceptionGroup for errors inside a task group,
            # so a plain `except Exception` would miss a relay error here.
            reason = _describe_error(exc)
            if link.down:
                logger.debug(
                    "%s: upstream error detail", config.server_name, exc_info=True
                )
            else:
                logger.exception("%s: upstream attempt failed", config.server_name)

        if (
            link.connected_at is not None
            and anyio.current_time() - link.connected_at >= _RECONNECT_HEALTHY_SECONDS
        ):
            failures = 0
        failures += 1
        delay = _backoff_after_failure(failures)
        if not link.down:
            link.down = True
            logger.warning(
                "%s: upstream unavailable (%s); retrying with backoff",
                config.server_name,
                reason,
            )
            # Hold the loss notice until the client has finished the handshake.
            await client_ready.wait()
            if not await _notify_link(
                stdio_write,
                config,
                client_id,
                event="upstream_disconnected",
                message=_disconnected_message(config, base_url),
            ):
                logger.debug(
                    "%s: stdio client closed; stopping upstream relay",
                    config.server_name,
                )
                return
        logger.debug(
            "%s: attempt %d ended (%s); next in %ss",
            config.server_name,
            failures,
            reason,
            delay,
        )
        await anyio.sleep(delay)


def _scope_sentence(
    config: ChannelProxyConfig,
    client_id: str | None,
    *,
    repo: str | None,
    block_all: bool,
) -> str:
    if block_all:
        return (
            f"Scope: repo resolution failed for client {client_id!r}, so this "
            "proxy does not connect to the channel server and nothing described "
            "above is pushed or replayed."
        )
    if config.filter_by_repo and repo:
        return (
            f"Scope: PR events for repo {repo} only (resolved from client "
            f"{client_id!r})."
        )
    if config.filter_by_client and client_id:
        if config.always_relay is not None:
            return (
                f"Scope: only events whose client field is {client_id!r}, plus "
                "the exception named above."
            )
        return (
            f"Scope: only events whose client field is {client_id!r}; events "
            "with no client are not forwarded."
        )
    return "Scope: not scoped; events for every client or repo are forwarded."


def _build_instructions(
    config: ChannelProxyConfig,
    client_id: str | None,
    *,
    repo: str | None,
    block_all: bool,
) -> str | None:
    """Compose the server instructions, or None when the channel has none."""
    if not config.instructions:
        return None
    flag = f" -c {client_id}" if client_id else ""
    static = config.instructions.replace(_CLIENT_FLAG_PLACEHOLDER, flag)
    parts = [
        static,
        _scope_sentence(config, client_id, repo=repo, block_all=block_all),
    ]
    if not block_all:
        parts.append(_LINK_SENTENCE)
    return "\n\n".join(parts)


def run_proxy(
    client_id: str | None = None,
    *,
    config: ChannelProxyConfig,
    all_repos: bool = False,
) -> None:
    """Start the stdio MCP proxy. Returns when the stdio client closes stdin."""
    import anyio
    from mcp import types
    from mcp.server import Server
    from mcp.server.stdio import stdio_server

    base_url = os.environ.get(config.base_url_env, config.default_base_url)
    # filter_client: the cw client name to filter events by (None = relay all)
    filter_client = client_id or os.environ.get(config.client_id_env)
    # cursor_id: the SSE subscription identity for replay cursor tracking
    cursor_id = filter_client or socket.gethostname()
    sse_url = f"{base_url}{config.sse_path}?client_id={urllib.parse.quote(cursor_id)}"
    repo, block_all = _resolve_effective_repo(
        filter_client, config, all_repos=all_repos
    )

    mcp_server: Server = Server(
        config.server_name,
        instructions=_build_instructions(
            config, filter_client, repo=repo, block_all=block_all
        ),
    )
    init_options = mcp_server.create_initialization_options(
        experimental_capabilities={"claude/channel": {}},
    )

    async def _main() -> None:
        # Link notices wait for the client's handshake to finish (#3975).
        client_ready = anyio.Event()

        async def _on_initialized(_ctx: Any, _params: Any) -> None:
            client_ready.set()

        mcp_server.add_notification_handler(
            "notifications/initialized", types.NotificationParams, _on_initialized
        )
        async with (
            stdio_server() as (stdio_read, stdio_write),
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(
                functools.partial(
                    _supervise_upstream,
                    base_url=base_url,
                    sse_url=sse_url,
                    config=config,
                    client_id=filter_client,
                    repo=repo,
                    block_all=block_all,
                    stdio_write=stdio_write,
                    client_ready=client_ready,
                )
            )
            # The server returns on stdin EOF (#3970); the group then ends.
            await serve_handshake_only(
                mcp_server, stdio_read, stdio_write, init_options
            )
            tg.cancel_scope.cancel()

    anyio.run(_main)
