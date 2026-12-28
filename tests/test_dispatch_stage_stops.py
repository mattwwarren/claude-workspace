"""The dispatcher holds a ticket at an operator stage stop (#4420, ADR-0027).

A stop is approval to start the next stage. A worker's result, a multi-stage
result, an approved plan on disk and a regressed ticket all have to stop there;
a client that sets neither key behaves exactly as before.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from cw import guided_automation as automation
from cw.config import clients_file, dev_queue_file, load_state, save_state
from cw.cw_operator_events import _is_held
from cw.dev_queue import (
    FINALIZE_GATE_HELD_DISPOSITION,
    STAGE_STOP_HELD_DISPOSITION,
    STAGE_STOP_UNENFORCEABLE_DISPOSITION,
    _stage_regress,
    approve_ticket,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.dispositions import HOLD_DISPOSITIONS
from cw.dev_queue.gates import DRAIN_DISPOSITIONS
from cw.dev_queue.requeue.plan_guard import _ImplBypassPlanCheck
from cw.dispatch import (
    apply_staged_decision,
    consume_completed_sessions,
    dispatch_tick,
)
from cw.dispatch.claim.screening import _claim_next_pending
from cw.doctor.wedge._constants import _OPERATOR_GATED_PARK_DISPOSITIONS
from cw.events import read_events, record_event
from cw.exceptions import ApproveGateError, CwError
from cw.models import (
    ClientConfig,
    DevQueueStore,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    ReapPolicy,
    SessionStatus,
    Stage,
    StagePipelineConfig,
    TicketTask,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.queue_rows import _revert_claimed_task_to_pending
from cw.reconcile import reconcile
from tests._clients_yaml import write_clients_yaml
from tests._reconcile_helpers import run_gate_recipes_prefetched, use_reconcile_daemon
from tests._shared.git_repos import _clean_git_env
from tests._shared.review_builders import plan_body, stub_fetch_plan
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)
from tests._shared.stage_stop_builders import no_stop_client, stop_client
from tests._shared.workflow_text import _REPO_ROOT
from tests._ticket_view_helpers import invoke_dev_queue, patch_roster
from tests.test_reconcile_gate_recipes import _clean_result, _plan_result

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_TICKET = "STOP-1"
_CLIENT = "test-client"
_PR_URL = "https://example.test/pr/1"
_RULE_1 = "Rule 1"
_RULE_3 = "Rule 3"
_RULE_WALK = "stage_walk"


def _running(stage: Stage, **overrides: object) -> TicketTask:
    fields: dict[str, object] = {
        "ticket_id": _TICKET,
        "client": _CLIENT,
        "status": QueueItemStatus.RUNNING,
        "stage": stage,
        "session_id": "sess-stop",
        **overrides,
    }
    return _make_ticket_task(**fields)


def _result(status: str, stage_reached: str, tier: str = "small") -> dict[str, object]:
    return {
        "status": status,
        "stage_reached": stage_reached,
        "scope": {"tier": tier, "forbidden_touched": False},
        "health": {"recommendation": "PROCEED"},
    }


def _route(
    task: TicketTask, result: dict[str, object], client: ClientConfig
) -> TicketTask:
    save_dev_queue(DevQueueStore(tasks=[task]))
    status = result["status"]
    assert isinstance(status, str)
    apply_staged_decision(task, status, result, {client.name: client})
    return task


def _payloads(event_type: OrchestratorEventType) -> list[dict[str, Any]]:
    return [event.payload for event in read_events(event_types=[event_type])]


def _pages() -> list[dict[str, Any]]:
    return _payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION)


def _rules() -> list[object]:
    decisions = _payloads(OrchestratorEventType.SCOPE_ROUTING_DECISION)
    return [payload["rule"] for payload in decisions]


def _assert_held(task: TicketTask, stage: Stage, key: str, source: str) -> None:
    entered = {"impl_gate": "impl", "review_gate": "review"}[key]
    assert task.status is QueueItemStatus.BLOCKED_ON_USER
    assert task.disposition == STAGE_STOP_HELD_DISPOSITION
    assert task.stage is stage
    assert task.session_id == "sess-stop"
    assert task.unproductive_attempts == 0
    assert _pages() == [
        {
            "session_id": "sess-stop",
            "session_name": "",
            "client": _CLIENT,
            "ticket_id": _TICKET,
            "claude_session_id": None,
            "paused_status": "stage_stop_held",
            "breadcrumbs": (
                f"{key}: manual (from {source}) stops lane 'default' before"
                f" {entered}. Release this one stop with `cw dev-queue approve"
                f" {_TICKET} -c {_CLIENT}`."
            ),
            "crashed": False,
            "lane": "default",
        }
    ]


class TestWorkerResultParksAtStop:
    @pytest.mark.parametrize(
        ("status", "rule"),
        [("plan_pending_approval", _RULE_1), ("stage_complete", _RULE_3)],
    )
    def test_a_finished_plan_stops_before_implementation(
        self, status: str, rule: str
    ) -> None:
        task = _route(
            _running(Stage.PLAN),
            _result(status, "stage1_plan"),
            stop_client(impl=True),
        )
        _assert_held(task, Stage.PLAN, "impl_gate", "client")
        assert _rules() == [rule]

    def test_finished_implementation_stops_before_review(self) -> None:
        task = _route(
            _running(Stage.IMPL, pr_url=_PR_URL),
            _result("stage_complete", "stage2_impl"),
            stop_client(lanes=[LaneConfig(name="default", review_gate="manual")]),
        )
        _assert_held(task, Stage.IMPL, "review_gate", "lane")
        assert _rules() == [_RULE_3]
        assert task.pr_url == _PR_URL

    def test_a_stop_only_holds_its_own_boundary(self) -> None:
        task = _route(
            _running(Stage.PLAN),
            _result("stage_complete", "stage1_plan"),
            stop_client(review=True),
        )
        assert (task.stage, task.status) == (Stage.IMPL, QueueItemStatus.PENDING)
        assert _pages() == []


class TestMultiStageResult:
    """A worker that ran past its own stage does not carry the ticket past a stop."""

    @pytest.mark.parametrize(
        ("client", "stage", "key"),
        [
            (stop_client(impl=True, review=True), Stage.PLAN, "impl_gate"),
            (stop_client(review=True), Stage.IMPL, "review_gate"),
        ],
        ids=["both-stops", "review-only"],
    )
    def test_the_walk_parks_at_the_first_stop(
        self, client: ClientConfig, stage: Stage, key: str
    ) -> None:
        task = _route(
            _running(Stage.PLAN),
            _result("stage_complete", "stage3_review"),
            client,
        )
        _assert_held(task, stage, key, "client")
        assert _rules() == [_RULE_WALK]


class TestLargeTierPlan:
    def test_it_keeps_the_approval_park_and_pages(self) -> None:
        """The plan recipe would release this park; under a stop it must not."""
        result = {
            **_result("plan_pending_approval", "stage1_plan", tier="large"),
            "plan_draft_fingerprint": "a" * 64,
        }
        held = _route(_running(Stage.PLAN), result, stop_client(impl=True))

        assert held.status is QueueItemStatus.BLOCKED_ON_USER
        assert held.disposition == "plan_pending_approval"
        assert [page["paused_status"] for page in _pages()] == ["approval_gate"]

    def test_the_same_park_without_a_stop_is_left_to_the_recipe(self) -> None:
        result = {
            **_result("plan_pending_approval", "stage1_plan", tier="large"),
            "plan_draft_fingerprint": "a" * 64,
        }
        _route(_running(Stage.PLAN), result, no_stop_client())
        assert _pages() == []


class TestPlanBypass:
    @pytest.mark.parametrize(
        ("stopped", "prompt", "stage"),
        [
            (True, f"/auto-dev-plan {_TICKET} --headless", Stage.PLAN),
            (False, f"/auto-dev-impl {_TICKET} --headless", Stage.IMPL),
        ],
        ids=["stopped", "no-stop"],
    )
    def test_an_approved_plan_on_disk_does_not_cross_the_stop(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        stopped: bool,
        prompt: str,
        stage: Stage,
    ) -> None:
        from cw.worktree import create_worktree

        client = sample_client_config.model_copy(
            update={"impl_gate": "manual"} if stopped else {}
        )
        write_clients_yaml(client)
        branch = f"{client.feature_branch_prefix}/{_TICKET}"
        worktree = create_worktree(client, branch, allow_dirty_reuse=True)
        plan = worktree / ".cw" / "plan.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(plan_body(), encoding="utf-8")
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))

        dispatch_tick(simple_config, native_daemon=mock_native_daemon)

        assert mock_native_daemon.spawn_calls[0][1].splitlines()[0] == prompt
        assert load_dev_queue().tasks[0].stage is stage


class TestMixedClients:
    """One dispatcher; two clients that differ only by settings (ADR-0028)."""

    def test_the_stopped_client_waits_while_the_other_moves_on(
        self,
        make_git_repo: Callable[[str], Path],
        mock_native_daemon: FakeNativeDaemonClient,
        tmp_path: Path,
    ) -> None:
        training = _repo_client(make_git_repo, tmp_path, "training", impl=True)
        mature = _repo_client(make_git_repo, tmp_path, "mature")
        write_clients_yaml(training, mature)
        rows = [_finished_plan("training", "T-1"), _finished_plan("mature", "M-1")]
        save_dev_queue(DevQueueStore(tasks=rows))
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"training": 1, "mature": 1},
        )

        consume_completed_sessions()
        for _ in range(3):
            dispatch_tick(config, native_daemon=mock_native_daemon)

        prompts = [call[1].splitlines()[0] for call in mock_native_daemon.spawn_calls]
        assert prompts == ["/auto-dev-impl M-1 --headless"]
        stored = {task.ticket_id: task for task in load_dev_queue().tasks}
        assert stored["T-1"].status is QueueItemStatus.BLOCKED_ON_USER
        assert stored["T-1"].disposition == STAGE_STOP_HELD_DISPOSITION
        assert stored["T-1"].stage is Stage.PLAN
        assert stored["T-1"].session_id == "sess-T-1"
        assert stored["M-1"].stage is Stage.IMPL


def _repo_client(
    make_git_repo: Callable[[str], Path],
    tmp_path: Path,
    name: str,
    **fields: Any,
) -> ClientConfig:
    return stop_client(
        name,
        workspace=make_git_repo(f"workspace/{name}"),
        worktree_base=tmp_path / "worktrees" / name,
        **fields,
    )


def _finished_plan(client: str, ticket_id: str) -> TicketTask:
    session_id = f"sess-{ticket_id}"
    _seed_sessions(
        _make_daemon_session(
            id=session_id,
            name=f"{client}/auto-dev/{ticket_id}",
            client=client,
            status="completed",
            last_result=_result("stage_complete", "stage1_plan"),
        )
    )
    record_event(
        OrchestratorEventType.SESSION_COMPLETED,
        {"ticket_id": ticket_id, "session_id": session_id, "client": client},
    )
    return _running(
        Stage.PLAN, ticket_id=ticket_id, client=client, session_id=session_id
    )


class TestOmittedSettings:
    @pytest.mark.parametrize(
        ("stage", "reached", "landed"),
        [
            (Stage.PLAN, "stage1_plan", Stage.IMPL),
            (Stage.IMPL, "stage2_impl", Stage.REVIEW),
        ],
    )
    def test_transitions_and_events_are_unchanged(
        self, stage: Stage, reached: str, landed: Stage
    ) -> None:
        task = _route(
            _running(stage), _result("stage_complete", reached), no_stop_client()
        )
        assert (task.stage, task.status) == (landed, QueueItemStatus.PENDING)
        assert (task.disposition, task.session_id) == (None, None)
        assert _pages() == []
        assert _rules() == [_RULE_3]


def test_a_regressed_ticket_stops_again() -> None:
    client = stop_client(review=True)
    task = _running(Stage.REVIEW, status=QueueItemStatus.BLOCKED_ON_USER)
    _stage_regress(task, Stage.IMPL)
    assert task.stage is Stage.IMPL
    task.status = QueueItemStatus.RUNNING
    task.session_id = "sess-stop"

    _route(task, _result("stage_complete", "stage2_impl"), client)

    _assert_held(task, Stage.IMPL, "review_gate", "client")


# -- claim: a stop that cannot be enforced --------------------------------------

_ALL = [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]


def _pending(stage: Stage, **overrides: object) -> TicketTask:
    return _running(stage, status=QueueItemStatus.PENDING, session_id=None, **overrides)


def _claim(client: ClientConfig) -> TicketTask | None:
    claimed, _ = _claim_next_pending(
        _CLIENT,
        lane="default",
        client=client,
        config=OrchestratorConfig(
            tick_interval_seconds=30, per_client_max_parallel={_CLIENT: 4}
        ),
        review_approval_holds=None,
    )
    return claimed


def _pipeline(*stages: Stage) -> StagePipelineConfig:
    return StagePipelineConfig(stages=list(stages))


class TestUnenforceableStop:
    @pytest.mark.parametrize(
        ("key", "stages", "stop_stage", "problem", "where"),
        [
            ("review_gate", _ALL[:2], "review", "absent", "not in the pipeline"),
            ("impl_gate", _ALL[1:], "impl", "first", "the first stage of the pipeline"),
        ],
        ids=["absent", "first"],
    )
    def test_it_parks_uncharged_before_any_claim(
        self, key: str, stages: list[Stage], stop_stage: str, problem: str, where: str
    ) -> None:
        fields: dict[str, Any] = {key: "manual"}
        client = stop_client(pipeline=_pipeline(*stages), **fields)
        row = _pending(stages[0], attempts=2, unproductive_attempts=1, pr_url=_PR_URL)
        save_dev_queue(DevQueueStore(tasks=[row]))

        assert _claim(client) is None

        parked = load_dev_queue().tasks[0]
        reason = (
            f"{key}: manual cannot be enforced on lane 'default': stage"
            f" '{stop_stage}' is {where}. Remove {key} or change the lane's"
            " pipeline stages, then run `cw dev-queue requeue"
            f" {_TICKET} -c {_CLIENT}`."
        )
        assert parked.status is QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == STAGE_STOP_UNENFORCEABLE_DISPOSITION
        assert parked.blocked_reason == reason
        assert (parked.attempts, parked.unproductive_attempts) == (2, 1)
        assert parked.pr_url == _PR_URL
        assert _pages() == [
            {
                "session_id": "",
                "session_name": "",
                "client": _CLIENT,
                "ticket_id": _TICKET,
                "claude_session_id": None,
                "paused_status": "stage_stop_unenforceable",
                "breadcrumbs": reason,
                "crashed": False,
                "lane": "default",
                "stop_key": key,
                "stop_stage": stop_stage,
                "problem": problem,
            }
        ]

    def test_the_lane_pipeline_decides(self) -> None:
        """A lane whose own pipeline has no review stage refuses the client stop."""
        lane = LaneConfig(name="default", pipeline=_pipeline(*_ALL[:2]))
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        assert _claim(stop_client(review=True, lanes=[lane])) is None
        parked = load_dev_queue().tasks[0]
        assert parked.disposition == STAGE_STOP_UNENFORCEABLE_DISPOSITION

    def test_a_compatible_pipeline_is_claimed(self) -> None:
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        assert _claim(stop_client(impl=True, review=True)) is not None

    def test_an_old_finalize_gate_without_review_still_dispatches(self) -> None:
        lane = LaneConfig(
            name="default",
            finalize_gate="manual",
            signoff="operator",
            pipeline=_pipeline(Stage.PLAN, Stage.IMPL, Stage.FINALIZE),
        )
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        assert _claim(stop_client(lanes=[lane])) is not None

    def test_a_config_fix_and_requeue_release_it(self) -> None:
        broken = stop_client(review=True, pipeline=_pipeline(*_ALL[:2]))
        fixed = stop_client(review=True)
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        assert _claim(broken) is None

        write_clients_yaml(fixed)
        requeue_ticket(_TICKET, _CLIENT)

        assert _claim(fixed) is not None


@pytest.mark.parametrize(
    "disposition",
    [STAGE_STOP_HELD_DISPOSITION, STAGE_STOP_UNENFORCEABLE_DISPOSITION],
)
def test_a_stop_pages_at_once_and_is_never_drained(disposition: str) -> None:
    row = _running(
        Stage.PLAN, status=QueueItemStatus.BLOCKED_ON_USER, disposition=disposition
    )
    assert disposition not in HOLD_DISPOSITIONS
    assert disposition not in DRAIN_DISPOSITIONS
    assert not _is_held(row)
    # `cw doctor --reap` must not revert it either.
    assert disposition in _OPERATOR_GATED_PARK_DISPOSITIONS


# -- one release, one stop, whatever happens in between (#4423) ---------------------

_REACHED = {
    Stage.PLAN: "stage1_plan",
    Stage.IMPL: "stage2_impl",
    Stage.REVIEW: "stage3_review",
}


def _row(ticket_id: str = _TICKET) -> TicketTask:
    return next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)


def _position(ticket_id: str = _TICKET) -> tuple[Stage, QueueItemStatus]:
    row = _row(ticket_id)
    return row.stage, row.status


class _Loop:
    """One dispatch loop over the real queue, session and event files."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *clients: str) -> None:
        self._monkeypatch = monkeypatch
        self.config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel=dict.fromkeys(clients, 2),
        )
        self.restart()

    def restart(self) -> None:
        """A new process and daemon: only what is on disk survives."""
        self.daemon = FakeNativeDaemonClient()
        use_reconcile_daemon(self._monkeypatch, self.daemon)

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            consume_completed_sessions()
            dispatch_tick(self.config, native_daemon=self.daemon)

    def prompts(self) -> list[str]:
        """Each spawned worker's command line, the first line of its prompt."""
        return [prompt.splitlines()[0] for _, prompt in self.daemon.spawn_calls]

    def finish(self, ticket_id: str = _TICKET, reached: str | None = None) -> str:
        """The row's worker reports success and ends; returns its session id."""
        row = _row(ticket_id)
        result = _result("stage_complete", reached or _REACHED[row.stage])
        session_id = self.end_worker(ticket_id, result)
        self.report(ticket_id, session_id, row.client)
        return session_id

    def end_worker(
        self, ticket_id: str = _TICKET, result: dict[str, object] | None = None
    ) -> str:
        """Close the row's worker, with no completion event; returns its id."""
        row = _row(ticket_id)
        assert row.status is QueueItemStatus.RUNNING
        state = load_state()
        session = next(s for s in state.sessions if s.id == row.session_id)
        session.last_result = result
        session.status = SessionStatus.COMPLETED
        session.completed_at = datetime.now(UTC)
        save_state(state)
        assert session.surface_ref is not None
        self.daemon.stop(session.surface_ref)
        return session.id

    def report(self, ticket_id: str, session_id: str, client: str = _CLIENT) -> None:
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": ticket_id, "session_id": session_id, "client": client},
        )


_HELD_AT_PLAN = (Stage.PLAN, QueueItemStatus.BLOCKED_ON_USER)
_QUEUED_FOR_IMPL = (Stage.IMPL, QueueItemStatus.PENDING)
_HELD_AT_IMPL = (Stage.IMPL, QueueItemStatus.BLOCKED_ON_USER)


class TestOneReleaseOneStop:
    """One approval moves one ticket past one stop, once (ADR-0027 D-3)."""

    @pytest.fixture(autouse=True)
    def _no_tracker_plan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for module in ("dev_queue.lifecycle", "reconcile.gate_recipes"):
            stub_fetch_plan(
                monkeypatch, None, target=f"cw.{module}.fetch_approved_plan_comment"
            )

    @pytest.fixture
    def loop(
        self,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> _Loop:
        """One ticket whose finished plan is held at ``impl_gate``."""
        client = _repo_client(make_git_repo, tmp_path, _CLIENT, impl=True, review=True)
        write_clients_yaml(client)
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        loop = _Loop(monkeypatch, _CLIENT)
        loop.tick()
        loop.finish()
        loop.tick()
        assert _position() == _HELD_AT_PLAN
        assert _row().disposition == STAGE_STOP_HELD_DISPOSITION
        return loop

    def test_training_waits_at_each_stop_while_mature_runs_through(
        self,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        lane = LaneConfig(name="default", finalize_gate="manual")
        write_clients_yaml(
            _repo_client(
                make_git_repo,
                tmp_path,
                "training",
                impl=True,
                review=True,
                lanes=[lane],
            ),
            _repo_client(make_git_repo, tmp_path, "mature"),
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _pending(Stage.PLAN, ticket_id="T-1", client="training"),
                    _pending(Stage.PLAN, ticket_id="M-1", client="mature"),
                ]
            )
        )
        loop = _Loop(monkeypatch, "training", "mature")
        loop.tick()

        parks = [
            (Stage.PLAN, STAGE_STOP_HELD_DISPOSITION, Stage.IMPL),
            (Stage.IMPL, STAGE_STOP_HELD_DISPOSITION, Stage.REVIEW),
            (Stage.REVIEW, FINALIZE_GATE_HELD_DISPOSITION, Stage.FINALIZE),
        ]
        for stage, disposition, following in parks:
            loop.finish("T-1")
            loop.finish("M-1")
            loop.tick()
            assert _position("T-1") == (stage, QueueItemStatus.BLOCKED_ON_USER)
            assert _position("M-1") == (following, QueueItemStatus.RUNNING)

            patch_roster(monkeypatch, set())
            shown = invoke_dev_queue("show", "T-1", "-c", "training").output
            assert f"disposition: {disposition}" in shown
            assert "cw dev-queue approve T-1 -c training" in shown
            assert "operator-only human gate" in shown

            approve_ticket("T-1", "training")
            assert _position("T-1") == (following, QueueItemStatus.PENDING)
            loop.tick()
            assert _position("T-1") == (following, QueueItemStatus.RUNNING)

    def test_a_retry_keeps_the_release_and_the_next_stop(self, loop: _Loop) -> None:
        approve_ticket(_TICKET, _CLIENT)
        loop.tick()
        first = loop.end_worker()
        assert _revert_claimed_task_to_pending(
            _CLIENT, _TICKET, expected_session_id=first
        )
        assert _position() == _QUEUED_FOR_IMPL

        loop.tick()

        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        assert _row().session_id != first
        loop.finish()
        loop.tick()
        assert _position() == _HELD_AT_IMPL
        assert _row().disposition == STAGE_STOP_HELD_DISPOSITION

    def test_a_restart_neither_forgets_nor_repeats_a_release(self, loop: _Loop) -> None:
        loop.restart()
        loop.tick(2)
        assert _position() == _HELD_AT_PLAN
        assert loop.prompts() == []

        approve_ticket(_TICKET, _CLIENT)
        loop.restart()
        loop.tick(2)

        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        assert loop.prompts() == [f"/auto-dev-impl {_TICKET} --headless"]

    def test_repeated_ticks_leave_a_held_row_alone(self, loop: _Loop) -> None:
        spawned = len(loop.daemon.spawn_calls)
        before = dev_queue_file().read_bytes()
        loop.tick(4)
        assert dev_queue_file().read_bytes() == before
        assert len(loop.daemon.spawn_calls) == spawned
        assert [p["paused_status"] for p in _pages()] == ["stage_stop_held"]

    @pytest.fixture
    def _auto_recovery(self, loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
        """Reconcile may act, and sees a roster without this ticket's worker."""
        config = loop.config.model_copy(update={"reap_policy": ReapPolicy.AUTO})
        monkeypatch.setattr(
            "cw.reconcile.core.load_orchestrator_config", lambda: config
        )
        monkeypatch.setattr(
            "cw.reconcile._deps.pr_is_merged_for_ticket",
            lambda _tid, **_kw: (False, True),
        )
        # A live bystander, so an empty roster does not read as a daemon outage.
        monkeypatch.setattr(
            "cw.reconcile.core._claude_agents_json",
            lambda: [{"sessionId": "decoy000"}],
        )

    @pytest.mark.usefixtures("_auto_recovery")
    def test_recovery_leaves_a_held_row_whose_session_is_gone(
        self, loop: _Loop
    ) -> None:
        state = load_state()
        state.sessions = []
        save_state(state)
        reconcile()
        loop.tick()
        assert _position() == _HELD_AT_PLAN
        assert _row().disposition == STAGE_STOP_HELD_DISPOSITION

    @pytest.mark.usefixtures("_auto_recovery")
    def test_recovery_of_a_released_row_keeps_the_next_stop(self, loop: _Loop) -> None:
        approve_ticket(_TICKET, _CLIENT)
        loop.tick()
        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        # The worker vanished, past the grace reconcile gives a new spawn.
        state = load_state()
        session = next(s for s in state.sessions if s.id == _row().session_id)
        session.started_at -= timedelta(hours=1)
        session.surface_bound_at = session.started_at
        save_state(state)
        assert reconcile().reverted_ticket_ids == [_TICKET]
        assert _position() == _QUEUED_FOR_IMPL

        loop.tick()
        loop.finish()
        loop.tick()
        assert _position() == _HELD_AT_IMPL

    def test_a_replayed_result_releases_nothing(self, loop: _Loop) -> None:
        plan_session = _row().session_id
        assert plan_session is not None
        approve_ticket(_TICKET, _CLIENT)
        loop.report(_TICKET, plan_session)
        loop.tick()
        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        impl_session = _row().session_id

        loop.report(_TICKET, plan_session)
        loop.tick()

        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        assert _row().session_id == impl_session

    def test_a_stale_approval_is_refused(self, loop: _Loop) -> None:
        approve_ticket(_TICKET, _CLIENT)
        with pytest.raises(ApproveGateError, match="status is 'pending'"):
            approve_ticket(_TICKET, _CLIENT)
        loop.tick()
        with pytest.raises(ApproveGateError, match="status is 'running'"):
            approve_ticket(_TICKET, _CLIENT)
        assert _row().stage is Stage.IMPL

    def test_a_ticket_sent_back_needs_a_new_approval(self, loop: _Loop) -> None:
        approve_ticket(_TICKET, _CLIENT)
        loop.tick()
        loop.finish()
        loop.tick()
        assert _position() == _HELD_AT_IMPL
        requeue_ticket(_TICKET, _CLIENT, "plan", allow_regress=True)
        loop.tick()
        loop.finish()
        loop.tick()
        assert _position() == _HELD_AT_PLAN

    @pytest.mark.parametrize("rival", ["approve", "requeue"])
    def test_concurrent_releases_cross_one_boundary(
        self, loop: _Loop, monkeypatch: pytest.MonkeyPatch, rival: str
    ) -> None:
        monkeypatch.setattr(
            "cw.dev_queue.requeue.stage_gate._impl_bypass_plan_available",
            lambda *_a, **_k: _ImplBypassPlanCheck(True, True, None),
        )
        start = threading.Barrier(2)
        outcomes: list[str] = []

        def _run(release: Callable[[], object]) -> None:
            start.wait(timeout=10)
            try:
                release()
            except CwError:
                outcomes.append("refused")
            else:
                outcomes.append("released")

        releases: list[Callable[[], object]] = [
            lambda: approve_ticket(_TICKET, _CLIENT),
            lambda: (
                approve_ticket(_TICKET, _CLIENT)
                if rival == "approve"
                else requeue_ticket(_TICKET, _CLIENT, "impl", operator_release=True)
            ),
        ]
        threads = [threading.Thread(target=_run, args=(r,)) for r in releases]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert sorted(outcomes) == ["refused", "released"]
        assert _position() == _QUEUED_FOR_IMPL
        changes = _payloads(OrchestratorEventType.TASK_STAGE_CHANGED)
        assert [(c["old_stage"], c["new_stage"]) for c in changes] == [("plan", "impl")]

    def test_a_multi_stage_result_is_not_walked_again(
        self,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        write_clients_yaml(
            _repo_client(make_git_repo, tmp_path, _CLIENT, impl=True, review=True)
        )
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        loop = _Loop(monkeypatch, _CLIENT)
        loop.tick()
        old = loop.finish(reached="stage3_review")
        loop.tick()
        assert _position() == _HELD_AT_PLAN

        approve_ticket(_TICKET, _CLIENT)
        assert _position() == _QUEUED_FOR_IMPL
        loop.report(_TICKET, old)
        loop.tick(2)
        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)

    def test_a_sibling_and_the_settings_are_untouched(self, loop: _Loop) -> None:
        store = load_dev_queue()
        sibling = store.tasks[0].model_copy(update={"ticket_id": "STOP-2"})
        store.tasks.append(sibling)
        save_dev_queue(store)
        before = _row("STOP-2").model_dump()
        settings = clients_file().read_bytes()

        approve_ticket(_TICKET, _CLIENT)
        loop.tick()

        assert _row().stage is Stage.IMPL
        assert _row("STOP-2").model_dump() == before
        assert clients_file().read_bytes() == settings

    @pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "control"])
    def test_the_gate_recipes_release_no_stop(
        self, tmp_path: Path, stopped: bool
    ) -> None:
        """The control rows prove both recipes would act without the stops."""
        recipes = {"auto_approve_clean_review": True, "auto_adopt_clean_plan": True}
        lane = LaneConfig(
            name="default",
            gate_recipes=recipes,
            finalize_gate="manual" if stopped else None,
        )
        client = stop_client(
            _CLIENT, impl=stopped, workspace=tmp_path / "ws", lanes=[lane]
        )
        write_clients_yaml(client, ensure_workspaces=True)
        rows = [
            ("P-1", Stage.PLAN, _plan_result(), STAGE_STOP_HELD_DISPOSITION),
            ("R-1", Stage.REVIEW, _clean_result(), FINALIZE_GATE_HELD_DISPOSITION),
        ]
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _running(
                        stage,
                        ticket_id=ticket,
                        session_id=f"sess-{ticket}",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition=disposition if stopped else "approval_gate",
                    )
                    for ticket, stage, _, disposition in rows
                ]
            )
        )
        _seed_sessions(
            *(
                _make_daemon_session(
                    id=f"sess-{ticket}",
                    name=f"{_CLIENT}/auto-dev/{ticket}",
                    client=_CLIENT,
                    surface_ref=None,
                    worktree_path=None,
                    last_result=result,
                )
                for ticket, _, result, _ in rows
            )
        )
        before = dev_queue_file().read_bytes()
        config = OrchestratorConfig(gate_recipes_enabled=True)

        released = [
            ticket
            for _ in range(3)
            for ticket in run_gate_recipes_prefetched(
                now=datetime.now(UTC), config=config
            )
        ]

        assert sorted(released) == ([] if stopped else ["P-1", "R-1"])
        assert (dev_queue_file().read_bytes() == before) is stopped


class TestAutomatedPlanAndReview:
    """What ``cw guided apply`` saves is what the next ticket meets (#4424)."""

    def test_the_next_ticket_stops_before_implement_and_finalize(
        self,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        for module in ("dev_queue.lifecycle", "reconcile.gate_recipes"):
            stub_fetch_plan(
                monkeypatch, None, target=f"cw.{module}.fetch_approved_plan_comment"
            )
        client = _repo_client(make_git_repo, tmp_path, _CLIENT)
        write_clients_yaml(client)
        selected = ("plan", "review")
        automation.apply(
            _CLIENT, selected, automation.propose(_CLIENT, selected).digest
        )
        save_dev_queue(DevQueueStore(tasks=[_pending(Stage.PLAN)]))
        loop = _Loop(monkeypatch, _CLIENT)
        loop.tick()

        loop.finish()
        loop.tick(2)
        assert _position() == _HELD_AT_PLAN
        assert _row().disposition == STAGE_STOP_HELD_DISPOSITION

        approve_ticket(_TICKET, _CLIENT)
        loop.tick()
        assert _position() == (Stage.IMPL, QueueItemStatus.RUNNING)
        loop.finish()
        loop.tick()
        # Review was automated, so nothing waits before it.
        assert _position() == (Stage.REVIEW, QueueItemStatus.RUNNING)
        loop.finish()
        loop.tick(2)
        assert _position() == (Stage.REVIEW, QueueItemStatus.BLOCKED_ON_USER)
        assert _row().disposition == FINALIZE_GATE_HELD_DISPOSITION

    def test_a_human_merge_setting_still_refuses_arming(
        self, make_git_repo: Callable[[str], Path], tmp_path: Path
    ) -> None:
        client = _repo_client(make_git_repo, tmp_path, _CLIENT, impl=True)
        write_clients_yaml(client)
        config = client.workspace_path / ".claude" / "project-config.yaml"
        config.parent.mkdir()
        config.write_text("pr:\n  auto_merge: false\n")
        automation.apply(
            _CLIENT,
            automation.STAGES,
            automation.propose(_CLIENT, automation.STAGES).digest,
        )

        script = _REPO_ROOT / ".claude" / "scripts" / "prep_pr_finalize.py"
        repo = str(client.workspace_path)
        checked = subprocess.run(
            [sys.executable, script, "check-automerge-allowed", "--repo-path", repo],
            capture_output=True,
            text=True,
            check=False,
            env=_clean_git_env(),
        )

        assert (checked.returncode, checked.stdout) == (1, "false\n"), checked.stderr
