"""Tests for cw_operator_events_channel: payload extraction, notification building."""

from __future__ import annotations

import json
import socket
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

    def test_pr_registered_always_relayed_even_with_client_id(self) -> None:
        """pr.registered has no "client" key in its payload (producer gap,

        fixing it is out of scope per #1002) -- the operator proxy must relay
        it regardless of --client-id scoping.
        """
        import anyio

        msg = _make_operator_session_message(
            OrchestratorEventType.PR_REGISTERED.value,
            {"pr": 42, "repo": "owner/repo", "branch": "feat/x", "session_id": "s1"},
        )

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            await send_in.send(msg)
            await send_in.aclose()

            await _relay_upstream(recv_in, send_out, client_id="some-other-client")
            await send_out.aclose()

            count = 0
            async for _ in recv_out:
                count += 1
            return count

        count = anyio.run(_run)
        assert count == 1


# ---------------------------------------------------------------------------
# TestClientIdFilter
# ---------------------------------------------------------------------------


class TestClientIdFilter:
    def test_matching_client_id_relayed(self) -> None:
        import anyio

        msg = _make_operator_session_message("task.deleted", {"client": "acme"})

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            await send_in.send(msg)
            await send_in.aclose()

            await _relay_upstream(recv_in, send_out, client_id="acme")
            await send_out.aclose()

            count = 0
            async for _ in recv_out:
                count += 1
            return count

        count = anyio.run(_run)
        assert count == 1

    def test_non_matching_client_id_suppressed(self) -> None:
        import anyio

        msg = _make_operator_session_message("task.deleted", {"client": "acme"})

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            await send_in.send(msg)
            await send_in.aclose()

            await _relay_upstream(recv_in, send_out, client_id="other-client")
            await send_out.aclose()

            count = 0
            async for _ in recv_out:
                count += 1
            return count

        count = anyio.run(_run)
        assert count == 0

    def test_no_client_id_relays_all(self) -> None:
        import anyio

        msg1 = _make_operator_session_message("task.deleted", {"client": "acme"})
        msg2 = _make_operator_session_message("task.deleted", {"client": "other"})

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            send_out, recv_out = anyio.create_memory_object_stream[Any](
                max_buffer_size=5
            )
            await send_in.send(msg1)
            await send_in.send(msg2)
            await send_in.aclose()

            await _relay_upstream(recv_in, send_out, client_id=None)
            await send_out.aclose()

            count = 0
            async for _ in recv_out:
                count += 1
            return count

        count = anyio.run(_run)
        assert count == 2


# ---------------------------------------------------------------------------
# TestRunProxyEnvVars
# ---------------------------------------------------------------------------


class TestOperatorChannelInstructions:
    """Operator instructions name live-only and every default type (#3977)."""

    def test_instructions_name_live_only_and_every_default_type(self) -> None:
        from cw.cw_operator_events_channel import _CONFIG
        from cw.models.orchestrator_config.operator_forward import (
            OperatorChannelForward,
        )

        text = _CONFIG.instructions
        assert "Live only:" in text
        assert "cw dev-queue tasks{client_flag}" in text
        assert "does not receive that digest" in text
        for event_type in OperatorChannelForward().event_types:
            assert event_type.value in text
        assert "task.pending_stuck" in text
        assert "next_command" in text


class TestRunProxyEnvVars:
    def _invoke_proxy_capture_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_id: str | None = None,
    ) -> str:
        """Invoke run_proxy, capturing the SSE URL it dials."""
        from cw.cw_operator_events_channel import run_proxy
        from tests._shared.channel_proxy import capture_sse_url

        return capture_sse_url(monkeypatch, lambda: run_proxy(client_id=client_id))

    def test_default_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme + "://" + parsed.netloc == _DEFAULT_BASE_URL
        assert parsed.path == "/sse/operator/"

    def test_custom_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CW_OPERATOR_EVENTS_BASE_URL", "http://example.com:9999")
        monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "example.com:9999"
        assert parsed.path == "/sse/operator/"

    def test_custom_client_id_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        monkeypatch.setenv("CW_OPERATOR_EVENTS_CLIENT_ID", "my-custom-id")
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == ["my-custom-id"]

    def test_client_id_param_overrides_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        monkeypatch.setenv("CW_OPERATOR_EVENTS_CLIENT_ID", "env-id")
        url = self._invoke_proxy_capture_url(monkeypatch, client_id="explicit-id")
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == ["explicit-id"]

    def test_default_client_id_is_hostname(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CW_OPERATOR_EVENTS_BASE_URL", raising=False)
        monkeypatch.delenv("CW_OPERATOR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params.get("client_id") == [socket.gethostname()]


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
