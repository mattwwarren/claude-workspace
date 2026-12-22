"""The dispatcher holds a ticket at an operator stage stop (#4420, ADR-0027).

A stop is approval to start the next stage. A worker's result, a multi-stage
result, an approved plan on disk and a regressed ticket all have to stop there;
a client that sets neither key behaves exactly as before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cw.cw_operator_events import _is_held
from cw.dev_queue import (
    STAGE_STOP_HELD_DISPOSITION,
    STAGE_STOP_UNENFORCEABLE_DISPOSITION,
    _stage_regress,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.gates import DRAIN_DISPOSITIONS, HOLD_DISPOSITIONS
from cw.dispatch import (
    apply_staged_decision,
    consume_completed_sessions,
    dispatch_tick,
)
from cw.dispatch.claim.screening import _claim_next_pending
from cw.doctor.wedge._constants import _OPERATOR_GATED_PARK_DISPOSITIONS
from cw.events import read_events, record_event
from cw.models import (
    ClientConfig,
    DevQueueStore,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    StagePipelineConfig,
    TicketTask,
)
from tests._clients_yaml import write_clients_yaml
from tests._shared.review_builders import plan_body
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)
from tests._shared.stage_stop_builders import no_stop_client, stop_client

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.native_daemon import FakeNativeDaemonClient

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

        assert mock_native_daemon.spawn_calls[0][1] == prompt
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

        prompts = [call[1] for call in mock_native_daemon.spawn_calls]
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
    *,
    impl: bool = False,
) -> ClientConfig:
    return stop_client(
        name,
        impl=impl,
        workspace=make_git_repo(f"workspace/{name}"),
        worktree_base=tmp_path / "worktrees" / name,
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
        client = stop_client(pipeline=_pipeline(*stages), **{key: "manual"})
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
