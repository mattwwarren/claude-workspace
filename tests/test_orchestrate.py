"""Tests for cw.orchestrate -- PR retirement and status snapshot."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NoReturn, cast

import pytest
from click.testing import CliRunner
from freezegun import freeze_time

from cw.cli import main
from cw.config import load_state, save_state
from cw.dev_queue import add_ticket, save_dev_queue
from cw.dispatch import FRESHNESS_MAIN_BEHIND, FRESHNESS_NON_MAIN_HEAD
from cw.events import advance_cursor, inbox_path, load_cursor, read_events, record_event
from cw.exceptions import CwError, SessionsLockTimeoutError
from cw.gh import github_pr_url
from cw.models import (
    DEFAULT_LANE,
    CompletionReason,
    CwState,
    DevQueueStore,
    DispatchSkipReason,
    OrchestratorEvent,
    OrchestratorEventType,
    PrState,
    QueueItemStatus,
    ReapPolicy,
    Session,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    TicketTask,
    WatchedPr,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.orchestrate import (
    _RETIREMENT_CONSUMER,
    _REVIEW_MONITOR_SCRIPT,
    EventSummary,
    MissingWorkerEntry,
    OrchestratorStatus,
    PRDispatchRecord,
    TickSummary,
    WorkerEntry,
    _aggregate_feed,
    _derive_last_stage_by_session,
    _invoke_review_monitor_complete,
    _latest_tick_by_client,
    _load_monitored_prs,
    _parse_pr_merged_event,
    clear_completed_pr_sessions,
    latest_tick_summary_by_client,
    orchestrator_parent,
    orchestrator_status,
    orchestrator_workers,
    retire_merged_prs,
    save_dispatch_record,
)
from cw.reconcile import ProposedAction
from cw.tick_snapshot import record_client_tick
from tests import _git_sandbox
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._reconcile_helpers import probe_sessions_lock_free
from tests._shared.default_paths import default_path
from tests._shared.dispatch_fixtures import (
    _seed_inbox_with_cursor,
    _spy_parse_lines,
    assert_cursor_miss_count,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)

_RunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]

NOW = datetime(2026, 6, 14, 12, 0, 0, tzinfo=UTC)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_orchestrate_dirs(tmp_config_dir: Path) -> Path:
    """Return tmp_path; state isolation is handled by the autouse fixture.

    Also creates the review-monitor directory so tests that seed monitor
    files can write them.
    """
    (tmp_config_dir / "review-monitor").mkdir(parents=True, exist_ok=True)
    return tmp_config_dir


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Return a workspace dir for sessions used in tests."""
    ws = tmp_path / "workspace" / "test-project"
    ws.mkdir(parents=True)
    return ws


@pytest.fixture
def captured_runner() -> tuple[
    list[list[str]],
    _RunnerFn,
]:
    """Provide a runner that records calls and returns success."""
    calls: list[list[str]] = []
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return completed

    # Returning the closure plus the calls list so tests can inspect both.
    return calls, _runner


@pytest.fixture
def fake_runner() -> tuple[list[list[str]], _RunnerFn]:
    """Yield (recorded_calls, runner_callable)."""
    calls: list[list[str]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    return calls, _runner


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session(
    session_id: str,
    workspace: Path,
    *,
    surface_ref: str | None = "fake-pane-1",
    status: SessionStatus = SessionStatus.ACTIVE,
) -> Session:
    return _make_daemon_session(
        id=session_id,
        name=f"test-client/fix-ci/{session_id}",
        client="test-client",
        origin=SessionOrigin.USER,
        status=status,
        workspace_path=workspace,
        surface_ref=surface_ref,
        worktree_path=None,
        started_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
    )


def _seed_dispatch_record(
    repo: str,
    pr_number: int,
    role: str,
    session_id: str,
) -> None:
    record = PRDispatchRecord(active={f"{repo}#{pr_number}|{role}": session_id})
    save_dispatch_record(record)


def _orchestrate_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Messages ``cw.orchestrate`` logged, ignoring other loggers' records."""
    return [r.getMessage() for r in caplog.records if r.name == "cw.orchestrate"]


def _seed_pr_merged(repo: str, pr_number: int, *, client: str = "test-client") -> str:
    event = record_event(
        OrchestratorEventType.PR_MERGED,
        {"client": client, "repo": repo, "pr_number": pr_number},
    )
    return event.id


def _write_monitor_file(
    review_monitor_dir: Path,
    repo: str,
    pr_number: int,
    *,
    status: str = "watching",
    role: str = "author",
    thread_status: dict[str, dict[str, bool]] | None = None,
    ci_status: str | None = None,
    mergeable: bool | None = None,
) -> Path:
    pr_key = f"{repo}#{pr_number}"
    pr_data: dict[str, object] = {
        "role": role,
        "repo": repo,
        "repo_path": "/tmp/some-repo",
        "pr_number": pr_number,
        "status": status,
        "thread_status": thread_status or {},
        "delta_findings": [],
    }
    if ci_status is not None:
        pr_data["ci_status"] = ci_status
    if mergeable is not None:
        pr_data["mergeable"] = mergeable
    payload = {"monitored": {pr_key: pr_data}, "completed": {}}
    filename = repo.replace("/", "--") + ".json"
    path = review_monitor_dir / filename
    path.write_text(json.dumps(payload, indent=2))
    return path


# ---------------------------------------------------------------------------
# Tests: retire_merged_prs
# ---------------------------------------------------------------------------


class TestRetireMergedPRs:
    def test_no_events_returns_empty_list(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """When there are no pr.merged events, retirement is a no-op."""
        _calls, runner = fake_runner
        retired = retire_merged_prs(runner=runner)
        assert retired == []

    def test_retires_correlated_session(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """A pr.merged event marks the correlated session COMPLETED."""
        # Set up state with one ACTIVE session linked via dispatch record.
        sess = _make_session("sess0001", workspace, surface_ref="pane-7")
        save_state(CwState(sessions=[sess]))
        _seed_dispatch_record("owner/repo", 42, "fix-ci", "sess0001")
        _seed_pr_merged("owner/repo", 42)

        calls, runner = fake_runner
        retired = retire_merged_prs(runner=runner)

        # Returned list contains the session ID.
        assert retired == ["sess0001"]

        # review_monitor.py was invoked with the right arguments.
        assert len(calls) == 1
        cmd = calls[0]
        assert "complete" in cmd
        assert "42" in cmd
        assert "owner/repo" in cmd

        # Session row was updated.
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "sess0001")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.HANDOFF
        assert updated.completed_at is not None

        # session.completed event was emitted.
        events = read_events(event_types=[OrchestratorEventType.SESSION_COMPLETED])
        assert len(events) == 1
        payload = events[0].payload
        assert payload["session_id"] == "sess0001"
        assert payload["reason"] == CompletionReason.HANDOFF.value
        assert payload["pr_number"] == 42
        assert payload["repo"] == "owner/repo"

    def test_idempotent_second_call_noop(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """A second tick with no new events returns empty and does no work."""
        sess = _make_session("sess0010", workspace)
        save_state(CwState(sessions=[sess]))
        _seed_dispatch_record("owner/repo", 9, "fix-ci", "sess0010")
        _seed_pr_merged("owner/repo", 9)

        calls, runner = fake_runner
        first = retire_merged_prs(runner=runner)
        assert first == ["sess0010"]
        assert len(calls) == 1

        # Second call: cursor advanced, nothing left to do.
        second = retire_merged_prs(runner=runner)
        assert second == []
        assert len(calls) == 1  # no additional review-monitor invocations

    def test_dispatch_record_entry_removed(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """The dispatch record entry is dropped after retirement."""
        sess = _make_session("sess0020", workspace)
        save_state(CwState(sessions=[sess]))
        _seed_dispatch_record("owner/repo", 11, "address-review", "sess0020")
        _seed_pr_merged("owner/repo", 11)

        _calls, runner = fake_runner
        retire_merged_prs(runner=runner)

        from cw.orchestrate import load_dispatch_record

        record = load_dispatch_record()
        assert record.active == {}

    def test_no_dispatch_match_only_calls_review_monitor(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """A merged PR with no correlated sessions still cleans monitor state."""
        save_state(CwState(sessions=[]))
        _seed_pr_merged("owner/other", 5)

        calls, runner = fake_runner
        retired = retire_merged_prs(runner=runner)

        assert retired == []
        assert len(calls) == 1

    def test_completed_session_skipped_but_record_dropped(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """An already-COMPLETED session is not re-closed but its record is removed."""
        sess = _make_session("sess0030", workspace, status=SessionStatus.COMPLETED)
        save_state(CwState(sessions=[sess]))
        _seed_dispatch_record("owner/repo", 14, "fix-ci", "sess0030")
        _seed_pr_merged("owner/repo", 14)

        _calls, runner = fake_runner
        retired = retire_merged_prs(runner=runner)

        assert retired == []

        from cw.orchestrate import load_dispatch_record

        assert load_dispatch_record().active == {}

    def test_invalid_pr_number_advances_cursor(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """A pr.merged event without a usable pr_number is skipped, cursor advances."""
        record_event(
            OrchestratorEventType.PR_MERGED,
            {"client": "test-client", "repo": "owner/repo", "pr_number": "bogus"},
        )

        calls, runner = fake_runner
        retired = retire_merged_prs(runner=runner)

        assert retired == []
        # review_monitor.py was NOT invoked because pr_number was invalid.
        assert calls == []

        # Second call is a no-op (cursor advanced).
        retired_second = retire_merged_prs(runner=runner)
        assert retired_second == []

    def test_missing_repo_warns_and_advances_cursor(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A pr.merged event without a repo warns in-lock and advances the cursor.

        The quiet pre-lock parse skips it, so the monitor is never invoked.
        """
        event_id = record_event(
            OrchestratorEventType.PR_MERGED,
            {"client": "test-client", "pr_number": 7},
        ).id

        calls, runner = fake_runner
        with caplog.at_level(logging.WARNING, logger="cw.orchestrate"):
            retired = retire_merged_prs(runner=runner)

        assert retired == []
        assert calls == []
        assert _orchestrate_messages(caplog) == [
            f"pr.merged event {event_id} missing repo field"
        ]

        caplog.clear()
        assert retire_merged_prs(runner=runner) == []
        assert _orchestrate_messages(caplog) == []

    def test_lost_cursor_replays_once_then_stays_quiet(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#4039: a lost retirement cursor with no pr.merged is re-pointed once."""
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T-1"})
        last = record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T-2"})
        dead = "deadbeef-0000-1111-2222-333333333333"
        advance_cursor(_RETIREMENT_CONSUMER, dead)
        calls, runner = fake_runner

        with caplog.at_level(logging.WARNING, logger="cw.events"):
            assert retire_merged_prs(runner=runner) == []
            assert retire_merged_prs(runner=runner) == []

        cursor = load_cursor(_RETIREMENT_CONSUMER)
        assert cursor != dead
        assert cursor == last.id
        assert_cursor_miss_count(caplog, 1)
        assert calls == []


# ---------------------------------------------------------------------------
# Tests: retire_merged_prs runs the review-monitor cleanup lock-free (#1232)
# ---------------------------------------------------------------------------


def _probing_runner(
    probes: list[tuple[bool, dict[str, SessionStatus]]],
    *,
    returncode: int = 0,
) -> _RunnerFn:
    """Runner recording (lock free?, on-disk statuses) at each invocation."""

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        statuses = {s.id: s.status for s in load_state().sessions}
        probes.append((probe_sessions_lock_free(), statuses))
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout="", stderr="boom"
        )

    return _runner


def _seed_merged_pr_session(session_id: str, workspace: Path, pr_number: int) -> None:
    sess = _make_session(session_id, workspace, surface_ref=None)
    save_state(CwState(sessions=[sess]))
    _seed_dispatch_record("owner/repo", pr_number, "fix-ci", session_id)
    _seed_pr_merged("owner/repo", pr_number)


class TestRetireMergedPrsMonitorCleanupOutsideLock:
    def test_monitor_cleanup_runs_with_sessions_lock_free(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """The review_monitor.py subprocess never runs under sessions_lock."""
        _seed_merged_pr_session("sess0101", workspace, 101)
        probes: list[tuple[bool, dict[str, SessionStatus]]] = []

        retired = retire_merged_prs(runner=_probing_runner(probes))

        assert retired == ["sess0101"]
        assert [lock_free for lock_free, _ in probes] == [True]

    def test_monitor_cleanup_runs_before_retirement(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """The cleanup still precedes retirement: the session is ACTIVE at call."""
        _seed_merged_pr_session("sess0102", workspace, 102)
        probes: list[tuple[bool, dict[str, SessionStatus]]] = []

        retire_merged_prs(runner=_probing_runner(probes))

        assert [statuses for _, statuses in probes] == [
            {"sess0102": SessionStatus.ACTIVE}
        ]
        updated = next(s for s in load_state().sessions if s.id == "sess0102")
        assert updated.status == SessionStatus.COMPLETED

    def test_failed_monitor_cleanup_still_retires(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A non-zero review_monitor.py exit is logged and retirement proceeds."""
        _seed_merged_pr_session("sess0103", workspace, 103)
        probes: list[tuple[bool, dict[str, SessionStatus]]] = []

        with caplog.at_level(logging.WARNING, logger="cw.orchestrate"):
            retired = retire_merged_prs(runner=_probing_runner(probes, returncode=1))

        assert retired == ["sess0103"]
        assert len(probes) == 1
        assert _orchestrate_messages(caplog) == [
            "review_monitor complete failed for owner/repo#103: boom"
        ]

    def test_lock_timeout_leaves_cursor_and_replays_event(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A bounded-lock timeout leaves the cursor unadvanced; the replay retires.

        The cleanup ran before the lock on the timed-out pass and runs again
        on the replay -- a repeat ``review_monitor.py complete`` is a no-op.
        """
        _seed_merged_pr_session("sess0104", workspace, 104)
        probes: list[tuple[bool, dict[str, SessionStatus]]] = []
        runner = _probing_runner(probes)

        def _timed_out_lock(**_kwargs: object) -> NoReturn:
            msg = "sessions lock busy"
            raise SessionsLockTimeoutError(
                msg, lock_path=tmp_orchestrate_dirs / "sessions.lock", waited_s=0.0
            )

        with monkeypatch.context() as patch:
            patch.setattr("cw.orchestrate.sessions_lock", _timed_out_lock)
            with pytest.raises(SessionsLockTimeoutError):
                retire_merged_prs(runner=runner)
        assert len(probes) == 1
        assert load_state().sessions[0].status == SessionStatus.ACTIVE

        assert retire_merged_prs(runner=runner) == ["sess0104"]
        assert len(probes) == 2
        assert retire_merged_prs(runner=runner) == []


# One event per row: (payload, in-lock parse accepts it).
_PR_MERGED_PARSE_CASES: list[tuple[dict[str, object], bool]] = [
    ({"repo": "owner/repo", "pr_number": 42}, True),
    ({"repo": "owner/repo", "pr_number": "43"}, True),
    ({"repo": "owner/repo", "pr_number": 44.0}, True),
    ({"repo": "owner/repo"}, True),
    ({"repo": "owner/repo", "pr_number": "bogus"}, False),
    ({"repo": "owner/repo", "pr_number": None}, False),
    ({"repo": "owner/repo", "pr_number": [45]}, False),
    ({"pr_number": 46}, False),
    ({"repo": "", "pr_number": 47}, False),
    ({"pr_number": "bogus"}, False),
]


class TestParsePrMergedEvent:
    def test_valid_event_returns_repo_and_pr_number(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        event = record_event(
            OrchestratorEventType.PR_MERGED, {"repo": "owner/repo", "pr_number": 42}
        )
        assert _parse_pr_merged_event(event) == ("owner/repo", 42)

    @pytest.mark.parametrize(
        "payload",
        [
            {"repo": "owner/repo", "pr_number": "bogus"},
            {"repo": "owner/repo", "pr_number": None},
            {"pr_number": 42},
            {"repo": "", "pr_number": 42},
        ],
        ids=["bogus-pr", "none-pr", "missing-repo", "empty-repo"],
    )
    def test_malformed_event_returns_none_quietly(
        self,
        tmp_orchestrate_dirs: Path,
        caplog: pytest.LogCaptureFixture,
        payload: dict[str, object],
    ) -> None:
        event = record_event(OrchestratorEventType.PR_MERGED, payload)
        with caplog.at_level(logging.DEBUG, logger="cw.orchestrate"):
            assert _parse_pr_merged_event(event) is None
        assert _orchestrate_messages(caplog) == []

    @pytest.mark.parametrize(("payload", "in_lock_accepts"), _PR_MERGED_PARSE_CASES)
    def test_parity_with_the_in_lock_parse(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
        caplog: pytest.LogCaptureFixture,
        payload: dict[str, object],
        in_lock_accepts: bool,
    ) -> None:
        """The quiet pre-lock parse accepts exactly what the in-lock parse does.

        In-lock acceptance is observed end to end: an accepted event retires
        the session correlated to the helper's ``(repo, pr_number)`` and logs
        no malformed-event warning; a rejected one warns and retires nothing.
        """
        event = record_event(OrchestratorEventType.PR_MERGED, payload)
        parsed = _parse_pr_merged_event(event)
        if parsed is not None:
            save_state(CwState(sessions=[_make_session("sess0200", workspace)]))
            _seed_dispatch_record(parsed[0], parsed[1], "fix-ci", "sess0200")

        calls, runner = fake_runner
        with caplog.at_level(logging.WARNING, logger="cw.orchestrate"):
            retired = retire_merged_prs(runner=runner)

        warned = any(
            f"pr.merged event {event.id}" in m for m in _orchestrate_messages(caplog)
        )
        assert (parsed is not None) is in_lock_accepts
        assert warned is not in_lock_accepts
        assert retired == (["sess0200"] if in_lock_accepts else [])
        assert len(calls) == (1 if in_lock_accepts else 0)


# ---------------------------------------------------------------------------
# Tests: _invoke_review_monitor_complete invocation hardening
# ---------------------------------------------------------------------------


class TestInvokeReviewMonitorComplete:
    def test_invoke_review_monitor_complete_uses_sys_executable(
        self,
        tmp_orchestrate_dirs: Path,
        fake_runner: tuple[list[list[str]], _RunnerFn],
    ) -> None:
        """The monitor is invoked as `sys.executable <script> ...`, not by path."""
        calls, runner = fake_runner

        result = _invoke_review_monitor_complete("owner/repo", 123, runner=runner)

        assert result is True
        assert calls[-1][0] == sys.executable
        assert calls[-1][1] == str(_REVIEW_MONITOR_SCRIPT)

    def test_invoke_review_monitor_complete_logs_oserror_not_raise(
        self,
        tmp_orchestrate_dirs: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An OSError from the runner is logged at WARNING and swallowed."""

        def _oserror_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            raise OSError(2, "No such file or directory")

        with caplog.at_level(logging.WARNING):
            result = _invoke_review_monitor_complete(
                "owner/repo", 123, runner=_oserror_runner
            )

        assert result is False
        assert any(
            str(_REVIEW_MONITOR_SCRIPT) in record.getMessage()
            and "No such file or directory" in record.getMessage()
            for record in caplog.records
        )


# ---------------------------------------------------------------------------
# CLI tests: cw orchestrate retire
# ---------------------------------------------------------------------------


class TestOrchestrateRetireCli:
    def test_no_sessions_retired(
        self,
        tmp_orchestrate_dirs: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """CLI prints 'No sessions retired.' when nothing was retired."""
        monkeypatch.setattr(
            "cw.cli.orchestrate.retire_merged_prs",
            lambda **_kw: [],
        )
        cli_runner = CliRunner()
        result = cli_runner.invoke(main, ["orchestrate", "retire"])
        assert result.exit_code == 0
        assert "No sessions retired." in result.output

    def test_sessions_retired_prints_ids(
        self,
        tmp_orchestrate_dirs: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """CLI lists retired session IDs when sessions were retired."""
        monkeypatch.setattr(
            "cw.cli.orchestrate.retire_merged_prs",
            lambda **_kw: ["sess-abc", "sess-def"],
        )
        cli_runner = CliRunner()
        result = cli_runner.invoke(main, ["orchestrate", "retire"])
        assert result.exit_code == 0
        assert "Retired 2 session(s)" in result.output
        assert "sess-abc" in result.output
        assert "sess-def" in result.output


# ---------------------------------------------------------------------------
# Tests: orchestrator_status
# ---------------------------------------------------------------------------


class TestOrchestratorStatus:
    def test_empty_state(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Snapshot of an empty system has empty lists, populated metadata."""
        snapshot = orchestrator_status()
        assert isinstance(snapshot, OrchestratorStatus)
        assert snapshot.pending_tickets == []
        assert snapshot.running_sessions == []
        assert snapshot.monitored_prs == []
        assert snapshot.recent_events == []
        # generated_at should be a recent UTC timestamp
        assert snapshot.generated_at.tzinfo is not None

    def test_includes_pending_ticket(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Pending dev-queue tickets show up in the snapshot."""
        add_ticket(
            TicketTask(
                ticket_id="GEN-100",
                client="test-client",
                priority=5,
                status=QueueItemStatus.PENDING,
            )
        )
        # A RUNNING task should NOT appear under pending_tickets.
        add_ticket(
            TicketTask(
                ticket_id="GEN-101",
                client="test-client",
                priority=1,
                status=QueueItemStatus.RUNNING,
            )
        )

        snapshot = orchestrator_status()
        ids = [t.ticket_id for t in snapshot.pending_tickets]
        assert "GEN-100" in ids
        assert "GEN-101" not in ids

    def test_includes_active_and_idle_sessions(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """ACTIVE and IDLE sessions appear; COMPLETED ones do not."""
        save_state(
            CwState(
                sessions=[
                    _make_session("a1", workspace, status=SessionStatus.ACTIVE),
                    _make_session("i1", workspace, status=SessionStatus.IDLE),
                    _make_session("c1", workspace, status=SessionStatus.COMPLETED),
                ]
            )
        )
        snapshot = orchestrator_status()
        ids = sorted(s.id for s in snapshot.running_sessions)
        assert ids == ["a1", "i1"]

    def test_includes_monitored_prs(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """PRs in review-monitor state show up with unresolved counts."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        _write_monitor_file(
            review_dir,
            "owner/repo",
            42,
            status="watching",
            thread_status={"t1": {"resolved": False}, "t2": {"resolved": True}},
        )
        snapshot = orchestrator_status()
        assert len(snapshot.monitored_prs) == 1
        pr = snapshot.monitored_prs[0]
        assert pr.repo == "owner/repo"
        assert pr.pr_number == 42
        assert pr.unresolved_threads == 1
        assert pr.status == "watching"

    def test_recent_events_capped(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """recent_events is bounded to the last 20 events."""
        # Emit 25 events to verify capping at 20.
        for i in range(25):
            record_event(
                OrchestratorEventType.TICKET_ENQUEUED,
                {"ticket_id": f"GEN-{i}"},
            )
        snapshot = orchestrator_status()
        assert len(snapshot.recent_events) == 20
        # Should be the LAST 20, so first should be GEN-5.
        assert snapshot.recent_events[0].payload["ticket_id"] == "GEN-5"
        assert snapshot.recent_events[-1].payload["ticket_id"] == "GEN-24"

    def test_last_tick_by_client_from_dispatch_tick_event(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """dispatch.tick event populates last_tick_by_client in the snapshot."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "test-client",
                "claimed": 1,
                "pending": 2,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
            },
        )
        snapshot = orchestrator_status()
        assert "test-client" in snapshot.last_tick_by_client
        tick = snapshot.last_tick_by_client["test-client"]
        assert tick.claimed == 1
        assert tick.pending == 2
        assert tick.running == 1
        assert tick.cap == 2
        assert tick.skip_reason == "none"
        assert tick.tick_at is not None

    def test_cli_orchestrate_status_collapses_dispatch_ticks(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Recent-events section aggregates consecutive dispatch.tick events;
        the raw event count line is unaffected."""
        for _ in range(3):
            record_event(OrchestratorEventType.DISPATCH_TICK, {"client": "test-client"})
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "GEN-100"})
        for _ in range(3):
            record_event(OrchestratorEventType.DISPATCH_TICK, {"client": "test-client"})

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "status"])
        assert result.exit_code == 0, result.output
        assert "Recent events:     7" in result.output
        assert result.output.count("dispatch.tick x3") == 2
        assert result.output.count("dispatch.tick") == 2

    def test_cli_orchestrate_status_raw_events_flag(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """--raw-events restores the unaggregated per-event stream with ids."""
        events = [
            record_event(OrchestratorEventType.DISPATCH_TICK, {"client": "test-client"})
            for _ in range(3)
        ]

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "status", "--raw-events"])
        assert result.exit_code == 0, result.output
        assert result.output.count("dispatch.tick") == 3
        for event in events:
            assert event.id in result.output

    def test_last_tick_by_client_multiple_clients(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Each client gets its own last_tick_by_client entry; latest event wins."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "client-a",
                "claimed": 1,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
            },
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "client-b",
                "claimed": 0,
                "pending": 3,
                "running": 0,
                "cap": 2,
                "skip_reason": "no_pending",
            },
        )
        # Second event for client-a — should overwrite the first
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "client-a",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "cap_full",
            },
        )
        snapshot = orchestrator_status()
        assert "client-a" in snapshot.last_tick_by_client
        assert "client-b" in snapshot.last_tick_by_client
        # Latest event for client-a wins
        assert snapshot.last_tick_by_client["client-a"].skip_reason == "cap_full"
        assert snapshot.last_tick_by_client["client-b"].skip_reason == "no_pending"

    def test_last_tick_by_client_empty_when_no_events(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """No DISPATCH_TICK events → last_tick_by_client is empty."""
        snapshot = orchestrator_status()
        assert snapshot.last_tick_by_client == {}

    def test_last_tick_skips_non_string_client(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK events with non-string client are ignored."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": 123,  # non-string — should be skipped
                "claimed": 1,
                "pending": 0,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
            },
        )
        snapshot = orchestrator_status()
        assert snapshot.last_tick_by_client == {}

    def test_last_tick_skips_bad_numeric_payload(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK events with non-castable numeric fields are skipped."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "bad-client",
                "claimed": "not-a-number",
                "pending": "also-not-a-number",
                "running": "nope",
                "cap": "nope",
                "skip_reason": "none",
            },
        )
        # The event has a valid client but bad numeric fields — raises
        # ValueError from int() which we catch and skip.
        snapshot = orchestrator_status()
        # Skipped due to ValueError — bad-client absent from map.
        assert "bad-client" not in snapshot.last_tick_by_client

    def test_load_monitored_prs_uses_monitored_key(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """_load_monitored_prs reads the 'monitored' key (not 'active')."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        _write_monitor_file(
            review_dir,
            "owner/repo",
            99,
            status="watching",
            role="author",
        )
        # After _write_monitor_file update, file uses 'monitored' key.
        # _load_monitored_prs must read it.
        snapshot = orchestrator_status()
        assert len(snapshot.monitored_prs) == 1
        assert snapshot.monitored_prs[0].pr_number == 99

    def test_monitored_pr_ci_status_and_mergeable_populated(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        """ci_status and mergeable are read from the monitor file when present."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        _write_monitor_file(
            review_dir, "owner/repo", 42, ci_status="success", mergeable=True
        )
        snapshot = orchestrator_status()
        assert len(snapshot.monitored_prs) == 1
        pr = snapshot.monitored_prs[0]
        assert pr.ci_status == "success"
        assert pr.mergeable is True

    def test_monitored_pr_ci_status_and_mergeable_none_when_absent(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        """When ci_status/mergeable absent from monitor file, fields are None."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        _write_monitor_file(review_dir, "owner/repo", 42)  # no new kwargs
        snapshot = orchestrator_status()
        pr = snapshot.monitored_prs[0]
        assert pr.ci_status is None
        assert pr.mergeable is None

    def test_monitored_pr_mergeable_false_preserved(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        """mergeable=False is preserved (not coerced to None by or-None patterns)."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        _write_monitor_file(review_dir, "owner/repo", 42, mergeable=False)
        snapshot = orchestrator_status()
        pr = snapshot.monitored_prs[0]
        assert pr.mergeable is False
        assert pr.ci_status is None

    def test_serialises_to_json(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """The snapshot round-trips through JSON cleanly."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        # ci_status/mergeable absent → None (backward compat)
        _write_monitor_file(review_dir, "owner/repo", 42)
        save_state(CwState(sessions=[_make_session("s1", workspace)]))
        snapshot = orchestrator_status()
        as_json = snapshot.model_dump_json()
        parsed = json.loads(as_json)

        assert "generated_at" in parsed
        assert "running_sessions" in parsed
        assert parsed["running_sessions"][0]["id"] == "s1"
        assert "monitored_prs" in parsed
        assert len(parsed["monitored_prs"]) == 1
        pr_json = parsed["monitored_prs"][0]
        # null guard: must serialize to null, not be excluded
        assert pr_json["ci_status"] is None
        assert pr_json["mergeable"] is None


# ---------------------------------------------------------------------------
# Tests: bounded status -- --limit, --since, monitored-PR cap (#2937)
# ---------------------------------------------------------------------------

_CURSOR_MISS = "not found in inbox; replaying from start"


def _tick(client: str, skip_reason: str) -> OrchestratorEvent:
    return record_event(
        OrchestratorEventType.DISPATCH_TICK,
        {
            "client": client,
            "claimed": 0,
            "pending": 1,
            "running": 0,
            "cap": 2,
            "skip_reason": skip_reason,
        },
    )


def _stage(session_id: str, stage: str) -> OrchestratorEvent:
    return record_event(
        OrchestratorEventType.STAGE_ENTERED,
        {"session_id": session_id, "ticket_id": "2937", "stage": stage},
    )


def _attention(session_id: str) -> OrchestratorEvent:
    return record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {"session_id": session_id, "paused_status": "dirty_worktree"},
    )


def _seed_status_history(workspace: Path) -> list[OrchestratorEvent]:
    """Stage, tick and attention events covering every derivation edge.

    Returns the events in inbox order. s1's stage is overwritten by a later
    one; s2's only stage is outside the §10.2 enum (hand-appended, as
    ``record_event`` rejects it); one attention flag is outside the 24h window
    and one belongs to a session no longer in state.
    """
    save_state(
        CwState(
            sessions=[
                _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                _make_session("s2", workspace, status=SessionStatus.ACTIVE),
            ]
        )
    )
    seeded = [_stage("s1", "s1_plan_reviewed"), _tick("client-a", "none")]
    with freeze_time(datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)):
        seeded.append(_attention("s1"))
    seeded.append(_stage("s1", "s2_impl_started"))
    off_enum = OrchestratorEvent(
        type=OrchestratorEventType.STAGE_ENTERED,
        payload={"session_id": "s2", "ticket_id": "2937", "stage": "s2_impl_startd"},
    )
    with inbox_path().open("a") as handle:
        handle.write(off_enum.model_dump_json() + "\n")
    seeded.extend(
        [
            off_enum,
            _tick("client-b", "no_pending"),
            _attention("s2"),
            _attention("reaped-session"),
            _tick("client-a", "cap_full"),
        ]
    )
    return seeded


def _live_attention_ids(events: list[OrchestratorEvent]) -> list[str]:
    """The attention oracle: recent flags for sessions still in state."""
    since = datetime.now(UTC) - timedelta(hours=24)
    live = {s.id for s in load_state().sessions}
    return [
        e.id
        for e in events
        if e.type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        and e.created_at >= since
        and e.payload.get("session_id") in live
    ]


def _assert_derived_from(
    snapshot: OrchestratorStatus, window: list[OrchestratorEvent]
) -> None:
    """Every derived field equals the unchanged pure functions over *window*."""
    expected_stage = _derive_last_stage_by_session(window)
    assert {s.id: s.last_stage for s in snapshot.running_sessions} == {
        sid: expected_stage.get(sid) for sid in ("s1", "s2")
    }
    assert snapshot.last_tick_by_client == _latest_tick_by_client(window)
    assert [e.id for e in snapshot.attention_events] == _live_attention_ids(window)


def _seed_monitored(review_dir: Path, count: int, *, unresolved_at: int) -> None:
    """*count* PRs in distinct repo files; only *unresolved_at* has a thread open."""
    for i in range(count):
        threads = {"t1": {"resolved": False}} if i == unresolved_at else None
        _write_monitor_file(review_dir, f"owner/repo{i:02d}", i, thread_status=threads)


class TestOrchestratorStatusBounds:
    def test_default_path_parity(
        self, tmp_orchestrate_dirs: Path, workspace: Path
    ) -> None:
        seeded = _seed_status_history(workspace)

        snapshot = orchestrator_status()

        assert {s.id: s.last_stage for s in snapshot.running_sessions} == {
            "s1": "s2_impl_started",
            "s2": None,
        }
        assert {c: t.skip_reason for c, t in snapshot.last_tick_by_client.items()} == {
            "client-a": "cap_full",
            "client-b": "no_pending",
        }
        assert [e.id for e in snapshot.attention_events] == [seeded[6].id]
        _assert_derived_from(snapshot, read_events())
        assert snapshot.events_since is None
        assert snapshot.recent_events_total == len(seeded)

    def test_since_window_parity(
        self, tmp_orchestrate_dirs: Path, workspace: Path
    ) -> None:
        seeded = _seed_status_history(workspace)
        cursor_index = 3  # s1's second stage: the window loses it
        cursor = seeded[cursor_index].id

        snapshot = orchestrator_status(since=cursor)

        window = read_events()[cursor_index + 1 :]
        _assert_derived_from(snapshot, window)
        assert {s.id: s.last_stage for s in snapshot.running_sessions} == {
            "s1": None,
            "s2": None,
        }
        assert snapshot.events_since == cursor
        assert [e.id for e in snapshot.recent_events] == [e.id for e in window]

    @pytest.mark.parametrize(
        ("cursor_index", "kept_seeded_attention"),
        [(5, [6]), (7, [])],
        ids=["cursor-on-client-b-tick", "cursor-after-live-attention"],
    )
    def test_since_window_drops_pre_cursor_ticks_and_attention(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
        cursor_index: int,
        kept_seeded_attention: list[int],
    ) -> None:
        """Literal window semantics for ticks and attention (not the pure functions).

        Seeded order: 5 is client-b's only tick, 6 is s2's live attention, 7 is
        an attention flag for a session no longer in state, 8 is client-a's
        later tick. A live flag for s1 is appended after the seed (index 9).
        Under a cursor at index 5 or later, client-b has no tick in the window
        and, for the later cursor, s2's pre-cursor live flag is dropped. A full
        inbox derivation would keep both, so this fails if the window widens.
        """
        seeded = _seed_status_history(workspace)
        seeded.append(_attention("s1"))
        cursor = seeded[cursor_index].id

        snapshot = orchestrator_status(since=cursor)

        assert set(snapshot.last_tick_by_client) == {"client-a"}
        assert "client-b" not in snapshot.last_tick_by_client
        assert snapshot.last_tick_by_client["client-a"].skip_reason == "cap_full"
        expected_attention = [seeded[i].id for i in kept_seeded_attention]
        expected_attention.append(seeded[9].id)
        assert [e.id for e in snapshot.attention_events] == expected_attention
        assert len(snapshot.attention_events) == len(kept_seeded_attention) + 1
        assert snapshot.recent_events_total == len(seeded) - cursor_index - 1

    def test_recent_events_total_default_counts_whole_inbox(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        for i in range(25):
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})

        snapshot = orchestrator_status()

        assert len(snapshot.recent_events) == 20
        assert snapshot.recent_events_total == len(read_events()) == 25

    def test_recent_events_total_under_since_is_window_size(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        events = [
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})
            for i in range(25)
        ]
        k = 9

        few = orchestrator_status(since=events[k].id, events_limit=3)
        many = orchestrator_status(since=events[k].id, events_limit=20)

        assert few.recent_events_total == many.recent_events_total == 25 - (k + 1)
        assert [e.payload["ticket_id"] for e in few.recent_events] == [
            "T-22",
            "T-23",
            "T-24",
        ]
        assert len(many.recent_events) == 15

    def test_unknown_since_replays_from_start_bounded_by_limit(
        self, tmp_orchestrate_dirs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        for i in range(25):
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})

        with caplog.at_level(logging.WARNING, logger="cw.events"):
            snapshot = orchestrator_status(since="0" * 16, events_limit=4)

        assert snapshot.recent_events_total == 25
        assert len(snapshot.recent_events) == 4
        assert snapshot.recent_events[-1].payload["ticket_id"] == "T-24"
        assert snapshot.events_since == "0" * 16
        misses = [r for r in caplog.records if _CURSOR_MISS in r.getMessage()]
        assert len(misses) == 1

    def test_events_limit_three_and_zero(self, tmp_orchestrate_dirs: Path) -> None:
        for i in range(25):
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})

        three = orchestrator_status(events_limit=3)
        zero = orchestrator_status(events_limit=0)

        assert [e.payload["ticket_id"] for e in three.recent_events] == [
            "T-22",
            "T-23",
            "T-24",
        ]
        assert three.recent_events_total == 25
        assert zero.recent_events == []
        assert zero.recent_events_total == 25

    def test_monitored_prs_capped_at_fifty_by_default(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 60, unresolved_at=59)

        snapshot = orchestrator_status()

        assert len(snapshot.monitored_prs) == 50
        assert snapshot.monitored_prs_total == 60
        # The PR with an open thread sorts last by filename but survives the cap.
        assert snapshot.monitored_prs[0].repo == "owner/repo59"
        assert [p.repo for p in snapshot.monitored_prs[1:3]] == [
            "owner/repo00",
            "owner/repo01",
        ]

    def test_monitored_prs_unbounded_and_explicit_limit(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 60, unresolved_at=59)

        unbounded = orchestrator_status(pr_limit=None)
        ten = orchestrator_status(pr_limit=10)

        assert len(unbounded.monitored_prs) == 60
        assert unbounded.monitored_prs_total == 60
        # No cap, no reordering: glob order is kept.
        assert unbounded.monitored_prs[-1].repo == "owner/repo59"
        assert len(ten.monitored_prs) == 10
        assert ten.monitored_prs_total == 60
        assert [p.repo for p in ten.monitored_prs[:2]] == [
            "owner/repo59",
            "owner/repo00",
        ]

    def test_monitored_prs_under_cap_total_equals_len(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 3, unresolved_at=1)

        snapshot = orchestrator_status()

        assert snapshot.monitored_prs_total == len(snapshot.monitored_prs) == 3

    def test_since_reads_only_the_window(
        self, tmp_orchestrate_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A large inbox costs the post-cursor window, not history, under --since."""
        cursor, newer_ids = _seed_inbox_with_cursor(300, 5)
        parsed = _spy_parse_lines(monkeypatch)

        def no_full_read(*_args: object, **_kwargs: object) -> NoReturn:
            msg = "read_events must not be used under --since"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.orchestrate.read_events", no_full_read)

        snapshot = orchestrator_status(since=cursor)

        assert sum(parsed) == 5
        assert snapshot.recent_events_total == 5
        assert [e.id for e in snapshot.recent_events] == newer_ids


class TestOrchestrateStatusBoundsCli:
    def test_json_carries_new_fields_and_old_keys(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        first = record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T"})
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "U"})

        runner = CliRunner()
        plain = runner.invoke(main, ["orchestrate", "status", "--json"])
        since = runner.invoke(
            main, ["orchestrate", "status", "--json", "--since", first.id]
        )

        assert plain.exit_code == 0, plain.output
        payload = json.loads(plain.output)
        assert set(OrchestratorStatus.model_fields) <= set(payload)
        assert {
            "generated_at",
            "pending_tickets",
            "running_sessions",
            "monitored_prs",
            "recent_events",
            "attention_events",
            "total_cost_by_client",
            "last_tick_by_client",
        } <= set(payload)
        assert payload["events_since"] is None
        assert payload["recent_events_total"] == 2
        assert payload["monitored_prs_total"] == 0
        assert since.exit_code == 0, since.output
        since_payload = json.loads(since.output)
        assert since_payload["events_since"] == first.id
        assert since_payload["recent_events_total"] == 1

    def test_limit_and_pr_options_accepted(self, tmp_orchestrate_dirs: Path) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 3, unresolved_at=2)
        for i in range(4):
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})

        runner = CliRunner()
        capped = runner.invoke(
            main,
            ["orchestrate", "status", "--json", "--limit", "2", "--pr-limit", "1"],
        )
        every = runner.invoke(main, ["orchestrate", "status", "--json", "--all-prs"])
        zero = runner.invoke(main, ["orchestrate", "status", "--json", "--limit", "0"])

        assert zero.exit_code == 0, zero.output
        zero_payload = json.loads(zero.output)
        assert zero_payload["recent_events"] == []
        assert zero_payload["recent_events_total"] == 4
        assert capped.exit_code == 0, capped.output
        capped_payload = json.loads(capped.output)
        assert len(capped_payload["recent_events"]) == 2
        assert capped_payload["recent_events_total"] == 4
        assert [p["repo"] for p in capped_payload["monitored_prs"]] == ["owner/repo02"]
        assert capped_payload["monitored_prs_total"] == 3
        assert every.exit_code == 0, every.output
        assert len(json.loads(every.output)["monitored_prs"]) == 3

    @pytest.mark.parametrize(
        "args",
        [["--pr-limit", "0"], ["--limit", "-1"]],
        ids=["pr-limit-zero", "limit-negative"],
    )
    def test_out_of_range_rejected(
        self, tmp_orchestrate_dirs: Path, args: list[str]
    ) -> None:
        result = CliRunner().invoke(main, ["orchestrate", "status", *args])

        assert result.exit_code == 2
        assert "Invalid value" in result.output

    def test_pr_limit_with_all_prs_is_usage_error(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        result = CliRunner().invoke(
            main, ["orchestrate", "status", "--pr-limit", "5", "--all-prs"]
        )

        assert result.exit_code == 2
        assert "--pr-limit and --all-prs are mutually exclusive." in result.output

    def test_human_output_shows_truncation(self, tmp_orchestrate_dirs: Path) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 60, unresolved_at=0)
        for i in range(25):
            record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": f"T-{i}"})

        result = CliRunner().invoke(main, ["orchestrate", "status"])

        assert result.exit_code == 0, result.output
        assert "Monitored PRs:     50 of 60 (use --all-prs for all)" in result.output
        assert "Recent events:     20 of 25" in result.output
        assert "events since" not in result.output

    def test_human_output_untruncated_is_unchanged(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _seed_monitored(tmp_orchestrate_dirs / "review-monitor", 2, unresolved_at=0)
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T"})

        result = CliRunner().invoke(main, ["orchestrate", "status"])

        assert result.exit_code == 0, result.output
        assert "Monitored PRs:     2\n" in result.output
        assert "Recent events:     1\n" in result.output
        assert "--all-prs" not in result.output

    def test_human_output_notes_since_window(self, tmp_orchestrate_dirs: Path) -> None:
        first = record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T"})
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "U"})

        result = CliRunner().invoke(
            main, ["orchestrate", "status", "--since", first.id]
        )

        assert result.exit_code == 0, result.output
        assert (
            f"(events since {first.id}; last_stage and last tick reflect only"
            " that window)"
        ) in result.output

    def test_help_documents_caps_and_since_window(self) -> None:
        result = CliRunner().invoke(main, ["orchestrate", "status", "--help"])

        assert result.exit_code == 0, result.output
        text = " ".join(result.output.split())
        assert "Maximum number of monitored PRs listed (default 50)." in text
        assert (
            "PRs being monitored (capped at 50, see --pr-limit and --all-prs)" in text
        )
        assert (
            "The event log is scanned backward from the end, so cost scales with"
            " the events after the id, not with total history." in text
        )
        assert "last_stage and last_tick then reflect only that window." in text


class TestMonitoredPrPrStateOverlay:
    """_load_monitored_prs overlays a fresh persisted pr_state.mergeable onto
    the review-monitor JSON value (GitHub #975)."""

    def test_fresh_task_pr_state_mergeable_overlays_true(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        repo = "owner/repo"
        pr_number = 42
        _write_monitor_file(review_dir, repo, pr_number, mergeable=False)

        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-1",
            client="test-client",
            pr_url=github_pr_url(repo, pr_number),
            pr_state=PrState(
                mergeable="MERGEABLE", hydrated_at=now - timedelta(seconds=10)
            ),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        monitored = _load_monitored_prs()
        assert len(monitored) == 1
        assert monitored[0].mergeable is True
        # ci_status is left exactly as review-monitor reported it (None here).
        assert monitored[0].ci_status is None

    def test_fresh_task_pr_state_conflicting_overlays_false(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        repo = "owner/repo"
        pr_number = 43
        _write_monitor_file(review_dir, repo, pr_number, mergeable=True)

        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-2",
            client="test-client",
            pr_url=github_pr_url(repo, pr_number),
            pr_state=PrState(
                mergeable="CONFLICTING", hydrated_at=now - timedelta(seconds=10)
            ),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        monitored = _load_monitored_prs()
        assert len(monitored) == 1
        assert monitored[0].mergeable is False

    def test_stale_pr_state_leaves_json_value_unchanged(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        repo = "owner/repo"
        pr_number = 44
        _write_monitor_file(review_dir, repo, pr_number, mergeable=True)

        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-3",
            client="test-client",
            pr_url=github_pr_url(repo, pr_number),
            pr_state=PrState(
                mergeable="CONFLICTING", hydrated_at=now - timedelta(seconds=300)
            ),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        monitored = _load_monitored_prs()
        assert len(monitored) == 1
        assert monitored[0].mergeable is True

    def test_no_matching_task_leaves_json_value_unchanged(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        repo = "owner/repo"
        pr_number = 45
        _write_monitor_file(review_dir, repo, pr_number, mergeable=False)

        monitored = _load_monitored_prs()
        assert len(monitored) == 1
        assert monitored[0].mergeable is False

    def test_fresh_watched_pr_state_overlays_correctly(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        """A WatchedPr (not a TicketTask) supplying the fresh pr_state for the
        same (repo, pr_number) also overlays correctly."""
        review_dir = tmp_orchestrate_dirs / "review-monitor"
        repo = "owner/repo"
        pr_number = 46
        _write_monitor_file(review_dir, repo, pr_number, mergeable=False)

        now = datetime.now(UTC)
        watched = WatchedPr(
            pr_url=github_pr_url(repo, pr_number),
            repo=repo,
            pr_number=pr_number,
            source="cli",
            client="test-client",
            pr_state=PrState(
                mergeable="MERGEABLE",
                hydrated_at=now - timedelta(seconds=10),
            ),
        )
        save_dev_queue(DevQueueStore(watched_prs=[watched]))

        monitored = _load_monitored_prs()
        assert len(monitored) == 1
        assert monitored[0].mergeable is True


# ---------------------------------------------------------------------------
# Tests: orchestrator_workers
# ---------------------------------------------------------------------------


def _make_worker(
    session_id: str,
    workspace: Path,
    *,
    branch: str | None = "feat/x",
    parent_id: str | None = None,
    status: SessionStatus = SessionStatus.ACTIVE,
) -> Session:
    return Session(
        id=session_id,
        name=f"test-client/impl/{session_id}",
        client="test-client",
        purpose=SessionPurpose.IMPL,
        status=status,
        workspace_path=workspace,
        surface_ref=f"pane-{session_id}",
        branch=branch,
        started_at=datetime(2025, 3, 1, 10, 0, 0, tzinfo=UTC),
        parent_session_id=parent_id,
    )


class TestOrchestratorWorkers:
    def test_no_workers_returns_empty(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """orchestrator_workers on a session with no workers returns empty lists."""
        orch = _make_session("orch01", workspace)
        save_state(CwState(sessions=[orch]))

        present, missing = orchestrator_workers("orch01")
        assert present == []
        assert missing == []

    def test_no_workers_cli_exits_zero_human(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """cw orchestrate workers <id> with no workers: exit 0, empty output."""
        orch = _make_session("orch02", workspace)
        save_state(CwState(sessions=[orch]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch02"])
        assert result.exit_code == 0
        assert result.output.strip() == ""

    def test_no_workers_cli_exits_zero_json(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """cw orchestrate workers --json with no workers: exit 0, empty JSON array."""
        orch = _make_session("orch03", workspace)
        save_state(CwState(sessions=[orch]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch03", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data == []

    def test_workers_present_returned(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Workers in state appear in present list with correct fields."""
        orch = _make_session("orch10", workspace)
        orch.worker_session_ids = ["wrk01", "wrk02"]
        worker1 = _make_worker("wrk01", workspace, parent_id="orch10", branch="feat/a")
        worker2 = _make_worker("wrk02", workspace, parent_id="orch10", branch="feat/b")
        save_state(CwState(sessions=[orch, worker1, worker2]))

        present, missing = orchestrator_workers("orch10")
        assert len(present) == 2
        assert missing == []
        ids = {w.id for w in present}
        assert ids == {"wrk01", "wrk02"}
        for w in present:
            assert isinstance(w, WorkerEntry)
            assert w.status == "active"
            assert w.branch is not None
            # _last_activity falls back to started_at when no other timestamps
            # are set; _make_worker pins that to a fixed value.
            assert w.last_activity == datetime(2025, 3, 1, 10, 0, 0, tzinfo=UTC)

    def test_missing_worker_labelled(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """A worker ID not in state appears as a MissingWorkerEntry."""
        orch = _make_session("orch11", workspace)
        orch.worker_session_ids = ["wrk10", "ghost99"]
        worker = _make_worker("wrk10", workspace, parent_id="orch11")
        save_state(CwState(sessions=[orch, worker]))

        present, missing = orchestrator_workers("orch11")
        assert len(present) == 1
        assert present[0].id == "wrk10"
        assert len(missing) == 1
        assert isinstance(missing[0], MissingWorkerEntry)
        assert missing[0].id == "ghost99"
        assert missing[0].missing is True

    def test_missing_worker_in_human_output(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Human output labels missing workers as 'status=missing'."""
        orch = _make_session("orch12", workspace)
        orch.worker_session_ids = ["ghost88"]
        save_state(CwState(sessions=[orch]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch12"])
        assert result.exit_code == 0
        assert "ghost88" in result.output
        assert "missing" in result.output

    def test_missing_worker_in_json_output(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """JSON output includes missing sentinel for deleted worker sessions."""
        orch = _make_session("orch13", workspace)
        orch.worker_session_ids = ["ghost77"]
        save_state(CwState(sessions=[orch]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch13", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert len(data) == 1
        assert data[0]["id"] == "ghost77"
        assert data[0]["missing"] is True

    def test_json_output_round_trips_present_worker(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """--json output for present workers contains expected keys."""
        orch = _make_session("orch14", workspace)
        orch.worker_session_ids = ["wrk20"]
        worker = _make_worker("wrk20", workspace, parent_id="orch14", branch="feat/z")
        save_state(CwState(sessions=[orch, worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch14", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert len(data) == 1
        entry = data[0]
        assert entry["id"] == "wrk20"
        assert entry["status"] == "active"
        assert entry["branch"] == "feat/z"
        assert "last_activity" in entry
        assert "missing" not in entry

    def test_unknown_orchestrator_exits_nonzero(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Unknown orchestrator ID raises CwError; CLI exits nonzero."""
        save_state(CwState(sessions=[]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "no-such-id"])
        assert result.exit_code != 0
        assert "no-such-id" in result.output

    def test_unknown_orchestrator_error_direct(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """orchestrator_workers raises CwError for unknown ID."""
        save_state(CwState(sessions=[]))

        with pytest.raises(CwError, match="no-such-id"):
            orchestrator_workers("no-such-id")

    def test_lookup_by_name(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """orchestrate workers accepts session name as well as ID."""
        orch = _make_session("orch15", workspace)
        save_state(CwState(sessions=[orch]))

        # Use the name field for lookup (set by _make_session).
        present, missing = orchestrator_workers(orch.name)
        assert present == []
        assert missing == []

    def test_worker_branch_none_shown_in_human_output(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """A worker with branch=None shows '(none)' in human output."""
        orch = _make_session("orch16", workspace)
        orch.worker_session_ids = ["wrk30"]
        worker = _make_worker("wrk30", workspace, parent_id="orch16", branch=None)
        save_state(CwState(sessions=[orch, worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "workers", "orch16"])
        assert result.exit_code == 0
        assert "(none)" in result.output


# ---------------------------------------------------------------------------
# Tests: orchestrator_parent
# ---------------------------------------------------------------------------


class TestOrchestratorParent:
    def test_no_parent_returns_none(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Worker with no parent_session_id returns None from orchestrator_parent."""
        worker = _make_worker("wrk50", workspace)
        save_state(CwState(sessions=[worker]))

        result = orchestrator_parent("wrk50")
        assert result is None

    def test_no_parent_cli_human_prints_no_parent(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """cw orchestrate parent <id> with no parent: exits 0, prints 'no parent'."""
        worker = _make_worker("wrk51", workspace)
        save_state(CwState(sessions=[worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "parent", "wrk51"])
        assert result.exit_code == 0
        assert "no parent" in result.output

    def test_no_parent_cli_json_prints_null(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """cw orchestrate parent --json with no parent: exits 0, prints 'null'."""
        worker = _make_worker("wrk52", workspace)
        save_state(CwState(sessions=[worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "parent", "wrk52", "--json"])
        assert result.exit_code == 0
        assert result.output.strip() == "null"

    def test_parent_resolved_correctly(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Worker with parent_session_id resolves to the parent session."""
        orch = _make_session("orch50", workspace)
        orch.worker_session_ids = ["wrk60"]
        worker = _make_worker("wrk60", workspace, parent_id="orch50")
        save_state(CwState(sessions=[orch, worker]))

        entry = orchestrator_parent("wrk60")
        assert entry is not None
        assert entry.id == "orch50"
        assert entry.status == "active"

    def test_parent_json_output_round_trips(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """--json output for parent contains expected keys."""
        orch = _make_session("orch51", workspace)
        orch.worker_session_ids = ["wrk61"]
        worker = _make_worker("wrk61", workspace, parent_id="orch51")
        save_state(CwState(sessions=[orch, worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "parent", "wrk61", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["id"] == "orch51"
        assert data["status"] == "active"
        assert "surface_ref" in data

    def test_missing_parent_exits_nonzero(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Worker whose parent has been deleted: CwError, CLI exits nonzero."""
        worker = _make_worker("wrk70", workspace, parent_id="deleted-parent")
        save_state(CwState(sessions=[worker]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "parent", "wrk70"])
        assert result.exit_code != 0
        # Both substrings should appear: the missing parent ID is named, and
        # the user is told it's not found. Disjunction would mask a regression
        # where one of the two was dropped from the message.
        assert "deleted-parent" in result.output
        assert "not found" in result.output

    def test_missing_parent_raises_cwerror_direct(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """orchestrator_parent raises CwError (not crashes) for missing parent."""
        worker = _make_worker("wrk71", workspace, parent_id="gone-parent")
        save_state(CwState(sessions=[worker]))

        with pytest.raises(CwError, match="gone-parent"):
            orchestrator_parent("wrk71")

    def test_unknown_worker_exits_nonzero(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Unknown worker ID raises CwError; CLI exits nonzero."""
        save_state(CwState(sessions=[]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "parent", "no-such-worker"])
        assert result.exit_code != 0
        assert "no-such-worker" in result.output

    def test_lookup_worker_by_name(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """orchestrate parent accepts session name as well as ID."""
        orch = _make_session("orch52", workspace)
        orch.worker_session_ids = ["wrk80"]
        worker = _make_worker("wrk80", workspace, parent_id="orch52")
        save_state(CwState(sessions=[orch, worker]))

        # Lookup worker by name.
        entry = orchestrator_parent(worker.name)
        assert entry is not None
        assert entry.id == "orch52"

    def test_parent_handles_none_surface_ref(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """ParentEntry.surface_ref is None when the parent session has no surface."""
        orch = _make_session("orch53", workspace, surface_ref=None)
        orch.worker_session_ids = ["wrk81"]
        worker = _make_worker("wrk81", workspace, parent_id="orch53")
        save_state(CwState(sessions=[orch, worker]))

        entry = orchestrator_parent("wrk81")
        assert entry is not None
        assert entry.surface_ref is None


# ---------------------------------------------------------------------------
# Tests: last_stage derivation from stage events (issue #173)
# ---------------------------------------------------------------------------


class TestRunningSessionLastStage:
    def test_running_session_last_stage_picks_most_recent(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Last STAGE_ENTERED event wins per session_id."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                    _make_session("s2", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s1_plan_reviewed",
                "started_at": "2026-05-23T13:00:00Z",
            },
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:01:00Z",
            },
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s2",
                "ticket_id": "174",
                "stage": "s1_plan_generated",
                "started_at": "2026-05-23T13:02:00Z",
            },
        )

        snapshot = orchestrator_status()
        by_id = {s.id: s for s in snapshot.running_sessions}
        assert by_id["s1"].last_stage == "s2_impl_started"
        assert by_id["s2"].last_stage == "s1_plan_generated"

    def test_running_session_last_stage_none_when_no_events(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """A running session with no stage events has last_stage=None."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        snapshot = orchestrator_status()
        assert len(snapshot.running_sessions) == 1
        assert snapshot.running_sessions[0].last_stage is None

    def test_running_session_last_stage_ignores_completed_session_events(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """COMPLETED sessions don't appear in running_sessions even with events."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                    _make_session("c1", workspace, status=SessionStatus.COMPLETED),
                ]
            )
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:00:00Z",
            },
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "c1",
                "ticket_id": "172",
                "stage": "done",
                "started_at": "2026-05-23T13:01:00Z",
            },
        )

        snapshot = orchestrator_status()
        ids = [s.id for s in snapshot.running_sessions]
        assert "c1" not in ids
        by_id = {s.id: s for s in snapshot.running_sessions}
        assert by_id["s1"].last_stage == "s2_impl_started"

    def test_running_session_last_stage_ignores_non_stage_events(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """PR_MERGED and other non-stage events don't redefine last_stage."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s1_plan_reviewed",
                "started_at": "2026-05-23T13:00:00Z",
            },
        )
        record_event(
            OrchestratorEventType.PR_MERGED,
            {"session_id": "s1", "pr_number": 42},
        )

        snapshot = orchestrator_status()
        by_id = {s.id: s for s in snapshot.running_sessions}
        assert by_id["s1"].last_stage == "s1_plan_reviewed"

    def test_running_session_last_stage_handles_errored_event(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """STAGE_ERRORED is deliberately ignored when deriving last_stage."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:00:00Z",
            },
        )
        record_event(
            OrchestratorEventType.STAGE_ERRORED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:01:00Z",
                "error_kind": "agent_block",
            },
        )

        snapshot = orchestrator_status()
        by_id = {s.id: s for s in snapshot.running_sessions}
        assert by_id["s1"].last_stage == "s2_impl_started"

    def test_running_session_last_stage_ignores_stage_outside_enum(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """A STAGE_ENTERED stage outside the §10.2 enum renders as None (#2429).

        Since #2443, ``record_event`` itself rejects an out-of-enum stage for
        every caller (CLI and internal alike), so this out-of-set value can no
        longer arrive via a live producer call -- only via historical or
        hand-edited inbox data written before that record-time gate existed
        (or a direct edit of the inbox file). This test simulates exactly
        that: it appends the event straight to the inbox JSONL, bypassing
        ``record_event`` entirely, to prove the render-time consumer filter
        (``_derive_last_stage_by_session``) still degrades such a value to
        ``None`` as defense-in-depth.
        """
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        event = OrchestratorEvent(
            type=OrchestratorEventType.STAGE_ENTERED,
            payload={
                "session_id": "s1",
                "ticket_id": "2429",
                "stage": "s2_impl_startd",
                "started_at": "2026-09-26T13:00:00Z",
            },
        )
        inbox = inbox_path()
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a") as f:
            f.write(event.model_dump_json() + "\n")

        snapshot = orchestrator_status()
        by_id = {s.id: s for s in snapshot.running_sessions}
        assert by_id["s1"].last_stage is None


# ---------------------------------------------------------------------------
# Tests: _aggregate_feed (relocated from cw.board -- issue #854)
# ---------------------------------------------------------------------------


class TestAggregateFeed:
    def test_consecutive_ticks_collapse(self) -> None:
        events = [
            OrchestratorEvent(type=OrchestratorEventType.DISPATCH_TICK, created_at=NOW),
            OrchestratorEvent(
                type=OrchestratorEventType.DISPATCH_TICK,
                created_at=NOW + timedelta(minutes=1),
            ),
            OrchestratorEvent(
                type=OrchestratorEventType.DISPATCH_TICK,
                created_at=NOW + timedelta(minutes=2),
            ),
        ]
        result = _aggregate_feed(events)
        assert len(result) == 1
        assert "x3" in result[0].text
        assert "2m" in result[0].text

    def test_non_tick_breaks_run(self) -> None:
        events = [
            OrchestratorEvent(type=OrchestratorEventType.DISPATCH_TICK, created_at=NOW),
            OrchestratorEvent(
                type=OrchestratorEventType.DISPATCH_TICK,
                created_at=NOW + timedelta(minutes=1),
            ),
            OrchestratorEvent(
                type=OrchestratorEventType.SESSION_NEEDS_ATTENTION,
                created_at=NOW + timedelta(minutes=2),
            ),
            OrchestratorEvent(
                type=OrchestratorEventType.DISPATCH_TICK,
                created_at=NOW + timedelta(minutes=3),
            ),
        ]
        result = _aggregate_feed(events)
        texts = [e.text for e in result]
        assert any("x2" in t for t in texts)
        assert any("x1" in t for t in texts)

    def test_single_tick_exact_label(self) -> None:
        events = [
            OrchestratorEvent(type=OrchestratorEventType.DISPATCH_TICK, created_at=NOW)
        ]
        result = _aggregate_feed(events)
        assert result[0].text == "dispatch.tick x1 over 0m"

    def test_event_summary_input_collapses_identically(self) -> None:
        """_aggregate_feed must behave identically over EventSummary input --
        the Protocol generalization exists precisely so status.recent_events
        (a list[EventSummary]) can be aggregated without a bulk conversion
        through OrchestratorEvent."""
        events = [
            EventSummary(
                id=f"evt-{i}",
                type=OrchestratorEventType.DISPATCH_TICK.value,
                created_at=NOW + timedelta(minutes=i),
            )
            for i in range(3)
        ]
        result = _aggregate_feed(events)
        assert len(result) == 1
        assert result[0].text == "dispatch.tick x3 over 2m"

    def test_passthrough_entry_carries_id_tick_summary_does_not(self) -> None:
        events = [
            EventSummary(
                id="evt-tick-1",
                type=OrchestratorEventType.DISPATCH_TICK.value,
                created_at=NOW,
            ),
            EventSummary(
                id="evt-attn-1",
                type=OrchestratorEventType.SESSION_NEEDS_ATTENTION.value,
                created_at=NOW + timedelta(minutes=1),
            ),
        ]
        result = _aggregate_feed(events)
        assert len(result) == 2
        assert result[0].id is None
        assert result[1].id == "evt-attn-1"


# ---------------------------------------------------------------------------
# Tests: CLI orchestrate status surfaces last_stage (issue #173)
# ---------------------------------------------------------------------------


class TestCliOrchestrateStatusLastStage:
    def test_cli_orchestrate_status_includes_last_stage(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Running-sessions section includes last_stage=<value> when set."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )
        record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "s1",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:00:00Z",
            },
        )

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "status"])
        assert result.exit_code == 0, result.output
        assert "last_stage=s2_impl_started" in result.output

    def test_cli_orchestrate_status_omits_last_stage_when_none(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Sessions with no stage events show placeholder in last_stage field."""
        save_state(
            CwState(
                sessions=[
                    _make_session("s1", workspace, status=SessionStatus.ACTIVE),
                ]
            )
        )

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "status"])
        assert result.exit_code == 0, result.output
        expected = "last_stage=(none — no stage events recorded for this session)"
        assert expected in result.output


# ---------------------------------------------------------------------------
# clear_completed_pr_sessions
# ---------------------------------------------------------------------------


class TestClearCompletedPrSessions:
    def test_removes_completed_session_dispatch_key(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Dispatch keys for completed sessions are removed."""
        dispatch_key = "owner/repo#42|fix-ci"
        session_id = "abc12345"
        record = PRDispatchRecord(active={dispatch_key: session_id})
        save_dispatch_record(record)

        state = CwState(
            sessions=[
                Session(
                    id=session_id,
                    name="myproject/fix-ci-42",
                    client="myproject",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.COMPLETED,
                    workspace_path=workspace,
                )
            ]
        )

        clear_completed_pr_sessions(state)

        from cw.orchestrate import load_dispatch_record

        updated = load_dispatch_record()
        assert dispatch_key not in updated.active

    def test_retains_active_session_dispatch_key(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Dispatch keys for non-completed sessions are kept."""
        dispatch_key = "owner/repo#99|address-review"
        session_id = "def67890"
        record = PRDispatchRecord(active={dispatch_key: session_id})
        save_dispatch_record(record)

        state = CwState(
            sessions=[
                Session(
                    id=session_id,
                    name="myproject/address-review-99",
                    client="myproject",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=workspace,
                )
            ]
        )

        clear_completed_pr_sessions(state)

        from cw.orchestrate import load_dispatch_record

        updated = load_dispatch_record()
        assert dispatch_key in updated.active
        assert updated.active[dispatch_key] == session_id

    def test_no_op_when_dispatch_record_empty(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """No error when dispatch record is empty."""
        state = CwState(sessions=[])
        clear_completed_pr_sessions(state)  # should not raise


# ---------------------------------------------------------------------------
# Tests: TickSummary.lanes field + _extract_lanes helper (issue #561)
# ---------------------------------------------------------------------------


class TestTickSummaryLanes:
    def test_tick_summary_lanes_defaults_empty(self) -> None:
        """TickSummary without lanes kwarg has lanes == {}."""
        tick = TickSummary(
            claimed=0,
            pending=0,
            running=0,
            cap=1,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
        )
        assert tick.lanes == {}

    def test_tick_summary_lanes_round_trip(self) -> None:
        """TickSummary with lanes serialises and deserialises with lanes intact."""
        tick = TickSummary(
            claimed=0,
            pending=0,
            running=0,
            cap=1,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            lanes={"fast": {"claimed": 1, "running": 0, "pending": 2}},
        )
        parsed = json.loads(tick.model_dump_json())
        assert parsed["lanes"]["fast"]["claimed"] == 1
        assert parsed["lanes"]["fast"]["pending"] == 2

    def test_latest_tick_by_client_preserves_lanes(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK event with lanes key populates TickSummary.lanes."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "lane-client",
                "claimed": 1,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {"fast": {"claimed": 1, "running": 0, "pending": 1}},
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        assert "lane-client" in result
        assert result["lane-client"].lanes == {
            "fast": {"claimed": 1, "running": 0, "pending": 1}
        }

    def test_latest_tick_by_client_tolerates_additive_last_error(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """A spawn_error tick with the additive last_error key parses (#1679)."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "err-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "spawn_error",
                "last_error": "boom",
                "lanes": {"fast": {"claimed": 0, "running": 0, "pending": 1}},
            },
        )
        result = _latest_tick_by_client(read_events())

        tick = result["err-client"]
        assert tick.skip_reason == "spawn_error"
        assert tick.claimed == 0
        assert tick.pending == 1
        assert tick.lanes == {"fast": {"claimed": 0, "running": 0, "pending": 1}}

    def test_latest_tick_by_client_legacy_event_no_lanes_key(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK event without lanes key yields TickSummary.lanes == {}."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "legacy-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                # no "lanes" key — pre-#558 format
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        assert "legacy-client" in result
        assert result["legacy-client"].lanes == {}

    def test_orchestrate_status_json_guard(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """orchestrator_status snapshot includes lanes when present in tick event."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "json-client",
                "claimed": 1,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {"fast": {"claimed": 1, "running": 1, "pending": 0}},
            },
        )
        snapshot = orchestrator_status()
        parsed = json.loads(snapshot.model_dump_json())
        assert "json-client" in parsed["last_tick_by_client"]
        assert "lanes" in parsed["last_tick_by_client"]["json-client"]
        fast_lane = parsed["last_tick_by_client"]["json-client"]["lanes"]["fast"]
        assert fast_lane["claimed"] == 1

    def test_orchestrate_status_json_legacy_lanes_empty(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """orchestrator_status snapshot has lanes == {} for legacy tick events."""
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "legacy-json-client",
                "claimed": 0,
                "pending": 2,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                # no lanes key
            },
        )
        snapshot = orchestrator_status()
        parsed = json.loads(snapshot.model_dump_json())
        assert "legacy-json-client" in parsed["last_tick_by_client"]
        assert parsed["last_tick_by_client"]["legacy-json-client"]["lanes"] == {}


# ---------------------------------------------------------------------------
# TestTickSummaryLaneOccupants — lane_occupants + occupied (#1243)
# ---------------------------------------------------------------------------


class TestTickSummaryLaneOccupants:
    def test_tick_summary_lane_occupants_defaults_empty(self) -> None:
        """TickSummary without lane_occupants/occupied kwargs defaults empty."""
        tick = TickSummary(
            claimed=0,
            pending=0,
            running=0,
            cap=1,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
        )
        assert tick.lane_occupants == {}
        assert tick.occupied == 0

    def test_tick_summary_lane_occupants_round_trip(self) -> None:
        """TickSummary serialises lane_occupants/occupied intact."""
        tick = TickSummary(
            claimed=0,
            pending=0,
            running=0,
            cap=1,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            lane_occupants={"impl": [{"ticket_id": "GEN-1", "status": "running"}]},
            occupied=1,
        )
        parsed = json.loads(tick.model_dump_json())
        assert parsed["lane_occupants"]["impl"] == [
            {"ticket_id": "GEN-1", "status": "running"}
        ]
        assert parsed["occupied"] == 1

    def test_latest_tick_by_client_extracts_lane_occupants(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK with lane_occupants/occupied populates TickSummary."""
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "occ-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "lane_cap_blocked",
                "lane_occupants": {
                    "impl": [{"ticket_id": "GEN-1", "status": "blocked_on_user"}]
                },
                "occupied": 1,
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        assert "occ-client" in result
        assert result["occ-client"].lane_occupants == {
            "impl": [{"ticket_id": "GEN-1", "status": "blocked_on_user"}]
        }
        assert result["occ-client"].occupied == 1

    def test_latest_tick_by_client_legacy_event_no_lane_occupants_key(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK without the key yields empty lane_occupants, occupied=0."""
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "legacy-occ-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                # no lane_occupants/occupied keys — pre-#1243 format
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        assert "legacy-occ-client" in result
        assert result["legacy-occ-client"].lane_occupants == {}
        assert result["legacy-occ-client"].occupied == 0

    def test_extract_lane_occupants_tolerates_malformed_entries(self) -> None:
        """_extract_lane_occupants drops malformed shapes without raising."""
        from cw.orchestrate import _extract_lane_occupants

        assert _extract_lane_occupants("not-a-dict") == {}
        assert _extract_lane_occupants(None) == {}
        raw = {
            "good": [
                {"ticket_id": "T1", "status": "running"},
                "not-a-dict",
                {"ticket_id": "T2"},  # missing status
                {"status": "running"},  # missing ticket_id
                {"ticket_id": 5, "status": "running"},  # non-str ticket_id
                {"ticket_id": "T3", "status": 9},  # non-str status
            ],
            "bad-value": "not-a-list",
            5: [{"ticket_id": "T9", "status": "running"}],  # non-str lane name
        }
        result = _extract_lane_occupants(raw)
        assert result["good"] == [{"ticket_id": "T1", "status": "running"}]
        assert "bad-value" not in result
        assert 5 not in cast("dict[object, object]", result)


# ---------------------------------------------------------------------------
# TestTickSummaryFreshnessFields — freshness_detail + blocked_branch (#820)
# ---------------------------------------------------------------------------


class TestTickSummaryFreshnessFields:
    def test_non_main_head_fields_extracted(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """freshness_detail + blocked_branch populate TickSummary."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "freshness-client",
                "claimed": 0,
                "pending": 2,
                "running": 0,
                "cap": 3,
                "skip_reason": DispatchSkipReason.FRESHNESS_GATE,
                "freshness_detail": FRESHNESS_NON_MAIN_HEAD,
                "blocked_branch": "docs/foo",
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        assert "freshness-client" in result
        tick = result["freshness-client"]
        assert tick.freshness_detail == FRESHNESS_NON_MAIN_HEAD
        assert tick.blocked_branch == "docs/foo"

    def test_main_behind_origin_fields_extracted(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """DISPATCH_TICK with main_behind_origin has blocked_branch == None."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "behind-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": DispatchSkipReason.FRESHNESS_GATE,
                "freshness_detail": FRESHNESS_MAIN_BEHIND,
                "blocked_branch": None,
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        tick = result["behind-client"]
        assert tick.freshness_detail == FRESHNESS_MAIN_BEHIND
        assert tick.blocked_branch is None

    def test_fail_open_freshness_failure_field_extracted(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Ordinary dispatch ticks preserve additive freshness diagnostics."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        detail = "auth_failed: fatal: Authentication failed"
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "fetch-warning-client",
                "claimed": 1,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
                "freshness_detail": detail,
            },
        )

        tick = _latest_tick_by_client(read_events())["fetch-warning-client"]

        assert tick.freshness_detail == detail
        assert tick.skip_reason == "none"

    def test_legacy_event_no_freshness_keys(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """Old-format DISPATCH_TICK without freshness keys yields None fields."""
        from cw.events import read_events
        from cw.orchestrate import _latest_tick_by_client

        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "old-client",
                "claimed": 1,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
                # no freshness_detail or blocked_branch keys
            },
        )
        events = read_events()
        result = _latest_tick_by_client(events)
        tick = result["old-client"]
        assert tick.freshness_detail is None
        assert tick.blocked_branch is None


# ---------------------------------------------------------------------------
# TestAttentionEventsInOrchestratorStatus — #537
# ---------------------------------------------------------------------------


class TestAttentionEventsInOrchestratorStatus:
    def test_attention_events_empty_when_none_emitted(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """attention_events is empty when no SESSION_NEEDS_ATTENTION events exist."""
        snapshot = orchestrator_status()
        assert snapshot.attention_events == []

    def test_attention_events_populated_from_needs_attention(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """Recent attention flags for a session still in state are surfaced."""
        save_state(CwState(sessions=[_make_session("abc123", workspace)]))
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            {
                "session_id": "abc123",
                "session_name": "client/impl",
                "client": "test-client",
                "paused_status": "dirty_worktree",
                "ticket_id": "T-1",
            },
        )
        snapshot = orchestrator_status()
        assert len(snapshot.attention_events) == 1
        ev = snapshot.attention_events[0]
        assert ev.type == "session.needs_attention"
        assert ev.payload["session_id"] == "abc123"
        assert ev.payload["paused_status"] == "dirty_worktree"

    def test_attention_events_not_capped_by_recent_limit(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """attention_events fetched via dedicated call — not capped at 20-event tail."""
        # Emit attention event first, then flood with 25 non-attention events
        # so the attention event falls off the 20-tail.
        save_state(CwState(sessions=[_make_session("old-session", workspace)]))
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            {
                "session_id": "old-session",
                "paused_status": "dirty_worktree",
                "client": "test-client",
            },
        )
        for i in range(25):
            record_event(
                OrchestratorEventType.TICKET_ENQUEUED,
                {"ticket_id": f"GEN-{i}"},
            )
        snapshot = orchestrator_status()
        # recent_events capped at 20 — attention event should be excluded
        assert all(
            ev.type != "session.needs_attention" for ev in snapshot.recent_events
        )
        # But attention_events must have captured it
        assert len(snapshot.attention_events) == 1
        assert snapshot.attention_events[0].payload["session_id"] == "old-session"

    def test_attention_events_excludes_sessions_not_in_state(
        self,
        tmp_orchestrate_dirs: Path,
    ) -> None:
        """A recent attention flag for a session no longer in state is dropped.

        Without the live-session bound the panel replays flags for long-reaped
        sessions forever (#854).
        """
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            {
                "session_id": "reaped-session",
                "paused_status": "silently_idle",
                "client": "test-client",
                "ticket_id": "T-9",
            },
        )
        snapshot = orchestrator_status()
        assert snapshot.attention_events == []

    def test_attention_events_excludes_events_older_than_window(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """An attention flag older than the window is dropped even for a live session.

        Without the recency bound the panel replays the entire history; there is
        no "attention resolved" event to net flags out (#854).
        """
        save_state(CwState(sessions=[_make_session("stale-flag", workspace)]))
        with freeze_time(datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)):
            record_event(
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
                {
                    "session_id": "stale-flag",
                    "paused_status": "dirty_worktree",
                    "client": "test-client",
                },
            )
        # orchestrator_status() runs at real "now" — far beyond _ATTENTION_WINDOW.
        snapshot = orchestrator_status()
        assert snapshot.attention_events == []

    def test_attention_events_excludes_other_event_types(
        self,
        tmp_orchestrate_dirs: Path,
        workspace: Path,
    ) -> None:
        """attention_events only contains SESSION_NEEDS_ATTENTION events."""
        save_state(CwState(sessions=[_make_session("s1", workspace)]))
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "c",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
            },
        )
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            {"session_id": "s1", "paused_status": "dirty_worktree", "client": "c"},
        )
        snapshot = orchestrator_status()
        assert all(
            ev.type == "session.needs_attention" for ev in snapshot.attention_events
        )
        assert len(snapshot.attention_events) == 1


# ---------------------------------------------------------------------------
# TestOrchestrateStart — Phase 4b: cw orchestrate start --lane
# ---------------------------------------------------------------------------


def _write_client_with_lane(
    tmp_config_dir: Path,
    lane_name: str = "impl",
) -> Path:
    """Write a clients.yaml with one client declaring a named lane.

    Initialises the workspace as a minimal git repo so _validate_worktree
    inside spawn_create_impl accepts it. Returns the workspace path.
    """
    workspace = tmp_config_dir / "workspace" / "test-client"
    workspace.mkdir(parents=True, exist_ok=True)

    # Initialise a bare-minimum git repo (validate_worktree runs git rev-parse).
    # Not tests.conftest.git_in: closes over a local workspace, not
    # (repo, *args)-shaped.
    def _git(*args: str) -> None:
        _git_sandbox.run(*args, cwd=str(workspace), text=False)

    _git("init", "-b", "main")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "cw test")
    _git("commit", "--allow-empty", "-m", "initial")

    write_clients_yaml(
        ClientSpec(
            "test-client",
            workspace,
            default_branch="main",
            lanes=[{"name": lane_name, "max_parallel": 1}],
        )
    )
    return workspace


class TestOrchestrateStart:
    """Tests for `cw orchestrate start --lane` command (Phase 4b)."""

    def test_start_happy_path(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """start --lane <declared> spawns ORCHESTRATE session with correct metadata."""
        _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "start", "--lane", "impl"])

        assert result.exit_code == 0, result.output
        assert "impl" in result.output

        state = load_state()
        assert len(state.sessions) == 1
        sess = state.sessions[0]
        assert sess.purpose == SessionPurpose.ORCHESTRATE
        assert sess.lane == "impl"
        assert sess.client == "test-client"

    def test_start_undeclared_lane(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """start --lane <undeclared> exits non-zero with LaneNotFoundError message."""
        _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "start", "--lane", "no-such-lane"])

        assert result.exit_code != 0
        assert "no-such-lane" in result.output

    def test_start_rejects_live_duplicate(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Second start on a lane with a live ORCHESTRATE session is rejected."""
        workspace = _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        # Seed a live ORCHESTRATE session for the lane.
        existing = Session(
            id="orch-live-01",
            name="test-client/orchestrate/impl",
            client="test-client",
            purpose=SessionPurpose.ORCHESTRATE,
            status=SessionStatus.ACTIVE,
            workspace_path=workspace,
            lane="impl",
        )
        save_state(CwState(sessions=[existing]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "start", "--lane", "impl"])

        assert result.exit_code != 0
        assert "impl" in result.output
        assert "orch-live-01" in result.output
        assert "cw spawn close orch-live-01" in result.output
        assert "--status completed" not in result.output

    def test_start_ignores_live_review_session_on_lane(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#3253: only a live ORCHESTRATE session blocks a lane rebind."""
        workspace = _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )
        review = Session(
            id="review-live-01",
            name="test-client/review",
            client="test-client",
            purpose=SessionPurpose.REVIEW,
            status=SessionStatus.ACTIVE,
            workspace_path=workspace,
            lane="impl",
        )
        save_state(CwState(sessions=[review]))

        result = CliRunner().invoke(main, ["orchestrate", "start", "--lane", "impl"])

        assert result.exit_code == 0, result.output
        purposes = {s.purpose for s in load_state().sessions}
        assert purposes == {SessionPurpose.REVIEW, SessionPurpose.ORCHESTRATE}

    def test_start_allows_rebind_on_terminal(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """start succeeds when prior ORCHESTRATE session for lane is COMPLETED."""
        workspace = _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        # Prior ORCHESTRATE session is COMPLETED (terminal) — rebind allowed.
        old = Session(
            id="orch-done-01",
            name="test-client/orchestrate/impl",
            client="test-client",
            purpose=SessionPurpose.ORCHESTRATE,
            status=SessionStatus.COMPLETED,
            workspace_path=workspace,
            lane="impl",
        )
        save_state(CwState(sessions=[old]))

        runner = CliRunner()
        result = runner.invoke(main, ["orchestrate", "start", "--lane", "impl"])

        assert result.exit_code == 0, result.output
        state = load_state()
        # Two sessions now: the old completed one + new active one.
        orch_sessions = [
            s for s in state.sessions if s.purpose == SessionPurpose.ORCHESTRATE
        ]
        assert len(orch_sessions) == 2
        new_sess = next(s for s in orch_sessions if s.id != "orch-done-01")
        assert new_sess.lane == "impl"
        assert new_sess.status == SessionStatus.ACTIVE

    def test_start_json_output(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json emits parseable JSON with session_id, lane, client keys."""
        _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        runner = CliRunner()
        result = runner.invoke(
            main, ["orchestrate", "start", "--lane", "impl", "--json"]
        )

        assert result.exit_code == 0, result.output
        # stdout only: the first-client default warning goes to stderr (#3170).
        data = json.loads(result.stdout)
        assert "session_id" in data
        assert data["lane"] == "impl"
        assert data["client"] == "test-client"

    def test_orchestrate_start_defaults_to_first_client_with_warning(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No -c keeps the first-client default but warns on stderr (#3170)."""
        _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        result = CliRunner().invoke(main, ["orchestrate", "start", "--lane", "impl"])

        assert result.exit_code == 0, result.output
        assert "no --client given; defaulting to test-client" in result.stderr
        assert "defaulting to" not in result.stdout

    def test_orchestrate_start_explicit_client_no_warning(
        self,
        tmp_config_dir: Path,
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An explicit -c never prints the default warning."""
        _write_client_with_lane(tmp_config_dir, "impl")
        monkeypatch.setattr(
            "cw.cli.orchestrate.get_native_daemon_client", lambda: mock_native_daemon
        )

        result = CliRunner().invoke(
            main, ["orchestrate", "start", "--lane", "impl", "-c", "test-client"]
        )

        assert result.exit_code == 0, result.output
        assert "defaulting to" not in result.output


# ---------------------------------------------------------------------------
# cw orchestrate run — drain + authorize
# ---------------------------------------------------------------------------


def _mk_orchestrate_session(
    sid: str,
    lane: str,
    client: str = "client-a",
    status: SessionStatus = SessionStatus.COMPLETED,
) -> Session:
    """Create an ORCHESTRATE-purpose binding session for test setup."""
    return _make_daemon_session(
        id=sid,
        name=f"{client}/orchestrate/{lane}",
        client=client,
        purpose=SessionPurpose.ORCHESTRATE,
        origin=SessionOrigin.USER,
        status=status,
        lane=lane,
        surface_ref=None,
        worktree_path=None,
        started_at=datetime(2026, 4, 19, tzinfo=UTC),
    )


def _mk_impl_session(
    sid: str,
    lane: str = DEFAULT_LANE,
    client: str = "client-a",
    status: SessionStatus = SessionStatus.ACTIVE,
) -> Session:
    """Create an IMPL-purpose active session for reap candidate tests."""
    return _make_daemon_session(
        id=sid,
        name=f"{client}/impl/{sid}",
        client=client,
        origin=SessionOrigin.USER,
        status=status,
        lane=lane,
        surface_ref=f"surf-{sid}",
        worktree_path=None,
        started_at=datetime(2026, 4, 19, tzinfo=UTC),
    )


def _emit_reap_event(
    session_id: str,
    lane: str,
    proposed_action: ProposedAction,
    client: str = "client-a",
) -> None:
    """Emit a SESSION_REAP_PROPOSED event for testing."""
    record_event(
        OrchestratorEventType.SESSION_REAP_PROPOSED,
        {
            "session_id": session_id,
            "session_name": f"{client}/impl/{session_id}",
            "client": client,
            "ticket_id": None,
            "lane": lane,
            "proposed_action": proposed_action.value,
            "reason": None,
            "evidence": {},
        },
        correlation_id=session_id,
    )


@pytest.fixture
def run_env(tmp_orchestrate_dirs: Path) -> Path:
    """Set up a minimal client config with a lane for orchestrate run tests."""
    write_clients_yaml(
        ClientSpec(
            "client-a",
            default_path("ws"),
            lanes=[
                {"name": name, "reap_policy": ReapPolicy.SIGNAL_ONLY}
                for name in ("default", "lane-x", "lane-y")
            ],
        )
    )
    return tmp_orchestrate_dirs


def test_orchestrate_run_drain_authorizes_revert_task(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain authorizes REVERT_TASK by calling _reap_session_by_selector."""
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    # Seed state with an active IMPL session
    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_impl_session("s1", lane="default"))
    save_state(state)

    _emit_reap_event("s1", "default", ProposedAction.REVERT_TASK)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    assert reap_calls == ["s1"]


@pytest.mark.parametrize(
    "proposed_action",
    [ProposedAction.REVERT_TASK, ProposedAction.PARK_BLOCKED_ON_USER],
    ids=["revert_task", "park_blocked_on_user"],
)
def test_orchestrate_run_drain_skips_a_no_owner_proposal(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    proposed_action: ProposedAction,
) -> None:
    """#3328: a NO_OWNER proposal names no session, so the drain acts on nothing."""
    from cw.cli.orchestrate import _drain_reap_proposals
    from cw.reconcile.unowned_running_text import reap_proposed_payload

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)
    record_event(
        OrchestratorEventType.SESSION_REAP_PROPOSED,
        reap_proposed_payload(
            client="client-a",
            ticket_id="GEN-1",
            lane="default",
            proposed_action=proposed_action.value,
            worktree_path="/w/GEN-1",
            context_state="missing",
            launch_owner_pid=2_000_000_000,
            claim_age_seconds=None,
        ),
        correlation_id="GEN-1",
    )

    assert _drain_reap_proposals("client-a", "default") == 1
    assert reap_calls == []
    # "Already resolved, skipping" still advanced the cursor.
    assert _drain_reap_proposals("client-a", "default") == 0


def test_orchestrate_run_drain_reap_stays_unbounded(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unattended poll loop must NOT opt in to the bounded sessions lock (#2491).

    A ``SessionsLockTimeoutError`` there would end the lane's reap-authorization
    consumer for good, so the drain calls the reap helper without ``bounded``
    (default: wait the lock out).
    """
    from cw.cli.orchestrate import _drain_reap_proposals
    from cw.config import load_state, save_state

    reap_kwargs: list[dict[str, object]] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_kwargs.append(kwargs)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)
    state = load_state()
    state.sessions.append(_mk_impl_session("s1", lane="default"))
    save_state(state)
    _emit_reap_event("s1", "default", ProposedAction.REVERT_TASK)

    assert _drain_reap_proposals("client-a", "default") == 1

    assert len(reap_kwargs) == 1
    assert "bounded" not in reap_kwargs[0]


def test_orchestrate_run_drain_authorizes_crash_complete(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain authorizes CRASH_COMPLETE by calling _reap_session_by_selector."""
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_impl_session("s2", lane="default"))
    save_state(state)

    _emit_reap_event("s2", "default", ProposedAction.CRASH_COMPLETE)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    assert reap_calls == ["s2"]


def test_orchestrate_run_drain_logs_and_leaves_park_blocked(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain does NOT reap for PARK_BLOCKED_ON_USER.

    Leaves at BLOCKED_ON_USER routing for operator review.
    """
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_impl_session("s3", lane="default"))
    save_state(state)

    _emit_reap_event("s3", "default", ProposedAction.PARK_BLOCKED_ON_USER)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    assert reap_calls == []  # NOT reaped


def test_orchestrate_run_drain_logs_and_leaves_close_routed_result_session(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain never authorizes CLOSE_ROUTED_RESULT_SESSION (#2524).

    The stranded routed-result proposal is operator-only: only
    ``cw doctor --reap`` or ``cw spawn close`` closes it, so the unattended
    drain logs it and advances past it without reaping.
    """
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_impl_session("s4", lane="default"))
    save_state(state)

    _emit_reap_event("s4", "default", ProposedAction.CLOSE_ROUTED_RESULT_SESSION)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    assert reap_calls == []


def test_orchestrate_run_drain_idempotent_replay(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain is a no-op for already-terminal sessions (idempotent replay)."""
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    # Session already COMPLETED
    state = load_state()
    state.sessions.append(
        _mk_impl_session("s4", lane="default", status=SessionStatus.COMPLETED)
    )
    save_state(state)

    _emit_reap_event("s4", "default", ProposedAction.REVERT_TASK)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    assert reap_calls == []  # No reap — already terminal


def test_orchestrate_run_drain_backgrounded_proceeds_to_reap_check(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BACKGROUNDED sessions are not treated as terminal by the idempotency guard (R3).

    A BACKGROUNDED session passes the outer guard and proceeds to
    _reap_session_by_selector, which applies its own inner lock-guarded check.
    """
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return False  # inner guard would reject BACKGROUNDED

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(
        _mk_impl_session("s5", lane="default", status=SessionStatus.BACKGROUNDED)
    )
    save_state(state)

    _emit_reap_event("s5", "default", ProposedAction.REVERT_TASK)
    count = _drain_reap_proposals("client-a", "default")

    assert count == 1
    # BACKGROUNDED is in the live set — drain forwards to _reap_session_by_selector
    assert reap_calls == ["s5"]


def test_orchestrate_run_lane_isolation_adversarial(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane-X drain MUST NOT reap a lane-Y session (adversarial isolation test)."""
    from cw.cli.orchestrate import _drain_reap_proposals

    reap_calls: list[str] = []

    def fake_reap(selector: str, **kwargs: object) -> bool:
        reap_calls.append(selector)
        return True

    monkeypatch.setattr("cw.cli.orchestrate._reap_session_by_selector", fake_reap)

    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_impl_session("lane-y-session", lane="lane-y"))
    save_state(state)

    # Emit event for lane-Y
    _emit_reap_event("lane-y-session", "lane-y", ProposedAction.REVERT_TASK)

    # Drain lane-X — must not touch lane-Y session
    count = _drain_reap_proposals("client-a", "lane-x")

    # lane-X consumer does not count lane-Y events as processed
    assert count == 0
    state_after = load_state()
    lane_y_session = next(s for s in state_after.sessions if s.id == "lane-y-session")
    assert lane_y_session.status == SessionStatus.ACTIVE  # Unchanged


def test_orchestrate_run_lane_validation_raises(
    run_env: Path,
) -> None:
    """--lane with unknown lane raises LaneNotFoundError."""
    runner = CliRunner()
    result = runner.invoke(
        main, ["orchestrate", "run", "--lane", "nonexistent-lane", "--once"]
    )
    assert result.exit_code != 0
    assert "nonexistent-lane" in (result.output + str(result.exception or ""))


def test_orchestrate_run_binding_gate_raises_without_binding(
    run_env: Path,
) -> None:
    """cw orchestrate run errors if no ORCHESTRATE binding exists for lane."""
    runner = CliRunner()
    result = runner.invoke(main, ["orchestrate", "run", "--lane", "lane-x", "--once"])
    assert result.exit_code != 0
    combined = result.output + str(result.exception or "")
    assert "No ORCHESTRATE binding" in combined


def test_orchestrate_run_review_session_is_not_a_binding(run_env: Path) -> None:
    """#3253: a REVIEW session on the lane does not satisfy the binding gate."""
    _seed_sessions(
        _make_daemon_session(
            id="review-1",
            name="client-a/review/lane-x",
            client="client-a",
            purpose=SessionPurpose.REVIEW,
            status=SessionStatus.ACTIVE,
            lane="lane-x",
        )
    )
    result = CliRunner().invoke(
        main, ["orchestrate", "run", "--lane", "lane-x", "--once"]
    )
    assert result.exit_code != 0
    assert "No ORCHESTRATE binding" in result.output + str(result.exception or "")


def test_orchestrate_run_defaults_to_first_client_with_warning(
    run_env: Path,
) -> None:
    """No -c keeps the first-client default but warns on stderr (#3170)."""
    result = CliRunner().invoke(
        main, ["orchestrate", "run", "--lane", "lane-x", "--once"]
    )

    assert "no --client given; defaulting to client-a" in result.stderr
    assert "No ORCHESTRATE binding" in result.output


def test_orchestrate_run_once_flag_exits(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--once flag: drains once and exits (does not poll)."""
    # Seed a binding so the binding gate passes
    from cw.config import load_state, save_state

    state = load_state()
    # Default status is COMPLETED — matches 4b's self-completing binding
    state.sessions.append(_mk_orchestrate_session("binding-1", lane="lane-x"))
    save_state(state)

    drain_calls: list[tuple[str, str]] = []

    def counting_drain(client: str, lane: str) -> int:
        drain_calls.append((client, lane))
        return 0

    monkeypatch.setattr("cw.cli.orchestrate._drain_reap_proposals", counting_drain)

    runner = CliRunner()
    result = runner.invoke(main, ["orchestrate", "run", "--lane", "lane-x", "--once"])

    assert result.exit_code == 0
    assert len(drain_calls) == 1  # Exactly one drain, then exit


def test_orchestrate_run_keyboard_interrupt(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """poll loop: KeyboardInterrupt exits with code 130 and stop message."""
    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_orchestrate_session("binding-1", lane="lane-x"))
    save_state(state)

    def raising_drain(client: str, lane: str) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("cw.cli.orchestrate._drain_reap_proposals", raising_drain)

    runner = CliRunner()
    result = runner.invoke(main, ["orchestrate", "run", "--lane", "lane-x"])

    assert result.exit_code == 130
    assert "orchestrate run: stopped." in result.output


def test_orchestrate_run_keyboard_interrupt_during_sleep(
    run_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """poll loop: KeyboardInterrupt during sleep also exits with code 130."""
    from cw.config import load_state, save_state

    state = load_state()
    state.sessions.append(_mk_orchestrate_session("binding-2", lane="lane-y"))
    save_state(state)

    def noop_drain(client: str, lane: str) -> int:
        return 0

    def raising_sleep(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("cw.cli.orchestrate._drain_reap_proposals", noop_drain)
    monkeypatch.setattr("cw.cli.orchestrate.time.sleep", raising_sleep)

    runner = CliRunner()
    result = runner.invoke(main, ["orchestrate", "run", "--lane", "lane-y"])

    assert result.exit_code == 130
    assert "orchestrate run: stopped." in result.output


_SNAPSHOT_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_SNAPSHOT_LATER = _SNAPSHOT_T0 + timedelta(minutes=20)


def _idle_client_ticks(client: str = "idle-client") -> OrchestratorEvent:
    """Log one idle tick at T0, then suppress an identical one at T0+20m.

    The client is configured: the overlay only covers clients in clients.yaml.
    """
    write_clients_yaml(ClientSpec(client, default_path("ws-idle-tick")))
    payload: dict[str, object] = {
        "client": client,
        "claimed": 0,
        "pending": 0,
        "running": 0,
        "cap": 1,
        "skip_reason": "no_pending",
        "occupied": 0,
    }
    with freeze_time(_SNAPSHOT_T0):
        assert record_client_tick(payload) is True
    with freeze_time(_SNAPSHOT_LATER):
        assert record_client_tick(payload) is False
    logged = read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])
    assert len(logged) == 1
    return logged[0]


class TestIdleTickSnapshotOverlay:
    """Readers see the snapshot's tick time for an idle client (#4026)."""

    def test_latest_tick_summary_uses_the_snapshot(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _idle_client_ticks()

        assert latest_tick_summary_by_client()["idle-client"].tick_at == (
            _SNAPSHOT_LATER
        )

    def test_status_without_since_uses_the_snapshot(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        _idle_client_ticks()

        snapshot = orchestrator_status()

        assert snapshot.last_tick_by_client["idle-client"].tick_at == (_SNAPSHOT_LATER)
        assert all(e.created_at != _SNAPSHOT_LATER for e in snapshot.recent_events)

    def test_status_with_since_ignores_the_overlay(
        self, tmp_orchestrate_dirs: Path
    ) -> None:
        logged = _idle_client_ticks()

        snapshot = orchestrator_status(since=logged.id)

        assert "idle-client" not in snapshot.last_tick_by_client
