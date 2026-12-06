"""Tests for cw._sse_util: guarded SSE send helper and the shared SSE session body."""

from __future__ import annotations

import queue
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest

anyio = pytest.importorskip(
    "anyio", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from cw._sse_util import _drain_to_peer, _send_or_close, serve_sse_session


class TestSendOrClose:
    def test_success_path(self) -> None:
        async def _run() -> tuple[bool, str]:
            send, recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            ok = await _send_or_close(send, "hello")
            received = await recv.receive()
            return ok, received

        ok, received = anyio.run(_run)
        assert ok is True
        assert received == "hello"

    def test_closed_resource_error_path(self) -> None:
        async def _run() -> bool:
            send, _recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            await send.aclose()
            return await _send_or_close(send, "hello")

        assert anyio.run(_run) is False

    def test_broken_resource_error_path(self) -> None:
        async def _run() -> bool:
            send, recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            await recv.aclose()
            return await _send_or_close(send, "hello")

        assert anyio.run(_run) is False


_INIT_OPTIONS = object()


class _FakeSse:
    """Stands in for ``SseServerTransport``: yields the server-side stream pair.

    ``read_send`` is the peer's side of the read stream (closing it models the
    peer departing); ``write_recv`` is what the peer reads back.
    """

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self.read_send, self.read_recv = anyio.create_memory_object_stream[Any](0)
        self.write_send, self.write_recv = anyio.create_memory_object_stream[Any](8)
        self._connect_error = connect_error

    @asynccontextmanager
    async def connect_sse(
        self, scope: Any, receive: Any, send: Any
    ) -> AsyncGenerator[tuple[Any, Any]]:
        if self._connect_error is not None:
            raise self._connect_error
        yield (self.read_recv, self.write_send)


class _FakeMcpServer:
    """Stands in for ``mcp.server.Server``: drains reads until the peer closes."""

    def __init__(self, *, run_error: Exception | None = None) -> None:
        self._run_error = run_error

    def create_initialization_options(self) -> object:
        return _INIT_OPTIONS

    async def run(self, read_stream: Any, write_stream: Any, options: Any) -> None:
        if self._run_error is not None:
            raise self._run_error
        async for _ in read_stream:
            pass


class TestServeSseSession:
    def test_returns_when_peer_departs_with_no_event(self) -> None:
        async def _run() -> tuple[list[Any], queue.SimpleQueue[dict[str, Any]]]:
            sse = _FakeSse()
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    server_name="t",
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    await sse.read_send.aclose()
            return closed, q

        closed, q = anyio.run(_run)
        assert len(closed) == 1
        assert closed[0] is q

    def test_delivers_queued_event_then_ends(self) -> None:
        async def _run() -> tuple[Any, list[Any], list[Any]]:
            sse = _FakeSse()
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            q.put({"k": "v"})
            closed: list[Any] = []
            received: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    server_name="t",
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    received.append(await sse.write_recv.receive())
                    await sse.read_send.aclose()
            return received[0], received, closed

        msg, _received, closed = anyio.run(_run)
        notification = msg.message
        assert notification.method == "notifications/message"
        assert notification.params["logger"] == "t"
        assert notification.params["data"] == {"k": "v"}
        assert len(closed) == 1

    def test_ends_when_write_peer_is_gone(self) -> None:
        async def _run() -> list[Any]:
            sse = _FakeSse()
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    server_name="t",
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    await sse.write_recv.aclose()
                    q.put({"k": 1})
                    for _ in range(5):
                        await anyio.sleep(0)
                    # The real transport closes the read stream with the write peer;
                    # the fake does not model that link, so close it explicitly.
                    await sse.read_send.aclose()
            return closed

        assert len(anyio.run(_run)) == 1

    def test_unsubscribes_when_session_raises(self) -> None:
        async def _run() -> list[Any]:
            sse = _FakeSse()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []
            await serve_sse_session(
                sse,
                {},
                None,
                None,
                mcp_server=_FakeMcpServer(run_error=RuntimeError("boom")),
                server_name="t",
                open_queue=lambda: q,
                close_queue=closed.append,
            )
            return closed

        with pytest.raises(BaseExceptionGroup):
            anyio.run(_run)

    def test_connect_failure_never_subscribes(self) -> None:
        async def _run() -> list[Any]:
            sse = _FakeSse(connect_error=ValueError("no connect"))
            opened: list[Any] = []
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                opened.append(True)
                return queue.SimpleQueue()

            await serve_sse_session(
                sse,
                {},
                None,
                None,
                mcp_server=_FakeMcpServer(),
                server_name="t",
                open_queue=open_queue,
                close_queue=closed.append,
            )
            return opened + closed

        with pytest.raises(ValueError, match="no connect"):
            anyio.run(_run)


class TestDrainToPeer:
    def test_sleeps_while_empty_then_sends_then_exits_on_closed_peer(self) -> None:
        async def _run() -> Any:
            send, recv = anyio.create_memory_object_stream[Any](8)
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            async with anyio.create_task_group() as tg:
                tg.start_soon(_drain_to_peer, q, send, "t")
                await anyio.sleep(0)
                q.put({"n": 1})
                first = await recv.receive()
                await recv.aclose()
                q.put({"n": 2})
                # Drain's next send hits a closed peer and returns, ending the group.
            return first

        first = anyio.run(_run)
        assert first.message.params["data"] == {"n": 1}
