"""Shared SSE session body and guarded writes for the channel event servers.

Isolated from :mod:`cw._util` because that module must stay ``anyio``-free so
:mod:`cw.cli` and :mod:`cw.reconcile` load at base install (``anyio`` is only
available with the ``[mcp]`` extra). Its consumers are the SSE event servers
(:func:`serve_sse_session`, which runs the drain loop and the MCP session for
the queue, pr and operator routes) and the channel proxy's stdio writes
(:mod:`cw._events_channel_base`), which already require the extra.

The session ends when the MCP session ends (the peer departed or the server is
exiting), and that end cancels the drain. Ending the session by cancellation
is what lets uvicorn's graceful shutdown finish (#4030).
"""

from __future__ import annotations

import logging
import queue
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

_DRAIN_POLL_SECONDS = 0.05


async def _send_or_close(write_stream: Any, session_msg: Any) -> bool:
    """Send *session_msg* on *write_stream*, tolerating a gone peer.

    Returns ``True`` on success, ``False`` when the peer stream has already
    closed (``ClosedResourceError``/``BrokenResourceError``) — signalling the
    caller to stop draining rather than crash on an idle-disconnect race.
    """
    import anyio

    try:
        await write_stream.send(session_msg)
    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
        return False
    return True


async def _drain_to_peer(
    q: queue.SimpleQueue[dict[str, Any]], write_stream: Any, server_name: str
) -> None:
    """Forward queued bus events to *write_stream* until the peer is gone.

    Polls the queue (``get_nowait``) and sleeps while it is empty. Returns when a
    send fails because the peer stream closed. Session end cancels this loop
    from the outside, so it never has to observe the exit itself.
    """
    import anyio

    from cw._events_channel_base import build_server_notification

    while True:
        try:
            notification = q.get_nowait()
        except queue.Empty:
            await anyio.sleep(_DRAIN_POLL_SECONDS)
            continue
        session_msg = build_server_notification(server_name, notification)
        if not await _send_or_close(write_stream, session_msg):
            logger.debug("drain: peer stream closed, exiting")
            return


async def serve_sse_session(
    sse: Any,
    scope: Any,
    receive: Any,
    send: Any,
    *,
    mcp_server: Any,
    server_name: str,
    open_queue: Callable[[], queue.SimpleQueue[dict[str, Any]]],
    close_queue: Callable[[queue.SimpleQueue[dict[str, Any]]], None],
) -> None:
    """Run one SSE client session for a channel route (#4030).

    Opens the SSE stream, subscribes via *open_queue* (called after the stream
    is open, so a route can read its query first), runs the MCP session and the
    drain side by side, and cancels the drain when the MCP session returns.
    *close_queue* always runs, so the subscriber is released even if the session
    raises.
    """
    import anyio

    async with sse.connect_sse(scope, receive, send) as streams:
        read_stream, write_stream = streams
        q = open_queue()
        try:
            async with anyio.create_task_group() as tg:

                async def _run_session() -> None:
                    await mcp_server.run(
                        read_stream,
                        write_stream,
                        mcp_server.create_initialization_options(),
                    )
                    # Peer gone or server exiting: stop draining.
                    tg.cancel_scope.cancel()

                tg.start_soon(_run_session)
                tg.start_soon(_drain_to_peer, q, write_stream, server_name)
        finally:
            close_queue(q)
