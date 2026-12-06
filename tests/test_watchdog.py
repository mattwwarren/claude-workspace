"""Tests for cw.watchdog (RFC 0008 capstone, GitHub #1015)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from cw.config import save_state, state_dir
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events, record_event
from cw.exceptions import CwError, SessionsLockTimeoutError
from cw.models import (
    CwState,
    DevQueueStore,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    TicketTask,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.tick_snapshot import record_client_tick
from cw.watchdog import (
    WatchdogStatus,
    _resolve_cw_executable_path,
    generate_launchd_plist_text,
    generate_systemd_service_text,
    generate_systemd_timer_text,
    install,
    launchd_plist_path,
    run_tick,
    status,
    systemd_service_path,
    systemd_timer_path,
    uninstall,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable

_NOW = datetime(2026, 7, 6, 12, 0, 0, tzinfo=UTC)


def _make_task(
    ticket_id: str = "GEN-1",
    client: str = "acme",
    status_val: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    disposition: str | None = None,
) -> TicketTask:
    return _make_ticket_task(
        ticket_id=ticket_id, client=client, status=status_val, disposition=disposition
    )


def _make_session(
    ticket_id: str = "GEN-1",
    client: str = "acme",
    session_id: str = "sess-1",
    last_result: dict[str, object] | None = None,
    consecutive_salvage_skips: int = 0,
) -> Session:
    return _make_daemon_session(
        id=session_id,
        name=f"{client}/auto-dev/{ticket_id}",
        client=client,
        surface_ref="surf-1",
        worktree_path=None,
        started_at=datetime.now(UTC),
        last_result=last_result,
        consecutive_salvage_skips=consecutive_salvage_skips,
    )


@pytest.fixture(autouse=True)
def mock_desktop_notification(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr("cw.watchdog.send_desktop_notification", mock)
    return mock


class TestEscalationCheck:
    def test_newly_escalated_ticket_fires_notification_and_logs(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        from cw.reconcile.escalation import ESCALATION_PARK_MINUTES

        task = _make_task(disposition="plan_pending_approval")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))
        # Prime the latch (tick 1 stamps escalation_parked_at).
        run_tick(now=_NOW)
        mock_desktop_notification.reset_mock()

        result = run_tick(now=_NOW + timedelta(minutes=ESCALATION_PARK_MINUTES))

        assert result.escalated_ticket_ids == ["GEN-1"]
        mock_desktop_notification.assert_called_once()
        log_path = state_dir() / "watchdog.log"
        assert log_path.exists()
        lines = log_path.read_text().splitlines()
        assert any(json.loads(line)["check"] == "escalation" for line in lines)

    def test_healthy_tick_writes_no_log(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        run_tick(now=_NOW)

        log_path = state_dir() / "watchdog.log"
        assert not log_path.exists()
        mock_desktop_notification.assert_not_called()

    def test_rearm_owed_park_pages_once_after_thirty_minutes(
        self, tmp_config_dir: Path
    ) -> None:
        task = _make_task()
        task.pr_url = "https://github.com/acme/widgets/pull/17"
        task.auto_merge_rearm_owed_at = _NOW - timedelta(hours=1)
        task.completed_at = _NOW - timedelta(minutes=30)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        run_tick(now=_NOW)
        run_tick(now=_NOW + timedelta(minutes=15))

        events = read_events(
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION]
        )
        assert len(events) == 1
        assert events[0].payload["reason"] == "parked_past_threshold"
        assert events[0].payload["paused_status"] == "auto_merge_rearm_owed"
        row = load_dev_queue().tasks[0]
        assert row.auto_merge_rearm_owed_at is not None
        assert row.auto_merge_rearm_attention_at is not None

    def test_rearm_owed_sweep_fails_closed_without_park_timestamp(
        self, tmp_config_dir: Path
    ) -> None:
        task = _make_task()
        task.auto_merge_rearm_owed_at = _NOW - timedelta(hours=1)
        task.completed_at = None
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        run_tick(now=_NOW + timedelta(hours=2))

        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )


class TestDispatchLivenessCheck:
    def test_no_events_at_all_is_not_dead(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        """Zero dispatch.tick events ever is 'no evidence', not 'dead'."""
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        result = run_tick(now=_NOW)

        assert result.dispatch_loop_dead is False
        mock_desktop_notification.assert_not_called()

    def test_recent_tick_is_alive(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        record_event(OrchestratorEventType.DISPATCH_TICK, {})
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        result = run_tick(now=datetime.now(UTC))

        assert result.dispatch_loop_dead is False

    def test_stale_tick_is_dead(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        import freezegun

        with freezegun.freeze_time(_NOW - timedelta(hours=2)):
            record_event(OrchestratorEventType.DISPATCH_TICK, {})
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        result = run_tick(now=_NOW)

        assert result.dispatch_loop_dead is True
        assert mock_desktop_notification.call_count == 1
        log_path = state_dir() / "watchdog.log"
        lines = log_path.read_text().splitlines()
        assert any(json.loads(line)["check"] == "dispatch_liveness" for line in lines)

    def test_threshold_scales_with_tick_interval(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        """A slower configured tick_interval_seconds raises the dead threshold."""
        import freezegun

        with freezegun.freeze_time(_NOW - timedelta(minutes=20)):
            record_event(OrchestratorEventType.DISPATCH_TICK, {})
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        # tick_interval_seconds=600 -> threshold = max(600*4, 600) = 2400s = 40m.
        # 20m stale must NOT be flagged dead under this slower config.
        result = run_tick(
            now=_NOW, config=OrchestratorConfig(tick_interval_seconds=600)
        )

        assert result.dispatch_loop_dead is False

    @pytest.mark.parametrize(
        ("snapshot_minutes_ago", "dead"),
        [(1, False), (30, True)],
        ids=["idle-loop-fresh-snapshot", "dead-loop-old-snapshot"],
    )
    def test_snapshot_tick_counts_as_liveness(
        self,
        tmp_config_dir: Path,
        mock_desktop_notification: MagicMock,
        snapshot_minutes_ago: int,
        dead: bool,
    ) -> None:
        """An idle loop's suppressed ticks still prove it is alive (#4026)."""
        import freezegun

        idle: dict[str, object] = {
            "client": "acme",
            "claimed": 0,
            "pending": 0,
            "running": 0,
            "cap": 1,
            "skip_reason": "no_pending",
            "occupied": 0,
        }
        write_clients_yaml(ClientSpec("acme", "/tmp/ws-idle-tick"))
        with freezegun.freeze_time(_NOW - timedelta(minutes=40)):
            assert record_client_tick(idle) is True
        with freezegun.freeze_time(_NOW - timedelta(minutes=snapshot_minutes_ago)):
            assert record_client_tick(idle) is False
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        result = run_tick(now=_NOW)

        assert result.dispatch_loop_dead is dead

    def test_newest_tick_wins_over_a_later_listed_snapshot(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        """The overlay appends snapshots last; liveness takes the newest time."""
        import freezegun

        idle: dict[str, object] = {
            "client": "acme",
            "claimed": 0,
            "pending": 0,
            "running": 0,
            "cap": 1,
            "skip_reason": "no_pending",
            "occupied": 0,
        }
        write_clients_yaml(ClientSpec("acme", "/tmp/ws-idle-tick"))
        with freezegun.freeze_time(_NOW - timedelta(minutes=60)):
            record_client_tick(idle)
        with freezegun.freeze_time(_NOW - timedelta(minutes=1)):
            record_event(OrchestratorEventType.DISPATCH_TICK, {"client": "beta"})
        with freezegun.freeze_time(_NOW - timedelta(minutes=15)):
            assert record_client_tick(idle) is False
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))

        result = run_tick(now=_NOW)

        assert result.dispatch_loop_dead is False


@pytest.fixture
def dispatching_config(
    tmp_config_dir: Path, make_git_repo: Callable[..., Path]
) -> OrchestratorConfig:
    """An ``OrchestratorConfig`` whose one real client makes ``dispatch_tick`` emit.

    A bare ``OrchestratorConfig()`` has no clients, so even a tick that PROCEEDS
    records no ``dispatch.tick`` event and a "skipped ticks record none"
    assertion would pass vacuously. With this client every non-skipped tick
    records exactly one (see ``test_a_proceeding_tick_records_one_dispatch_tick``).
    """
    workspace = make_git_repo("workspace/acme")
    write_clients_yaml(ClientSpec("acme", workspace, default_branch="main"))
    return OrchestratorConfig(per_client_max_parallel={"acme": 1})


def _tick_at(tick_time: datetime, config: OrchestratorConfig) -> None:
    """Run one ``dispatch_tick`` with the clock frozen at *tick_time*."""
    import freezegun

    from cw.dispatch import dispatch_tick

    with freezegun.freeze_time(tick_time):
        dispatch_tick(config, native_daemon=FakeNativeDaemonClient())


def _hold_sessions_lock_via_reconcile_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make every tick's reconcile raise ``SessionsLockTimeoutError`` (#2491).

    Mirrors a wedged ``cw dev-queue serve`` holding ``.sessions.lock``: each
    tick is skipped, so none of them records a ``dispatch.tick`` event.
    """

    def _timeout(*_args: object, **_kwargs: object) -> None:
        msg = "sessions lock held"
        raise SessionsLockTimeoutError(
            msg, lock_path=state_dir() / ".sessions.lock", waited_s=60.0
        )

    monkeypatch.setattr("cw.dispatch.gating.usage_limit.reconcile", _timeout)


def _dispatch_tick_events() -> list[object]:
    return list(read_events(event_types=[OrchestratorEventType.DISPATCH_TICK]))


def test_a_proceeding_tick_records_one_dispatch_tick(
    dispatching_config: OrchestratorConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: the fixture client makes a non-skipped tick emit.

    Without it the skipped-tick assertions below could pass for the wrong reason
    (a client-less tick never emits). A skipped tick then adds none.
    """
    _tick_at(_NOW - timedelta(minutes=2), dispatching_config)
    assert len(_dispatch_tick_events()) == 1

    _hold_sessions_lock_via_reconcile_timeout(monkeypatch)
    _tick_at(_NOW, dispatching_config)

    assert len(_dispatch_tick_events()) == 1


class TestDispatchLivenessCoversSkippedTicks:
    """The external watchdog is what notices ticks skipped on a held lock (#2491).

    A skipped tick records no ``dispatch.tick`` event, so the only signal is the
    age of the newest one: ``cw watchdog tick`` alarms past
    ``max(4 * tick_interval_seconds, 600s)`` whether or not work is pending.
    """

    def test_only_skipped_ticks_past_threshold_alarm(
        self,
        tmp_config_dir: Path,
        mock_desktop_notification: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        dispatching_config: OrchestratorConfig,
    ) -> None:
        # One real, proceeding tick an hour ago: the last event before the wedge.
        _tick_at(_NOW - timedelta(hours=1), dispatching_config)
        assert len(_dispatch_tick_events()) == 1
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))
        _hold_sessions_lock_via_reconcile_timeout(monkeypatch)
        for minutes_ago in (40, 20, 0):
            _tick_at(_NOW - timedelta(minutes=minutes_ago), dispatching_config)

        result = run_tick(now=_NOW)

        # The pre-wedge tick only: three skipped ticks (each of which WOULD have
        # emitted, per the control above) added none.
        assert len(_dispatch_tick_events()) == 1
        assert result.dispatch_loop_dead is True
        assert mock_desktop_notification.call_count == 1
        lines = (state_dir() / "watchdog.log").read_text().splitlines()
        assert any(json.loads(line)["check"] == "dispatch_liveness" for line in lines)

    def test_skipped_ticks_within_threshold_do_not_alarm_yet(
        self,
        tmp_config_dir: Path,
        mock_desktop_notification: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        dispatching_config: OrchestratorConfig,
    ) -> None:
        # Default tick_interval_seconds=30 -> threshold = max(120, 600) = 600s.
        _tick_at(_NOW - timedelta(minutes=5), dispatching_config)
        assert len(_dispatch_tick_events()) == 1
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[]))
        _hold_sessions_lock_via_reconcile_timeout(monkeypatch)
        for minutes_ago in (2, 0):
            _tick_at(_NOW - timedelta(minutes=minutes_ago), dispatching_config)
        assert len(_dispatch_tick_events()) == 1

        result = run_tick(now=_NOW)

        assert result.dispatch_loop_dead is False
        mock_desktop_notification.assert_not_called()


class TestParkedMarkerSessionLeftAlone:
    """The park-marker-cycling check was removed with the process-kill
    timeouts: nothing increments ``consecutive_salvage_skips`` anymore, so a
    parked-marker session must produce no watchdog detection at all."""

    def test_park_marker_session_produces_no_detection(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        task = _make_task(disposition=None)
        session = _make_session(
            last_result={"paused_status": "silently_idle"},
            consecutive_salvage_skips=10,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[session]))

        result = run_tick(now=_NOW)

        assert result.escalated_ticket_ids == []
        assert result.dispatch_loop_dead is False
        mock_desktop_notification.assert_not_called()
        assert not (state_dir() / "watchdog.log").exists()


class TestLogAppendOnlyOnDetection:
    def test_multiple_ticks_accumulate_only_on_detection(
        self, tmp_config_dir: Path, mock_desktop_notification: MagicMock
    ) -> None:
        from cw.reconcile.escalation import ESCALATION_PARK_MINUTES

        task = _make_task(disposition="plan_pending_approval")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        run_tick(now=_NOW)  # tick 1: parks the latch, no fire yet, no log
        log_path = state_dir() / "watchdog.log"
        assert not log_path.exists()

        run_tick(now=_NOW + timedelta(minutes=1))  # tick 2: still not due, no log
        assert not log_path.exists()

        run_tick(now=_NOW + timedelta(minutes=ESCALATION_PARK_MINUTES))  # fires
        assert log_path.exists()
        assert len(log_path.read_text().splitlines()) == 1

        run_tick(
            now=_NOW + timedelta(minutes=ESCALATION_PARK_MINUTES + 10)
        )  # latched, no re-fire
        assert len(log_path.read_text().splitlines()) == 1


class TestInstallUninstallStatusLinux:
    def test_install_writes_service_and_timer(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        xdg = tmp_config_dir / "xdg-config"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr("cw.watchdog.sys.argv", ["pytest"])
        monkeypatch.setattr(
            "cw.watchdog.shutil.which", lambda _name: "/usr/local/bin/cw"
        )

        paths = install()

        assert paths == [systemd_service_path(), systemd_timer_path()]
        for path in paths:
            assert path.exists()
        assert (
            "ExecStart=/usr/local/bin/cw watchdog tick"
            in systemd_service_path().read_text()
        )
        assert "OnUnitActiveSec=15min" in systemd_timer_path().read_text()

    def test_respects_xdg_config_home(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        xdg = tmp_config_dir / "custom-xdg"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

        expected_service = xdg / "systemd" / "user" / "cw-watchdog.service"
        expected_timer = xdg / "systemd" / "user" / "cw-watchdog.timer"
        assert systemd_service_path() == expected_service
        assert systemd_timer_path() == expected_timer

    def test_falls_back_to_home_config_when_xdg_unset(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("cw.watchdog.Path.home", lambda: tmp_config_dir)

        assert systemd_service_path() == (
            tmp_config_dir / ".config" / "systemd" / "user" / "cw-watchdog.service"
        )

    def test_status_reflects_installed_state(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_config_dir / "xdg"))

        assert status() == WatchdogStatus(
            platform="linux",
            installed=False,
            paths=[str(systemd_service_path()), str(systemd_timer_path())],
        )

        install()

        assert status().installed is True

    def test_uninstall_removes_files(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_config_dir / "xdg"))
        install()

        removed = uninstall()

        assert removed == [systemd_service_path(), systemd_timer_path()]
        assert not systemd_service_path().exists()
        assert not systemd_timer_path().exists()

    def test_uninstall_when_not_installed_returns_empty(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Linux")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_config_dir / "xdg"))

        assert uninstall() == []


class TestInstallUninstallStatusMacos:
    def test_install_writes_plist(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Darwin")
        monkeypatch.setattr("cw.watchdog.Path.home", lambda: tmp_config_dir)
        monkeypatch.setattr("cw.watchdog.sys.argv", ["pytest"])
        monkeypatch.setattr(
            "cw.watchdog.shutil.which", lambda _name: "/usr/local/bin/cw"
        )

        paths = install()

        assert paths == [launchd_plist_path()]
        assert launchd_plist_path().exists()
        text = launchd_plist_path().read_text()
        assert "com.cw.watchdog" in text
        assert "<integer>900</integer>" in text
        assert "<string>/usr/local/bin/cw</string>" in text

    def test_plist_path_under_library_launchagents(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.Path.home", lambda: tmp_config_dir)
        assert launchd_plist_path() == (
            tmp_config_dir / "Library" / "LaunchAgents" / "com.cw.watchdog.plist"
        )

    def test_status_and_uninstall(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.platform.system", lambda: "Darwin")
        monkeypatch.setattr("cw.watchdog.Path.home", lambda: tmp_config_dir)

        assert status().installed is False
        install()
        assert status().installed is True

        removed = uninstall()
        assert removed == [launchd_plist_path()]
        assert not launchd_plist_path().exists()


class TestUnitFileTextGeneration:
    def test_systemd_service_text_contains_expected_fields(self) -> None:
        text = generate_systemd_service_text("/usr/local/bin/cw")
        assert "[Service]" in text
        assert "Type=oneshot" in text
        assert "ExecStart=/usr/local/bin/cw watchdog tick" in text

    def test_systemd_timer_text_contains_expected_fields(self) -> None:
        text = generate_systemd_timer_text()
        assert "[Timer]" in text
        assert "OnUnitActiveSec=15min" in text
        assert "Unit=cw-watchdog.service" in text
        assert "WantedBy=timers.target" in text

    def test_launchd_plist_text_is_valid_xml_shape(self) -> None:
        text = generate_launchd_plist_text("/usr/local/bin/cw")
        assert text.startswith('<?xml version="1.0"')
        assert "<key>Label</key>" in text
        assert "<string>com.cw.watchdog</string>" in text
        assert "<key>StartInterval</key>" in text
        assert "        <string>/usr/local/bin/cw</string>" in text


class TestResolveCwExecutablePath:
    def test_prefers_argv0_when_it_names_cw(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cw_file = tmp_path / "cw"
        cw_file.write_text("#!/bin/sh\n")
        monkeypatch.setattr("cw.watchdog.sys.argv", [str(cw_file)])
        monkeypatch.setattr(
            "cw.watchdog.shutil.which", lambda _name: "/should/not/be/used"
        )

        result = _resolve_cw_executable_path()

        assert result == str(cw_file.resolve())

    def test_falls_back_to_which_when_argv0_not_cw(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.sys.argv", ["/usr/bin/python3"])
        monkeypatch.setattr("cw.watchdog.shutil.which", lambda _name: "/opt/bin/cw")

        result = _resolve_cw_executable_path()

        assert result == "/opt/bin/cw"

    def test_falls_back_to_which_on_python_m_invocation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.watchdog.sys.argv", ["/home/u/.venv/lib/cw/cli/__main__.py"]
        )
        monkeypatch.setattr("cw.watchdog.shutil.which", lambda _name: "/opt/bin/cw")

        result = _resolve_cw_executable_path()

        assert result == "/opt/bin/cw"

    def test_raises_when_neither_resolves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.watchdog.sys.argv", ["/usr/bin/python3"])
        monkeypatch.setattr("cw.watchdog.shutil.which", lambda _name: None)

        with pytest.raises(CwError) as exc_info:
            _resolve_cw_executable_path()

        assert "'cw' executable" in str(exc_info.value)
        assert "/usr/bin/python3" in str(exc_info.value)
        assert "PATH" in str(exc_info.value)
