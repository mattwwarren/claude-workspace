"""Tests for cw_operator_events_channel: payload extraction, notification building."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any, cast

import pytest
from click.testing import CliRunner

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCNotification, JSONRPCResponse

from cw.cw_operator_events_channel import (
    _DEFAULT_BASE_URL,
    _NOTIFICATION_TYPE,
    _build_meta,
    _build_outbound_notification,
    _extract_payload,
    _relay_upstream,
)
from cw.models import OrchestratorEventType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_operator_session_message(
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> SessionMessage:
    """Build a server-shaped SessionMessage for testing the operator proxy."""
    extra: dict[str, Any] = payload or {}
    data = {
        "notification_type": _NOTIFICATION_TYPE,
        "message": json.dumps({"event": event_type, **extra}),
        "title": f"Operator: {event_type}",
    }
    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info", "logger": "cw-operator", "data": data},
        )
    )


# ---------------------------------------------------------------------------
# TestExtractPayload
# ---------------------------------------------------------------------------


class TestExtractPayload:
    def test_valid_cw_operator_event(self) -> None:
        msg = _make_operator_session_message(
            "task.deleted", {"ticket_id": "T-1", "client": "acme"}
        )
        result = _extract_payload(msg)
        assert result is not None
        assert result["event"] == "task.deleted"
        assert result["ticket_id"] == "T-1"
        assert result["client"] == "acme"

    def test_non_notification_root(self) -> None:
        response = JSONRPCResponse(jsonrpc="2.0", id=1, result={})
        msg = SessionMessage(message=response)
        assert _extract_payload(msg) is None

    def test_notification_type_mismatch(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={
                "level": "info",
                "logger": "cw-operator",
                "data": {
                    "notification_type": "not-an-operator-event",
                    "message": json.dumps({"event": "task.deleted"}),
                },
            },
        )
        msg = SessionMessage(message=notif)
        assert _extract_payload(msg) is None

    def test_missing_data_key(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info"},
        )
        msg = SessionMessage(message=notif)
        assert _extract_payload(msg) is None

    def test_malformed_json_in_message(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={
                "level": "info",
                "logger": "cw-operator",
                "data": {
                    "notification_type": _NOTIFICATION_TYPE,
                    "message": "not-json",
                },
            },
        )
        msg = SessionMessage(message=notif)
        assert _extract_payload(msg) is None

    def test_missing_message_key(self) -> None:
        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={
                "level": "info",
                "data": {"notification_type": _NOTIFICATION_TYPE},
            },
        )
        msg = SessionMessage(message=notif)
        assert _extract_payload(msg) is None


# ---------------------------------------------------------------------------
# TestBuildMeta
# ---------------------------------------------------------------------------


class TestBuildMeta:
    def test_basic_fields(self) -> None:
        data = {"event": "task.deleted", "correlation_id": "T-1", "client": "acme"}
        meta = _build_meta(data)
        assert meta["event_type"] == "task.deleted"
        assert meta["correlation_id"] == "T-1"
        assert meta["client"] == "acme"

    def test_empty_values_omitted(self) -> None:
        data = {"event": "session.needs_attention", "correlation_id": "", "client": ""}
        meta = _build_meta(data)
        assert "correlation_id" not in meta
        assert "client" not in meta
        assert meta["event_type"] == "session.needs_attention"

    def test_missing_optional_keys_omitted(self) -> None:
        data = {"event": "session.needs_attention"}
        meta = _build_meta(data)
        assert meta["event_type"] == "session.needs_attention"
        assert "correlation_id" not in meta
        assert "client" not in meta


# ---------------------------------------------------------------------------
# TestBuildOutboundNotification
# ---------------------------------------------------------------------------


class TestBuildOutboundNotification:
    def _data(self) -> dict[str, Any]:
        return {"event": "task.deleted", "ticket_id": "T-5", "client": "acme"}

    def test_returns_session_message(self) -> None:
        result = _build_outbound_notification(self._data())
        assert isinstance(result, SessionMessage)

    def test_root_is_json_rpc_notification(self) -> None:
        result = _build_outbound_notification(self._data())
        assert isinstance(result.message, JSONRPCNotification)

    def test_method_is_notifications_claude_channel(self) -> None:
        result = _build_outbound_notification(self._data())
        assert result.message.method == "notifications/claude/channel"

    def test_data_preserved(self) -> None:
        data = self._data()
        result = _build_outbound_notification(data)
        params = result.message.params or {}
        assert json.loads(params["content"]) == data


# ---------------------------------------------------------------------------
# TestRelayUpstream
# ---------------------------------------------------------------------------


class TestRelayUpstream:
    def test_valid_message_forwarded(self) -> None:
        import anyio

        msg = _make_operator_session_message("task.deleted", {"ticket_id": "T-10"})

        async def _run() -> SessionMessage | None:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            with send_in, recv_in, send_out, recv_out:
                await send_in.send(msg)
                await send_in.aclose()

                await _relay_upstream(recv_in, send_out)
                await send_out.aclose()

                try:
                    return cast("SessionMessage", await recv_out.receive())
                except anyio.EndOfStream:
                    return None

        result = anyio.run(_run)
        assert result is not None
        root = result.message
        assert isinstance(root, JSONRPCNotification)
        assert root.method == "notifications/claude/channel"
        params = root.params or {}
        assert json.loads(params["content"])["ticket_id"] == "T-10"

    def test_exception_skipped(self) -> None:
        import anyio

        exc = Exception("sse error")

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            with send_in, recv_in, send_out, recv_out:
                await send_in.send(exc)
                await send_in.aclose()

                await _relay_upstream(recv_in, send_out)
                await send_out.aclose()

                count = 0
                async for _ in recv_out:
                    count += 1
                return count

        count = anyio.run(_run)
        assert count == 0

    def test_non_operator_event_skipped(self) -> None:
        import anyio

        notif = JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"data": {"notification_type": "other"}},
        )
        msg = SessionMessage(message=notif)

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            with send_in, recv_in, send_out, recv_out:
                await send_in.send(msg)
                await send_in.aclose()

                await _relay_upstream(recv_in, send_out)
                await send_out.aclose()

                count = 0
                async for _ in recv_out:
                    count += 1
                return count

        count = anyio.run(_run)
        assert count == 0


# ---------------------------------------------------------------------------
# The proxy does not filter: the server filters per connection (#3979)
# ---------------------------------------------------------------------------


class TestProxyForwardsWhatTheServerSends:
    """Client filtering and the pr.registered exception moved to the server.

    Their cases are ``tests/test_subscription_matching.py``.
    """

    @pytest.mark.parametrize(
        ("event", "payload"),
        [
            pytest.param("task.deleted", {"client": "acme"}, id="other-client"),
            pytest.param(
                OrchestratorEventType.PR_REGISTERED.value,
                {"pr": 42, "repo": "owner/repo"},
                id="client-less-pr-registered",
            ),
        ],
    )
    def test_relayed_whatever_the_client_id(
        self, event: str, payload: dict[str, Any]
    ) -> None:
        import anyio

        msg = _make_operator_session_message(event, payload)

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            with send_in, recv_in, send_out, recv_out:
                await send_in.send(msg)
                await send_in.aclose()

                await _relay_upstream(recv_in, send_out, client_id="some-other-client")
                await send_out.aclose()

                return len([item async for item in recv_out])

        assert anyio.run(_run) == 1

    def test_config_does_not_filter_by_client(self) -> None:
        from cw.cw_operator_events_channel import CONFIG

        assert CONFIG.filter_by_client is False


# ---------------------------------------------------------------------------
# TestRunProxyEnvVars
# ---------------------------------------------------------------------------


class TestOperatorChannelInstructions:
    """Operator instructions name live-only and every default type (#3977)."""

    def test_instructions_name_live_only_and_every_default_type(self) -> None:
        from cw.cw_operator_events_channel import CONFIG
        from cw.models.orchestrator_config.operator_forward import (
            OperatorChannelForward,
        )

        text = CONFIG.instructions
        assert "Live only:" in text
        assert "cw dev-queue tasks{client_flag}" in text
        # A scoped connection now gets a digest filtered to its scope (#3979).
        assert "does not receive that digest" not in text
        assert "holds only the entries in your scope" in text
        for tool in ("subscribe", "status", "mark", "unmark"):
            assert tool in text
        for event_type in OperatorChannelForward().event_types:
            assert event_type.value in text
        assert "task.pending_stuck" in text
        assert "next_command" in text


class TestRunProxyEnvVars:
    def _invoke_proxy_capture_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_id: str | None = None,
    ) -> tuple[str, str]:
        """Invoke run_proxy; return the SSE URL it dials and its connection id."""
        from cw.operator_proxy import run_proxy
        from tests._shared.channel_proxy import capture_sse_url
        from tests._shared.operator_registry import FakeRegistryClient

        fake = FakeRegistryClient()
        url = capture_sse_url(
            monkeypatch,
            lambda: run_proxy(
                client_id=client_id or "acme",
                dispatch_worker=False,
                registry_client=fake.factory,
            ),
        )
        return url, fake.connection_id

    def test_default_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        url, _connection_id = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme + "://" + parsed.netloc == _DEFAULT_BASE_URL
        assert parsed.path == "/sse/operator/"

    def test_custom_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CW_OPERATOR_EVENTS_BASE_URL", "http://example.com:9999")
        monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        url, _connection_id = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "example.com:9999"
        assert parsed.path == "/sse/operator/"

    @pytest.mark.parametrize(
        ("arg_client_id", "env_client_id"),
        [
            pytest.param("explicit-id", "env-id", id="argument-beats-env"),
            pytest.param(None, "my-custom-id", id="env-var"),
            pytest.param("acme", None, id="argument"),
            pytest.param(None, None, id="nothing"),
        ],
    )
    def test_sse_url_carries_only_the_connection_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        arg_client_id: str | None,
        env_client_id: str | None,
    ) -> None:
        """No client id or hostname reaches the URL; only the connection id (#3979)."""
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        if env_client_id is None:
            monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        else:
            monkeypatch.setenv("CW_OPERATOR_EVENTS_CLIENT_ID", env_client_id)
        url, connection_id = self._invoke_proxy_capture_url(
            monkeypatch, client_id=arg_client_id
        )
        assert len(connection_id) == 32
        assert url == f"{_DEFAULT_BASE_URL}/sse/operator/?connection_id={connection_id}"
        for client in ("explicit-id", "env-id", "my-custom-id", "acme"):
            assert client not in url


# ---------------------------------------------------------------------------
# resolve_base_url (#3170): the value the proxy and orchestrator-start share
# ---------------------------------------------------------------------------


def test_resolve_base_url_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from cw.cw_operator_events_channel import BASE_URL_ENV, resolve_base_url

    monkeypatch.delenv(BASE_URL_ENV, raising=False)

    assert BASE_URL_ENV == "CW_OPERATOR_EVENTS_BASE_URL"
    assert resolve_base_url() == _DEFAULT_BASE_URL


def test_resolve_base_url_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from cw.cw_operator_events_channel import BASE_URL_ENV, resolve_base_url

    monkeypatch.setenv(BASE_URL_ENV, "http://example.com:9999")

    assert resolve_base_url() == "http://example.com:9999"


# ---------------------------------------------------------------------------
# TestCLI
# ---------------------------------------------------------------------------


class TestCLI:
    def test_operator_channel_proxy_help(self) -> None:
        from cw.cli import main

        result = CliRunner().invoke(main, ["operator-channel", "proxy", "--help"])
        assert result.exit_code == 0
        assert "--client-id" in result.output
