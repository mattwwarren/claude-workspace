"""Tests for the idle-teammate reconcile backstop (#4597).

Job states come from the redacted Claude Code 2.1.358 captures. The roster
entry is the shared finished-job capture with ``status`` set to ``"idle"``.
"""

from __future__ import annotations

import ast
import inspect
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from cw import native_daemon
from cw.config import load_state, save_state
from cw.dev_queue import load_dev_queue
from cw.events import read_events
from cw.models import (
    CompletionReason,
    CwState,
    LocalLivenessHandle,
    OrchestratorEventType,
    Session,
    SessionPurpose,
    SessionStatus,
)
from cw.reconcile import idle_teammate_completion as itc
from cw.reconcile import reconcile
from cw.reconcile.deferred import DeferredReconcileJobs, run_post_lock_jobs
from cw.reconcile.dirty_checks import normalize_roster
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._reconcile_helpers import (
    _mk_routed_session,
    _routed_last_result,
    _stage_complete_payload,
    _stamp_transcript_age,
)
from tests._shared.claude_home_files import (
    load_teammate_capture,
    nested_subagent_job_state,
    write_job_state,
)
from tests._shared.roster_entries import FINISHED_JOB_FIXTURE, agent_entry

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.native_daemon import FakeNativeDaemonClient

_SHORT = "abcdef12"
_TICKET = "4597"
_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
_MARKER = "PROVIDER-ENV-MARKER-4597"


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An idle-teammate job state behind the real reader."""
    base = tmp_path / "jobs"
    monkeypatch.setattr(native_daemon, "_JOBS_PATH", base)
    _write(base, _idle_state())
    return base


@pytest.fixture
def daemon(
    monkeypatch: pytest.MonkeyPatch, mock_native_daemon: FakeNativeDaemonClient
) -> FakeNativeDaemonClient:
    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", lambda: mock_native_daemon
    )
    return mock_native_daemon


def _idle_state() -> dict[str, Any]:
    state: dict[str, Any] = load_teammate_capture()["both_idle"]["job_state"]
    return state


def _write(jobs: Path, state: dict[str, Any]) -> None:
    write_job_state(jobs, _SHORT, {**state, "providerEnv": {"TOKEN": _MARKER}})


def _session(tmp_path: Path) -> Session:
    return _mk_routed_session(
        _TICKET,
        tmp_path / "wt",
        surface_ref=_SHORT,
        started_at=_NOW - timedelta(hours=1),
    )


def _sweep(
    session: Session,
    *,
    agents: list[dict[str, object]] | None = None,
    deferred: DeferredReconcileJobs | None = None,
    roster_captured_at: datetime | None = _NOW,
) -> list[str]:
    roster = [agent_entry(status="idle")] if agents is None else agents
    _live, surface_to_full = normalize_roster(roster)
    return itc.sweep_idle_teammate_sessions(
        CwState(sessions=[session]),
        agents=roster,
        surface_to_full=surface_to_full,
        now=_NOW,
        deferred=DeferredReconcileJobs() if deferred is None else deferred,
        roster_captured_at=roster_captured_at,
    )


def _assert_spared(session: Session, **kwargs: Any) -> None:
    deferred = DeferredReconcileJobs()
    before = session.status

    assert _sweep(session, deferred=deferred, **kwargs) == []

    assert session.status is before
    assert deferred.post_lock == []
    assert read_events() == []


class TestCompletes:
    def test_completes_once_and_queues_one_stop(
        self,
        tmp_path: Path,
        jobs: Path,
        daemon: FakeNativeDaemonClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        session = _session(tmp_path)
        deferred = DeferredReconcileJobs()

        assert _sweep(session, deferred=deferred) == [_TICKET]

        assert session.status is SessionStatus.COMPLETED
        assert session.completed_reason is CompletionReason.NORMAL
        assert daemon.stop_calls == []
        run_post_lock_jobs(deferred)
        assert daemon.stop_calls == [_SHORT]
        [event] = read_events()
        assert event.type == OrchestratorEventType.SESSION_COMPLETED
        assert event.payload == {
            "session_id": _TICKET,
            "session_name": f"client-a/auto-dev/{_TICKET}",
            "client": "client-a",
            "ticket_id": _TICKET,
            "claude_session_id": session.claude_session_id,
            "crashed": False,
            "reason": "idle_teammates",
        }
        assert load_dev_queue().tasks == []
        assert (
            f"idle_teammate_completion: session={_TICKET} surface_ref={_SHORT} "
            f"ticket={_TICKET} agents=2 roster_status=idle tempo=idle"
        ) in caplog.messages
        assert _MARKER not in caplog.text
        assert _MARKER not in event.model_dump_json()
        assert _MARKER not in load_state().model_dump_json()

    def test_a_stale_shell_entry_is_ignored(self, tmp_path: Path, jobs: Path) -> None:
        state = load_teammate_capture()["idle_teammate_with_running_shell"]["job_state"]
        assert "doneAt" not in state["fan"][1]
        _write(jobs, state)

        assert _sweep(_session(tmp_path)) == [_TICKET]

    def test_a_finished_nested_subagent_is_done(
        self, tmp_path: Path, jobs: Path
    ) -> None:
        _write(jobs, nested_subagent_job_state("last_lead_stop_after_finish"))

        assert _sweep(_session(tmp_path)) == [_TICKET]

    def test_an_unknown_capture_time_spares_nothing(
        self, tmp_path: Path, jobs: Path
    ) -> None:
        assert _sweep(_session(tmp_path), roster_captured_at=None) == [_TICKET]


class TestSparedOnTheRoster:
    @pytest.mark.parametrize(
        ("overrides", "drop"),
        [
            ({"status": "busy"}, ()),
            ({"status": "waiting"}, ()),
            ({}, ("status",)),
            ({"status": "idle", "waitingFor": "permission prompt"}, ()),
            ({"status": "idle"}, ("sessionId",)),
        ],
    )
    def test_no_idle_evidence(
        self,
        tmp_path: Path,
        jobs: Path,
        overrides: dict[str, object],
        drop: tuple[str, ...],
    ) -> None:
        _assert_spared(
            _session(tmp_path),
            agents=[agent_entry(fixture=FINISHED_JOB_FIXTURE, drop=drop, **overrides)],
        )

    def test_no_roster_entry(self, tmp_path: Path, jobs: Path) -> None:
        other = agent_entry(
            status="idle", sessionId="99999999-3456-4789-8abc-def012345678"
        )

        _assert_spared(_session(tmp_path), agents=[other])

    def test_a_surface_newer_than_the_capture(self, tmp_path: Path, jobs: Path) -> None:
        session = _session(tmp_path)
        session.started_at = _NOW - timedelta(seconds=5)

        _assert_spared(session)


class TestSparedOnTheSession:
    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"last_result": _stage_complete_payload()}, id="not-routed"),
            pytest.param(
                {
                    "last_result": {
                        **_routed_last_result(),
                        "sentinel_advance_refused": True,
                    }
                },
                id="refusal-latched",
            ),
            pytest.param({"purpose": SessionPurpose.ORCHESTRATE}, id="orchestrator"),
            pytest.param({"is_orchestrator": True}, id="registered-orchestrator"),
            pytest.param({"status": SessionStatus.COMPLETED}, id="completed"),
            pytest.param({"surface_ref": None}, id="no-surface"),
            pytest.param(
                {"local_liveness": LocalLivenessHandle(pid=4242, start_time_ns=1)},
                id="local-executor",
            ),
        ],
    )
    def test_out_of_scope(
        self, tmp_path: Path, jobs: Path, overrides: dict[str, object]
    ) -> None:
        _assert_spared(_session(tmp_path).model_copy(update=overrides))

    def test_a_surface_that_is_not_a_native_short_id(
        self, tmp_path: Path, jobs: Path
    ) -> None:
        """The ref names a job-state directory, so only a short id is joined."""
        ref = "ABCDEF12"
        write_job_state(jobs, ref, _idle_state())
        session = _session(tmp_path).model_copy(update={"surface_ref": ref})
        entry = agent_entry(status="idle", sessionId=f"{ref}-3456")

        _assert_spared(session, agents=[entry])

    def test_no_ticket_id_in_the_session_name(
        self, tmp_path: Path, jobs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=itc.__name__)
        session = _session(tmp_path).model_copy(update={"name": "client-a/impl"})

        _assert_spared(session)

        assert caplog.messages == [
            f"idle_teammate_completion spared: session={_TICKET} reason=no_ticket_id"
        ]


def _set(**values: object) -> Callable[[dict[str, Any]], object]:
    return lambda state: state.update(values)


class TestSparedOnTheJobState:
    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            pytest.param(_set(tempo="active"), "tempo_not_idle", id="tempo-active"),
            pytest.param(_set(tempo="blocked"), "tempo_not_idle", id="tempo-blocked"),
            pytest.param(lambda s: s.pop("tempo"), "tempo_not_idle", id="no-tempo"),
            pytest.param(
                _set(inFlight={"kinds": ["local_agent"]}),
                "no_teammate",
                id="ordinary-subagent",
            ),
            pytest.param(lambda s: s.pop("inFlight"), "no_teammate", id="no-in-flight"),
            pytest.param(
                lambda s: s["fan"][1].pop("doneAt"), "agent_busy", id="agent-working"
            ),
            pytest.param(_set(fan=[]), "no_agent_entry", id="no-agent-entry"),
            pytest.param(_set(fan=None), "job_state_unavailable", id="no-fan"),
        ],
    )
    def test_a_changed_field_spares_and_names_the_reason(
        self,
        tmp_path: Path,
        jobs: Path,
        caplog: pytest.LogCaptureFixture,
        change: Callable[[dict[str, Any]], object],
        reason: str,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=itc.__name__)
        state = _idle_state()
        change(state)
        _write(jobs, state)

        _assert_spared(_session(tmp_path))

        assert caplog.messages == [
            f"idle_teammate_completion spared: session={_TICKET} reason={reason}"
        ]

    def test_the_captured_running_nested_subagent(
        self, tmp_path: Path, jobs: Path
    ) -> None:
        """Idle in every field the backstop reads but the subagent's own entry."""
        state = nested_subagent_job_state("lead_stop_subagent_running")
        state["tempo"] = "idle"
        _write(jobs, state)

        _assert_spared(_session(tmp_path))


def test_module_never_stops_a_worker_inline() -> None:
    """The stop is queued by the shared act, never called here (#2524, #1232)."""
    tree = ast.parse(inspect.getsource(itc))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(part for a in node.names for part in a.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            names.update((node.module or "").split("."))
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)

    assert names & {"stop", "subprocess", "get_native_daemon_client"} == set()


def test_tick_spares_a_surface_bound_after_the_roster_capture(
    tmp_config_dir: Path,
    tmp_path: Path,
    jobs: Path,
    daemon: FakeNativeDaemonClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tick hands the sweep its capture time, so a fresh bind is not judged."""
    write_clients_yaml(staged_client("client-a", tmp_path / "ws"))
    session = _session(tmp_path)
    session.started_at = datetime.now(UTC)
    save_state(CwState(sessions=[session]))
    daemon._live.add(_SHORT)
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [agent_entry(status="idle")]
    )

    reconcile()

    assert load_state().sessions[0].status is SessionStatus.ACTIVE
    assert daemon.stop_calls == []


@pytest.mark.parametrize("teammate", [True, False])
def test_tick_closes_a_teammate_stranded_session_instead_of_paging_it(
    tmp_config_dir: Path,
    tmp_path: Path,
    jobs: Path,
    daemon: FakeNativeDaemonClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    teammate: bool,
) -> None:
    """The same stranded session is paged when no teammate strands it."""
    from pathlib import Path as _Path

    now = datetime.now(UTC)
    if not teammate:
        _write(jobs, {**_idle_state(), "inFlight": {"kinds": ["local_agent"]}})
    write_clients_yaml(staged_client("client-a", tmp_path / "ws"))
    session = _session(tmp_path)
    session.started_at = now - timedelta(hours=3)
    _stamp_transcript_age(
        _Path.home(), tmp_path / "wt", stale_minutes=60, now=now, surface_ref=_SHORT
    )
    save_state(CwState(sessions=[session]))
    daemon._live.add(_SHORT)
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [agent_entry(status="idle")]
    )

    reconcile()

    stranded_pages = [
        e
        for e in read_events()
        if e.type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        and e.payload.get("paused_status") == "routed_result_session_stranded"
    ]
    [after] = load_state().sessions
    if teammate:
        assert after.status is SessionStatus.COMPLETED
        assert daemon.stop_calls == [_SHORT]
        assert stranded_pages == []
    else:
        assert after.status is SessionStatus.ACTIVE
        assert daemon.stop_calls == []
        assert len(stranded_pages) == 1
