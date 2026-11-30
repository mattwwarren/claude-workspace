"""Tests for _events_channel_base: shared MCP channel-proxy primitives.

Covers only what is genuinely new/shared and not already exercised end-to-end
by tests/test_cw_{queue,pr,operator}_events_channel.py: the generic
ChannelProxyConfig carrier, extract_payload/build_outbound_notification
parameterized on an arbitrary notification_type, relay_upstream's two
injectable hooks (filter_by_client, always_relay), and run_proxy's R1
(no `instructions=` kwarg) contract plus generic env-var/URL construction.
"""

from __future__ import annotations

import dataclasses
import json
import socket
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCNotification, JSONRPCResponse

from cw._events_channel_base import (
    ChannelProxyConfig,
    _resolve_effective_repo,
    build_outbound_notification,
    build_server_notification,
    extract_payload,
    relay_upstream,
    run_proxy,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_channel_session_message(
    notification_type: str,
    message_dict: dict[str, Any],
    *,
    logger: str = "cw-events-channel-base",
    title: str = "test-notification",
) -> SessionMessage:
    """Build a server-shaped SessionMessage for the generic base functions.

    Deliberately not a shared conftest fixture -- see the plan's Test-helper
    inventory: this signature (bare notification_type + pre-built dict) has
    no per-module field contract, unlike the three existing per-module
    private builders which hardcode their own module's field names.
    """
    data = {
        "notification_type": notification_type,
        "message": json.dumps(message_dict),
        "title": title,
    }
    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info", "logger": logger, "data": data},
        )
    )


def _noop_build_meta(_data: dict[str, Any]) -> dict[str, str]:
    return {}


def _make_test_config(**overrides: Any) -> ChannelProxyConfig:
    base: dict[str, Any] = {
        "server_name": "events-base-test-server",
        "default_base_url": "http://127.0.0.1:9099",
        "base_url_env": "_EVENTS_BASE_TEST_BASE_URL",
        "client_id_env": "_EVENTS_BASE_TEST_CLIENT_ID",
        "sse_path": "/sse/events-base-test/",
        "notification_type": "events-base-test-event",
        "build_meta": _noop_build_meta,
    }
    base.update(overrides)
    return ChannelProxyConfig(**base)


# ---------------------------------------------------------------------------
# TestChannelProxyConfig
# ---------------------------------------------------------------------------


class TestChannelProxyConfig:
    def test_defaults(self) -> None:
        config = _make_test_config()
        assert config.filter_by_client is True
        assert config.always_relay is None
        assert config.instructions == ""
        assert config.filter_by_repo is False
        assert config.resolve_repo is None

    def test_frozen(self) -> None:
        config = _make_test_config()
        with pytest.raises(dataclasses.FrozenInstanceError):
            config.server_name = "changed"  # type: ignore[misc]

    def test_filter_by_repo_true_without_resolve_repo_raises(self) -> None:
        with pytest.raises(ValueError, match="filter_by_repo"):
            _make_test_config(filter_by_repo=True, resolve_repo=None)

    def test_resolve_repo_set_without_filter_by_repo_raises(self) -> None:
        with pytest.raises(ValueError, match="filter_by_repo"):
            _make_test_config(filter_by_repo=False, resolve_repo=lambda c: c)


# ---------------------------------------------------------------------------
# TestExtractPayload
# ---------------------------------------------------------------------------


class TestExtractPayload:
    NOTIFICATION_TYPE = "arbitrary-test-event"

    def test_valid_match(self) -> None:
        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"foo": "bar"})
        result = extract_payload(msg, self.NOTIFICATION_TYPE)
        assert result == {"foo": "bar"}

    def test_non_notification_root(self) -> None:
        response = JSONRPCResponse(jsonrpc="2.0", id=1, result={})
        msg = SessionMessage(message=response)
        assert extract_payload(msg, self.NOTIFICATION_TYPE) is None

    def test_notification_type_mismatch(self) -> None:
        msg = _make_channel_session_message("some-other-type", {"foo": "bar"})
        assert extract_payload(msg, self.NOTIFICATION_TYPE) is None

    def test_missing_data_key(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info"},
        )
        msg = SessionMessage(message=notif)
        assert extract_payload(msg, self.NOTIFICATION_TYPE) is None

    def test_malformed_json_in_message(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={
                "level": "info",
                "logger": "cw-events-channel-base",
                "data": {
                    "notification_type": self.NOTIFICATION_TYPE,
                    "message": "not-json",
                },
            },
        )
        msg = SessionMessage(message=notif)
        assert extract_payload(msg, self.NOTIFICATION_TYPE) is None

    def test_missing_message_key(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={
                "level": "info",
                "data": {"notification_type": self.NOTIFICATION_TYPE},
            },
        )
        msg = SessionMessage(message=notif)
        assert extract_payload(msg, self.NOTIFICATION_TYPE) is None


# ---------------------------------------------------------------------------
# TestBuildOutboundNotification
# ---------------------------------------------------------------------------


class TestBuildOutboundNotification:
    def _data(self) -> dict[str, Any]:
        return {"foo": "bar", "n": 1}

    def _build_meta(self, _data: dict[str, Any]) -> dict[str, str]:
        return {"meta_key": "meta_value"}

    def test_returns_session_message(self) -> None:
        result = build_outbound_notification(self._data(), self._build_meta)
        assert isinstance(result, SessionMessage)

    def test_root_is_json_rpc_notification(self) -> None:
        result = build_outbound_notification(self._data(), self._build_meta)
        assert isinstance(result.message, JSONRPCNotification)

    def test_method_is_notifications_claude_channel(self) -> None:
        result = build_outbound_notification(self._data(), self._build_meta)
        assert result.message.method == "notifications/claude/channel"

    def test_content_and_meta_from_build_meta_callback(self) -> None:
        data = self._data()
        result = build_outbound_notification(data, self._build_meta)
        params = result.message.params or {}
        assert json.loads(params["content"]) == data
        assert params["meta"] == {"meta_key": "meta_value"}


# ---------------------------------------------------------------------------
# TestBuildServerNotification
# ---------------------------------------------------------------------------


class TestBuildServerNotification:
    """Covers the construction the three server ``_drain`` closures share.

    The drains themselves are ``pragma: no cover``; this is the executed
    assertion that the mcp ``SessionMessage``/``JSONRPCNotification`` shape
    still fits (the 1.x -> 2.x change raised ``TypeError`` here in production).
    """

    def _notification(self) -> dict[str, Any]:
        return {"notification_type": "cw-pr-event", "message": "{}", "title": "t"}

    def test_returns_session_message_wrapping_notification(self) -> None:
        result = build_server_notification("cw-pr-events", self._notification())
        assert isinstance(result, SessionMessage)
        assert isinstance(result.message, JSONRPCNotification)

    def test_method_and_params(self) -> None:
        data = self._notification()
        result = build_server_notification("cw-queue-events", data)
        assert result.message.method == "notifications/message"
        params = result.message.params or {}
        assert params["level"] == "info"
        assert params["logger"] == "cw-queue-events"
        assert params["data"] == data

    def test_round_trips_through_extract_payload(self) -> None:
        payload = {"client": "c", "ticket_id": "1"}
        data = {"notification_type": "cw-op", "message": json.dumps(payload)}
        result = build_server_notification("cw-operator", data)
        assert extract_payload(result, "cw-op") == payload

    def test_level_param_defaults_to_info(self) -> None:
        result = build_server_notification("cw-pr-events", self._notification())
        params = result.message.params or {}
        assert params["level"] == "info"

    def test_level_error_threaded_through(self) -> None:
        result = build_server_notification(
            "cw-pr-events", self._notification(), level="error"
        )
        params = result.message.params or {}
        assert params["level"] == "error"


# ---------------------------------------------------------------------------
# TestRelayUpstream
# ---------------------------------------------------------------------------


class TestRelayUpstream:
    NOTIFICATION_TYPE = "relay-test-event"

    async def _drain_raw(
        self,
        config: ChannelProxyConfig,
        messages: list[Any],
        client_id: str | None,
        *,
        repo: str | None = None,
        block_all: bool = False,
    ) -> list[Any]:
        import anyio

        send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=10)
        send_out, recv_out = anyio.create_memory_object_stream[Any](max_buffer_size=10)
        for m in messages:
            await send_in.send(m)
        await send_in.aclose()

        await relay_upstream(
            recv_in, send_out, client_id, config=config, repo=repo, block_all=block_all
        )
        await send_out.aclose()

        return [item async for item in recv_out]

    async def _drain(
        self,
        config: ChannelProxyConfig,
        messages: list[Any],
        client_id: str | None,
        *,
        repo: str | None = None,
        block_all: bool = False,
    ) -> int:
        sent = await self._drain_raw(
            config, messages, client_id, repo=repo, block_all=block_all
        )
        return len(sent)

    def test_filter_by_client_matching_relayed(self) -> None:
        import anyio

        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "acme"})
        config = _make_test_config(
            notification_type=self.NOTIFICATION_TYPE, filter_by_client=True
        )

        async def _run() -> int:
            return await self._drain(config, [msg], "acme")

        assert anyio.run(_run) == 1

    def test_filter_by_client_non_matching_suppressed(self) -> None:
        import anyio

        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "acme"})
        config = _make_test_config(
            notification_type=self.NOTIFICATION_TYPE, filter_by_client=True
        )

        async def _run() -> int:
            return await self._drain(config, [msg], "other-client")

        assert anyio.run(_run) == 0

    def test_filter_by_client_no_client_id_relays_all(self) -> None:
        import anyio

        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "acme"})
        config = _make_test_config(
            notification_type=self.NOTIFICATION_TYPE, filter_by_client=True
        )

        async def _run() -> int:
            return await self._drain(config, [msg], None)

        assert anyio.run(_run) == 1

    def test_filter_by_client_false_relays_regardless_of_client_id(self) -> None:
        """Regression guard for pr's "always relay" behavior once driven

        through the shared code path (filter_by_client=False) instead of
        pr's own bespoke _relay_upstream.
        """
        import anyio

        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "acme"})
        config = _make_test_config(
            notification_type=self.NOTIFICATION_TYPE, filter_by_client=False
        )

        async def _run() -> int:
            return await self._drain(config, [msg], "does-not-match")

        assert anyio.run(_run) == 1

    def test_always_relay_bypasses_filter_before_client_check(self) -> None:
        """Proves the bypass-before-filter ordering is preserved in the

        shared implementation -- mirrors operator's
        test_pr_registered_always_relayed_even_with_client_id.
        """
        import anyio

        msg = _make_channel_session_message(
            self.NOTIFICATION_TYPE, {"client": "acme", "special": True}
        )
        config = _make_test_config(
            notification_type=self.NOTIFICATION_TYPE,
            filter_by_client=True,
            always_relay=lambda payload: payload.get("special") is True,
        )

        async def _run() -> int:
            return await self._drain(config, [msg], "does-not-match")

        assert anyio.run(_run) == 1

    def test_exception_skipped(self) -> None:
        import anyio

        exc = Exception("sse error")
        config = _make_test_config(notification_type=self.NOTIFICATION_TYPE)

        async def _run() -> int:
            return await self._drain(config, [exc], None)

        assert anyio.run(_run) == 0

    def test_non_matching_notification_type_skipped(self) -> None:
        import anyio

        msg = _make_channel_session_message("some-other-type", {"client": "acme"})
        config = _make_test_config(notification_type=self.NOTIFICATION_TYPE)

        async def _run() -> int:
            return await self._drain(config, [msg], None)

        assert anyio.run(_run) == 0

    def _repo_config(self, **overrides: Any) -> ChannelProxyConfig:
        kwargs: dict[str, Any] = {
            "notification_type": self.NOTIFICATION_TYPE,
            "filter_by_client": False,
            "filter_by_repo": True,
            # relay_upstream's per-event repo filter never reads resolve_repo
            # (that's _resolve_effective_repo's concern) -- this dummy only
            # satisfies ChannelProxyConfig.__post_init__'s pairing invariant.
            "resolve_repo": lambda _c: "acme/widgets",
        }
        kwargs.update(overrides)
        return _make_test_config(**kwargs)

    def _repo_msg(self, repo: str) -> SessionMessage:
        return _make_channel_session_message(self.NOTIFICATION_TYPE, {"repo": repo})

    def test_filter_by_repo_matching_relayed(self) -> None:
        import anyio

        config = self._repo_config()

        async def _run() -> int:
            return await self._drain(
                config, [self._repo_msg("acme/widgets")], None, repo="acme/widgets"
            )

        assert anyio.run(_run) == 1

    def test_filter_by_repo_non_matching_suppressed(self) -> None:
        import anyio

        config = self._repo_config()

        async def _run() -> int:
            return await self._drain(
                config, [self._repo_msg("acme/widgets")], None, repo="acme/other"
            )

        assert anyio.run(_run) == 0

    def test_filter_by_repo_no_repo_relays_all(self) -> None:
        """No repo requested is pass-through, NOT the fail-closed case.

        Contrast with the block_all tests below: repo=None means "no
        filtering was requested", block_all=True means "filtering was
        requested and resolution failed".
        """
        import anyio

        config = self._repo_config()

        async def _run() -> int:
            return await self._drain(
                config, [self._repo_msg("acme/widgets")], None, repo=None
            )

        assert anyio.run(_run) == 1

    def test_filter_by_repo_false_relays_regardless_of_repo(self) -> None:
        import anyio

        config = self._repo_config(filter_by_repo=False, resolve_repo=None)

        async def _run() -> int:
            return await self._drain(
                config, [self._repo_msg("acme/widgets")], None, repo="acme/other"
            )

        assert anyio.run(_run) == 1

    def test_filter_by_repo_case_insensitive(self) -> None:
        import anyio

        config = self._repo_config()

        async def _run() -> int:
            return await self._drain(
                config, [self._repo_msg("Acme/Widgets")], None, repo="acme/widgets"
            )

        assert anyio.run(_run) == 1

    def test_block_all_true_drops_all_events_and_sends_one_error_notification(
        self,
    ) -> None:
        import anyio

        config = self._repo_config()
        messages = [self._repo_msg("acme/widgets"), self._repo_msg("acme/other")]

        async def _run() -> list[Any]:
            return await self._drain_raw(config, messages, "acme", block_all=True)

        items = anyio.run(_run)
        assert len(items) == 1
        assert items[0].message.method == "notifications/message"
        params = items[0].message.params or {}
        assert params["level"] == "error"
        assert params["data"]["client"] == "acme"
        assert params["data"]["event"] == "repo_resolution_failed"

    def test_block_all_true_with_zero_upstream_events_still_sends_notification(
        self,
    ) -> None:
        import anyio

        config = self._repo_config()

        async def _run() -> list[Any]:
            return await self._drain_raw(config, [], "acme", block_all=True)

        items = anyio.run(_run)
        assert len(items) == 1
        params = items[0].message.params or {}
        assert params["level"] == "error"
        assert params["data"]["event"] == "repo_resolution_failed"

    def test_block_all_false_default_sends_no_extra_notification(self) -> None:
        import anyio

        config = self._repo_config()

        async def _run() -> list[Any]:
            return await self._drain_raw(
                config, [self._repo_msg("acme/widgets")], "acme", repo="acme/widgets"
            )

        items = anyio.run(_run)
        assert len(items) == 1
        assert items[0].message.method == "notifications/claude/channel"


# ---------------------------------------------------------------------------
# TestResolveEffectiveRepo
# ---------------------------------------------------------------------------


class TestResolveEffectiveRepo:
    """Pure unit tests for the (repo, block_all) resolution helper."""

    def _spy_config(self, result: str | None) -> tuple[ChannelProxyConfig, list[str]]:
        calls: list[str] = []

        def _resolve(client: str) -> str | None:
            calls.append(client)
            return result

        return _make_test_config(filter_by_repo=True, resolve_repo=_resolve), calls

    def test_all_repos_skips_resolution(self) -> None:
        config, calls = self._spy_config("acme/widgets")
        assert _resolve_effective_repo("acme", config, all_repos=True) == (None, False)
        assert calls == []

    def test_no_resolve_repo_configured(self) -> None:
        config = _make_test_config()
        assert _resolve_effective_repo("acme", config, all_repos=False) == (None, False)

    def test_no_client_id_skips_resolution(self) -> None:
        config, calls = self._spy_config("acme/widgets")
        assert _resolve_effective_repo(None, config, all_repos=False) == (None, False)
        assert calls == []

    def test_resolved_repo_returned(self) -> None:
        config, calls = self._spy_config("acme/widgets")
        assert _resolve_effective_repo("acme", config, all_repos=False) == (
            "acme/widgets",
            False,
        )
        assert calls == ["acme"]

    def test_resolution_failure_blocks_all(self) -> None:
        """Fail closed: resolution attempted and failed forwards nothing."""
        config, calls = self._spy_config(None)
        assert _resolve_effective_repo("acme", config, all_repos=False) == (None, True)
        assert calls == ["acme"]

    def test_resolve_repo_empty_string_blocks_all(self) -> None:
        """Fail closed even when resolve_repo returns '' instead of None.

        '' is falsy but not None -- a resolve_repo implementation that
        returns it on failure must not be treated as a legitimate resolved
        repo (which would then relay unfiltered, since relay_upstream's
        per-event filter short-circuits on a falsy repo value).
        """
        config, calls = self._spy_config("")
        assert _resolve_effective_repo("acme", config, all_repos=False) == (None, True)
        assert calls == ["acme"]

    def test_resolve_repo_raising_blocks_all(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Fail closed even when resolve_repo raises instead of returning None."""

        def _raise(_client: str) -> str | None:
            msg = "boom"
            raise RuntimeError(msg)

        config = _make_test_config(filter_by_repo=True, resolve_repo=_raise)
        with caplog.at_level("ERROR"):
            assert _resolve_effective_repo("acme", config, all_repos=False) == (
                None,
                True,
            )
        assert "acme" in caplog.text
        assert caplog.records[-1].exc_info is not None
        assert "boom" in caplog.text


# ---------------------------------------------------------------------------
# TestRunProxy
# ---------------------------------------------------------------------------


class TestRunProxy:
    def test_server_constructed_without_instructions_kwarg(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct regression test for R1: Server(config.server_name) stays a

        single positional arg -- ChannelProxyConfig.instructions is stored
        but never read by run_proxy. Fails loudly if a future change wires
        config.instructions through.
        """
        import mcp.server as _server_mod

        calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

        class _StopEarly(Exception):  # noqa: N818
            pass

        class _FakeServer:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                calls.append((args, kwargs))
                raise _StopEarly

        monkeypatch.setattr(_server_mod, "Server", _FakeServer)
        config = _make_test_config(instructions="some unused instructions")

        with pytest.raises(_StopEarly):
            run_proxy(config=config)

        assert calls == [((config.server_name,), {})]


# ---------------------------------------------------------------------------
# TestRunProxyEnvVars
# ---------------------------------------------------------------------------


class TestRunProxyEnvVars:
    def _invoke_proxy_capture_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config: ChannelProxyConfig,
        client_id: str | None = None,
        *,
        all_repos: bool = False,
    ) -> str:
        """Invoke run_proxy, capturing the SSE URL via sse_client patch."""
        import contextlib
        from contextlib import asynccontextmanager

        import mcp.client.sse as _sse_mod

        captured: list[str] = []

        class _StopEarly(Exception):  # noqa: N818
            pass

        @asynccontextmanager
        async def _fake_sse_client(url: str, **_kw: Any) -> Any:
            captured.append(url)
            raise _StopEarly
            yield

        monkeypatch.setattr(_sse_mod, "sse_client", _fake_sse_client)

        with contextlib.suppress(_StopEarly, RuntimeError):
            run_proxy(client_id=client_id, config=config, all_repos=all_repos)

        return captured[0] if captured else ""

    def test_default_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = _make_test_config()
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.delenv(config.client_id_env, raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch, config)
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme + "://" + parsed.netloc == config.default_base_url
        assert parsed.path == config.sse_path

    def test_custom_base_url_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = _make_test_config()
        monkeypatch.setenv(config.base_url_env, "http://example.com:9999")
        monkeypatch.delenv(config.client_id_env, raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch, config)
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "example.com:9999"
        assert parsed.path == config.sse_path

    def test_custom_client_id_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = _make_test_config()
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.setenv(config.client_id_env, "my-custom-id")
        url = self._invoke_proxy_capture_url(monkeypatch, config)
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == ["my-custom-id"]

    def test_client_id_param_overrides_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_test_config()
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.setenv(config.client_id_env, "env-id")
        url = self._invoke_proxy_capture_url(
            monkeypatch, config, client_id="explicit-id"
        )
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == ["explicit-id"]

    def test_default_client_id_is_hostname(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_test_config()
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.delenv(config.client_id_env, raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch, config)
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == [socket.gethostname()]

    def test_resolve_repo_called_once_with_client_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def _resolve(client: str) -> str | None:
            calls.append(client)
            return "acme/widgets"

        config = _make_test_config(filter_by_repo=True, resolve_repo=_resolve)
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.delenv(config.client_id_env, raising=False)
        self._invoke_proxy_capture_url(monkeypatch, config, client_id="acme")
        assert calls == ["acme"]

    def test_all_repos_suppresses_resolve_repo_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def _resolve(client: str) -> str | None:
            calls.append(client)
            return "acme/widgets"

        config = _make_test_config(filter_by_repo=True, resolve_repo=_resolve)
        monkeypatch.delenv(config.base_url_env, raising=False)
        monkeypatch.delenv(config.client_id_env, raising=False)
        self._invoke_proxy_capture_url(
            monkeypatch, config, client_id="acme", all_repos=True
        )
        assert calls == []


WIRE_CONTRACT_DOC = (
    Path(__file__).resolve().parent.parent / "docs" / "event-channel-wire-contract.md"
)
_WIRE_BLOCK_OPEN = "```json wire-example"


def _redacted_wire_example(item: dict[str, Any]) -> dict[str, Any]:
    """Real JSON-RPC wire dump of one live item, with values (not shape) redacted."""
    from cw._events_channel_base import build_server_notification

    msg = build_server_notification("cw-pr-events", item)
    dumped: dict[str, Any] = msg.message.model_dump(mode="json", exclude_none=True)
    dumped["params"]["data"]["message"] = "<redacted JSON string>"
    dumped["params"]["data"]["title"] = "<redacted>"
    return dumped


class TestDurableOffsetOnTheWire:
    @pytest.fixture
    def bus(self) -> Any:
        from cw.event_bus import EventBus

        return EventBus(
            events_file="wire-test-events.jsonl",
            cursors_file="wire-test-cursors.json",
            log_label="wire-test",
        )

    def test_offset_survives_build_server_notification(self, bus: Any) -> None:
        from cw._events_channel_base import build_server_notification

        q = bus.subscribe()
        bus.broadcast({"notification_type": "pr", "message": "{}", "title": "t"})
        item = q.get_nowait()
        result = build_server_notification("cw-pr-events", item)
        assert result.message.params["data"]["offset"] == item["offset"]
        assert result.message.params["data"] == item

    def test_offset_ignored_by_extract_payload(self, bus: Any) -> None:
        from cw._events_channel_base import build_server_notification

        q = bus.subscribe()
        bus.broadcast({"notification_type": "pr", "message": '{"a": 1}'})
        item = q.get_nowait()
        msg = build_server_notification("cw-pr-events", item)
        assert extract_payload(msg, "pr") == {"a": 1}

    def test_wire_example_matches_observed_output(self, bus: Any) -> None:
        q = bus.subscribe()
        bus.broadcast({"notification_type": "pr", "message": '{"a": 1}', "title": "x"})
        observed = _redacted_wire_example(q.get_nowait())
        doc = WIRE_CONTRACT_DOC.read_text()
        assert _WIRE_BLOCK_OPEN in doc, "wire example block missing from contract doc"
        block = doc.split(_WIRE_BLOCK_OPEN, 1)[1].split("```", 1)[0]
        assert json.loads(block) == observed


# ---------------------------------------------------------------------------
# TestHandshakeEra
# ---------------------------------------------------------------------------

# Frames Claude Code 2.1.332 wrote to a proxy's stdin, captured verbatim: the
# server/discover probe, then the initialize fallback it sends once the probe
# is refused.
_CLIENT_FRAMES = (
    Path(__file__).parent / "fixtures" / "claude_code_2.1.332_mcp_handshake.jsonl"
)


class TestHandshakeEra:
    def test_probe_refused_then_channel_declared_and_pushed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_proxy against a real client's opening frames (#3968).

        Claude Code drops channel notifications on a modern-era connection, so
        the proxy must refuse server/discover, declare claude/channel in the
        initialize result, and still relay upstream events.
        """
        from contextlib import asynccontextmanager

        import anyio
        import mcp.client.sse as sse_mod
        import mcp.server.stdio as stdio_mod
        from mcp import types

        discover, initialize, initialized = (
            SessionMessage(message=types.jsonrpc_message_adapter.validate_json(line))
            for line in _CLIENT_FRAMES.read_text(encoding="utf-8").splitlines()
        )
        config = _make_test_config()
        event = {"event": "probe.event", "client": "acme"}
        replies: list[Any] = []

        async def _drive(to_proxy: Any, from_proxy: Any, upstream: Any) -> None:
            with anyio.fail_after(10):
                async with to_proxy:
                    await to_proxy.send(discover)
                    replies.append((await from_proxy.receive()).message)
                    await to_proxy.send(initialize)
                    replies.append((await from_proxy.receive()).message)
                    await to_proxy.send(initialized)
                    async with upstream:
                        await upstream.send(
                            _make_channel_session_message(
                                config.notification_type, event
                            )
                        )
                    replies.append((await from_proxy.receive()).message)

        upstream_send, upstream_read = anyio.create_memory_object_stream[Any](1)

        @asynccontextmanager
        async def _fake_sse_client(_url: str, **_kw: Any) -> Any:
            yield upstream_read, None

        @asynccontextmanager
        async def _fake_stdio_server() -> Any:
            to_proxy, proxy_read = anyio.create_memory_object_stream[Any](1)
            proxy_write, from_proxy = anyio.create_memory_object_stream[Any](1)
            async with anyio.create_task_group() as tg:
                tg.start_soon(_drive, to_proxy, from_proxy, upstream_send)
                yield proxy_read, proxy_write

        monkeypatch.setattr(sse_mod, "sse_client", _fake_sse_client)
        monkeypatch.setattr(stdio_mod, "stdio_server", _fake_stdio_server)
        monkeypatch.delenv(config.client_id_env, raising=False)

        run_proxy(config=config)

        refusal, handshake, pushed = replies
        assert refusal.id == "server-discover-probe-1"
        assert refusal.error.code == types.METHOD_NOT_FOUND
        assert handshake.result["capabilities"]["experimental"] == {
            "claude/channel": {}
        }
        assert pushed.method == "notifications/claude/channel"
        assert json.loads(pushed.params["content"]) == event

    def test_stdin_eof_ends_the_server_and_closes_the_write_stream(self) -> None:
        """serve_handshake_only returns and closes the write stream on EOF (#3968).

        This covers the server task only. The proxy as a whole does not exit on
        stdin EOF, because relay_upstream keeps running: see #3970.
        """
        import anyio
        from mcp.server import Server

        from cw._events_channel_base import serve_handshake_only

        async def _run() -> None:
            server: Server = Server("eof-test")
            to_proxy, proxy_read = anyio.create_memory_object_stream[Any](1)
            proxy_write, from_proxy = anyio.create_memory_object_stream[Any](1)
            await to_proxy.aclose()
            async with from_proxy:
                with anyio.fail_after(5):
                    await serve_handshake_only(
                        server,
                        proxy_read,
                        proxy_write,
                        server.create_initialization_options(),
                    )
                    with pytest.raises(anyio.EndOfStream):
                        await from_proxy.receive()

        anyio.run(_run)
