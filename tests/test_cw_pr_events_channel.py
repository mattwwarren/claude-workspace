"""Tests for cw_pr_events_channel: payload extraction, notification building, relay."""

from __future__ import annotations

import dataclasses
import json
import logging
import urllib.parse
from pathlib import Path
from typing import Any, cast

import pytest
from click.testing import CliRunner

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCNotification, JSONRPCResponse

from cw._events_channel_base import _resolve_effective_repo
from cw.cw_pr_events_channel import (
    _CONFIG,
    _DEFAULT_BASE_URL,
    _NOTIFICATION_TYPE,
    _build_meta,
    _build_outbound_notification,
    _extract_payload,
    _relay_upstream,
    _resolve_client_repo,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session_message(
    repo: str,
    pr_number: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> SessionMessage:
    """Build a SessionMessage matching the server's _build_notification + SSE format."""
    inner = json.dumps(
        {
            "repo": repo,
            "pr_number": pr_number,
            "event_type": event_type,
            "payload": payload or {},
        }
    )
    notif = JSONRPCNotification(
        jsonrpc="2.0",
        method="notifications/message",
        params={
            "level": "info",
            "logger": "cw-pr-events",
            "data": {
                "notification_type": _NOTIFICATION_TYPE,
                "message": inner,
                "title": f"PR #{pr_number}: {event_type}",
            },
        },
    )
    return SessionMessage(message=notif)


# ---------------------------------------------------------------------------
# _extract_payload
# ---------------------------------------------------------------------------


class TestExtractPayload:
    def test_valid_cw_pr_event(self) -> None:
        msg = _make_session_message("owner/repo", 42, "ci_failed", {"key": "val"})
        result = _extract_payload(msg)
        assert result is not None
        assert result["repo"] == "owner/repo"
        assert result["pr_number"] == 42
        assert result["event_type"] == "ci_failed"
        assert result["payload"] == {"key": "val"}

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
                "logger": "cw-pr-events",
                "data": {
                    "notification_type": "not-a-pr-event",
                    "message": json.dumps({"repo": "x", "pr_number": 1}),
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
                "logger": "cw-pr-events",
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
                "data": {
                    "notification_type": _NOTIFICATION_TYPE,
                },
            },
        )
        msg = SessionMessage(message=notif)
        assert _extract_payload(msg) is None


# ---------------------------------------------------------------------------
# _build_meta
# ---------------------------------------------------------------------------


class TestBuildMeta:
    def test_basic_fields(self) -> None:
        data = {"repo": "owner/repo", "pr_number": 42, "event_type": "ci_failed"}
        meta = _build_meta(data)
        assert meta["repo"] == "owner/repo"
        assert meta["pr_number"] == "42"
        assert meta["event_type"] == "ci_failed"

    def test_empty_values_omitted(self) -> None:
        # Empty string values must be filtered out; missing keys produce empty strings.
        data = {
            "repo": "",
            "event_type": "merged",
        }  # pr_number absent → str("") omitted
        meta = _build_meta(data)
        assert "repo" not in meta
        assert "pr_number" not in meta
        assert meta["event_type"] == "merged"

    def test_pr_number_as_string(self) -> None:
        data = {"repo": "r/r", "pr_number": 99, "event_type": "opened"}
        meta = _build_meta(data)
        assert isinstance(meta["pr_number"], str)
        assert meta["pr_number"] == "99"

    def test_role_from_payload(self) -> None:
        data = {
            "repo": "r/r",
            "pr_number": 1,
            "event_type": "review",
            "payload": {"role": "author"},
        }
        meta = _build_meta(data)
        assert meta["role"] == "author"

    def test_client_from_payload(self) -> None:
        data = {
            "repo": "r/r",
            "pr_number": 1,
            "event_type": "review",
            "payload": {"client": "acme"},
        }
        meta = _build_meta(data)
        assert meta["client"] == "acme"

    def test_missing_payload(self) -> None:
        data = {"repo": "r/r", "pr_number": 5, "event_type": "merged"}
        meta = _build_meta(data)
        assert "role" not in meta
        assert "client" not in meta
        assert meta["repo"] == "r/r"


# ---------------------------------------------------------------------------
# _build_outbound_notification
# ---------------------------------------------------------------------------


class TestBuildOutboundNotification:
    def _data(self) -> dict[str, Any]:
        return {"repo": "owner/repo", "pr_number": 5, "event_type": "merged"}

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
# _relay_upstream
# ---------------------------------------------------------------------------


class TestRelayUpstream:
    def test_valid_message_forwarded(self) -> None:
        import anyio

        msg = _make_session_message("owner/repo", 10, "review_received")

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
        assert isinstance(result, SessionMessage)
        root = result.message
        assert isinstance(root, JSONRPCNotification)
        assert root.method == "notifications/claude/channel"
        params = root.params or {}
        assert json.loads(params["content"])["repo"] == "owner/repo"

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

    def test_non_pr_event_skipped(self) -> None:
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
# _relay_upstream: repo filtering (#2146)
# ---------------------------------------------------------------------------


async def _drain_pr(
    messages: list[Any],
    *,
    client_id: str | None = None,
    repo: str | None = None,
    block_all: bool = False,
) -> list[Any]:
    """Drive the real pr-channel _relay_upstream, returning what it sent."""
    import anyio

    send_in, recv_in = anyio.create_memory_object_stream[Any](max_buffer_size=10)
    send_out, recv_out = anyio.create_memory_object_stream[Any](max_buffer_size=10)
    with send_in, recv_in, send_out, recv_out:
        for m in messages:
            await send_in.send(m)
        await send_in.aclose()

        await _relay_upstream(
            recv_in, send_out, client_id, repo=repo, block_all=block_all
        )
        await send_out.aclose()

        return [item async for item in recv_out]


class TestRelayUpstreamRepoFilter:
    def test_relay_upstream_matching_repo_forwarded(self) -> None:
        import anyio

        msg = _make_session_message("acme/widgets", 7, "merged")

        async def _run() -> list[Any]:
            return await _drain_pr([msg], repo="acme/widgets")

        assert len(anyio.run(_run)) == 1

    def test_relay_upstream_non_matching_repo_dropped(self) -> None:
        import anyio

        msg = _make_session_message("acme/other", 7, "merged")

        async def _run() -> list[Any]:
            return await _drain_pr([msg], repo="acme/widgets")

        assert anyio.run(_run) == []

    def test_relay_upstream_all_repos_forwards_both(self) -> None:
        import anyio

        messages = [
            _make_session_message("acme/widgets", 7, "merged"),
            _make_session_message("acme/other", 8, "merged"),
        ]

        async def _run() -> list[Any]:
            return await _drain_pr(messages, repo=None, block_all=False)

        assert len(anyio.run(_run)) == 2

    def test_relay_upstream_block_all_drops_everything_for_pr_channel(self) -> None:
        import anyio

        msg = _make_session_message("acme/widgets", 7, "merged")

        async def _run() -> list[Any]:
            return await _drain_pr([msg], client_id="acme", block_all=True)

        items = anyio.run(_run)
        assert len(items) == 1
        assert items[0].message.method == "notifications/message"
        params = items[0].message.params or {}
        assert params["level"] == "error"
        assert params["data"]["client"] == "acme"
        assert params["data"]["event"] == "repo_resolution_failed"

    def test_relay_upstream_no_client_id_unchanged(self) -> None:
        """Regression guard: today's unfiltered behavior is byte-identical."""
        import anyio

        msg = _make_session_message("someone/else", 7, "merged")

        async def _run() -> list[Any]:
            return await _drain_pr([msg])

        assert len(anyio.run(_run)) == 1


# ---------------------------------------------------------------------------
# _resolve_client_repo (#2146)
# ---------------------------------------------------------------------------


class TestResolveClientRepo:
    """Patch the names bound in cw_pr_events_channel's own namespace.

    Same shape as tests/test_reconcile_stale_dispatch_watch.py's
    _stub_slug/_no_clients helpers: both modules import these helpers at
    module level, so the importing module is the mock target. Written inline
    rather than extracted to a shared conftest helper -- two occurrences is
    "consider", not "must", under this repo's DRY threshold, and a helper
    parameterized on the target-module string would only save two lines.

    _is_dangling_client is deliberately NOT mocked: it is pure dict logic, so
    the dangling condition is exercised for real from the clients mapping.
    """

    def _patch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        clients: dict[str, Any],
        cwd: Path | None = None,
        slug: str | None = "acme/widgets",
    ) -> list[Path]:
        import cw.cw_pr_events_channel as channel

        slug_calls: list[Path] = []

        def _fake_slug(git_dir: Path) -> str | None:
            slug_calls.append(git_dir)
            return slug

        monkeypatch.setattr(channel, "load_clients", lambda: clients)
        monkeypatch.setattr(channel, "_client_cwd", lambda _n, _c: cwd)
        monkeypatch.setattr(channel, "_resolve_repo_slug", _fake_slug)
        return slug_calls

    def test_dangling_client_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        slug_calls = self._patch(monkeypatch, clients={"other": object()})
        with caplog.at_level(logging.ERROR):
            assert _resolve_client_repo("acme") is None
        assert slug_calls == []
        assert "dangling client" in caplog.text
        assert "acme" in caplog.text

    def test_empty_clients_yaml_falls_back_to_cwd(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        slug_calls = self._patch(monkeypatch, clients={}, cwd=None)
        with caplog.at_level(logging.ERROR):
            assert _resolve_client_repo("acme") == "acme/widgets"
        assert slug_calls == [Path.cwd()]
        assert caplog.text == ""

    def test_happy_path_returns_slug(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        git_dir = Path("/workspace/acme")
        slug_calls = self._patch(monkeypatch, clients={"acme": object()}, cwd=git_dir)
        with caplog.at_level(logging.ERROR):
            assert _resolve_client_repo("acme") == "acme/widgets"
        assert slug_calls == [git_dir]
        assert caplog.text == ""

    def test_unresolvable_remote_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        git_dir = Path("/workspace/acme")
        self._patch(monkeypatch, clients={"acme": object()}, cwd=git_dir, slug=None)
        with caplog.at_level(logging.ERROR):
            assert _resolve_client_repo("acme") is None
        assert "origin remote" in caplog.text
        assert "acme" in caplog.text


# ---------------------------------------------------------------------------
# Fail-closed vs pass-through wiring (#2146)
# ---------------------------------------------------------------------------


class TestFailClosedWiring:
    """The two outcomes that both leave ``repo`` None must not be conflated."""

    def _messages(self) -> list[Any]:
        return [
            _make_session_message("acme/widgets", 7, "merged"),
            _make_session_message("acme/other", 8, "merged"),
        ]

    def test_all_repos_passes_through_unfiltered(self) -> None:
        import anyio

        repo, block_all = _resolve_effective_repo("acme", _CONFIG, all_repos=True)
        assert (repo, block_all) == (None, False)

        async def _run() -> list[Any]:
            return await _drain_pr(
                self._messages(), client_id="acme", repo=repo, block_all=block_all
            )

        assert len(anyio.run(_run)) == 2

    def test_resolution_failure_forwards_zero_events(self) -> None:
        import anyio

        config = dataclasses.replace(_CONFIG, resolve_repo=lambda _c: None)
        repo, block_all = _resolve_effective_repo("acme", config, all_repos=False)
        assert (repo, block_all) == (None, True)

        async def _run() -> list[Any]:
            return await _drain_pr(
                self._messages(), client_id="acme", repo=repo, block_all=block_all
            )

        items = anyio.run(_run)
        assert len(items) == 1
        params = items[0].message.params or {}
        assert params["level"] == "error"
        assert params["data"]["event"] == "repo_resolution_failed"


# ---------------------------------------------------------------------------
# run_proxy: env var / URL construction
#
# Strategy: patch anyio.run to call a real async runner that intercepts
# sse_client at the mcp.client.sse module level before the deferred import.
# ---------------------------------------------------------------------------


class TestPrChannelInstructions:
    """PR instructions list every PR event type and say it is live only (#3977)."""

    def test_instructions_list_every_pr_event_type_and_live_only(self) -> None:
        from cw.cw_pr_events_channel import _CONFIG
        from cw.models.pr_channel_event import PREventType

        text = _CONFIG.instructions
        for event_type in PREventType:
            assert event_type.value in text
        assert "Live only: events from a gap may not have been sent." in text
        assert "again after upstream_reconnected" in text
        assert "check received_at in the event body" in text
        assert "replay" not in text


class TestRunProxyEnvVars:
    def _invoke_proxy_capture_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_id: str | None = None,
    ) -> str:
        """Invoke run_proxy, capturing the SSE URL it dials.

        The repo slug is stubbed so a client id resolves and the proxy connects
        instead of failing closed (block_all never dials).
        """
        import cw.cw_pr_events_channel as pr_channel
        from cw.cw_pr_events_channel import run_proxy
        from tests._shared.channel_proxy import capture_sse_url

        monkeypatch.setattr(
            pr_channel, "_resolve_repo_slug", lambda _git_dir: "acme/widgets"
        )
        return capture_sse_url(monkeypatch, lambda: run_proxy(client_id=client_id))

    def test_default_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CW_PR_EVENTS_BASE_URL", raising=False)
        monkeypatch.delenv("CW_PR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme + "://" + parsed.netloc == _DEFAULT_BASE_URL
        assert parsed.path == "/sse/"

    def test_custom_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CW_PR_EVENTS_BASE_URL", "http://example.com:9999")
        monkeypatch.delenv("CW_PR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "example.com:9999"
        assert parsed.path == "/sse/"

    @pytest.mark.parametrize(
        ("arg_client_id", "env_client_id"),
        [
            pytest.param("explicit-id", "env-id", id="argument-beats-env"),
            pytest.param(None, "my-custom-id", id="env-var"),
            pytest.param("acme", None, id="argument"),
            pytest.param(None, None, id="nothing"),
        ],
    )
    def test_sse_url_is_base_plus_path_whatever_the_client_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        arg_client_id: str | None,
        env_client_id: str | None,
    ) -> None:
        """No client id or hostname reaches the SSE URL, so no query (#3972)."""
        monkeypatch.delenv("CW_PR_EVENTS_BASE_URL", raising=False)
        if env_client_id is None:
            monkeypatch.delenv("CW_PR_EVENTS_CLIENT_ID", raising=False)
        else:
            monkeypatch.setenv("CW_PR_EVENTS_CLIENT_ID", env_client_id)
        url = self._invoke_proxy_capture_url(monkeypatch, client_id=arg_client_id)
        assert url == _DEFAULT_BASE_URL + "/sse/"
        assert urllib.parse.urlparse(url).query == ""

    def test_sse_url_uses_trailing_slash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SSE URL must use /sse/ to connect directly, not /sse which redirects."""
        monkeypatch.delenv("CW_PR_EVENTS_BASE_URL", raising=False)
        monkeypatch.delenv("CW_PR_EVENTS_CLIENT_ID", raising=False)
        url = self._invoke_proxy_capture_url(monkeypatch)
        parsed = urllib.parse.urlparse(url)
        assert parsed.path == "/sse/", f"Expected /sse/ path, got {parsed.path!r}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCLI:
    def test_pr_channel_proxy_help(self) -> None:
        from cw.cli import main

        result = CliRunner().invoke(main, ["pr-channel", "proxy", "--help"])
        assert result.exit_code == 0
        assert "--client-id" in result.output
        assert "--all-repos" in result.output
        assert "unfiltered by client" in result.output

    def test_all_repos_flag_passed_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw.cw_pr_events_channel as _channel_mod
        from cw.cli import main

        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(_channel_mod, "run_proxy", lambda **kw: calls.append(kw))

        result = CliRunner().invoke(
            main, ["pr-channel", "proxy", "--client-id", "acme", "--all-repos"]
        )
        assert result.exit_code == 0
        assert calls == [{"client_id": "acme", "all_repos": True}]

    def test_all_repos_defaults_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import cw.cw_pr_events_channel as _channel_mod
        from cw.cli import main

        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(_channel_mod, "run_proxy", lambda **kw: calls.append(kw))

        result = CliRunner().invoke(main, ["pr-channel", "proxy"])
        assert result.exit_code == 0
        assert calls == [{"client_id": None, "all_repos": False}]


# ---------------------------------------------------------------------------
# PR channel schema v1 passthrough (#3173)
# ---------------------------------------------------------------------------

_PR_FIXTURES = Path(__file__).parent / "fixtures" / "pr_channel"


def _outbound_for(notif: dict[str, Any]) -> dict[str, Any] | None:
    """Run a server notification through the proxy's extract and outbound path."""
    from cw._events_channel_base import build_server_notification

    session_msg = build_server_notification("cw-pr-events", notif)
    data = _extract_payload(session_msg)
    if data is None:
        return None
    outbound = _build_outbound_notification(data)
    params = outbound.message.params or {}
    return json.loads(params["content"])


class TestPrChannelV1Passthrough:
    def test_v1_message_keys_reach_claude_content(self) -> None:
        from cw.cw_pr_events_server import PREventRequest, _build_notification

        notif = _build_notification(
            PREventRequest.model_validate(
                {"repo": "acme/widgets", "pr_number": 42, "event_type": "merged"}
            )
        )
        content = _outbound_for(notif)
        assert content is not None
        assert content["schema_version"] == 1
        assert content["kind"] == "transition"
        assert content["event_id"] is None
        assert content["source_id"] is None
        assert content["repo"] == "acme/widgets"

    def test_v1_meta_does_not_leak_new_keys(self) -> None:
        from cw._events_channel_base import build_server_notification
        from cw.cw_pr_events_server import PREventRequest, _build_notification

        notif = _build_notification(
            PREventRequest.model_validate(
                {"repo": "acme/widgets", "pr_number": 42, "event_type": "merged"}
            )
        )
        data = _extract_payload(build_server_notification("cw-pr-events", notif))
        assert data is not None
        outbound = _build_outbound_notification(data)
        params = outbound.message.params or {}
        assert params["meta"] == {
            "event_type": "merged",
            "pr_number": "42",
            "repo": "acme/widgets",
        }

    def test_v0_legacy_message_still_passes_through(self) -> None:
        notif = json.loads(
            (_PR_FIXTURES / "message_v0_legacy.json").read_text(encoding="utf-8")
        )
        content = _outbound_for(notif)
        assert content is not None
        assert content == {
            "repo": "acme/widgets",
            "pr_number": 42,
            "event_type": "merged",
            "payload": {},
        }
        assert "schema_version" not in content

    def test_non_json_message_is_dropped(self) -> None:
        notif = {"notification_type": "cw-pr-event", "message": "m0", "title": "t0"}
        assert _outbound_for(notif) is None
