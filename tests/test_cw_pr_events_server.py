"""Tests for cw_pr_events_server: payload validation, notification shape, registry."""

from __future__ import annotations

import hashlib
import hmac
import json
import queue
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from freezegun import freeze_time
from pydantic import ValidationError

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from starlette.testclient import TestClient

import cw.cw_pr_events_server as _server_mod
from cw.cw_pr_events_server import (
    _NOTIFICATION_TYPE,
    PREventRequest,
    _build_notification,
    broadcast,
    make_app,
    serve,
    subscribe,
    unsubscribe,
)
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events
from cw.models import DevQueueStore, OrchestratorEventType, PrState, TicketTask
from cw.models.pr_channel_event import PREventType
from cw.pr_events_auth import (
    CW_PR_EVENTS_HMAC_SECRET_ENV,
    SIGNATURE_HEADER,
    SIGNATURE_PREFIX,
)
from cw.pr_hydrate import observe_pushed_event


def _sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return SIGNATURE_PREFIX + digest


@pytest.fixture(autouse=True)
def _reset_subscribers() -> Generator[None]:
    """Clear global subscriber list between tests to prevent state bleed."""
    with _server_mod._lock:
        _server_mod._subscribers.clear()
    yield
    with _server_mod._lock:
        _server_mod._subscribers.clear()


@pytest.fixture(autouse=True)
def _reset_channel_state() -> Generator[None]:
    """Reset the in-memory offset counter between tests."""
    with _server_mod._file_lock:
        _server_mod._event_offset[0] = 0
    yield
    with _server_mod._file_lock:
        _server_mod._event_offset[0] = 0


class TestPREventPayloadValidation:
    def test_valid_payload_accepted(self) -> None:
        event = PREventRequest(
            repo="owner/repo", pr_number=42, event_type="ci_failed", payload={}
        )
        assert event.repo == "owner/repo"
        assert event.pr_number == 42

    def test_missing_required_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            PREventRequest.model_validate({"pr_number": 42, "event_type": "ci_failed"})

    def test_invalid_event_type_rejected(self) -> None:
        with pytest.raises(ValidationError):
            PREventRequest(repo="x", pr_number=1, event_type="unknown_type")

    def test_pr_number_must_be_int(self) -> None:
        with pytest.raises(ValidationError):
            PREventRequest.model_validate(
                {"repo": "x", "pr_number": "foo", "event_type": "ci_failed"}
            )


class TestMCPNotificationShape:
    def _make_event(self, event_type: str = "ci_failed") -> PREventRequest:
        return PREventRequest(
            repo="owner/repo",
            pr_number=42,
            event_type=event_type,
            payload={"key": "val"},
        )

    def test_notification_has_correct_type(self) -> None:
        notif = _build_notification(self._make_event())
        assert notif["notification_type"] == _NOTIFICATION_TYPE

    def test_notification_message_is_json(self) -> None:
        notif = _build_notification(self._make_event())
        data = json.loads(notif["message"])
        assert "repo" in data
        assert "pr_number" in data
        assert "event_type" in data

    def test_notification_title_is_short_string(self) -> None:
        notif = _build_notification(self._make_event())
        assert "42" in notif["title"]
        assert isinstance(notif["title"], str)

    @pytest.mark.parametrize(
        "event_type",
        ["ci_failed", "review_received", "mergeable", "merged", "review_requested"],
    )
    def test_all_known_event_types_produce_title(self, event_type: str) -> None:
        event = self._make_event(event_type)
        notif = _build_notification(event)
        assert notif["title"]


class TestSubscriberRegistry:
    def test_subscribe_adds_to_registry(self) -> None:
        q = subscribe()
        try:
            assert isinstance(q, queue.SimpleQueue)
        finally:
            unsubscribe(q)

    def test_unsubscribe_removes_from_registry(self) -> None:
        q = subscribe()
        unsubscribe(q)
        broadcast({"test": True})
        assert q.empty()

    def test_broadcast_sends_to_all_queues(self) -> None:
        from cw.cw_pr_events_server import _read_events_from_offset

        q1 = subscribe()
        q2 = subscribe()
        try:
            broadcast({"x": 1})
            live1 = q1.get_nowait()
            live2 = q2.get_nowait()
            assert live1["x"] == 1
            assert isinstance(live1["offset"], int)
            assert live1 == live2
            assert live1 in _read_events_from_offset(0)
        finally:
            unsubscribe(q1)
            unsubscribe(q2)


class TestHandlePostPrEvent:
    def _make_client(self) -> TestClient:
        # These tests exercise payload validation / broadcast behavior, not
        # auth -- allow_unsigned=True keeps them focused on that (#1127).
        return TestClient(make_app(allow_unsigned=True))

    def test_valid_event_returns_ok(self) -> None:
        client = self._make_client()
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 42, "event_type": "ci_failed"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_invalid_event_type_returns_400(self) -> None:
        client = self._make_client()
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 42, "event_type": "bad_type"},
        )
        assert resp.status_code == 400
        assert "error" in resp.json()

    def test_missing_repo_returns_400(self) -> None:
        client = self._make_client()
        resp = client.post(
            "/pr-event",
            json={"pr_number": 42, "event_type": "merged"},
        )
        assert resp.status_code == 400

    def test_valid_event_broadcasts_notification(self) -> None:
        q = subscribe()
        try:
            client = self._make_client()
            client.post(
                "/pr-event",
                json={"repo": "org/proj", "pr_number": 7, "event_type": "merged"},
            )
            notif = q.get_nowait()
            assert notif["notification_type"] == _NOTIFICATION_TYPE
            data = json.loads(notif["message"])
            assert data["pr_number"] == 7
        finally:
            unsubscribe(q)

    def test_make_app_returns_starlette_app(self) -> None:
        from starlette.applications import Starlette

        app = make_app()
        assert isinstance(app, Starlette)


class TestReviewRequestedWebhook:
    """review_requested webhook registration (GitHub #1154, RFC 0011 S2, R4)."""

    _OPERATOR = "mattwwarren"

    def _make_client(self) -> TestClient:
        return TestClient(make_app(allow_unsigned=True))

    def _post(self, client: TestClient, payload: dict[str, Any]) -> Any:
        return client.post(
            "/pr-event",
            json={
                "repo": "acme/widgets",
                "pr_number": 42,
                "event_type": "review_requested",
                "payload": payload,
            },
        )

    def test_individual_review_request_registers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        resp = self._post(self._make_client(), {"reviewer": {"login": self._OPERATOR}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": True, "reason": "registered"}
        watched = load_dev_queue().watched_prs
        assert len(watched) == 1
        assert watched[0].status == "active"
        assert watched[0].source == "webhook"

    def test_team_review_request_ignored_with_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        resp = self._post(self._make_client(), {"reviewer": {"slug": "eng-team"}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": False, "reason": "team_targeted"}
        assert load_dev_queue().watched_prs == []

    def test_identity_unresolved_fails_closed_on_webhook(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: None)
        resp = self._post(self._make_client(), {"reviewer": {"login": self._OPERATOR}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": False, "reason": "identity_unresolved"}
        assert load_dev_queue().watched_prs == []

    def test_review_requested_idempotent_on_replay(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        client = self._make_client()
        first = self._post(client, {"reviewer": {"login": self._OPERATOR}})
        assert first.json() == {"registered": True, "reason": "registered"}
        second = self._post(client, {"reviewer": {"login": self._OPERATOR}})
        assert second.json() == {"registered": False, "reason": "already_registered"}

    def test_review_requested_still_broadcasts_mcp_notification(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        q = subscribe()
        try:
            self._post(self._make_client(), {"reviewer": {"login": self._OPERATOR}})
            notif = q.get_nowait()
            assert notif["notification_type"] == _NOTIFICATION_TYPE
            data = json.loads(notif["message"])
            assert data["event_type"] == "review_requested"
        finally:
            unsubscribe(q)

    def test_review_requested_missing_reviewer_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        resp = self._post(self._make_client(), {})
        assert resp.status_code == 200
        assert resp.json() == {"registered": False, "reason": "no_reviewer"}
        assert load_dev_queue().watched_prs == []

    def test_repo_override_wins_over_process_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RFC 0011 follow-up (#1171): the repo-keyed override wins over the
        process gh identity at this client-less webhook entry point."""
        from cw.models import OrchestratorConfig

        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: "process-user"
        )
        monkeypatch.setattr(
            "cw.config.load_orchestrator_config",
            lambda: OrchestratorConfig(
                operator_github_login_by_repo={"acme/widgets": "override-user"}
            ),
        )
        resp = self._post(self._make_client(), {"reviewer": {"login": "override-user"}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": True, "reason": "registered"}
        watched = load_dev_queue().watched_prs
        assert len(watched) == 1

    def test_no_override_falls_back_to_process_identity_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression guard: default-empty-map behavior is bit-for-bit unchanged."""
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )
        resp = self._post(self._make_client(), {"reviewer": {"login": self._OPERATOR}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": True, "reason": "registered"}
        watched = load_dev_queue().watched_prs
        assert len(watched) == 1
        assert watched[0].source == "webhook"

    def test_malformed_config_does_not_crash_webhook_handler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed orchestrator.yaml must not crash the shared webhook path
        (#1171 Stage 1 plan review) -- fails open to the process gh identity,
        mirroring cw_queue_events_server.py._run_poller's fail-open pattern for
        config-load failures on shared server paths."""
        from cw.exceptions import ConfigValidationError

        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: self._OPERATOR
        )

        def _raise() -> Any:
            msg = "orchestrator.yaml: malformed"
            raise ConfigValidationError(msg)

        monkeypatch.setattr("cw.config.load_orchestrator_config", _raise)
        resp = self._post(self._make_client(), {"reviewer": {"login": self._OPERATOR}})
        assert resp.status_code == 200
        assert resp.json() == {"registered": True, "reason": "registered"}
        watched = load_dev_queue().watched_prs
        assert len(watched) == 1


class TestServe:
    def test_serve_calls_uvicorn_run(self) -> None:
        mock_run = MagicMock()
        with patch("uvicorn.run", mock_run):
            serve(host="127.0.0.1", port=9999)
        mock_run.assert_called_once()
        call_kwargs = mock_run.call_args[1]
        assert call_kwargs.get("host") == "127.0.0.1"
        assert call_kwargs.get("port") == 9999

    def test_serve_passes_allow_unsigned_to_make_app(self) -> None:
        mock_make_app = MagicMock()
        with (
            patch("uvicorn.run", MagicMock()),
            patch("cw.cw_pr_events_server.make_app", mock_make_app),
        ):
            serve(host="127.0.0.1", port=9999, allow_unsigned=True)
        mock_make_app.assert_called_once_with(allow_unsigned=True)

    def test_serve_calls_warn_with_allow_unsigned(self) -> None:
        mock_warn = MagicMock()
        with (
            patch("uvicorn.run", MagicMock()),
            patch("cw.cw_pr_events_server.warn_if_unsigned_mode", mock_warn),
        ):
            serve(host="127.0.0.1", port=9999, allow_unsigned=True)
        mock_warn.assert_called_once_with(allow_unsigned=True)


class TestCLIPrChannel:
    def test_pr_channel_serve_command_invokes_serve(self) -> None:
        from cw.cli import main

        mock_serve = MagicMock()
        runner = CliRunner()
        with patch("cw.cw_pr_events_server.serve", mock_serve):
            result = runner.invoke(main, ["pr-channel", "serve", "--port", "9123"])
        assert result.exit_code == 0
        mock_serve.assert_called_once_with(
            host="127.0.0.1", port=9123, allow_unsigned=False
        )

    def test_pr_channel_serve_command_passes_allow_unsigned_flag(self) -> None:
        from cw.cli import main

        mock_serve = MagicMock()
        runner = CliRunner()
        with patch("cw.cw_pr_events_server.serve", mock_serve):
            result = runner.invoke(
                main, ["pr-channel", "serve", "--port", "9123", "--allow-unsigned"]
            )
        assert result.exit_code == 0
        mock_serve.assert_called_once_with(
            host="127.0.0.1", port=9123, allow_unsigned=True
        )


class TestAppendEvent:
    def test_appends_to_jsonl_file(self) -> None:
        from cw.config import state_dir
        from cw.cw_pr_events_server import _append_event

        _append_event(
            {"notification_type": "cw-pr-event", "message": "m", "title": "t"}
        )
        path = state_dir() / "channel-events.jsonl"
        assert path.exists()
        lines = path.read_text().splitlines()
        assert len(lines) == 1

    def test_offset_increments_monotonically(self) -> None:
        from cw.cw_pr_events_server import _append_event

        _append_event(
            {"notification_type": "cw-pr-event", "message": "m", "title": "t"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "m2", "title": "t2"}
        )
        assert _server_mod._event_offset[0] == 2

    def test_record_contains_offset_field(self) -> None:
        from cw.config import state_dir
        from cw.cw_pr_events_server import _append_event

        _append_event(
            {"notification_type": "cw-pr-event", "message": "m", "title": "t"}
        )
        path = state_dir() / "channel-events.jsonl"
        record = json.loads(path.read_text().splitlines()[0])
        assert record["offset"] == 0

    def test_thread_safe_under_concurrent_appends(self) -> None:
        from cw.config import state_dir
        from cw.cw_pr_events_server import _append_event

        def worker() -> None:
            _append_event(
                {"notification_type": "cw-pr-event", "message": "x", "title": "x"}
            )

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        path = state_dir() / "channel-events.jsonl"
        lines = path.read_text().splitlines()
        assert len(lines) == 10
        records = [json.loads(line) for line in lines]
        offsets = {r["offset"] for r in records}
        assert len(offsets) == 10  # all unique


class TestReadEventsFromOffset:
    def test_returns_empty_for_missing_file(self) -> None:
        from cw.cw_pr_events_server import _read_events_from_offset

        result = _read_events_from_offset(0)
        assert result == []

    def test_returns_all_events_from_zero(self) -> None:
        from cw.cw_pr_events_server import _append_event, _read_events_from_offset

        _append_event(
            {"notification_type": "cw-pr-event", "message": "a", "title": "a"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "b", "title": "b"}
        )
        result = _read_events_from_offset(0)
        assert len(result) == 2

    def test_skips_malformed_line_without_raising(self) -> None:
        """A torn/partial JSONL line is skipped, not raised (#433)."""
        from cw.config import state_dir
        from cw.cw_pr_events_server import _read_events_from_offset

        path = state_dir() / "channel-events.jsonl"
        path.write_text(
            json.dumps({"notification_type": "cw-pr-event", "offset": 0})
            + "\n"
            + "\n"  # blank line (also skipped)
            + "{ partial torn line\n"  # malformed: no closing brace
        )
        result = _read_events_from_offset(0)
        assert len(result) == 1  # blank + malformed lines skipped, valid one kept

    def test_respects_offset_filter(self) -> None:
        from cw.cw_pr_events_server import _append_event, _read_events_from_offset

        _append_event(
            {"notification_type": "cw-pr-event", "message": "a", "title": "a"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "b", "title": "b"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "c", "title": "c"}
        )
        result = _read_events_from_offset(1)
        assert len(result) == 2
        assert result[0]["offset"] == 1
        assert result[1]["offset"] == 2

    def test_skips_malformed_lines(self) -> None:
        from cw.config import state_dir
        from cw.cw_pr_events_server import _append_event, _read_events_from_offset

        _append_event(
            {"notification_type": "cw-pr-event", "message": "a", "title": "a"}
        )
        path = state_dir() / "channel-events.jsonl"
        with path.open("a") as f:
            f.write("not-json\n")
        result = _read_events_from_offset(0)
        assert len(result) == 1


def _pr_marker_event(marker: str) -> dict[str, str]:
    return {"notification_type": "cw-pr-event", "message": marker, "title": "t"}


class TestPrRouteIsLiveOnly:
    """The /sse route sends a new connection only later broadcasts (#3972)."""

    def test_new_connection_gets_no_history_only_later_events(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._shared.channel_proxy import drive_sse_route, find_mount_app

        _seed_pr_events(3)
        broadcast(_pr_marker_event("before-connect"))
        app = find_mount_app(make_app().routes, "/sse")

        def _after() -> bytes:
            broadcast(_pr_marker_event("after-connect"))
            return b"after-connect"

        body = drive_sse_route(
            app,
            query_string=b"client_id=acme",
            broadcast_after_subscribe=_after,
            patch_subscribe=_server_mod,
            monkeypatch=monkeypatch,
        )

        assert b"before-connect" not in body
        assert b"after-connect" in body

    def test_routes_are_sse_messages_and_pr_event_only(self) -> None:
        assert [r.path for r in make_app().routes] == [
            "/sse",
            "/messages",
            "/pr-event",
        ]

    def test_post_ack_is_not_found(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post("/ack", json={"client_id": "c1", "offset": 0})
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "name",
        [
            "subscribe_with_cursor",
            "ack_offset",
            "handle_post_ack",
            "_cursors",
            "_load_cursors",
            "AckRequest",
        ],
    )
    def test_replay_and_ack_surface_is_gone(self, name: str) -> None:
        assert not hasattr(_server_mod, name)


def _seed_pr_events(n: int) -> None:
    """Broadcast ``n`` events so the PR channel frontier is ``n``."""
    for i in range(n):
        broadcast({"notification_type": "cw-pr-event", "n": i})


class TestBroadcastDurable:
    def test_appends_to_file(self) -> None:
        from cw.config import state_dir

        broadcast({"notification_type": "cw-pr-event", "message": "m", "title": "t"})
        path = state_dir() / "channel-events.jsonl"
        assert path.exists()
        lines = path.read_text().splitlines()
        assert len(lines) == 1

    def test_persists_before_subscriber_receives(self) -> None:
        from cw.config import state_dir

        # Verify file is written as part of broadcast
        q = subscribe()
        try:
            broadcast(
                {"notification_type": "cw-pr-event", "message": "m", "title": "t"}
            )
            # File must exist after broadcast completes
            path = state_dir() / "channel-events.jsonl"
            assert path.exists()
            # Subscriber also received it
            item = q.get_nowait()
            assert item["notification_type"] == "cw-pr-event"
        finally:
            unsubscribe(q)


class TestLoadOffsetFromFile:
    def test_returns_zero_for_missing_file(self) -> None:
        from cw.cw_pr_events_server import _load_offset_from_file

        result = _load_offset_from_file()
        assert result == 0

    def test_returns_max_offset_plus_one(self) -> None:
        from cw.cw_pr_events_server import _append_event, _load_offset_from_file

        _append_event(
            {"notification_type": "cw-pr-event", "message": "a", "title": "a"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "b", "title": "b"}
        )
        _append_event(
            {"notification_type": "cw-pr-event", "message": "c", "title": "c"}
        )
        result = _load_offset_from_file()
        assert result == 3

    def test_skips_malformed_lines(self) -> None:
        from cw.config import state_dir
        from cw.cw_pr_events_server import _append_event, _load_offset_from_file

        _append_event(
            {"notification_type": "cw-pr-event", "message": "a", "title": "a"}
        )
        path = state_dir() / "channel-events.jsonl"
        with path.open("a") as f:
            f.write("bad-json\n")
        result = _load_offset_from_file()
        assert result == 1


class TestLazyStarlette:
    """Verify starlette is not required at module-load time (lazy-import contract)."""

    def test_module_import_does_not_require_starlette(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib
        import sys

        # Block starlette sub-modules to simulate the [mcp] extra being absent
        for key in (
            "starlette",
            "starlette.applications",
            "starlette.responses",
            "starlette.routing",
            "starlette.requests",
        ):
            monkeypatch.setitem(sys.modules, key, None)

        server_mod_name = "cw.cw_pr_events_server"
        original_mod = sys.modules.pop(server_mod_name, None)
        try:
            mod = importlib.import_module(server_mod_name)
            assert mod is not None
        finally:
            sys.modules.pop(server_mod_name, None)
            if original_mod is not None:
                sys.modules[server_mod_name] = original_mod

    def test_make_app_raises_clear_importerror_without_starlette(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "starlette.applications", None)

        with pytest.raises(ImportError, match=r"channel server requires \[mcp\] extra"):
            _server_mod.make_app()

    def test_serve_raises_clear_importerror_without_starlette(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "starlette.applications", None)

        with pytest.raises(ImportError, match=r"channel server requires \[mcp\] extra"):
            _server_mod.serve()


class TestSSERouting:
    """Regression: /sse must not 307-redirect (issue #305).

    TestClient hangs on live SSE connections so tests are structural/unit-level.
    """

    def test_app_redirect_slashes_disabled(self) -> None:
        """make_app() disables Starlette's default redirect_slashes to stop /sse→307."""
        app = make_app()
        assert not app.router.redirect_slashes

    def test_sse_slash_middleware_rewrites_bare_path(self) -> None:
        """_SSESlashMiddleware rewrites /sse (no trailing slash) → /sse/."""
        import asyncio

        from cw.cw_pr_events_server import _SSESlashMiddleware

        captured: list[str] = []

        async def _capture(scope: object, receive: object, send: object) -> None:
            assert isinstance(scope, dict)
            captured.append(scope["path"])

        mw = _SSESlashMiddleware(_capture)

        async def _run() -> None:
            await mw(
                {"type": "http", "path": "/sse", "query_string": b"client_id=t"},
                None,
                None,
            )

        asyncio.run(_run())
        assert captured == ["/sse/"]

    def test_sse_slash_middleware_leaves_slash_path_unchanged(self) -> None:
        """_SSESlashMiddleware leaves /sse/ (already has trailing slash) untouched."""
        import asyncio

        from cw.cw_pr_events_server import _SSESlashMiddleware

        captured: list[str] = []

        async def _capture(scope: object, receive: object, send: object) -> None:
            assert isinstance(scope, dict)
            captured.append(scope["path"])

        mw = _SSESlashMiddleware(_capture)

        async def _run() -> None:
            await mw(
                {"type": "http", "path": "/sse/", "query_string": b"client_id=t"},
                None,
                None,
            )

        asyncio.run(_run())
        assert captured == ["/sse/"]

    def test_sse_slash_middleware_ignores_other_paths(self) -> None:
        """_SSESlashMiddleware does not rewrite non-/sse paths."""
        import asyncio

        from cw.cw_pr_events_server import _SSESlashMiddleware

        captured: list[str] = []

        async def _capture(scope: object, receive: object, send: object) -> None:
            assert isinstance(scope, dict)
            captured.append(scope["path"])

        mw = _SSESlashMiddleware(_capture)

        async def _run() -> None:
            for path in ["/pr-event", "/messages", "/messages/"]:
                scope = {"type": "http", "path": path, "query_string": b""}
                await mw(scope, None, None)

        asyncio.run(_run())
        assert captured == ["/pr-event", "/messages", "/messages/"]


# ---------------------------------------------------------------------------
# Defect #433: append fsync fix
# ---------------------------------------------------------------------------


class TestAppendEventDurability:
    """Appended records are flushed and fsynced before fan-out."""

    def test_append_event_fsyncs_after_flush(self) -> None:
        """_append_event must call os.fsync after flush (durability fix)."""
        import os
        from unittest.mock import patch

        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def _mock_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        with patch("os.fsync", side_effect=_mock_fsync):
            broadcast(
                {
                    "notification_type": "cw-pr-event",
                    "message": "durable",
                    "title": "d",
                }
            )

        assert fsync_calls, "os.fsync was never called during _append_event"


_PR_URL = "https://github.com/acme/widgets/pull/42"


class TestPrEventHMAC:
    """HMAC authentication on POST /pr-event (#930)."""

    def test_accepts_valid_signature(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(CW_PR_EVENTS_HMAC_SECRET_ENV, "s3cr3t")
        client = TestClient(make_app())
        body = json.dumps(
            {"repo": "owner/repo", "pr_number": 1, "event_type": "merged"}
        ).encode()
        sig = _sign("s3cr3t", body)
        resp = client.post(
            "/pr-event",
            content=body,
            headers={SIGNATURE_HEADER: sig, "content-type": "application/json"},
        )
        assert resp.status_code == 200

    def test_rejects_invalid_signature(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(CW_PR_EVENTS_HMAC_SECRET_ENV, "s3cr3t")
        client = TestClient(make_app())
        body = json.dumps(
            {"repo": "owner/repo", "pr_number": 1, "event_type": "merged"}
        ).encode()
        resp = client.post(
            "/pr-event",
            content=body,
            headers={
                SIGNATURE_HEADER: SIGNATURE_PREFIX + "deadbeef",
                "content-type": "application/json",
            },
        )
        assert resp.status_code == 401

    def test_rejects_missing_signature(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(CW_PR_EVENTS_HMAC_SECRET_ENV, "s3cr3t")
        client = TestClient(make_app())
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 1, "event_type": "merged"},
        )
        assert resp.status_code == 401

    def test_rejects_unsigned_when_secret_unset_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default-deny (#1127): no secret configured and no --allow-unsigned
        opt-in -- unsigned requests are rejected with 401, not accepted."""
        monkeypatch.delenv(CW_PR_EVENTS_HMAC_SECRET_ENV, raising=False)
        client = TestClient(make_app())
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 1, "event_type": "merged"},
        )
        assert resp.status_code == 401

    def test_accepts_unsigned_when_secret_unset_and_allow_unsigned_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The explicit --allow-unsigned opt-in restores the old open behavior."""
        monkeypatch.delenv(CW_PR_EVENTS_HMAC_SECRET_ENV, raising=False)
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 1, "event_type": "merged"},
        )
        assert resp.status_code == 200

    def test_signature_still_required_when_secret_set_even_with_allow_unsigned_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Load-bearing regression: allow_unsigned=True must never bypass a
        real signature check once a secret IS configured."""
        monkeypatch.setenv(CW_PR_EVENTS_HMAC_SECRET_ENV, "s3cr3t")
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={"repo": "owner/repo", "pr_number": 1, "event_type": "merged"},
        )
        assert resp.status_code == 401


class TestWireSuffixMapping:
    """Each of the 4 wire event_type suffixes maps to the matching pr.*
    OrchestratorEventType (#930)."""

    @pytest.mark.parametrize(
        ("suffix", "expected"),
        [
            ("ci_failed", OrchestratorEventType.PR_CI_FAILED),
            ("review_received", OrchestratorEventType.PR_REVIEW_RECEIVED),
            ("mergeable", OrchestratorEventType.PR_MERGEABLE),
            ("merged", OrchestratorEventType.PR_MERGED),
        ],
    )
    def test_suffix_maps_to_event_type(
        self, suffix: str, expected: OrchestratorEventType
    ) -> None:
        assert suffix in {e.value for e in PREventType}
        assert OrchestratorEventType("pr." + suffix) is expected


class TestPushFeedsSharedObservation:
    """POST /pr-event feeds the SAME persist/diff/emit path as poll hydration
    (#930): a pushed event lands in dev_queue.json (pr_state) and
    inbox.jsonl (pr.* events), just like hydrate_pr_states.
    """

    def test_merged_push_persists_pr_state_and_emits_event(self) -> None:
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-9",
                        client="acme",
                        pr_url=_PR_URL,
                        pr_state=PrState(state="OPEN"),
                    )
                ]
            )
        )
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={"repo": "acme/widgets", "pr_number": 42, "event_type": "merged"},
        )
        assert resp.status_code == 200

        task = load_dev_queue().tasks[0]
        assert task.pr_state is not None
        assert task.pr_state.state == "MERGED"

        events = read_events(event_types=[OrchestratorEventType.PR_MERGED])
        assert len(events) == 1
        assert events[0].payload["ticket_id"] == "GEN-9"
        assert events[0].payload["client"] == "acme"

    def test_unmatched_pr_is_silent_noop(self) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={"repo": "ghost/repo", "pr_number": 1, "event_type": "merged"},
        )
        assert resp.status_code == 200
        assert read_events(event_types=[OrchestratorEventType.PR_MERGED]) == []


class TestAsyncOffloadSeam:
    """observe_pushed_event's dev_queue_lock is a blocking fcntl.flock — it
    must be offloaded via anyio.to_thread.run_sync, never called directly on
    the event loop thread (#930).
    """

    def test_handler_offloads_via_run_sync(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[Any, ...]] = []

        async def _fake_run_sync(func: Any, *args: Any) -> Any:
            calls.append((func, args))
            return None

        monkeypatch.setattr("anyio.to_thread.run_sync", _fake_run_sync)
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={
                "repo": "owner/repo",
                "pr_number": 1,
                "event_type": "merged",
                "payload": {"foo": "bar"},
            },
        )
        assert resp.status_code == 200
        assert len(calls) == 1
        offloaded_func, offloaded_args = calls[0]
        assert offloaded_args == ()
        assert offloaded_func.func is observe_pushed_event
        assert offloaded_func.keywords == {
            "repo": "owner/repo",
            "pr_number": 1,
            "wire_event_type": "merged",
            "payload": {"foo": "bar"},
        }


# ---------------------------------------------------------------------------
# PR channel v1 envelope, ordering, hint guard and rejections (#3173).
# These touch process-global server state, so they live here, reusing the
# autouse _reset_subscribers / _reset_channel_state fixtures above.
# ---------------------------------------------------------------------------

_V1_FIXTURES = Path(__file__).parent / "fixtures" / "pr_channel"
_V1_FROZEN = "2026-11-09T12:00:00Z"


def _v1_load(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((_V1_FIXTURES / name).read_text())
    return loaded


def _durable_messages() -> list[dict[str, Any]]:
    records = _server_mod._read_events_from_offset(0)
    return [json.loads(r["message"]) for r in records]


class TestPRChannelV1Goldens:
    def test_merged_body_golden_through_wire(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        with freeze_time(_V1_FROZEN):
            resp = client.post("/pr-event", json=_v1_load("workflow_body_merged.json"))
        assert resp.status_code == 200
        records = _server_mod._read_events_from_offset(0)
        assert len(records) == 1
        assert json.loads(records[0]["message"]) == _v1_load(
            "message_v1_merged_null_source.json"
        )
        assert set(records[0]) == {"notification_type", "message", "title", "offset"}

    @pytest.mark.parametrize(
        "name",
        [
            "workflow_body_ci_failed.json",
            "workflow_body_review_received.json",
            "workflow_body_review_requested.json",
        ],
    )
    def test_other_workflow_bodies_null_identity(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.pr_hydrate.observe_pushed_event", lambda **_kw: None)
        monkeypatch.setattr(
            _server_mod, "_handle_review_requested_sync", lambda **_kw: (True, "ok")
        )
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post("/pr-event", json=_v1_load(name))
        assert resp.status_code == 200
        (msg,) = _durable_messages()
        assert msg["schema_version"] == 1
        assert msg["kind"] == "transition"
        assert msg["source_id"] is None
        assert msg["event_id"] is None
        assert msg["received_at"] is not None

    def test_supplied_source_head_gives_event_id_and_head(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        body = _v1_load("message_v1_ci_failed_with_source.json")
        resp = client.post(
            "/pr-event",
            json={
                "repo": body["repo"],
                "pr_number": body["pr_number"],
                "event_type": body["event_type"],
                "payload": body["payload"],
                "source_id": body["source_id"],
                "head_sha": body["head_sha"],
            },
        )
        assert resp.status_code == 200
        (msg,) = _durable_messages()
        assert msg["event_id"] == body["event_id"]
        assert msg["head_sha"] == body["head_sha"]


class TestPRChannelOrdering:
    def test_identical_body_twice_distinct_offsets_same_event_id(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        body = {
            "repo": "acme/widgets",
            "pr_number": 42,
            "event_type": "merged",
            "source_id": "dup-1",
        }
        client.post("/pr-event", json=body)
        client.post("/pr-event", json=body)
        records = _server_mod._read_events_from_offset(0)
        assert [r["offset"] for r in records] == [0, 1]
        msgs = _durable_messages()
        assert msgs[0]["event_id"] == msgs[1]["event_id"]

    def test_repo_case_change_same_event_id_different_echo(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        base = {"pr_number": 42, "event_type": "merged", "source_id": "c-1"}
        client.post("/pr-event", json={**base, "repo": "acme/widgets"})
        client.post("/pr-event", json={**base, "repo": "ACME/Widgets"})
        a, b = _durable_messages()
        assert a["event_id"] == b["event_id"]
        assert a["repo"] == "acme/widgets"
        assert b["repo"] == "ACME/Widgets"

    def test_out_of_order_event_time_keeps_arrival_offsets(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        later = {
            "repo": "acme/widgets",
            "pr_number": 42,
            "event_type": "merged",
            "source_id": "t-2",
            "event_time": "2026-11-09T13:00:00Z",
        }
        earlier = {**later, "source_id": "t-1", "event_time": "2026-11-09T11:00:00Z"}
        client.post("/pr-event", json=later)
        client.post("/pr-event", json=earlier)
        first, second = _durable_messages()
        assert first["event_time"] == "2026-11-09T13:00:00.000+00:00"
        assert second["event_time"] == "2026-11-09T11:00:00.000+00:00"
        assert first["event_id"] != second["event_id"]

    def test_live_item_equals_persisted_record(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        live_q = subscribe()
        try:
            client.post(
                "/pr-event",
                json={"repo": "acme/widgets", "pr_number": 1, "event_type": "merged"},
            )
            live = [json.loads(live_q.get_nowait()["message"])]
        finally:
            unsubscribe(live_q)
        assert live == _durable_messages()

    def test_restart_continues_offsets_from_file(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        body = {
            "repo": "acme/widgets",
            "pr_number": 42,
            "event_type": "merged",
            "source_id": "r-1",
        }
        client.post("/pr-event", json=body)
        before = _server_mod._read_events_from_offset(0)[0]
        _server_mod._event_offset[0] = _server_mod._load_offset_from_file()
        client.post("/pr-event", json=body)
        after = _server_mod._read_events_from_offset(0)
        assert [r["offset"] for r in after] == [before["offset"], before["offset"] + 1]
        assert (
            json.loads(after[0]["message"])["event_id"]
            == json.loads(after[1]["message"])["event_id"]
        )


class TestPRChannelHintGuard:
    @pytest.mark.parametrize("event_type", ["merged", "review_requested"])
    def test_hint_kind_is_broadcast_only(
        self, event_type: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.models.pr_channel_event import (
            EVENT_KIND_BY_TYPE,
            PREventKind,
            PREventType,
        )

        monkeypatch.setitem(
            EVENT_KIND_BY_TYPE, PREventType(event_type), PREventKind.HINT
        )
        observed: list[object] = []
        registered: list[object] = []
        monkeypatch.setattr(
            "cw.pr_hydrate.observe_pushed_event",
            lambda **kw: observed.append(kw),
        )
        monkeypatch.setattr(
            _server_mod,
            "_handle_review_requested_sync",
            lambda **kw: registered.append(kw) or (True, "ok"),
        )
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            json={"repo": "acme/widgets", "pr_number": 42, "event_type": event_type},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert observed == []
        assert registered == []
        (msg,) = _durable_messages()
        assert msg["kind"] == "hint"


class TestPRChannelRejections:
    def _post(self, body: object) -> Any:
        client = TestClient(make_app(allow_unsigned=True))
        return client.post("/pr-event", json=body)

    @pytest.mark.parametrize("event_type", ["bad_type", "ci_recovered", "ci_passed"])
    def test_unknown_event_type_400_with_accepted_list(self, event_type: str) -> None:
        resp = self._post(
            {"repo": "acme/widgets", "pr_number": 42, "event_type": event_type}
        )
        assert resp.status_code == 400
        body = resp.json()
        assert "event_type must be one of" in body["error"]
        assert body["accepted_event_types"] == [
            "ci_failed",
            "mergeable",
            "merged",
            "review_received",
            "review_requested",
        ]

    def test_missing_repo_400(self) -> None:
        assert self._post({"pr_number": 42, "event_type": "merged"}).status_code == 400

    def test_non_int_pr_number_400(self) -> None:
        resp = self._post({"repo": "a/b", "pr_number": "abc", "event_type": "merged"})
        assert resp.status_code == 400
        assert "accepted_event_types" not in resp.json()

    def test_non_json_body_400(self) -> None:
        client = TestClient(make_app(allow_unsigned=True))
        resp = client.post(
            "/pr-event",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400

    def test_unknown_top_level_key_accepted(self) -> None:
        resp = self._post(
            {"repo": "a/b", "pr_number": 1, "event_type": "merged", "future": 1}
        )
        assert resp.status_code == 200

    def test_wrong_type_identity_fields_are_200_nulls(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            resp = self._post(
                {
                    "repo": "a/b",
                    "pr_number": 1,
                    "event_type": "merged",
                    "source_id": 5,
                    "head_sha": [1],
                    "event_time": {"x": 1},
                }
            )
        assert resp.status_code == 200
        (msg,) = _durable_messages()
        assert msg["source_id"] is None
        assert msg["head_sha"] is None
        assert msg["event_time"] is None
        drops = [r for r in caplog.records if "dropped" in r.getMessage()]
        assert len(drops) == 3
        assert msg["received_at"] is not None
