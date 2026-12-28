"""Tests for the Stop hook's early-return audit trail (#4034).

Every silent ``return`` in ``cw signal-stop`` now leaves a record on the
pinned logger ``cw.cli.stop_hook``, and a ``session.stop_hook_early_return``
event for a known worker or the anomalous ``session_not_found``. Other unknown
sessions only log. Recording never changes what the hook does and never raises.

Most cases drive the real command through ``_invoke_hook_command``. The four
``rescued is None`` reasons other than ``no_sentinel_deferred`` and the routed
``bg_count`` return need a staged route outcome that is costly to build end to
end, so those patch ``command._resolve_stop_under_lock`` with a typed
``_LockedStop`` and keep the real post-lock code (page, stop, record) live.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cw.cli.stop_hook import (
    StopEarlyReturn,
    StopIdentity,
    _HeadlessResolution,
    _LockedStop,
    _resolve_stop_under_lock,
    _StopSkipped,
    build_stop_identity,
    record_stop_early_return,
)
from cw.cli.stop_hook import command as command_module
from cw.cli.stop_hook import early_return as early_return_module
from cw.config import load_state, save_state
from cw.events import read_events
from cw.models import (
    AGENT_SPAWN_UNRESOLVED_COUNT_KEY,
    HOOK_CONTEXT_RELATIVE_PATH,
    LocalLivenessHandle,
    OrchestratorEventType,
    SessionStatus,
)
from cw.models.orchestrator_config.operator_forward import _DEFAULT_OPERATOR_EVENT_TYPES
from cw.native_daemon import FakeNativeDaemonClient
from tests._shared.session_seeding import _make_daemon_session
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _read_stamp,
    _seed_session,
    _stop_payload,
    _write_hook_context_file,
)

PINNED = "cw.cli.stop_hook"
SESSION_ID = "sess940g"
_EVENT = "session.stop_hook_early_return"
_LOCAL_HANDLE = LocalLivenessHandle(pid=4242, start_time_ns=1, backend="codex")
# The two ways a Stop hook can belong to another Claude process (#4595).
_FOREIGN_SESSIONS = [
    pytest.param({"surface_ref": "abcdef12"}, id="surface-ref-mismatch"),
    pytest.param(
        {"surface_ref": None, "local_liveness": _LOCAL_HANDLE}, id="local-executor"
    ),
]


def _events() -> list[dict[str, Any]]:
    return [
        e.payload
        for e in read_events(
            event_types=[OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN]
        )
    ]


def _records(caplog: pytest.LogCaptureFixture, reason: str) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == PINNED and f"reason={reason}" in r.getMessage()
    ]


def _worktree(tmp_path: Path, *, headless: bool = False) -> Path:
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    _write_hook_context_file(worktree, headless=headless)
    return worktree


def _set_session(**fields: object) -> None:
    state = load_state()
    session = next(s for s in state.sessions if s.id == SESSION_ID)
    for name, value in fields.items():
        setattr(session, name, value)
    save_state(state)


def _bg(n: int) -> list[dict[str, object]]:
    return [{"id": f"bg-{i}", "type": "agent"} for i in range(n)]


@pytest.fixture
def daemon(
    monkeypatch: pytest.MonkeyPatch, mock_native_daemon: FakeNativeDaemonClient
) -> FakeNativeDaemonClient:
    monkeypatch.setattr(
        command_module, "get_native_daemon_client", lambda: mock_native_daemon
    )
    return mock_native_daemon


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG, logger=PINNED)
    return caplog


class TestEventType:
    def test_value_round_trips(self) -> None:
        assert (
            OrchestratorEventType(_EVENT)
            is OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN
        )

    def test_not_an_operator_forward_default(self) -> None:
        assert (
            OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN
            not in _DEFAULT_OPERATOR_EVENT_TYPES
        )


class TestBackgroundTasksPending:
    def test_daemon_session_records_event(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        result = _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(2))
        )

        assert result.exit_code == 0, result.output
        [event] = _events()
        assert event == {
            "reason": "background_tasks_pending",
            "session_id": SESSION_ID,
            "session_name": "client-a/impl",
            "client": "client-a",
            "ticket_id": "940",
            "claude_session_id": "claude-uuid-2229",
            "session_status": "active",
            "background_task_count": 2,
            "cwd": str(worktree),
        }
        [record] = _records(logs, "background_tasks_pending")
        assert record.levelno == logging.INFO

    def test_worker_records_one_pending_task(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert _events()[0]["background_task_count"] == 1
        [record] = _records(logs, "background_tasks_pending")
        assert record.levelno == logging.INFO

    def test_unknown_session_logs_only(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)

        _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert _events() == []
        assert len(_records(logs, "background_tasks_pending")) == 1

    def test_lockless_read_failure_logs_warning_and_no_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        def _raise() -> None:
            message = "state file unreadable"
            raise OSError(message)

        monkeypatch.setattr("cw.cli.stop_hook.locked.load_state", _raise)

        result = _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert result.exit_code == 0, result.output
        assert _events() == []
        assert any(
            r.name == PINNED
            and r.levelno == logging.WARNING
            and "snapshot failed" in r.getMessage()
            for r in logs.records
        )

    def test_record_failure_fails_open(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        def _boom(*_a: object, **_k: object) -> None:
            message = "inbox unwritable"
            raise OSError(message)

        monkeypatch.setattr(early_return_module, "record_event", _boom)

        result = _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert result.exit_code == 0, result.output
        assert any(
            r.name == PINNED
            and r.levelno == logging.WARNING
            and "not recorded" in r.getMessage()
            for r in logs.records
        )


class TestLockedSkips:
    def test_session_not_found_records_null_identity(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = _events()
        assert event["reason"] == "session_not_found"
        assert "origin" not in event
        assert event["session_name"] is None
        assert event["session_status"] is None
        assert event["background_task_count"] == 0
        [record] = _records(logs, "session_not_found")
        assert record.levelno == logging.WARNING

    @pytest.mark.parametrize(
        "status", [SessionStatus.COMPLETED, SessionStatus.TIMED_OUT]
    )
    def test_daemon_settled_records_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        status: SessionStatus,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)
        _set_session(status=status)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = _events()
        assert event["reason"] == "session_settled"
        assert event["session_status"] == status.value
        assert "origin" not in event
        [record] = _records(logs, "session_settled")
        assert record.levelno == logging.INFO

    def test_idle_records_settled(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)
        _set_session(status=SessionStatus.IDLE)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert len(_events()) == 1
        [record] = _records(logs, "session_settled")
        assert record.levelno == logging.INFO

    def test_stale_claude_session_records_event(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)
        _set_session(surface_ref="abcdef12")

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = _events()
        assert event["reason"] == "stale_claude_session"
        assert load_state().sessions[0].status is SessionStatus.ACTIVE

    def test_worker_finishes_without_skip(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert _events() == []
        assert load_state().sessions[0].status is SessionStatus.COMPLETED


class TestForeignHook:
    """A Claude hook fired in a worktree another session owns (#4595)."""

    @pytest.mark.parametrize("headless", [False, True])
    def test_local_executor_session_is_never_completed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        daemon: FakeNativeDaemonClient,
        headless: bool,
    ) -> None:
        worktree = _worktree(tmp_path, headless=headless)
        _seed_session(tmp_path)
        _set_session(surface_ref=None, local_liveness=_LOCAL_HANDLE)

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert result.exit_code == 0, result.output
        assert load_state().sessions[0].status is SessionStatus.ACTIVE
        assert [e["reason"] for e in _events()] == ["stale_claude_session"]
        assert read_events(event_types=[OrchestratorEventType.SESSION_COMPLETED]) == []
        assert daemon.stop_calls == []

    @pytest.mark.parametrize("fields", _FOREIGN_SESSIONS)
    def test_background_tasks_leave_the_context_untouched(
        self, tmp_config_dir: Path, tmp_path: Path, fields: dict[str, object]
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)
        _set_session(**fields)
        context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
        before = context_path.read_bytes()

        _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert context_path.read_bytes() == before
        assert [e["reason"] for e in _events()] == ["stale_claude_session"]

    @pytest.mark.parametrize("fields", _FOREIGN_SESSIONS)
    def test_owner_spawn_stamp_is_not_cleared(
        self, tmp_config_dir: Path, tmp_path: Path, fields: dict[str, object]
    ) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        _write_hook_context_file(worktree, stamp={AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 2})
        _seed_session(tmp_path)
        _set_session(**fields)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 2
        assert [e["reason"] for e in _events()] == ["stale_claude_session"]


class TestResolveStopUnderLockContract:
    def _resolve(self, worktree: Path) -> _LockedStop | _StopSkipped:
        context = json.loads(
            (worktree / ".claude" / "cw-context.json").read_text(encoding="utf-8")
        )
        return _resolve_stop_under_lock(
            _stop_payload(worktree),
            context,
            cwd_value=str(worktree),
            cw_session_id=SESSION_ID,
            complete_session=True,
        )

    def test_not_found(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        locked = self._resolve(_worktree(tmp_path))
        assert isinstance(locked, _StopSkipped)
        assert locked.reason is StopEarlyReturn.SESSION_NOT_FOUND
        assert locked.session is None

    @pytest.mark.parametrize(
        ("fields", "reason"),
        [
            ({"status": SessionStatus.COMPLETED}, StopEarlyReturn.SESSION_SETTLED),
            ({"surface_ref": "abcdef12"}, StopEarlyReturn.STALE_CLAUDE_SESSION),
            (
                {"surface_ref": None, "local_liveness": _LOCAL_HANDLE},
                StopEarlyReturn.STALE_CLAUDE_SESSION,
            ),
        ],
    )
    def test_skips_carry_reason_and_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        fields: dict[str, object],
        reason: StopEarlyReturn,
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)
        _set_session(**fields)

        locked = self._resolve(worktree)

        assert isinstance(locked, _StopSkipped)
        assert locked.reason is reason
        assert locked.session is not None
        assert locked.session.id == SESSION_ID

    def test_resolved_stop_is_locked_stop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        locked = self._resolve(worktree)

        assert isinstance(locked, _LockedStop)
        assert not isinstance(locked, _StopSkipped)


class TestUnroutedReasons:
    def test_headless_no_sentinel_records_deferred(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        daemon: FakeNativeDaemonClient,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        worktree = _worktree(tmp_path, headless=True)
        _seed_session(tmp_path)

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert result.exit_code == 0, result.output
        [event] = _events()
        assert event["reason"] == "no_sentinel_deferred"
        assert daemon.stop_calls == []

    @pytest.mark.parametrize(
        ("resolution", "reason", "stops", "level"),
        [
            (
                _HeadlessResolution(rescued=None, landed_terminal=True),
                "landed_terminal",
                ["pinref04"],
                logging.INFO,
            ),
            (
                _HeadlessResolution(
                    rescued=None, landed_terminal=False, stage_mismatch_refused=True
                ),
                "stage_mismatch_refused",
                [],
                logging.WARNING,
            ),
            (
                _HeadlessResolution(
                    rescued=None, landed_terminal=False, parked_abandoned=True
                ),
                "parked_abandoned",
                [],
                logging.INFO,
            ),
            (
                _HeadlessResolution(
                    rescued=None,
                    landed_terminal=False,
                    sentinel_unroutable_already_paged=True,
                ),
                "sentinel_unroutable",
                [],
                logging.WARNING,
            ),
        ],
    )
    def test_reason_recorded_and_existing_action_kept(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        daemon: FakeNativeDaemonClient,
        logs: pytest.LogCaptureFixture,
        resolution: _HeadlessResolution,
        reason: str,
        stops: list[str],
        level: int,
    ) -> None:
        worktree = _worktree(tmp_path)
        session = _make_daemon_session(
            id=SESSION_ID,
            name="client-a/impl",
            client="client-a",
            surface_ref="pinref04",
        )
        monkeypatch.setattr(
            command_module,
            "_resolve_stop_under_lock",
            lambda *_a, **_k: _LockedStop(session, "pinref04-uuid", resolution),
        )

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = _events()
        assert event["reason"] == reason
        assert daemon.stop_calls == stops
        [record] = _records(logs, reason)
        assert record.levelno == level

    def test_sentinel_unroutable_still_pages(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        daemon: FakeNativeDaemonClient,
    ) -> None:
        worktree = _worktree(tmp_path)
        session = _make_daemon_session(id=SESSION_ID, surface_ref="pinref04")
        resolution = _HeadlessResolution(rescued=None, landed_terminal=False)
        monkeypatch.setattr(command_module, "_sentinel_unroutable", lambda *_a: True)
        monkeypatch.setattr(
            command_module,
            "_resolve_stop_under_lock",
            lambda *_a, **_k: _LockedStop(session, "pinref04-uuid", resolution),
        )

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = _events()
        assert event["reason"] == "sentinel_unroutable"
        pages = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert [p.payload["paused_status"] for p in pages] == ["sentinel_unroutable"]

    def test_recorder_crash_still_reaches_unrouted_handler(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        daemon: FakeNativeDaemonClient,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        """A non-``OSError`` raise is caught at the recorder boundary."""
        worktree = _worktree(tmp_path)
        session = _make_daemon_session(id=SESSION_ID, surface_ref="pinref04")
        resolution = _HeadlessResolution(rescued=None, landed_terminal=True)
        monkeypatch.setattr(
            command_module,
            "_resolve_stop_under_lock",
            lambda *_a, **_k: _LockedStop(session, "pinref04-uuid", resolution),
        )

        def _boom(*_a: object, **_k: object) -> None:
            message = "prune failed"
            raise RuntimeError(message)

        monkeypatch.setattr(early_return_module, "record_event", _boom)

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert result.exit_code == 0, result.output
        assert daemon.stop_calls == ["pinref04"]

    def test_routed_background_tasks_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        daemon: FakeNativeDaemonClient,
    ) -> None:
        worktree = _worktree(tmp_path)
        session = _make_daemon_session(id=SESSION_ID, surface_ref="pinref04")
        resolution = _HeadlessResolution(rescued=False, landed_terminal=False)
        monkeypatch.setattr(command_module, "_peek_staged_emit_result", lambda _c: True)
        monkeypatch.setattr(
            command_module,
            "_resolve_stop_under_lock",
            lambda *_a, **_k: _LockedStop(session, "pinref04-uuid", resolution),
        )

        _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(3))
        )

        [event] = _events()
        assert event["reason"] == "routed_background_tasks_pending"
        assert event["background_task_count"] == 3
        assert daemon.stop_calls == []
        assert read_events(event_types=[OrchestratorEventType.SESSION_COMPLETED]) == []


class TestIdentityLessReturns:
    def _run_raw(self, stdin: str) -> Any:
        from cw.cli import main

        return CliRunner().invoke(main, ["signal-stop"], input=stdin)

    def test_stdin_unreadable(
        self, tmp_config_dir: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        result = self._run_raw("not json")

        assert result.exit_code == 0
        [record] = _records(logs, "stdin_unreadable")
        assert record.levelno == logging.WARNING
        assert _events() == []

    def test_cwd_missing(
        self, tmp_config_dir: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        _invoke_hook_command("signal-stop", {"hook_event_name": "Stop"})

        [record] = _records(logs, "cwd_missing")
        assert record.levelno == logging.WARNING
        assert _events() == []

    def test_context_missing(
        self, tmp_config_dir: Path, tmp_path: Path, logs: pytest.LogCaptureFixture
    ) -> None:
        _invoke_hook_command("signal-stop", _stop_payload(tmp_path))

        [record] = _records(logs, "context_missing")
        assert record.levelno == logging.DEBUG
        assert _events() == []

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            ("{not json", "context_unreadable"),
            (json.dumps({"session_id": 5}), "context_session_id_invalid"),
        ],
    )
    def test_context_bad(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        logs: pytest.LogCaptureFixture,
        body: str,
        reason: str,
    ) -> None:
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "cw-context.json").write_text(body, encoding="utf-8")

        _invoke_hook_command("signal-stop", _stop_payload(tmp_path))

        [record] = _records(logs, reason)
        assert record.levelno == logging.WARNING
        assert _events() == []


class TestHappyPath:
    def test_completing_stop_records_no_early_return(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        daemon: FakeNativeDaemonClient,
    ) -> None:
        worktree = _worktree(tmp_path)
        _seed_session(tmp_path)

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert _events() == []
        assert load_state().sessions[0].status is SessionStatus.COMPLETED


class TestBuilders:
    def test_build_stop_identity_narrows_non_strings(self) -> None:
        identity = build_stop_identity(
            {"session_id": 7},
            {"client": 3, "ticket_id": None},
            "/wt",
            "sess-x",
            0,
        )

        assert identity == StopIdentity(
            cw_session_id="sess-x",
            cwd="/wt",
            claude_session_id=None,
            client=None,
            ticket_id=None,
            background_task_count=0,
        )

    def test_correlation_falls_back_to_session_id(self, tmp_config_dir: Path) -> None:
        identity = build_stop_identity({}, {}, "/wt", "sess-y", 0)

        record_stop_early_return(StopEarlyReturn.SESSION_NOT_FOUND, identity, None)

        [event] = read_events(
            event_types=[OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN]
        )
        assert event.correlation_id == "sess-y"
