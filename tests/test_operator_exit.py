"""What survives an operator exit, and how the next operator recovers it (#4421).

Every scenario starts from the state either exit leaves behind: no dispatch
loop runs, one RUNNING row's worker has recorded its result, that row's
``session.completed`` event is unconsumed, and a second row is pending. The
exits themselves (SIGTERM as the normal one, SIGHUP and SIGKILL as unexpected
ones) are in ``tests/test_dispatch_loop_lock.py``.

These tests characterize existing behavior. ``cw dev-queue wait`` reports the
recorded result and routes nothing. Pausing every lane and running one tick
routes the row and claims nothing. The pause does not stop a recorded fix-loop
handoff: the same tick starts its fix worker, for any client.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner, Result

from cw.cli import main
from cw.config import dispatch_loop_lock, load_state
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.dispatch import run_dispatch_loop
from cw.dispatch.loop import read_pending_completions
from cw.events import record_event
from cw.exceptions import DispatchLoopLockedError
from cw.models import (
    DEFAULT_LANE,
    ClientConfig,
    DevQueueStore,
    LaneConfig,
    OrchestratorEventType,
    PendingFixDispatch,
    QueueItemStatus,
    SessionStatus,
    Stage,
    TicketTask,
)
from tests._clients_yaml import write_clients_yaml
from tests._reconcile_helpers import _no_op_salvage_payload, _stage_complete_payload
from tests._shared.session_seeding import _make_ticket_task, _seed_completed_session

if TYPE_CHECKING:
    from pathlib import Path

    from cw.native_daemon import FakeNativeDaemonClient

_CLIENT = "test-client"
_PENDING_TICKET = "T-pending"
_OTHER_CLIENT = "other-client"
_FIX_TICKET = "T-fix"
_FIX_SESSION = "fix-session"
_SIDE_LANE = "side"
_EXIT_TIMEOUT = 124
_WAIT_SECONDS = "0.05"


@dataclass(frozen=True)
class _AfterExit:
    """The state an operator exit leaves: one active row and one pending row."""

    active_ticket: str
    session_id: str
    payload: dict[str, Any]
    daemon: FakeNativeDaemonClient

    def row(self, ticket_id: str) -> TicketTask:
        (task,) = [t for t in load_dev_queue().tasks if t.ticket_id == ticket_id]
        return task

    @property
    def active(self) -> TicketTask:
        return self.row(self.active_ticket)

    @property
    def pending(self) -> TicketTask:
        return self.row(_PENDING_TICKET)

    def recorded_result(self) -> dict[str, Any] | None:
        (session,) = [s for s in load_state().sessions if s.id == self.session_id]
        return session.last_result

    def wait(self) -> Result:
        return CliRunner().invoke(
            main,
            [
                "dev-queue",
                "wait",
                self.active_ticket,
                "-c",
                _CLIENT,
                "--timeout",
                _WAIT_SECONDS,
            ],
        )

    def tick(self) -> None:
        """One ``cw dev-queue run --once -c`` tick at cap 1."""
        run_dispatch_loop(
            once=True, max_parallel=1, client=_CLIENT, native_daemon=self.daemon
        )


def _seed(
    client: ClientConfig,
    tmp_path: Path,
    daemon: FakeNativeDaemonClient,
    *,
    payload: dict[str, Any],
    stage: Stage,
    active_lane: str = DEFAULT_LANE,
) -> _AfterExit:
    write_clients_yaml(client)
    ticket = str(payload["ticket_id"])
    session = _seed_completed_session(
        tmp_path,
        tmp_path,
        ticket,
        status=SessionStatus.COMPLETED,
        last_result=payload,
    )
    active = _make_ticket_task(
        ticket_id=ticket,
        status=QueueItemStatus.RUNNING,
        session_id=session.id,
        stage=stage,
        lane=active_lane,
    )
    pending = _make_ticket_task(ticket_id=_PENDING_TICKET)
    save_dev_queue(DevQueueStore(tasks=[active, pending]))
    record_event(
        OrchestratorEventType.SESSION_COMPLETED,
        {"ticket_id": ticket, "session_id": session.id, "client": _CLIENT},
    )
    return _AfterExit(ticket, session.id, payload, daemon)


def _pause(*lanes: str) -> None:
    for lane in lanes:
        result = CliRunner().invoke(main, ["lane", "pause", _CLIENT, lane])
        assert result.exit_code == 0, result.output


@pytest.fixture(autouse=True)
def _main_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client repo has no remote; report its main as current."""
    monkeypatch.setattr(
        "cw.dispatch.gating.freshness.is_main_behind_origin",
        lambda _client, **_kw: (False, "abc", "abc", 0),
    )
    monkeypatch.setattr("cw.cli.dev_queue.wait._WAIT_SENTINEL_POLL_INTERVAL", 0)


@dataclass(frozen=True)
class _Case:
    payload: dict[str, Any]
    stage: Stage
    wait_exit: int
    wait_output: str
    routed: dict[str, object]


_CASES = [
    pytest.param(
        _Case(
            payload=_no_op_salvage_payload(),
            stage=Stage.PLAN,
            wait_exit=0,
            wait_output="NO_OP",
            routed={"status": QueueItemStatus.COMPLETED, "disposition": "no_op"},
        ),
        id="terminal",
    ),
    pytest.param(
        _Case(
            payload=_stage_complete_payload(),
            stage=Stage.IMPL,
            wait_exit=_EXIT_TIMEOUT,
            wait_output="Timeout waiting for",
            routed={
                "status": QueueItemStatus.PENDING,
                "stage": Stage.REVIEW,
                "session_id": None,
            },
        ),
        id="intermediate",
    ),
]


@pytest.mark.parametrize("case", _CASES)
def test_result_survives_operator_exit_and_routes_without_new_work(
    case: _Case,
    sample_client_config: ClientConfig,
    tmp_path: Path,
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    left = _seed(
        sample_client_config,
        tmp_path,
        mock_native_daemon,
        payload=case.payload,
        stage=case.stage,
    )
    active_before = left.active.model_dump()
    pending_before = left.pending.model_dump()

    waited = left.wait()

    assert waited.exit_code == case.wait_exit, waited.output
    assert case.wait_output in waited.output
    assert left.active.model_dump() == active_before
    assert left.pending.model_dump() == pending_before
    assert left.recorded_result() == case.payload
    unconsumed = [e.payload["session_id"] for e in read_pending_completions()]
    assert unconsumed == [left.session_id]

    _pause(DEFAULT_LANE)
    left.tick()

    routed = left.active.model_dump(include=set(case.routed))
    assert routed == case.routed
    assert left.pending.model_dump() == pending_before
    assert left.recorded_result() == case.payload
    assert read_pending_completions() == []
    assert mock_native_daemon.spawn_calls == []


def test_recovery_tick_without_a_pause_claims_the_pending_row(
    sample_client_config: ClientConfig,
    tmp_path: Path,
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    """Why the pause is required: the same tick routes, then claims."""
    left = _seed(
        sample_client_config,
        tmp_path,
        mock_native_daemon,
        payload=_no_op_salvage_payload(),
        stage=Stage.PLAN,
    )

    left.tick()

    assert left.active.status == QueueItemStatus.COMPLETED
    assert left.pending.status == QueueItemStatus.RUNNING
    assert len(mock_native_daemon.spawn_calls) == 1


@pytest.mark.parametrize("pause_side", [True, False])
def test_a_lane_with_no_pending_row_needs_the_pause_too(
    pause_side: bool,
    sample_client_config: ClientConfig,
    tmp_path: Path,
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    """Routing returns the active row to PENDING in its own lane, before the claim."""
    client = sample_client_config.model_copy(
        update={"lanes": [LaneConfig(name=DEFAULT_LANE), LaneConfig(name=_SIDE_LANE)]}
    )
    left = _seed(
        client,
        tmp_path,
        mock_native_daemon,
        payload=_stage_complete_payload(),
        stage=Stage.IMPL,
        active_lane=_SIDE_LANE,
    )
    pending_before = left.pending.model_dump()

    _pause(DEFAULT_LANE)
    if pause_side:
        _pause(_SIDE_LANE)
    left.tick()

    assert left.active.stage == Stage.REVIEW
    assert left.pending.model_dump() == pending_before
    if pause_side:
        assert left.active.status == QueueItemStatus.PENDING
        assert left.active.session_id is None
        assert mock_native_daemon.spawn_calls == []
    else:
        assert left.active.status == QueueItemStatus.RUNNING
        assert left.active.session_id not in {None, left.session_id}
        assert len(mock_native_daemon.spawn_calls) == 1


def test_recovery_tick_starts_a_recorded_fix_worker_despite_the_pause(
    sample_client_config: ClientConfig,
    tmp_path: Path,
    mock_native_daemon: FakeNativeDaemonClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fix handoff ignores the pause and ``-c``; only its own field shows it."""
    left = _seed(
        sample_client_config,
        tmp_path,
        mock_native_daemon,
        payload=_no_op_salvage_payload(),
        stage=Stage.PLAN,
    )
    other = sample_client_config.model_copy(update={"name": _OTHER_CLIENT})
    write_clients_yaml(sample_client_config, other)
    handoff = PendingFixDispatch(
        prompt="fix the findings",
        label="fix",
        cycle=1,
        requested_by_session_id="review-session",
        requested_at=datetime.now(UTC),
    )
    queue = load_dev_queue()
    queue.tasks.append(
        _make_ticket_task(
            ticket_id=_FIX_TICKET,
            client=_OTHER_CLIENT,
            status=QueueItemStatus.RUNNING,
            stage=Stage.REVIEW,
            pending_fix_dispatch=handoff,
        )
    )
    save_dev_queue(queue)
    started: list[str] = []

    def _start_fix_agent(**kwargs: object) -> str:
        started.append(str(kwargs["ticket_id"]))
        return _FIX_SESSION

    monkeypatch.setattr(
        "cw.reconcile.fix_dispatch.dispatch_fix_agent", _start_fix_agent
    )

    _pause(DEFAULT_LANE)
    result = CliRunner().invoke(main, ["lane", "pause", _OTHER_CLIENT, DEFAULT_LANE])
    assert result.exit_code == 0, result.output
    left.tick()

    assert started == [_FIX_TICKET]
    row = left.row(_FIX_TICKET)
    assert row.fix_dispatch_session_id == _FIX_SESSION
    assert row.session_id is None
    assert row.pending_fix_dispatch is None


def test_recovery_tick_is_refused_while_a_loop_holds_the_state_dir(
    sample_client_config: ClientConfig,
    tmp_path: Path,
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    left = _seed(
        sample_client_config,
        tmp_path,
        mock_native_daemon,
        payload=_no_op_salvage_payload(),
        stage=Stage.PLAN,
    )
    before = load_dev_queue()

    with dispatch_loop_lock(), pytest.raises(DispatchLoopLockedError):
        left.tick()

    assert load_dev_queue() == before
    assert mock_native_daemon.spawn_calls == []
