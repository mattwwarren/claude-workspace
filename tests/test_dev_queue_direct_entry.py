"""Direct stage entry checks the operator stops (#4423, ADR-0027).

``requeue --stage``, ``add --stage`` and ``add --adopt-pr`` place a ticket at a
named stage. An operator's command releases the stop before that stage and no
other; a dispatch worker releases none. ``cw.dev_queue.direct_entry`` is the one
rule all three share.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cw.config import dev_queue_file, load_state
from cw.dev_queue import (
    FINALIZE_GATE_HELD_DISPOSITION,
    STAGE_STOP_HELD_DISPOSITION,
    add_ticket,
    load_dev_queue,
    precheck_requeue,
    requeue_ticket,
)
from cw.dev_queue.crud import add_ticket_if_absent
from cw.dev_queue.direct_entry import UnreleasedStop, unreleased_stop
from cw.dev_queue.requeue.plan_guard import _ImplBypassPlanCheck
from cw.exceptions import RequeueStageError
from cw.models import (
    LaneConfig,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
    StagePipelineConfig,
)
from cw.native_daemon import FakeNativeDaemonClient
from tests._adopt_pr_helpers import (
    FIXTURE_CONFLICTING,
    FIXTURE_GREEN_UNKNOWN,
    load_adopt_fixture,
    make_repair_feedback,
    stub_pr_view,
)
from tests._cli_review_helpers import _enter_operator_machine, _write_session_context
from tests._clients_yaml import write_clients_yaml
from tests._doctor_helpers import write_orchestrator_yaml
from tests._reconcile_helpers import _mk_routed_session
from tests._shared.stage_stop_builders import stop_client
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    events_of,
    invoke_dev_queue,
    make_blocked,
    make_task,
    patch_roster,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask

_ALL = [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
_WORKER_REFUSAL = "A dispatch worker cannot cross an operator stop"
_MOVE_EVENTS = (
    OrchestratorEventType.TASK_STAGE_CHANGED,
    OrchestratorEventType.TICKET_REQUEUED,
    OrchestratorEventType.TICKET_ENQUEUED,
)


@pytest.fixture(autouse=True)
def _operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_roster(monkeypatch, set())
    _enter_operator_machine(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def _plan_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """An approved plan exists, so only a stop can refuse a move to IMPL."""
    monkeypatch.setattr(
        "cw.dev_queue.requeue.stage_gate._impl_bypass_plan_available",
        lambda *_a, **_k: _ImplBypassPlanCheck(True, True, None),
    )


def _enter_worker_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = tmp_path / "worker-wt"
    _write_session_context(worker, headless=True)
    monkeypatch.chdir(worker)


def _enter_worker_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = tmp_path / "worker-wt"
    _write_session_context(worker, headless=True)
    scratch = worker / ".cw" / "tmp"
    scratch.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(scratch))


_AS_WORKER = pytest.mark.parametrize(
    "enter_worker",
    [_enter_worker_cwd, _enter_worker_tmpdir],
    ids=["headless-cwd", "worker-tmpdir"],
)


def _configure(tmp_path: Path, **fields: Any) -> ClientConfig:
    client = stop_client(ACME, workspace=tmp_path / "ws", **fields)
    write_clients_yaml(client, ensure_workspaces=True)
    return client


def _requeue(
    stage: str, *, operator: bool, **kwargs: Any
) -> dict[str, str | bool | int]:
    return requeue_ticket(
        ACME_TICKET,
        ACME,
        stage,
        native_daemon=FakeNativeDaemonClient(),
        operator_release=operator,
        **kwargs,
    )


def _precheck(stage: str, *, operator: bool) -> None:
    precheck_requeue(
        ACME_TICKET,
        ACME,
        stage,
        native_daemon=FakeNativeDaemonClient(),
        operator_release=operator,
    )


def _assert_requeue_refused(stage: str, *, operator: bool, match: str) -> None:
    """The pre-check and the real call refuse alike, and neither writes."""
    before = dev_queue_file().read_bytes()
    with pytest.raises(RequeueStageError, match=match) as predicted:
        _precheck(stage, operator=operator)
    with pytest.raises(RequeueStageError, match=match) as raised:
        _requeue(stage, operator=operator)
    assert str(raised.value) == str(predicted.value)
    assert dev_queue_file().read_bytes() == before
    assert events_of(*_MOVE_EVENTS) == []


# -- the rule -------------------------------------------------------------------


_IMPL = {"impl": True}
_REVIEW = {"review": True}
_HOLD: dict[str, Any] = {"lanes": [LaneConfig(name="default", finalize_gate="manual")]}
_SIGNOFF = {"lanes": [LaneConfig(name="default", signoff="operator")]}
_FINAL = Stage.FINALIZE


@pytest.mark.parametrize(
    ("stops", "row", "current", "target", "operator_hit", "worker_hit"),
    [
        # A stop at the named stage: the operator releases it, a worker cannot.
        (_IMPL, {}, Stage.PLAN, Stage.IMPL, None, (Stage.IMPL, "impl_gate")),
        (_REVIEW, {}, Stage.IMPL, Stage.REVIEW, None, (Stage.REVIEW, "review_gate")),
        (_HOLD, {}, Stage.REVIEW, _FINAL, None, (_FINAL, "finalize_gate")),
        (_SIGNOFF, {}, Stage.REVIEW, _FINAL, None, (_FINAL, "signoff")),
        (
            {},
            {"scope_hint": "large"},
            Stage.REVIEW,
            _FINAL,
            None,
            (_FINAL, "scope_hint: large"),
        ),
        # A stop before an earlier stage: nobody jumps it.
        (
            _IMPL,
            {},
            Stage.PLAN,
            Stage.REVIEW,
            (Stage.IMPL, "impl_gate"),
            (Stage.IMPL, "impl_gate"),
        ),
        # Two stops: the first one is named.
        (
            {**_IMPL, **_REVIEW},
            {},
            Stage.PLAN,
            _FINAL,
            (Stage.IMPL, "impl_gate"),
            (Stage.IMPL, "impl_gate"),
        ),
        # Already past it, standing still, or going back: nothing is entered.
        (_IMPL, {}, Stage.IMPL, _FINAL, None, None),
        (_IMPL, {}, Stage.IMPL, Stage.IMPL, None, None),
        ({**_IMPL, **_REVIEW}, {}, _FINAL, Stage.PLAN, None, None),
        # A new row has crossed no stop; the first stage has no boundary.
        (_IMPL, {}, None, Stage.IMPL, None, (Stage.IMPL, "impl_gate")),
        (
            _IMPL,
            {},
            None,
            Stage.REVIEW,
            (Stage.IMPL, "impl_gate"),
            (Stage.IMPL, "impl_gate"),
        ),
        ({**_IMPL, **_REVIEW}, {}, None, Stage.PLAN, None, None),
        # A large hint guards FINALIZE only.
        ({}, {"scope_hint": "large"}, Stage.PLAN, Stage.REVIEW, None, None),
        ({}, {"scope_hint": "small"}, Stage.REVIEW, _FINAL, None, None),
    ],
)
def test_the_rule(
    stops: dict[str, Any],
    row: dict[str, object],
    current: Stage | None,
    target: Stage,
    operator_hit: tuple[Stage, str] | None,
    worker_hit: tuple[Stage, str] | None,
) -> None:
    client = stop_client(ACME, **stops)
    for operator, expected in ((True, operator_hit), (False, worker_hit)):
        found = unreleased_stop(
            make_task(**row),
            client,
            _ALL,
            target,
            current=current,
            operator_release=operator,
        )
        assert found == (UnreleasedStop(*expected) if expected else None)


def test_the_finalize_stops_do_not_guard_plan_after_harden() -> None:
    found = unreleased_stop(
        make_task(scope_hint="large"),
        stop_client(ACME, **_HOLD),
        [Stage.HARDEN, *_ALL],
        Stage.PLAN,
        current=Stage.HARDEN,
        operator_release=False,
    )
    assert found is None


def test_a_new_row_at_a_stopped_first_stage_is_not_refused() -> None:
    assert (
        unreleased_stop(
            make_task(),
            stop_client(ACME, impl=True),
            _ALL[1:],
            Stage.IMPL,
            current=None,
            operator_release=False,
        )
        is None
    )


# -- requeue --stage --------------------------------------------------------------


class TestRequeue:
    @pytest.mark.parametrize("operator", [True, False], ids=["operator", "worker"])
    @pytest.mark.parametrize(
        ("current", "target"),
        [
            (Stage.PLAN, "impl"),
            (Stage.PLAN, "finalize"),
            (Stage.REVIEW, "finalize"),
        ],
    )
    def test_no_settings_no_refusal(
        self, tmp_path: Path, current: Stage, target: str, operator: bool
    ) -> None:
        _configure(tmp_path)
        seed_queue([make_blocked(stage=current)])
        _precheck(target, operator=operator)
        _requeue(target, operator=operator)
        row = queue_row()
        assert (row.stage.value, row.status) == (target, QueueItemStatus.PENDING)
        assert (row.disposition, row.session_id) == (None, None)

    def test_an_operator_cannot_jump_an_earlier_stop(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_blocked(stage=Stage.PLAN)])
        _assert_requeue_refused(
            "review",
            operator=True,
            match=(
                r"impl_gate.*`cw dev-queue requeue ACM-1 -c acme --stage impl`"
                r".*releases that one stop"
            ),
        )

    def test_an_operator_releases_the_named_stages_stop(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True, review=True)
        seed_queue(
            [make_blocked(stage=Stage.PLAN, disposition=STAGE_STOP_HELD_DISPOSITION)]
        )
        _precheck("impl", operator=True)
        _requeue("impl", operator=True)
        assert queue_row().stage is Stage.IMPL

    def test_a_worker_does_not(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_blocked(stage=Stage.PLAN)])
        _assert_requeue_refused("impl", operator=False, match=_WORKER_REFUSAL)

    def test_the_default_caller_is_not_a_person(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_blocked(stage=Stage.PLAN)])
        daemon = FakeNativeDaemonClient()
        with pytest.raises(RequeueStageError, match="impl_gate"):
            precheck_requeue(ACME_TICKET, ACME, "impl", native_daemon=daemon)
        with pytest.raises(RequeueStageError, match="impl_gate"):
            requeue_ticket(ACME_TICKET, ACME, "impl", native_daemon=daemon)

    @pytest.mark.parametrize(
        ("lane", "orchestrator", "row", "key"),
        [
            ({"finalize_gate": "manual"}, "", {}, "finalize_gate"),
            ({}, "default_finalize_gate: manual\n", {}, "finalize_gate"),
            ({}, "", {"hold_finalize": "manual"}, "finalize_gate"),
            ({"signoff": "operator"}, "", {}, "signoff"),
            ({}, "default_signoff: operator\n", {}, "signoff"),
            ({}, "", {"signoff": "operator"}, "signoff"),
            ({}, "", {"scope_hint": "large"}, "scope_hint: large"),
        ],
        ids=[
            "lane-hold",
            "global-hold",
            "ticket-hold",
            "lane-signoff",
            "global-signoff",
            "ticket-signoff",
            "large",
        ],
    )
    def test_the_finalize_stops(
        self,
        tmp_path: Path,
        lane: dict[str, str],
        orchestrator: str,
        row: dict[str, object],
        key: str,
    ) -> None:
        lane_cfg = LaneConfig.model_validate({"name": "default", **lane})
        _configure(tmp_path, lanes=[lane_cfg])
        write_orchestrator_yaml(orchestrator)
        seed_queue([make_blocked(stage=Stage.REVIEW, **row)])

        _assert_requeue_refused("finalize", operator=False, match=key)

        _requeue("finalize", operator=True)
        assert queue_row().stage is Stage.FINALIZE

    @pytest.mark.parametrize(
        "row",
        [
            {"status": QueueItemStatus.AWAITING_OPERATOR_SIGNOFF},
            {"disposition": FINALIZE_GATE_HELD_DISPOSITION},
        ],
        ids=["awaiting-signoff", "finalize-held"],
    )
    def test_a_parked_human_gate(self, tmp_path: Path, row: dict[str, object]) -> None:
        lane = LaneConfig(name="default", signoff="operator", finalize_gate="manual")
        _configure(tmp_path, lanes=[lane])
        seed_queue([make_blocked(stage=Stage.REVIEW, **row)])
        _assert_requeue_refused("finalize", operator=False, match=_WORKER_REFUSAL)
        _requeue("finalize", operator=True)
        assert queue_row().stage is Stage.FINALIZE

    def test_a_worker_may_rerun_or_go_back(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True, review=True)
        seed_queue([make_blocked(stage=Stage.REVIEW, scope_hint="large")])
        _requeue("review", operator=False)
        assert queue_row().stage is Stage.REVIEW
        seed_queue([make_blocked(stage=Stage.REVIEW, scope_hint="large")])
        _requeue("impl", operator=False, allow_regress=True)
        assert queue_row().stage is Stage.IMPL

    @pytest.mark.parametrize(
        ("status", "kwargs"),
        [
            (QueueItemStatus.PENDING, {}),
            (QueueItemStatus.COMPLETED, {"from_completed": True}),
        ],
        ids=["pending-restage", "from-completed"],
    )
    def test_other_row_states_meet_the_same_gate(
        self, tmp_path: Path, status: QueueItemStatus, kwargs: dict[str, bool]
    ) -> None:
        _configure(tmp_path, review=True)
        seed_queue([make_task(stage=Stage.IMPL, status=status)])
        with pytest.raises(RequeueStageError, match="review_gate"):
            _requeue("review", operator=False, **kwargs)
        assert queue_row().stage is Stage.IMPL
        _requeue("review", operator=True, **kwargs)
        assert queue_row().stage is Stage.REVIEW


_FROM_ROWS = [
    (QueueItemStatus.CANCELLED, "--from-cancelled", "from_cancelled"),
    (QueueItemStatus.FAILED, "--from-failed", "from_failed"),
    (QueueItemStatus.COMPLETED, "--from-completed", "from_completed"),
]


class TestRefusalNamesAnAdmittedCommand:
    @pytest.mark.parametrize(
        ("status", "flag", "kwarg"),
        _FROM_ROWS,
        ids=["cancelled", "failed", "completed"],
    )
    def test_a_terminal_row_command_carries_its_flag(
        self, tmp_path: Path, status: QueueItemStatus, flag: str, kwarg: str
    ) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_task(stage=Stage.PLAN, status=status)])
        with pytest.raises(RequeueStageError) as raised:
            _requeue("review", operator=True, **{kwarg: True})
        assert (
            f"`cw dev-queue requeue ACM-1 -c acme --stage impl {flag}`"
            " releases that one stop."
        ) in str(raised.value)

        _requeue("impl", operator=True, **{kwarg: True})
        row = queue_row()
        assert (row.stage, row.status) == (Stage.IMPL, QueueItemStatus.PENDING)

    def test_a_row_no_requeue_admits_is_offered_no_release(
        self, tmp_path: Path
    ) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_task(stage=Stage.PLAN, status=QueueItemStatus.RUNNING)])
        with pytest.raises(RequeueStageError, match="impl_gate") as raised:
            _requeue("review", operator=True)
        message = str(raised.value)
        assert "status is 'running'" in message
        assert "releases that one stop" not in message
        assert "--stage impl" not in message


class TestRequeueCli:
    def test_operator_releases_one_stop_and_no_more(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        seed_queue([make_blocked(stage=Stage.PLAN)])

        jumped = invoke_dev_queue(
            "requeue", ACME_TICKET, "-c", ACME, "--stage", "review"
        )
        assert jumped.exit_code == 1
        assert "--stage impl" in jumped.output
        assert queue_row().stage is Stage.PLAN

        released = invoke_dev_queue(
            "requeue", ACME_TICKET, "-c", ACME, "--stage", "impl"
        )
        assert released.exit_code == 0, released.output
        assert queue_row().stage is Stage.IMPL

    @_AS_WORKER
    def test_a_worker_is_refused_only_at_a_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        enter_worker: Callable[[Path, pytest.MonkeyPatch], None],
    ) -> None:
        _configure(tmp_path, review=True)
        seed_queue([make_blocked(stage=Stage.PLAN)])
        enter_worker(tmp_path, monkeypatch)

        free = invoke_dev_queue("requeue", ACME_TICKET, "-c", ACME, "--stage", "impl")
        assert free.exit_code == 0, free.output
        before = dev_queue_file().read_bytes()

        refused = invoke_dev_queue(
            "requeue", ACME_TICKET, "-c", ACME, "--stage", "review"
        )
        assert refused.exit_code == 1
        assert _WORKER_REFUSAL in refused.output
        # The refusal hands a worker no command to run.
        assert "cw dev-queue" not in refused.output
        assert dev_queue_file().read_bytes() == before

    def test_a_refusal_closes_no_session_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pre-check runs before the leftover routed session is stopped."""
        _configure(tmp_path, impl=True)
        daemon = patch_roster(monkeypatch, set())
        worktree = tmp_path / "wt-orphan"
        surface = daemon.seed_live_worker(worktree)
        orphan = _mk_routed_session("orphan-1", worktree, surface_ref=surface)
        orphan.name = f"{ACME}/auto-dev/{ACME_TICKET}"
        orphan.client = ACME
        seed_queue([make_blocked(stage=Stage.PLAN, session_id="orphan-1")], [orphan])

        result = invoke_dev_queue(
            "requeue", ACME_TICKET, "-c", ACME, "--stage", "review"
        )

        assert result.exit_code == 1
        assert "impl_gate" in result.output
        assert daemon.stop_calls == []
        (stored,) = load_state().sessions
        assert stored.status is SessionStatus.ACTIVE


# -- add --stage --------------------------------------------------------------------


def _add(*extra: str) -> tuple[int, str]:
    result = invoke_dev_queue("add", ACME_TICKET, "-c", ACME, *extra)
    return result.exit_code, " ".join(result.output.split())


def _assert_nothing_added() -> None:
    assert load_dev_queue().tasks == []
    assert events_of(*_MOVE_EVENTS) == []


class TestAdd:
    def test_an_operator_cannot_add_past_an_earlier_stop(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        code, output = _add("--stage", "review")
        assert code == 1
        assert "impl_gate" in output
        assert "Add it at stage 'impl', or use a lane without that stop." in output
        _assert_nothing_added()

    def test_an_operator_adds_at_the_stopped_stage(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        code, output = _add("--stage", "impl")
        assert code == 0, output
        assert queue_row().stage is Stage.IMPL

    def test_an_operator_adds_at_a_held_finalize(self, tmp_path: Path) -> None:
        lane = LaneConfig(name="default", finalize_gate="manual")
        _configure(tmp_path, lanes=[lane])
        code, output = _add("--stage", "finalize")
        assert code == 0, output
        assert queue_row().stage is Stage.FINALIZE

    @_AS_WORKER
    def test_a_worker_is_refused_at_any_entered_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        enter_worker: Callable[[Path, pytest.MonkeyPatch], None],
    ) -> None:
        lane = LaneConfig(name="default", finalize_gate="manual")
        _configure(tmp_path, impl=True, lanes=[lane])
        enter_worker(tmp_path, monkeypatch)
        for stage in ("impl", "finalize"):
            code, output = _add("--stage", stage)
            assert code == 1
            assert _WORKER_REFUSAL in output
            assert "cw dev-queue" not in output
        _assert_nothing_added()

    def test_a_worker_default_add_passes_with_every_stop_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lane = LaneConfig(name="default", finalize_gate="manual", signoff="operator")
        _configure(tmp_path, impl=True, review=True, lanes=[lane])
        _enter_worker_cwd(tmp_path, monkeypatch)
        code, output = _add("--scope", "large")
        assert code == 0, output
        assert queue_row().stage is Stage.PLAN

    @pytest.mark.parametrize("worker", [False, True], ids=["operator", "worker"])
    def test_no_settings_no_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: bool
    ) -> None:
        _configure(tmp_path)
        if worker:
            _enter_worker_cwd(tmp_path, monkeypatch)
        code, output = _add("--stage", "finalize")
        assert code == 0, output

    @pytest.mark.parametrize("worker", [False, True], ids=["operator", "worker"])
    def test_a_pipeline_that_starts_at_the_stop_is_not_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: bool
    ) -> None:
        """Dispatch reports that stop as unenforceable; add has no boundary to hold."""
        _configure(tmp_path, impl=True, pipeline=StagePipelineConfig(stages=_ALL[1:]))
        if worker:
            _enter_worker_cwd(tmp_path, monkeypatch)
        code, output = _add("--stage", "impl")
        assert code == 0, output

    def test_library_callers_default_to_no_release(self, tmp_path: Path) -> None:
        _configure(tmp_path, impl=True)
        row: TicketTask = make_task(stage=Stage.IMPL)
        before = row.model_dump()
        with pytest.raises(RequeueStageError, match="impl_gate"):
            add_ticket(row)
        with pytest.raises(RequeueStageError, match="impl_gate"):
            add_ticket_if_absent(row)
        assert row.model_dump() == before
        _assert_nothing_added()


# -- add --adopt-pr -----------------------------------------------------------------

_PR = "2933"


def _adopt(*extra: str) -> tuple[int, str]:
    result = invoke_dev_queue("add", _PR, "--adopt-pr", _PR, "-c", ACME, *extra)
    return result.exit_code, " ".join(result.output.split())


def _stub_pr(monkeypatch: pytest.MonkeyPatch, *, green: bool) -> None:
    payload = (
        # mutated from capture: mergeable
        load_adopt_fixture(FIXTURE_GREEN_UNKNOWN, mergeable="MERGEABLE")
        if green
        else load_adopt_fixture(FIXTURE_CONFLICTING)
    )
    stub_pr_view(monkeypatch, payload)
    feedback = make_repair_feedback(
        repo="mattwwarren/claude-workspace",
        pr_number=int(_PR),
        reviewed_sha=payload["headRefOid"],
    )
    monkeypatch.setattr(
        "cw.adopt_pr.synthesize_pr_feedback", lambda *_a, **_k: feedback
    )


class TestAdopt:
    def test_a_green_pr_does_not_skip_the_impl_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(tmp_path, impl=True)
        _stub_pr(monkeypatch, green=True)
        code, output = _adopt()
        assert code == 1
        assert "impl_gate" in output
        assert "--stage impl --review-feedback-file" in output
        _assert_nothing_added()

    @pytest.mark.parametrize(
        ("green", "entry"),
        [(True, Stage.REVIEW), (False, Stage.IMPL)],
        ids=["green", "non-green"],
    )
    def test_only_an_operator_releases_the_entry_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        green: bool,
        entry: Stage,
    ) -> None:
        _configure(tmp_path, impl=not green, review=True)
        _stub_pr(monkeypatch, green=green)
        with monkeypatch.context() as worker:
            _enter_worker_cwd(tmp_path, worker)
            code, output = _adopt()
        assert code == 1
        assert _WORKER_REFUSAL in output
        assert "--review-feedback-file" not in output
        _assert_nothing_added()

        code, output = _adopt()
        assert code == 0, output
        assert queue_row(_PR).stage is entry

    def test_a_worker_adopts_when_nothing_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(tmp_path)
        _stub_pr(monkeypatch, green=True)
        _enter_worker_cwd(tmp_path, monkeypatch)
        code, output = _adopt()
        assert code == 0, output
        assert queue_row(_PR).stage is Stage.REVIEW
