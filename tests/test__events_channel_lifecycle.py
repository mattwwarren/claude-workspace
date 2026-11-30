"""Channel proxy lifecycle: stdin EOF, reconnect, item guard (#3970, #3975).

Each test runs ``run_proxy`` against a fake stdio client (``run_with_client``)
and a scripted or real upstream. Delays are patched or recorded so the suite
never waits on a real backoff. ``run_with_client`` bounds every run, so a proxy
that fails to exit fails the test with ``TimeoutError`` instead of hanging.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from cw import _events_channel_base as base
from cw._events_channel_base import (
    ChannelProxyConfig,
    relay_upstream,
    run_proxy,
)
from tests._shared.channel_proxy import (
    Connect,
    Fail,
    Hang,
    LocalSseServer,
    ProxyClient,
    _make_channel_session_message,
    _make_test_config,
    record_sleeps,
    run_with_client,
    scripted_sse,
)
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.platform_sensitive

_EVENT_TYPE = "events-base-test-event"
_SRC_ROOT = _REPO_ROOT / "src"
_CLIENT = "acme"


def _event(name: str, offset: int | None = None, client: str = _CLIENT) -> Any:
    return _make_channel_session_message(
        _EVENT_TYPE, {"event": name, "client": client}, offset=offset
    )


def _config(**overrides: Any) -> ChannelProxyConfig:
    return _make_test_config(**overrides)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    """Poll without sleeping, so a recorded ``anyio.sleep`` is not disturbed."""
    import anyio

    with anyio.fail_after(10):
        while not predicate():
            await anyio.lowlevel.checkpoint()


async def _read_link_pair(client: ProxyClient) -> tuple[Any, Any]:
    """The error-level log push and the channel push of one link notice."""
    log_msg = await client.next_message()
    channel_msg = await client.next_message()
    return log_msg, channel_msg


def _link_event(log_msg: Any) -> str:
    return str(log_msg.params["data"]["event"])


def _patch_delays(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", seconds)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", seconds)


# ---------------------------------------------------------------------------
# The harness itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("opens_stdio", [True, False], ids=["opened", "never-opened"])
def test_run_with_client_fails_when_proxy_exits_early(
    monkeypatch: pytest.MonkeyPatch, opens_stdio: bool
) -> None:
    import anyio
    import mcp.server.stdio as stdio_mod

    async def _main() -> None:
        if opens_stdio:
            async with stdio_mod.stdio_server():
                pass

    async def _never_finishes(_client: ProxyClient) -> None:
        await anyio.sleep_forever()

    with pytest.raises(AssertionError, match="exited before the client script"):
        run_with_client(monkeypatch, lambda: anyio.run(_main), _never_finishes)


# ---------------------------------------------------------------------------
# #3970: exit when stdin closes
# ---------------------------------------------------------------------------


def test_stdin_eof_exits_while_upstream_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](1)
    script = scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(script.urls))
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(_CLIENT, config=config),
        _client_script,
    )
    send.close()


def test_stdin_eof_during_backoff_sleep_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", 3600)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", 3600)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_stdin_eof_during_connect_attempt_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_CONNECT_TIMEOUT_SECONDS", 3600)
    script = scripted_sse(monkeypatch, [Hang()])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(script.urls))
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_relay_returns_false_when_stdio_closed() -> None:
    import anyio

    config = _config()

    async def _run() -> bool:
        up_send, up_read = anyio.create_memory_object_stream[Any](1)
        out_send, out_read = anyio.create_memory_object_stream[Any](1)
        await out_read.aclose()
        await up_send.send(_event("probe.a"))
        await up_send.aclose()
        return await relay_upstream(up_read, out_send, _CLIENT, config=config)

    assert anyio.run(_run) is False


@pytest.mark.parametrize(
    "server_up", [True, False], ids=["server-open", "server-not-up"]
)
def test_real_stdio_proxy_exits_on_stdin_eof(
    monkeypatch: pytest.MonkeyPatch, server_up: bool, tmp_path: Path
) -> None:
    """The real stdin reader thread: the process exits when stdin closes."""
    monkeypatch.delenv("CW_QUEUE_EVENTS_BASE_URL", raising=False)
    server = LocalSseServer()
    if server_up:
        server.start()
        base_url = server.base_url
    else:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        base_url = f"http://127.0.0.1:{probe.getsockname()[1]}"
        probe.close()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(_SRC_ROOT),
        "NO_PROXY": "127.0.0.1",
        "CW_QUEUE_EVENTS_BASE_URL": base_url,
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cw",
            "queue-channel",
            "proxy",
            "--client-id",
            _CLIENT,
        ],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        if server_up:
            deadline = time.monotonic() + 20
            while server.connections == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.connections >= 1, "proxy never connected to the server"
        _out, err = proc.communicate(input=b"", timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
        server.stop()
    assert proc.returncode == 0
    if server_up:
        assert b"Traceback" not in err


# ---------------------------------------------------------------------------
# #3975: reconnect with backoff
# ---------------------------------------------------------------------------


def test_upstream_goes_away_and_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real sse_client against a server that stops, misses an event, and returns."""
    server = LocalSseServer()
    server.start()
    config = _config(live_only=False)
    monkeypatch.setenv(config.base_url_env, server.base_url)
    monkeypatch.delenv(config.client_id_env, raising=False)
    _patch_delays(monkeypatch, 0)

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: server.connections >= 1)
        server.publish(
            {"event": "probe.a", "client": _CLIENT},
            notification_type=_EVENT_TYPE,
            offset=1,
        )
        first = await client.next_message()
        assert "probe.a" in first.params["content"]
        server.stop()
        loss_log, loss_channel = await _read_link_pair(client)
        assert _link_event(loss_log) == "upstream_disconnected"
        assert loss_log.params["level"] == "error"
        assert loss_channel.params["meta"]["event_type"] == "upstream_disconnected"
        server.publish(
            {"event": "probe.b", "client": _CLIENT},
            notification_type=_EVENT_TYPE,
            offset=2,
        )
        server.start()
        recover_log, recover_channel = await _read_link_pair(client)
        assert _link_event(recover_log) == "upstream_reconnected"
        assert recover_channel.params["meta"]["event_type"] == "upstream_reconnected"
        pushed = await client.next_message()
        assert "probe.b" in pushed.params["content"]
        assert "probe.a" not in pushed.params["content"]
        await client.close_stdin()

    try:
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    finally:
        server.stop()


def test_bad_item_then_good_item(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bad item is logged once and skipped; redelivery never repeats it."""
    import anyio

    def _meta(data: dict[str, Any]) -> dict[str, str]:
        if data.get("event") == "bad":
            msg = "poisoned payload"
            raise ValueError(msg)
        return {"event_type": str(data.get("event", ""))}

    config = _config(build_meta=_meta)
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    send_a, read_a = anyio.create_memory_object_stream[Any](10)
    send_b, read_b = anyio.create_memory_object_stream[Any](10)
    script = scripted_sse(monkeypatch, [Connect(read_a), Connect(read_b)])

    async def _client_script(client: ProxyClient) -> None:
        # Items flow only after the handshake: a pre-loaded item could race the
        # initialize reply (real SSE connect latency hides that ordering).
        await client.handshake()
        for item in (_event("bad", 1), _event("good", 2)):
            send_a.send_nowait(item)
        for item in (_event("bad", 1), _event("good", 2), _event("new", 3)):
            send_b.send_nowait(item)
        good = await client.next_message()
        assert "good" in good.params["content"]
        send_a.close()
        loss_log, _ = await _read_link_pair(client)
        assert _link_event(loss_log) == "upstream_disconnected"
        recover_log, _ = await _read_link_pair(client)
        assert _link_event(recover_log) == "upstream_reconnected"
        pushed = await client.next_message()
        assert "new" in pushed.params["content"]
        assert "good" not in pushed.params["content"]
        assert len(script.urls) == 2
        await client.close_stdin()

    with caplog.at_level(logging.ERROR, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    send_b.close()
    skips = [r for r in caplog.records if "skipping an upstream item" in r.getMessage()]
    assert len(skips) == 1
    assert skips[0].exc_info is not None


def test_non_dict_data_item_is_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    send, read = anyio.create_memory_object_stream[Any](10)
    junk = SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info", "logger": "x", "data": "not-a-dict"},
        )
    )
    scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(junk)
        send.send_nowait(_event("good", 2))
        pushed = await client.next_message()
        assert "good" in pushed.params["content"]
        await client.close_stdin()

    with caplog.at_level(logging.ERROR, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    send.close()
    skips = [r for r in caplog.records if "skipping an upstream item" in r.getMessage()]
    assert len(skips) == 1


def test_backoff_doubles_to_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(delays) >= 7)
        assert delays[:7] == [1, 2, 4, 8, 16, 30, 30]
        assert [_link_event(m) for m in client.drain_nowait()[:1]] == [
            "upstream_disconnected"
        ]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_short_lived_connections_keep_backing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    closed_send, closed_read = anyio.create_memory_object_stream[Any](1)
    closed_send.close()
    scripted_sse(monkeypatch, [Connect(closed_read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(delays) >= 4)
        assert delays[:4] == [1, 2, 4, 8]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_healthy_connection_resets_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_RECONNECT_HEALTHY_SECONDS", 0.0)
    delays = record_sleeps(monkeypatch)
    closed_send, closed_read = anyio.create_memory_object_stream[Any](1)
    closed_send.close()
    scripted_sse(monkeypatch, [Connect(closed_read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(delays) >= 4)
        assert delays[:4] == [1, 1, 1, 1]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_server_not_up_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    send, read = anyio.create_memory_object_stream[Any](10)
    script = scripted_sse(
        monkeypatch,
        [Fail(ConnectionError("down")), Fail(ConnectionError("down")), Connect(read)],
    )

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(_event("probe.late", 1))
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.next_message()
        assert _link_event(await client.next_message()) == "upstream_reconnected"
        await client.next_message()
        pushed = await client.next_message()
        assert "probe.late" in pushed.params["content"]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    assert delays[:2] == [1, 2]
    assert len(script.urls) == 3
    send.close()


@pytest.mark.parametrize(
    ("client_id", "expected_client"),
    [
        pytest.param(_CLIENT, _CLIENT, id="scoped"),
        pytest.param(None, None, id="unscoped"),
    ],
)
def test_notice_client_is_filter_client(
    monkeypatch: pytest.MonkeyPatch, client_id: str | None, expected_client: str | None
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        log_msg, channel_msg = await _read_link_pair(client)
        data = log_msg.params["data"]
        assert data["client"] == expected_client
        assert socket.gethostname() not in json.dumps(data)
        assert socket.gethostname() not in json.dumps(channel_msg.params)
        meta = channel_msg.params["meta"]
        if expected_client is None:
            assert "client" not in meta
        else:
            assert meta["client"] == expected_client
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(client_id, config=config),
        _client_script,
    )


def test_no_notice_before_initialized(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    script = scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        import anyio

        await client.initialize()
        await _wait_until(lambda: len(script.urls) >= 1)
        # The first failed attempt holds the loss notice until initialized: the
        # supervisor waits on client_ready, so nothing is written meanwhile.
        await anyio.sleep(0.05)
        assert client.drain_nowait() == []
        await client.initialized()
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_first_connect_success_sends_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](10)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(_event("probe.first", 1))
        first = await client.next_message()
        assert "probe.first" in first.params["content"]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    send.close()


def test_connect_timeout_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_CONNECT_TIMEOUT_SECONDS", 0.05)
    _patch_delays(monkeypatch, 0)
    import anyio

    send, read = anyio.create_memory_object_stream[Any](1)
    script = scripted_sse(monkeypatch, [Hang(), Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(script.urls) >= 2)
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    send.close()


def test_exception_group_failure_is_retried_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    group = ExceptionGroup("g", [ConnectionError("boom")])
    script = scripted_sse(
        monkeypatch, [Fail(group), Fail(group), Connect(_open_read())]
    )

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(script.urls) >= 3)
        await client.close_stdin()

    with caplog.at_level(logging.DEBUG, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ConnectionError: boom" in w for w in warnings)
    outages = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and r.exc_info is not None
    ]
    assert len(outages) == 1
    assert delays[:2] == [1, 2]


class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt/SystemExit, which pytest treats specially."""


def test_base_exception_group_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    record_sleeps(monkeypatch)
    group = BaseExceptionGroup("g", [_Interrupt()])
    script = scripted_sse(monkeypatch, [Fail(group), Hang()])

    async def _client_script(client: ProxyClient) -> None:
        import anyio

        await client.handshake()
        await anyio.sleep_forever()

    with pytest.raises(BaseExceptionGroup) as excinfo:
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    assert excinfo.group_contains(_Interrupt)
    assert len(script.urls) == 1


def _open_read() -> Any:
    import anyio

    _send, read = anyio.create_memory_object_stream[Any](1)
    return read


@pytest.mark.parametrize(
    ("live_only", "expected"),
    [
        pytest.param(True, "not replayed and may be missing", id="live-only"),
        pytest.param(False, "replays this log from your cursor", id="replaying"),
    ],
)
def test_recovery_message_states_gap_or_replay(
    monkeypatch: pytest.MonkeyPatch, live_only: bool, expected: str
) -> None:
    config = _config(live_only=live_only)
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    record_sleeps(monkeypatch)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down")), Connect(_open_read())])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _read_link_pair(client)
        recover_log, _ = await _read_link_pair(client)
        assert expected in recover_log.params["data"]["message"]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_block_all_never_connects_and_notifies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(filter_by_repo=True, resolve_repo=lambda _client: None)
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    script = scripted_sse(monkeypatch, [Hang()])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        failure = await client.next_message()
        assert failure.params["data"]["event"] == "repo_resolution_failed"
        assert client.drain_nowait() == []
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    assert script.urls == []


def test_block_all_relay_returns_false_when_stdio_closed() -> None:
    import anyio

    config = _config()

    async def _run() -> bool:
        up_send, up_read = anyio.create_memory_object_stream[Any](1)
        out_send, out_read = anyio.create_memory_object_stream[Any](1)
        await out_read.aclose()
        up_send.close()
        return await relay_upstream(
            up_read, out_send, _CLIENT, config=config, block_all=True
        )

    assert anyio.run(_run) is False


def _notification_message(params: dict[str, Any] | None) -> Any:
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0", method="notifications/message", params=params
        )
    )


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(_notification_message(None), id="no-params"),
        pytest.param(_notification_message({"data": "not-a-dict"}), id="data-not-dict"),
        pytest.param(
            _notification_message({"data": {"offset": True, "message": "{}"}}),
            id="offset-is-bool",
        ),
        pytest.param(
            _notification_message({"data": {"message": "{}"}}), id="offset-missing"
        ),
        pytest.param(
            _notification_message({"data": {"offset": 1, "message": 7}}),
            id="message-not-str",
        ),
    ],
)
def test_item_identity_is_none_for_unidentifiable_items(item: Any) -> None:
    from cw._events_channel_base import _item_identity

    assert _item_identity(item) is None


def test_item_identity_is_none_for_non_notification() -> None:
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCResponse

    from cw._events_channel_base import _item_identity

    response = SessionMessage(message=JSONRPCResponse(jsonrpc="2.0", id=1, result={}))
    assert _item_identity(response) is None
    assert _item_identity(object()) is None


def test_item_identity_keys_on_offset_and_message() -> None:
    from cw._events_channel_base import _item_identity

    first = _item_identity(_event("probe.a", 4))
    again = _item_identity(_event("probe.a", 4))
    later = _item_identity(_event("probe.a", 5))
    assert first is not None
    assert first == again
    assert first != later
