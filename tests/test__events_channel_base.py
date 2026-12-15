"""Tests for _events_channel_base: shared MCP channel-proxy primitives.

Covers only what is genuinely new/shared and not already exercised end-to-end
by tests/test_cw_{queue,pr,operator}_events_channel.py: the generic
ChannelProxyConfig carrier, extract_payload/build_outbound_notification
parameterized on an arbitrary notification_type, relay_upstream's
client filter and per-item gate, run_proxy's instructions composition (#3977),
and generic env-var/URL construction.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCNotification, JSONRPCResponse

from cw._events_channel_base import (
    ChannelProxyConfig,
    _build_instructions,
    _resolve_effective_repo,
    build_outbound_notification,
    build_server_notification,
    extract_payload,
    relay_upstream,
    run_proxy,
)
from tests._shared.channel_proxy import (
    _client_frame,
    _make_channel_session_message,
    _make_test_config,
    capture_sse_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# ---------------------------------------------------------------------------
# TestImportSurface
# ---------------------------------------------------------------------------


class TestImportSurface:
    def test_import_loads_no_operator_domain_module(self) -> None:
        """The pr and queue proxies import the base too (#3979)."""
        script = (
            "import sys, cw._events_channel_base; "
            "print([name for name in "
            "('cw.models.subscription', 'cw._log_redaction') "
            "if name in sys.modules])"
        )

        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )

        assert result.stdout.strip() == "[]"


# ---------------------------------------------------------------------------
# TestChannelProxyConfig
# ---------------------------------------------------------------------------


class TestChannelProxyConfig:
    def test_defaults(self) -> None:
        config = _make_test_config()
        assert config.filter_by_client is True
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

    The drain path is exercised in ``tests/test__sse_util.py``; this is the
    direct assertion that the mcp ``SessionMessage``/``JSONRPCNotification`` shape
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
        with send_in, recv_in, send_out, recv_out:
            for m in messages:
                await send_in.send(m)
            await send_in.aclose()

            await relay_upstream(
                recv_in,
                send_out,
                client_id,
                config=config,
                repo=repo,
                block_all=block_all,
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

    def test_shut_gate_consumes_and_discards_every_item(self) -> None:
        """A shut gate drains the stream (so its end is seen) and sends nothing."""
        import anyio

        config = _make_test_config(notification_type=self.NOTIFICATION_TYPE)
        messages = [
            _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "c"})
            for _ in range(3)
        ]

        async def _run() -> tuple[bool, list[Any]]:
            send_in, recv_in = anyio.create_memory_object_stream[Any](10)
            send_out, recv_out = anyio.create_memory_object_stream[Any](10)
            with send_in, recv_in, send_out, recv_out:
                for m in messages:
                    await send_in.send(m)
                await send_in.aclose()
                ended = await relay_upstream(
                    recv_in, send_out, None, config=config, gate=lambda: False
                )
                await send_out.aclose()
                return ended, [item async for item in recv_out]

        ended, sent = anyio.run(_run)
        assert ended is True
        assert sent == []

    def test_open_gate_relays(self) -> None:
        import anyio

        config = _make_test_config(notification_type=self.NOTIFICATION_TYPE)
        msg = _make_channel_session_message(self.NOTIFICATION_TYPE, {"client": "c"})

        async def _run() -> int:
            send_in, recv_in = anyio.create_memory_object_stream[Any](10)
            send_out, recv_out = anyio.create_memory_object_stream[Any](10)
            with send_in, recv_in, send_out, recv_out:
                await send_in.send(msg)
                await send_in.aclose()
                await relay_upstream(
                    recv_in, send_out, None, config=config, gate=lambda: True
                )
                await send_out.aclose()
                return len([item async for item in recv_out])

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


SCOPE_CLIENT = "acme"


def _initialize_result(
    monkeypatch: pytest.MonkeyPatch,
    config: ChannelProxyConfig,
    client_id: str | None = None,
    *,
    all_repos: bool = False,
) -> dict[str, Any]:
    """Run the proxy through a real handshake and return the initialize result."""
    from tests._shared.channel_proxy import Hang, run_with_client, scripted_sse

    replies: list[Any] = []

    async def _script(client: Any) -> None:
        replies.append(await client.handshake())
        await client.close_stdin()

    scripted_sse(monkeypatch, [Hang()])
    run_with_client(
        monkeypatch,
        lambda: run_proxy(client_id=client_id, config=config, all_repos=all_repos),
        _script,
    )
    return dict(replies[0].result)


class TestRunProxyInstructions:
    """Instructions composition (#3977), checked on the real initialize result."""

    def test_run_proxy_passes_instructions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_test_config(instructions="Static text for the reader.")
        monkeypatch.delenv(config.client_id_env, raising=False)
        result = _initialize_result(monkeypatch, config)
        assert result["instructions"].startswith("Static text for the reader.")

    def test_empty_instructions_omitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = _make_test_config()
        monkeypatch.delenv(config.client_id_env, raising=False)
        result = _initialize_result(monkeypatch, config)
        assert "instructions" not in result

    @pytest.mark.parametrize(
        ("overrides", "client_id", "all_repos", "expected_scope"),
        [
            pytest.param(
                {"filter_by_client": True},
                SCOPE_CLIENT,
                False,
                f"Scope: only events whose client field is {SCOPE_CLIENT!r}; "
                "events with no client are not forwarded.",
                id="client-filter",
            ),
            pytest.param(
                {
                    "filter_by_client": False,
                    "filter_by_repo": True,
                    "resolve_repo": lambda _client: "acme/widgets",
                },
                SCOPE_CLIENT,
                False,
                "Scope: PR events for repo acme/widgets only (resolved from client "
                f"{SCOPE_CLIENT!r}).",
                id="repo-filter",
            ),
            pytest.param(
                {"filter_by_client": False},
                None,
                False,
                "Scope: not scoped; events for every client or repo are forwarded.",
                id="unscoped",
            ),
            pytest.param(
                {
                    "filter_by_repo": True,
                    "resolve_repo": lambda _client: None,
                },
                SCOPE_CLIENT,
                False,
                f"Scope: repo resolution failed for client {SCOPE_CLIENT!r}, so "
                "this proxy does not connect to the channel server and nothing "
                "described above is pushed.",
                id="block-all",
            ),
        ],
    )
    def test_instructions_name_scope(
        self,
        monkeypatch: pytest.MonkeyPatch,
        overrides: dict[str, Any],
        client_id: str | None,
        all_repos: bool,
        expected_scope: str,
    ) -> None:
        config = _make_test_config(instructions="Static text.", **overrides)
        monkeypatch.delenv(config.client_id_env, raising=False)
        monkeypatch.delenv(config.base_url_env, raising=False)
        result = _initialize_result(monkeypatch, config, client_id, all_repos=all_repos)
        text = result["instructions"]
        assert expected_scope in text
        link = "upstream_disconnected"
        if expected_scope.startswith("Scope: repo resolution failed"):
            assert link not in text
        else:
            assert link in text

    def test_instructions_render_client_flag(self) -> None:
        config = _make_test_config(instructions="run `x{client_flag}`")
        scoped = _build_instructions(config, "acme", repo=None, block_all=False)
        unscoped = _build_instructions(config, None, repo=None, block_all=False)
        assert scoped is not None
        assert unscoped is not None
        assert scoped.startswith("run `x -c acme`")
        assert unscoped.startswith("run `x`")
        assert "{client_flag}" not in scoped
        assert "{client_flag}" not in unscoped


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
        """Invoke run_proxy, capturing the SSE URL it dials."""
        return capture_sse_url(
            monkeypatch,
            lambda: run_proxy(client_id=client_id, config=config, all_repos=all_repos),
        )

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
        """The proxy never puts a client id (or hostname) on the SSE URL (#3972)."""
        config = _make_test_config()
        monkeypatch.delenv(config.base_url_env, raising=False)
        if env_client_id is None:
            monkeypatch.delenv(config.client_id_env, raising=False)
        else:
            monkeypatch.setenv(config.client_id_env, env_client_id)
        url = self._invoke_proxy_capture_url(
            monkeypatch, config, client_id=arg_client_id
        )
        assert url == config.default_base_url + config.sse_path
        assert urllib.parse.urlparse(url).query == ""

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


class TestWireContractIsLiveOnly:
    """The doc states the live-only contract and no longer describes replay (#3972)."""

    def test_doc_says_live_only(self) -> None:
        assert "live only" in WIRE_CONTRACT_DOC.read_text().lower()

    @pytest.mark.parametrize("stale", ["/ack", "subscribe_with_cursor"])
    def test_doc_does_not_mention_removed_surface(self, stale: str) -> None:
        assert stale not in WIRE_CONTRACT_DOC.read_text()


# ---------------------------------------------------------------------------
# TestHandshakeEra
# ---------------------------------------------------------------------------


class TestHandshakeEra:
    def test_probe_refused_then_channel_declared_and_pushed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        memory_stream: Callable[[int], tuple[Any, Any]],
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

        discover = _client_frame(0)
        initialize = _client_frame(1)
        initialized = _client_frame(2)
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

        upstream_send, upstream_read = memory_stream(1)

        @asynccontextmanager
        async def _fake_sse_client(_url: str, **_kw: Any) -> Any:
            yield upstream_read, None

        @asynccontextmanager
        async def _fake_stdio_server() -> Any:
            to_proxy, proxy_read = anyio.create_memory_object_stream[Any](1)
            proxy_write, from_proxy = anyio.create_memory_object_stream[Any](1)
            with to_proxy, proxy_read, proxy_write, from_proxy:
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

        This covers the server task only. The whole proxy also exits on stdin EOF
        while upstream stays open: see test__events_channel_lifecycle.py (#3970).
        """
        import anyio
        from mcp.server import Server

        from cw._events_channel_base import serve_handshake_only

        async def _run() -> None:
            server: Server = Server("eof-test")
            to_proxy, proxy_read = anyio.create_memory_object_stream[Any](1)
            proxy_write, from_proxy = anyio.create_memory_object_stream[Any](1)
            await to_proxy.aclose()
            async with from_proxy, proxy_read:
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
