"""The returned-plan signature hold (#4042).

A row holding a returned plan passes PLAN only when ``cw dev-queue approve``
signs a plan both review stations reviewed. Covers the shared seams that carry
the rule: the stage writer, the status transition, the sentinel routing, the
approve path, requeue, resolve, the claim gate, the recipes and the next
commands. Signoff markers in ``.cw/plan.md`` are written by the worker, so on
claude-native they are never enough: the harness's station records are.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple, TypedDict, Unpack

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.config import (
    dev_queue_file,
    get_client,
    load_clients,
    load_orchestrator_config,
)
from cw.dev_queue import (
    approve_ticket,
    cancel_ticket,
    load_dev_queue,
    record_operator_resolution,
    requeue_ticket,
    revoke_plan_approval,
    save_dev_queue,
)
from cw.dev_queue.approval import RETURNED_PLAN_UNSIGNED_KEY, _approve_ticket_locked
from cw.dev_queue.lifecycle import (
    _plan_is_reviewed,
    _stage_regress,
    _stamp_salvage_stage,
    transition_task_status,
)
from cw.dev_queue.next_commands import is_human_kept_gate, next_commands
from cw.dev_queue.plan_signing import (
    park_for_plan_signature,
    plan_return_refusal,
    resolve_plan_signer,
    returned_plan_review,
    settle_plan_signature,
)
from cw.dev_queue.plan_station_evidence import (
    PLAN_REVIEWER,
    PLAN_SOUNDNESS_REVIEWER,
)
from cw.dev_queue.requeue.core import precheck_requeue
from cw.dev_queue.stage_entry import PlanSignatureHoldError, enter_stage
from cw.dispatch import apply_staged_decision, consume_completed_sessions
from cw.dispatch.claim import _apply_plan_bypass_if_available, _spawn_claimed_task
from cw.dispatch.claim.scope_recovery_gate import hold_unready_scope_recovery
from cw.events import read_events, record_event
from cw.exceptions import ApproveGateError, RequeueStageError
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import (
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.reconcile.gate_predicates import _row_eligible
from cw.reconcile.gate_recipes import gate_recipe_will_release
from cw.stage_verification.impl_gates import (
    SCOPE_SCRIPT_NAME,
    scope_policy_fingerprint,
)
from tests._clients_yaml import (
    ClientSpec,
    executor_backend_extra,
    write_clients_yaml,
)
from tests._shared.review_builders import _plan_text, stub_signed_tracker_comment
from tests._shared.scope_park_builders import (
    PARK_APPLIED_AT,
    PARK_CLAUDE_SESSION,
    PARK_CLIENT,
    PARK_HEAD,
    PARK_PR_URL,
    PARK_TICKET,
    PlanStationHarness,
    make_plan_hold,
    make_plan_signature,
    make_receipt,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from cw.models import Session, TicketTask
    from cw.models.scope_recovery import PlanSignature
    from cw.models.ticket_view import NextCommand


class _RowOverrides(TypedDict, total=False):
    """The row fields a scene's caller overrides."""

    adopted_pr_url: str | None
    adopted_head_sha: str | None
    stage: Stage
    scope_hint: str | None
    plan_signature: PlanSignature


class _SceneOptions(_RowOverrides, total=False):
    """The keyword options of :func:`_scene`."""

    backend: str | None
    plan: str | None
    stations: bool
    session_overrides: dict[str, object] | None


_FILES = ["src/widgets.py"]
_SIGNER = "octo-operator"
_SESSION_ID = "sess-plan"
_APPROVE = f"cw dev-queue approve {PARK_TICKET} -c {PARK_CLIENT}"
_REQUEUE = f"cw dev-queue requeue {PARK_TICKET} -c {PARK_CLIENT}"
_NOTHING_YET = (
    "no current reviewed .cw/plan.md; nothing to sign yet:"
    f" {_APPROVE} re-runs plan review"
)
_NO_FILES = (
    f"returned plan lists no files; nothing to sign: {_APPROVE} re-runs planning"
)
_STAGES = [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]


def _marked(files: list[str] | None = None, *, spec: str = "v2") -> str:
    """A plan carrying both signoff markers, listing *files*."""
    return (
        f"<!-- plan-spec-reviewed: 2026-11-04 {spec} -->\n"
        "<!-- plan-soundness-reviewed: 2026-11-04 v1 -->\n\n"
        + _plan_text(_FILES if files is None else files)
    )


class _Scene(NamedTuple):
    worktree: Path
    row: TicketTask
    session: Session


def _write_client(tmp_path: Path, extra: dict[str, object] | None = None) -> None:
    write_clients_yaml(
        ClientSpec(PARK_CLIENT, tmp_path / "ws", extra=extra or {}),
        ensure_workspaces=True,
    )


def _run_stations(worktree: Path, plan: str) -> None:
    harness = PlanStationHarness(worktree, plan=plan)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")


def _scene(
    tmp_path: Path,
    *,
    backend: str | None = None,
    plan: str | None = None,
    stations: bool = True,
    last_result: dict[str, object] | None = None,
    session_overrides: dict[str, object] | None = None,
    **row_overrides: object,
) -> _Scene:
    """A held (unless overridden) ``acme`` row at PLAN with its planning session."""
    _write_client(
        tmp_path, executor_backend_extra("plan", backend) if backend else None
    )
    worktree = tmp_path / "tree"
    (worktree / ".cw").mkdir(parents=True)
    text = _marked() if plan is None else plan
    (worktree / ".cw" / "plan.md").write_text(text, encoding="utf-8")
    if stations:
        _run_stations(worktree, text)
    row_kwargs: dict[str, object] = {
        "ticket_id": PARK_TICKET,
        "client": PARK_CLIENT,
        "stage": Stage.PLAN,
        "status": QueueItemStatus.RUNNING,
        "session_id": _SESSION_ID,
        "worktree_path": worktree,
        "adopted_pr_url": PARK_PR_URL,
        "adopted_head_sha": PARK_HEAD,
        "branch": "topic/widgets",
        "plan_hold": make_plan_hold(),
    }
    row_kwargs.update(row_overrides)
    row = _make_ticket_task(**row_kwargs)
    session_kwargs: dict[str, object] = {
        "id": _SESSION_ID,
        "client": PARK_CLIENT,
        "name": f"{PARK_CLIENT}/auto-dev/{PARK_TICKET}",
        "worktree_path": worktree,
        "claude_session_id": PARK_CLAUDE_SESSION,
        "started_at": PARK_APPLIED_AT + timedelta(minutes=1),
        "last_result": last_result,
    }
    session_kwargs.update(session_overrides or {})
    session = _make_daemon_session(**session_kwargs)
    _seed_sessions(session)
    save_dev_queue(DevQueueStore(tasks=[row]))
    return _Scene(worktree, row, session)


def _route(
    scene: _Scene,
    status: str,
    *,
    stage_reached: str = "stage1_plan",
    tier: str = "small",
    **result: object,
) -> TicketTask:
    """Route one sentinel for the scene's RUNNING row and persist it."""
    last: dict[str, object] = {
        "status": status,
        "stage_reached": stage_reached,
        "scope": {"tier": tier},
        **result,
    }
    assert apply_staged_decision(scene.row, status, last, load_clients())
    save_dev_queue(DevQueueStore(tasks=[scene.row]))
    return scene.row


def _parked(tmp_path: Path, **kwargs: Unpack[_SceneOptions]) -> _Scene:
    """A scene whose row routed a ``stage_complete`` and parked."""
    scene = _scene(tmp_path, **kwargs)
    _route(scene, "stage_complete")
    return scene


def _row() -> TicketTask:
    return load_dev_queue().tasks[0]


def _attention() -> list[str]:
    events = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    return [str(event.payload["breadcrumbs"]) for event in events]


def _assert_held_park(row: TicketTask, *, stage: Stage = Stage.PLAN) -> None:
    assert row.status == QueueItemStatus.BLOCKED_ON_USER
    assert row.disposition == "approval_gate"
    assert row.stage == stage
    assert row.plan_hold is not None
    assert row.plan_hold.signed_at is None
    assert row.adopted_pr_url == PARK_PR_URL
    assert row.pr_url == PARK_PR_URL


def _assert_petition(scene: _Scene) -> str:
    fingerprint = compute_plan_draft_fingerprint(
        (scene.worktree / ".cw" / "plan.md").read_text(encoding="utf-8")
    )
    row = _row()
    assert row.plan_hold is not None
    assert row.plan_hold.reviewed_fingerprint == fingerprint
    assert row.plan_hold.reviewed_session_id == _SESSION_ID
    assert _attention()[-1] == (
        f"returned plan reviewed ({fingerprint[:12]}); awaiting signature: {_APPROVE}"
    )
    return fingerprint


def _assert_no_petition(breadcrumbs: str = _NOTHING_YET) -> None:
    row = _row()
    assert row.plan_hold is not None
    assert row.plan_hold.reviewed_fingerprint is None
    assert row.plan_hold.reviewed_session_id is None
    assert _attention()[-1] == breadcrumbs
    assert not is_human_kept_gate(row)


def _assert_nothing_signed(row: TicketTask) -> None:
    assert row.plan_signature is None
    assert row.plan_approved_at is None
    assert row.plan_approved_fingerprint is None
    assert row.plan_hold is not None
    assert row.plan_hold.signed_at is None
    assert row.plan_hold.signed_by is None


class TestStationEvidence:
    def test_copied_markers_without_station_records_are_never_signable(
        self, tmp_path: Path
    ) -> None:
        _parked(tmp_path, stations=False)

        _assert_held_park(_row())
        _assert_no_petition()

        result = approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert result["plan_requeued"] is True
        assert result[RETURNED_PLAN_UNSIGNED_KEY] is True
        assert result["to_stage"] == "plan"
        row = _row()
        assert (row.stage, row.status) == (Stage.PLAN, QueueItemStatus.PENDING)
        _assert_nothing_signed(row)

    def test_completed_station_pair_is_signed_by_the_operator(
        self, tmp_path: Path
    ) -> None:
        scene = _parked(tmp_path)
        _assert_held_park(_row())
        fingerprint = _assert_petition(scene)
        assert is_human_kept_gate(_row())

        result = approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert result["to_stage"] == "impl"
        assert result["plan_approved_fingerprint"] == fingerprint
        assert RETURNED_PLAN_UNSIGNED_KEY not in result
        row = _row()
        assert (row.stage, row.status) == (Stage.IMPL, QueueItemStatus.PENDING)
        assert row.plan_approved_fingerprint == fingerprint
        assert row.plan_hold is not None
        assert row.plan_hold.signed_by == _SIGNER
        assert row.plan_hold.signed_fingerprint == fingerprint
        assert row.plan_hold.signed_at == row.plan_approved_at
        signature = row.plan_signature
        assert signature is not None
        assert signature.plan_fingerprint == fingerprint
        assert signature.files == _FILES
        assert signature.worktree == str(scene.worktree)
        assert (signature.mechanism, signature.actor) == ("operator", _SIGNER)
        assert signature.human_required is True
        # No installed scope gate in the test HOME: signed all the same.
        assert signature.scope_policy is None

    def test_codex_markers_are_the_evidence(self, tmp_path: Path) -> None:
        scene = _parked(tmp_path, backend="codex", stations=False)

        _assert_petition(scene)

    @pytest.mark.parametrize("backend", ["opencode"])
    def test_a_backend_without_stations_is_never_reviewed(
        self, tmp_path: Path, backend: str
    ) -> None:
        _parked(tmp_path, backend=backend)

        _assert_no_petition()

    def test_identical_content_reviewed_again_qualifies(self, tmp_path: Path) -> None:
        scene = _parked(tmp_path)
        first = _assert_petition(scene)
        row = _row()
        row.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[row]))

        _route(scene._replace(row=row), "stage_complete")

        assert _assert_petition(scene) == first


class TestUnsignablePlans:
    @pytest.mark.parametrize(
        "plan",
        [
            _marked(spec="v1"),
            "<!-- plan-spec-reviewed: 2026-11-04 v2 -->\n" + _plan_text(_FILES),
            "<!-- plan-spec-reviewed: -->\n<!-- plan-soundness-reviewed: v1 -->\n",
        ],
        ids=["old-version", "one-marker", "empty-version"],
    )
    def test_markers_must_be_current(self, tmp_path: Path, plan: str) -> None:
        _parked(tmp_path, backend="codex", plan=plan)

        _assert_no_petition()

    def test_plan_without_files_raises_no_petition_and_signs_nothing(
        self, tmp_path: Path
    ) -> None:
        _parked(tmp_path, plan=_marked([]))

        _assert_no_petition(_NO_FILES)

        result = approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert result[RETURNED_PLAN_UNSIGNED_KEY] is True
        _assert_nothing_signed(_row())

    @pytest.mark.parametrize(
        "shape", ["symlink", "directory", "binary", "symlinked-cw", "missing"]
    )
    def test_plan_must_be_a_regular_utf8_file(self, tmp_path: Path, shape: str) -> None:
        scene = _scene(tmp_path, backend="codex")
        plan = scene.worktree / ".cw" / "plan.md"
        text = plan.read_text(encoding="utf-8")
        plan.unlink()
        if shape == "symlink":
            (tmp_path / "elsewhere.md").write_text(text, encoding="utf-8")
            plan.symlink_to(tmp_path / "elsewhere.md")
        elif shape == "directory":
            plan.mkdir()
        elif shape == "binary":
            plan.write_bytes(b"\xff\xfe")
        elif shape == "symlinked-cw":
            (scene.worktree / ".cw").rmdir()
            (tmp_path / "cw-dir").mkdir()
            (tmp_path / "cw-dir" / "plan.md").write_text(text, encoding="utf-8")
            (scene.worktree / ".cw").symlink_to(tmp_path / "cw-dir")

        review = returned_plan_review(scene.row, get_client(PARK_CLIENT), scene.session)

        assert review == (None, _NOTHING_YET)

    @pytest.mark.parametrize("draft", [_marked(["src/other.py"]), None])
    def test_a_differing_or_unreadable_draft_blocks_review(
        self, tmp_path: Path, draft: str | None
    ) -> None:
        scene = _scene(tmp_path, backend="codex")
        path = scene.worktree / ".cw" / "plan-draft.md"
        if draft is None:
            path.symlink_to(tmp_path / "nowhere.md")
        else:
            path.write_text(draft, encoding="utf-8")

        review = returned_plan_review(scene.row, get_client(PARK_CLIENT), scene.session)

        assert review.fingerprint is None

    def test_a_matching_draft_is_signed_and_promoted(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path)
        draft = scene.worktree / ".cw" / "plan-draft.md"
        draft.write_text(_marked(), encoding="utf-8")
        _route(scene, "stage_complete")

        result = approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert result["plan_promoted"] is True
        assert not draft.exists()
        assert _row().plan_signature is not None

    @pytest.mark.parametrize("missing", ["session", "client", "worktree", "stage"])
    def test_review_needs_the_episode_facts(self, tmp_path: Path, missing: str) -> None:
        scene = _scene(tmp_path, backend="codex")
        client = None if missing == "client" else get_client(PARK_CLIENT)
        session: Session | None = scene.session
        if missing == "session":
            session = None
        elif missing == "worktree":
            session = scene.session.model_copy(update={"worktree_path": None})
        elif missing == "stage":
            scene.row.stage = Stage.HARDEN

        assert returned_plan_review(scene.row, client, session).fingerprint is None

    def test_a_session_started_before_the_return_is_not_this_episode(
        self, tmp_path: Path
    ) -> None:
        _parked(
            tmp_path,
            backend="codex",
            session_overrides={"started_at": PARK_APPLIED_AT - timedelta(minutes=1)},
        )

        _assert_no_petition()

    def test_a_row_without_a_hold_has_nothing_to_review(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path, backend="codex", plan_hold=None)

        review = returned_plan_review(scene.row, get_client(PARK_CLIENT), scene.session)

        assert review.fingerprint is None

    def test_parking_an_unheld_row_records_no_review(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path, backend="codex", plan_hold=None)

        park_for_plan_signature(scene.row, get_client(PARK_CLIENT), scene.session)

        assert scene.row.disposition == "approval_gate"
        assert scene.row.plan_hold is None


class TestRouting:
    @pytest.mark.parametrize("stage", [Stage.HARDEN, Stage.PLAN])
    def test_no_op_keeps_the_adoption(self, tmp_path: Path, stage: Stage) -> None:
        scene = _scene(tmp_path, stations=False, stage=stage)
        clients = load_clients()
        clients[PARK_CLIENT].pipeline.stages = [Stage.HARDEN, *_STAGES]
        last: dict[str, object] = {"status": "no_op"}

        assert apply_staged_decision(scene.row, "no_op", last, clients)
        save_dev_queue(DevQueueStore(tasks=[scene.row]))

        _assert_held_park(_row(), stage=stage)
        _assert_no_petition()

    def test_small_scope_gated_plan_parks_instead_of_advancing(
        self, tmp_path: Path
    ) -> None:
        scene = _scene(tmp_path, stations=False)

        _route(scene, "plan_pending_approval")

        _assert_held_park(_row())
        _assert_no_petition()

    def test_large_unreviewed_plan_follows_rule_1(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path, stations=False)

        _route(scene, "plan_pending_approval", tier="large")

        row = _row()
        assert row.status == QueueItemStatus.BLOCKED_ON_USER
        assert row.disposition == "plan_pending_approval"
        assert row.plan_hold is not None
        assert row.plan_hold.reviewed_session_id is None
        assert _attention() == [""]

    @pytest.mark.parametrize("tier", ["small", "large"])
    def test_reviewed_scope_gated_plan_raises_the_petition(
        self, tmp_path: Path, tier: str
    ) -> None:
        scene = _scene(tmp_path)

        _route(scene, "plan_pending_approval", tier=tier)

        _assert_held_park(_row())
        _assert_petition(scene)

    @pytest.mark.parametrize("missed", [False, True], ids=["held", "missed-mover"])
    def test_a_plan_that_is_not_on_the_ticket_is_named_beside_the_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missed: bool
    ) -> None:
        """#4601: the hold emits its own event, so it carries both texts."""
        scene = _scene(tmp_path)
        if missed:
            monkeypatch.setattr(
                "cw.dispatch.routing._intercept_returned_plan",
                lambda *_a, **_k: False,
            )

        _route(
            scene,
            "plan_pending_approval",
            worktree_path=str(scene.worktree),
            post_failure_reason="network unreachable",
        )

        _assert_held_park(_row())
        (breadcrumbs,) = _attention()
        review, _, missing = breadcrumbs.rpartition("; ")
        assert review.startswith("returned plan reviewed (")
        assert missing == (
            f"plan is not on the ticket: {scene.worktree}/.cw/plan-draft.md"
        )

    def test_harden_success_still_reaches_plan(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path, stage=Stage.HARDEN)
        clients = load_clients()
        clients[PARK_CLIENT].pipeline.stages = [Stage.HARDEN, *_STAGES]
        last: dict[str, object] = {"status": "stage_complete"}

        assert apply_staged_decision(scene.row, "stage_complete", last, clients)

        assert (scene.row.stage, scene.row.status) == (
            Stage.PLAN,
            QueueItemStatus.PENDING,
        )

    def test_a_pause_at_plan_is_routed_as_before(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path)

        _route(scene, "ambiguities_pending_resolution")

        assert _row().disposition == "ambiguities_pending_resolution"

    def test_a_later_stage_report_parks_at_the_plan_rung(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path)

        _route(scene, "stage_complete", stage_reached="stage2_impl")

        _assert_held_park(_row())
        assert _row().session_id == _SESSION_ID
        _assert_petition(scene)
        assert not read_events(event_types=[OrchestratorEventType.TASK_STAGE_CHANGED])

    def test_a_walk_from_harden_stops_at_plan(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path, stage=Stage.HARDEN, stations=False)
        clients = load_clients()
        clients[PARK_CLIENT].pipeline.stages = [Stage.HARDEN, *_STAGES]
        last: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
        }

        assert apply_staged_decision(scene.row, "stage_complete", last, clients)

        _assert_held_park(scene.row)

    def test_missed_mover_parks_one_row_and_the_batch_survives(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        sentinel: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage1_plan",
        }
        scene = _scene(tmp_path, last_result=sentinel)
        other = _make_ticket_task(
            ticket_id="T-2",
            client=PARK_CLIENT,
            stage=Stage.PLAN,
            status=QueueItemStatus.RUNNING,
            session_id="sess-other",
        )
        _seed_sessions(
            _make_daemon_session(
                id="sess-other",
                client=PARK_CLIENT,
                name=f"{PARK_CLIENT}/auto-dev/T-2",
                last_result=sentinel,
            )
        )
        save_dev_queue(DevQueueStore(tasks=[scene.row, other]))
        for ticket, session_id in ((PARK_TICKET, _SESSION_ID), ("T-2", "sess-other")):
            record_event(
                OrchestratorEventType.SESSION_COMPLETED,
                {"ticket_id": ticket, "session_id": session_id},
            )
        monkeypatch.setattr(
            "cw.dispatch.routing._intercept_returned_plan", lambda *_a, **_k: False
        )

        with caplog.at_level(logging.ERROR, logger="cw.dispatch"):
            assert consume_completed_sessions() == 2

        held, applied = load_dev_queue().tasks
        _assert_held_park(held)
        assert (applied.stage, applied.status) == (Stage.IMPL, QueueItemStatus.PENDING)
        assert (
            f"plan_signature_missed_mover: ticket={PARK_TICKET}"
            f" client={PARK_CLIENT} stage=impl" in caplog.messages
        )
        assert consume_completed_sessions() == 0


class TestStageSeam:
    @pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW, Stage.FINALIZE])
    def test_an_unsigned_plan_enters_no_stage_past_plan(self, stage: Stage) -> None:
        row = _make_ticket_task(plan_hold=make_plan_hold(), stage=Stage.PLAN)

        with pytest.raises(PlanSignatureHoldError) as excinfo:
            enter_stage(row, stage)

        assert str(excinfo.value) == (
            "Ticket 'T-1' holds a returned plan awaiting signature; it cannot enter"
            f" stage '{stage.value}'. Sign it with"
            " `cw dev-queue approve T-1 -c test-client`."
        )
        assert excinfo.value.refused_stage == stage
        assert row.stage == Stage.PLAN

    @pytest.mark.parametrize("stage", [Stage.HARDEN, Stage.PLAN])
    def test_it_may_enter_harden_and_plan(self, stage: Stage) -> None:
        row = _make_ticket_task(plan_hold=make_plan_hold(), stage=Stage.IMPL)

        enter_stage(row, stage)

        assert row.stage == stage

    def test_a_signed_hold_holds_nothing(self) -> None:
        row = _make_ticket_task(
            plan_hold=make_plan_hold(signed_at=PARK_APPLIED_AT), stage=Stage.PLAN
        )

        enter_stage(row, Stage.IMPL)

        assert row.stage == Stage.IMPL

    def test_merged_salvage_applies_to_a_completed_row_only(self) -> None:
        running = _make_ticket_task(
            plan_hold=make_plan_hold(),
            stage=Stage.PLAN,
            status=QueueItemStatus.RUNNING,
        )
        with pytest.raises(PlanSignatureHoldError):
            enter_stage(running, Stage.FINALIZE, merged_salvage=True)
        done = running.model_copy(update={"status": QueueItemStatus.COMPLETED})
        with pytest.raises(PlanSignatureHoldError):
            enter_stage(done, Stage.FINALIZE)

        _stamp_salvage_stage(done)

        assert done.stage == Stage.FINALIZE
        assert done.plan_hold is not None

    @pytest.mark.parametrize(
        ("stage", "state"),
        [(Stage.REVIEW, "settled"), (Stage.IMPL, "pending")],
    )
    def test_passing_impl_settles_an_open_retry(self, stage: Stage, state: str) -> None:
        row = _make_ticket_task(scope_recoveries=[make_receipt()], stage=Stage.IMPL)

        enter_stage(row, stage)

        assert row.scope_recoveries[0].state == state


class TestTransitions:
    @pytest.mark.parametrize(
        ("status", "state", "reason"),
        [
            (QueueItemStatus.COMPLETED, "settled", None),
            (QueueItemStatus.CANCELLED, "invalidated", "cancelled"),
            (QueueItemStatus.BLOCKED_ON_USER, "pending", None),
        ],
    )
    def test_status_closes_authority_and_clears_the_digest(
        self, status: QueueItemStatus, state: str, reason: str | None
    ) -> None:
        row = _make_ticket_task(
            scope_recoveries=[make_receipt()],
            park_blocker_digest="d" * 64,
            plan_hold=make_plan_hold(),
        )

        transition_task_status(row, status)

        receipt = row.scope_recoveries[0]
        assert (receipt.state, receipt.closed_reason) == (state, reason)
        assert row.park_blocker_digest is None
        assert row.plan_hold is not None

    def test_cancel_keeps_a_pending_hold(self, tmp_path: Path) -> None:
        _parked(tmp_path)

        cancel_ticket(PARK_TICKET, PARK_CLIENT)

        row = _row()
        assert row.status == QueueItemStatus.CANCELLED
        assert row.plan_hold is not None

    def test_regress_supersedes_receipts_and_may_skip_the_count(self) -> None:
        row = _make_ticket_task(
            stage=Stage.IMPL,
            status=QueueItemStatus.BLOCKED_ON_USER,
            scope_recoveries=[make_receipt()],
        )

        _stage_regress(row, Stage.PLAN, count_attempt=False)

        receipt = row.scope_recoveries[0]
        assert (receipt.state, receipt.closed_reason) == ("invalidated", "regressed")
        assert receipt.superseded_at is not None
        assert row.regress_attempts == 0
        _stage_regress(row, Stage.PLAN)
        assert row.regress_attempts == 1

    @pytest.mark.parametrize(
        ("signed_at", "kept"), [(None, True), (PARK_APPLIED_AT, False)]
    )
    def test_regress_into_plan_drops_only_a_signed_hold(
        self, signed_at: object, kept: bool
    ) -> None:
        row = _make_ticket_task(
            stage=Stage.PLAN if kept else Stage.IMPL,
            status=QueueItemStatus.BLOCKED_ON_USER,
            plan_hold=make_plan_hold(signed_at=signed_at),
            plan_signature=make_plan_signature(),
        )

        _stage_regress(row, Stage.PLAN)

        assert (row.plan_hold is not None) is kept
        assert row.plan_signature is None

    def test_revoke_clears_the_signature(self, tmp_path: Path) -> None:
        _scene(
            tmp_path,
            plan_hold=None,
            plan_approved_at=PARK_APPLIED_AT,
            plan_signature=make_plan_signature(),
        )

        revoke_plan_approval(PARK_TICKET, PARK_CLIENT)

        assert _row().plan_signature is None


class TestApprove:
    def test_an_edit_after_the_park_signs_nothing(self, tmp_path: Path) -> None:
        scene = _parked(tmp_path)
        (scene.worktree / ".cw" / "plan.md").write_text(
            _marked(["src/extra.py"]), encoding="utf-8"
        )

        result = approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert result[RETURNED_PLAN_UNSIGNED_KEY] is True
        _assert_nothing_signed(_row())

    def test_a_tracker_plan_does_not_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = _scene(tmp_path, stations=False)
        _route(scene, "stage_complete")

        stub_signed_tracker_comment(monkeypatch)

        assert not _plan_is_reviewed(_row(), get_client(PARK_CLIENT))

    def test_reviewed_check_matches_session_and_text(self, tmp_path: Path) -> None:
        scene = _parked(tmp_path)
        client = get_client(PARK_CLIENT)
        row = _row()
        assert _plan_is_reviewed(row, client)
        other = row.model_copy(update={"session_id": "sess-later"})
        assert not _plan_is_reviewed(other, client)
        (scene.worktree / ".cw" / "plan.md").unlink()
        assert not _plan_is_reviewed(row, client)

    def test_missing_signer_is_refused(self, tmp_path: Path) -> None:
        _parked(tmp_path)
        before = dev_queue_file().read_bytes()

        with pytest.raises(ApproveGateError) as excinfo:
            approve_ticket(PARK_TICKET, PARK_CLIENT)

        assert str(excinfo.value) == (
            f"Cannot approve ticket '{PARK_TICKET}': the signer identity could not"
            " be resolved; nothing was signed."
        )
        assert dev_queue_file().read_bytes() == before

    @pytest.mark.parametrize("stations", [True, False])
    def test_a_recipe_can_never_sign(self, tmp_path: Path, stations: bool) -> None:
        _parked(tmp_path, stations=stations)
        before = dev_queue_file().read_bytes()

        with pytest.raises(ApproveGateError) as excinfo:
            _approve_ticket_locked(
                PARK_TICKET, PARK_CLIENT, plan_reviewed=True, signer=_SIGNER
            )

        assert str(excinfo.value) == (
            f"Cannot approve ticket '{PARK_TICKET}': a returned plan can only be"
            " signed by the operator."
        )
        assert dev_queue_file().read_bytes() == before

    @pytest.mark.parametrize("change", ["draft", "unrecorded"])
    def test_settle_refuses_a_plan_that_no_longer_qualifies(
        self, tmp_path: Path, change: str
    ) -> None:
        scene = _parked(tmp_path)
        row = _row()
        if change == "draft":
            (scene.worktree / ".cw" / "plan-draft.md").write_text(
                _marked(["src/other.py"]), encoding="utf-8"
            )
        else:
            assert row.plan_hold is not None
            row.plan_hold.reviewed_fingerprint = None

        with pytest.raises(ApproveGateError) as excinfo:
            settle_plan_signature(
                row,
                get_client(PARK_CLIENT),
                scene.session,
                operator_initiated=True,
                signer=_SIGNER,
            )

        assert str(excinfo.value) == (
            f"Cannot approve ticket '{PARK_TICKET}': no reviewed returned plan to sign."
        )
        _assert_nothing_signed(row)

    def test_resolve_approve_is_refused(self, tmp_path: Path) -> None:
        _parked(tmp_path)
        before = dev_queue_file().read_bytes()

        with pytest.raises(ApproveGateError) as excinfo:
            record_operator_resolution(
                PARK_TICKET,
                PARK_CLIENT,
                "1. Keep it.",
                approve=True,
                operator_initiated=True,
            )

        assert str(excinfo.value) == (
            f"Cannot use --approve on ticket '{PARK_TICKET}': the row holds a"
            f" returned plan awaiting signature, which only `{_APPROVE}` records."
            " Nothing was recorded. Record the decisions without --approve."
        )
        assert dev_queue_file().read_bytes() == before


def _ordinary(
    tmp_path: Path,
    *,
    fingerprint: str | None = "plan.md",
    plan: str | None = None,
    **row: Unpack[_RowOverrides],
) -> _Scene:
    """An unheld adopted row parked at the plan gate with a draft sentinel."""
    text = _marked() if plan is None else plan
    stamped = (
        compute_plan_draft_fingerprint(text)
        if fingerprint == "plan.md"
        else fingerprint
    )
    return _scene(
        tmp_path,
        plan=text,
        plan_hold=None,
        status=QueueItemStatus.BLOCKED_ON_USER,
        disposition="plan_pending_approval",
        last_result={
            "status": "plan_pending_approval",
            "plan_draft_fingerprint": stamped,
        },
        **row,
    )


def _settle(
    scene: _Scene, *, operator: bool = True, signer: str | None = _SIGNER
) -> TicketTask:
    row = scene.row
    result = scene.session.last_result or {}
    raw = result.get("plan_draft_fingerprint")
    row.plan_approved_fingerprint = raw if isinstance(raw, str) else None
    assert (
        settle_plan_signature(
            row,
            get_client(PARK_CLIENT),
            scene.session,
            operator_initiated=operator,
            signer=signer,
        )
        is None
    )
    return row


class TestOrdinarySignature:
    def test_operator_approval_records_the_signature(self, tmp_path: Path) -> None:
        _ordinary(tmp_path)

        approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        signature = _row().plan_signature
        assert signature is not None
        assert (signature.mechanism, signature.actor) == ("operator", _SIGNER)
        assert signature.human_required is False
        assert signature.files == _FILES

    def test_the_draft_is_read_before_promotion_removes_it(
        self, tmp_path: Path
    ) -> None:
        draft = _marked(["src/drafted.py"])
        scene = _ordinary(tmp_path, fingerprint=compute_plan_draft_fingerprint(draft))
        (scene.worktree / ".cw" / "plan-draft.md").write_text(draft, encoding="utf-8")

        approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        signature = _row().plan_signature
        assert signature is not None
        assert signature.files == ["src/drafted.py"]

    def test_recipe_signs_where_no_human_is_required(self, tmp_path: Path) -> None:
        row = _settle(_ordinary(tmp_path), operator=False, signer=None)

        assert row.plan_signature is not None
        assert (row.plan_signature.mechanism, row.plan_signature.actor) == (
            "recipe",
            "",
        )

    @pytest.mark.parametrize(
        ("operator", "signer"), [(False, _SIGNER), (True, None), (True, "")]
    )
    def test_a_human_required_row_needs_a_named_operator(
        self, tmp_path: Path, operator: bool, signer: str | None
    ) -> None:
        row = _settle(
            _ordinary(tmp_path, scope_hint="large"), operator=operator, signer=signer
        )

        assert row.plan_signature is None

    def test_a_human_required_row_is_signed_by_the_operator(
        self, tmp_path: Path
    ) -> None:
        row = _settle(_ordinary(tmp_path, scope_hint="large"))

        assert row.plan_signature is not None
        assert row.plan_signature.human_required is True

    @pytest.mark.parametrize(
        ("fingerprint", "plan"),
        [(None, None), ("e" * 64, None), ("plan.md", _marked([]))],
        ids=["null-fingerprint", "unmatched", "no-files"],
    )
    def test_absent_evidence_records_nothing_and_still_advances(
        self, tmp_path: Path, fingerprint: str | None, plan: str | None
    ) -> None:
        _ordinary(tmp_path, fingerprint=fingerprint, plan=plan)

        approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        row = _row()
        assert row.plan_signature is None
        assert row.stage == Stage.IMPL

    def test_unbound_session_records_nothing(self, tmp_path: Path) -> None:
        scene = _ordinary(tmp_path)
        scene.row.session_id = "sess-other"

        assert _settle(scene).plan_signature is None

    def test_an_unadopted_row_is_never_signed(self, tmp_path: Path) -> None:
        unadopted = _ordinary(tmp_path, adopted_pr_url=None, adopted_head_sha=None)
        row = _settle(unadopted)

        assert row.plan_signature is None

    def test_only_a_plan_approval_signs(self, tmp_path: Path) -> None:
        row = _settle(_ordinary(tmp_path, stage=Stage.REVIEW))

        assert row.plan_signature is None

    def test_a_new_stamp_replaces_a_stale_signature(self, tmp_path: Path) -> None:
        _ordinary(tmp_path, fingerprint=None, plan_signature=make_plan_signature())

        approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        assert _row().plan_signature is None


class TestScopePolicy:
    def _install(self, root: Path, text: str) -> None:
        scripts = root / ".claude" / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / SCOPE_SCRIPT_NAME).write_text(text, encoding="utf-8")

    def _published(self) -> str:
        path = _REPO_ROOT / ".claude" / "scripts" / SCOPE_SCRIPT_NAME
        return path.read_text(encoding="utf-8")

    def test_installed_script_and_table_decide_the_policy(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        tree.mkdir()
        assert scope_policy_fingerprint(tree) is None
        self._install(Path.home(), self._published())
        bare = scope_policy_fingerprint(tree)
        assert bare is not None
        pyproject = tree / "pyproject.toml"
        pyproject.write_text("not toml [", encoding="utf-8")
        assert scope_policy_fingerprint(tree) == bare
        pyproject.write_text(
            "[tool.cw.scope_conformance]\nabs_floor = 1\n", encoding="utf-8"
        )
        assert scope_policy_fingerprint(tree) not in (None, bare)
        pyproject.write_text("tool = 1\n", encoding="utf-8")
        assert scope_policy_fingerprint(tree) is not None

    def test_a_differing_repo_copy_or_stale_marker_is_unavailable(
        self, tmp_path: Path
    ) -> None:
        tree = tmp_path / "tree"
        self._install(Path.home(), self._published())
        self._install(tree, self._published())
        assert scope_policy_fingerprint(tree) is not None
        self._install(tree, self._published() + "# local\n")
        assert scope_policy_fingerprint(tree) is None
        self._install(Path.home(), "# cw-script-version: 1\n")
        assert scope_policy_fingerprint(tmp_path / "clean") is None

    def test_an_unreadable_script_is_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install(Path.home(), self._published())
        self._install(tmp_path, self._published())

        def _boom(_self: Path) -> bytes:
            raise OSError

        monkeypatch.setattr("pathlib.Path.read_bytes", _boom)

        assert scope_policy_fingerprint(tmp_path) is None

    def test_signature_carries_the_policy(self, tmp_path: Path) -> None:
        self._install(Path.home(), self._published())
        scene = _parked(tmp_path)

        approve_ticket(PARK_TICKET, PARK_CLIENT, signer=_SIGNER)

        signature = _row().plan_signature
        assert signature is not None
        assert signature.scope_policy == scope_policy_fingerprint(scene.worktree)


class TestRequeue:
    @pytest.mark.parametrize("stage", ["impl", "review", "finalize"])
    def test_requeue_past_plan_is_refused(self, tmp_path: Path, stage: str) -> None:
        _parked(tmp_path)
        before = dev_queue_file().read_bytes()
        message = (
            f"Cannot requeue ticket '{PARK_TICKET}' to stage '{stage}': the row"
            " holds a returned plan awaiting signature. Let plan finish, then run"
            f" `{_APPROVE}`."
        )
        daemon = FakeNativeDaemonClient()

        with pytest.raises(RequeueStageError) as excinfo:
            requeue_ticket(PARK_TICKET, PARK_CLIENT, stage, native_daemon=daemon)
        with pytest.raises(RequeueStageError) as predicted:
            precheck_requeue(PARK_TICKET, PARK_CLIENT, stage, native_daemon=daemon)

        assert str(excinfo.value) == message
        assert str(predicted.value) == message
        assert dev_queue_file().read_bytes() == before

    @pytest.mark.parametrize("stage", [None, "review"])
    def test_a_row_already_past_plan_is_not_revived(
        self, tmp_path: Path, stage: str | None
    ) -> None:
        _scene(tmp_path, stage=Stage.REVIEW, status=QueueItemStatus.CANCELLED)

        with pytest.raises(RequeueStageError, match="awaiting signature"):
            requeue_ticket(
                PARK_TICKET,
                PARK_CLIENT,
                stage,
                from_cancelled=True,
                native_daemon=FakeNativeDaemonClient(),
            )

        assert _row().status == QueueItemStatus.CANCELLED

    def test_replanning_keeps_the_pending_hold(self, tmp_path: Path) -> None:
        _parked(tmp_path)

        requeue_ticket(PARK_TICKET, PARK_CLIENT, native_daemon=FakeNativeDaemonClient())

        row = _row()
        assert (row.stage, row.status) == (Stage.PLAN, QueueItemStatus.PENDING)
        assert row.plan_hold is not None
        assert not _plan_is_reviewed(row, get_client(PARK_CLIENT))


class TestClaim:
    @pytest.mark.parametrize("backend", [None, "codex"])
    def test_a_lane_that_can_review_passes_the_gate(
        self, tmp_path: Path, backend: str | None
    ) -> None:
        scene = _scene(tmp_path, backend=backend)

        assert hold_unready_scope_recovery(scene.row, get_client(PARK_CLIENT)) is None
        assert _row().status == QueueItemStatus.RUNNING

    def test_a_signed_off_plan_is_not_bypassed(self, tmp_path: Path) -> None:
        scene = _scene(tmp_path)

        _apply_plan_bypass_if_available(
            scene.row, get_client(PARK_CLIENT), scene.worktree
        )

        assert _row().stage == Stage.PLAN

    @pytest.mark.parametrize(
        ("extra", "reason", "backend"),
        [
            (
                executor_backend_extra("plan", "opencode"),
                "backend_unsupported",
                "opencode",
            ),
            (
                {"pipeline": {"stages": ["impl", "review", "finalize"]}},
                "stage_unavailable",
                "claude-native",
            ),
        ],
    )
    def test_a_lane_that_cannot_review_parks_without_spawning(
        self,
        tmp_path: Path,
        extra: dict[str, object],
        reason: str,
        backend: str,
    ) -> None:
        scene = _scene(tmp_path)
        _write_client(tmp_path, extra)
        daemon = FakeNativeDaemonClient()

        outcome = _spawn_claimed_task(
            scene.row,
            get_client(PARK_CLIENT),
            resolved_native_daemon=daemon,
            parent=None,
            emit=None,
        )

        assert outcome.capability_parked is True
        assert outcome.spawned is False
        assert outcome.spawn_error is False
        assert daemon.spawn_calls == []
        row = _row()
        assert (row.status, row.disposition) == (
            QueueItemStatus.BLOCKED_ON_USER,
            reason,
        )
        assert _attention() == [
            f"plan cannot run on this lane ({backend}); restore the stage on"
            f" claude-native or codex, then {_REQUEUE}"
        ]
        _assert_nothing_signed(row)

    def test_missed_mover_in_claim_parks_the_row(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        scene = _scene(tmp_path)
        spawn = "cw.dispatch.claim.spawn"
        monkeypatch.setattr(
            f"{spawn}.create_worktree", lambda *_a, **_k: scene.worktree
        )
        monkeypatch.setattr(f"{spawn}.check_not_main_checkout", lambda *_a: None)
        monkeypatch.setattr(
            f"{spawn}._impl_bypass_plan_available",
            lambda *_a, **_k: SimpleNamespace(available=True),
        )
        # The bypass forgets the hold; the stage writer does not.
        monkeypatch.setattr(f"{spawn}.awaits_plan_signature", lambda _task: False)
        daemon = FakeNativeDaemonClient()

        with caplog.at_level(logging.ERROR, logger="cw.dispatch"):
            outcome = _spawn_claimed_task(
                scene.row,
                get_client(PARK_CLIENT),
                resolved_native_daemon=daemon,
                parent=None,
                emit=None,
            )

        assert outcome.capability_parked is True
        assert outcome.spawn_error is False
        assert daemon.spawn_calls == []
        row = _row()
        assert (row.stage, row.disposition) == (Stage.PLAN, "plan_signature_hold")
        assert row.status == QueueItemStatus.BLOCKED_ON_USER
        assert _attention() == [
            "unsigned returned plan blocked from stage 'impl'; re-run planning:"
            f" {_REQUEUE}"
        ]
        assert (
            f"plan_signature_missed_mover: ticket={PARK_TICKET}"
            f" client={PARK_CLIENT} stage=impl" in caplog.messages
        )


@pytest.mark.parametrize(
    ("stages", "backend", "expected"),
    [
        (_STAGES, "claude-native", None),
        (_STAGES, "codex", None),
        (_STAGES, "opencode", "backend_unsupported"),
        ([Stage.IMPL, Stage.REVIEW], "codex", "stage_unavailable"),
        ([Stage.IMPL, Stage.PLAN], "codex", "stage_unavailable"),
        ([Stage.PLAN, Stage.REVIEW], "codex", "stage_unavailable"),
    ],
)
def test_plan_return_refusal(
    stages: list[Stage], backend: str, expected: str | None
) -> None:
    assert plan_return_refusal(stages, backend) == expected


class TestRecipes:
    def test_recipes_skip_a_held_row(self, tmp_path: Path) -> None:
        _write_client(tmp_path)
        held = _make_ticket_task(
            client=PARK_CLIENT, stage=Stage.PLAN, plan_hold=make_plan_hold()
        )
        free = held.model_copy(update={"plan_hold": None})

        assert _row_eligible(free, Stage.PLAN)
        assert not _row_eligible(held, Stage.PLAN)
        sentinel: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "large", "forbidden_touched": False},
            "plan_draft_fingerprint": "e" * 64,
        }
        assert not gate_recipe_will_release(
            held, sentinel, load_clients(), load_orchestrator_config()
        )


def _commands(row: TicketTask, session: Session | None) -> list[NextCommand]:
    return next_commands(row, session=session)


class TestNextCommands:
    def test_a_reviewed_plan_is_the_operators_to_sign(self, tmp_path: Path) -> None:
        scene = _parked(tmp_path)

        commands = _commands(_row(), scene.session)

        assert [c.command for c in commands] == [_APPROVE]
        assert commands[0].operator_only is True
        assert "sign the returned plan" in commands[0].purpose

    @pytest.mark.parametrize("scope_hint", [None, "large"])
    def test_an_unreviewed_plan_says_nothing_is_signed(
        self, tmp_path: Path, scope_hint: str | None
    ) -> None:
        scene = _parked(tmp_path, stations=False, scope_hint=scope_hint)

        commands = _commands(_row(), scene.session)

        assert commands[0].command == _APPROVE
        assert "nothing is signed" in commands[0].purpose
        assert commands[0].operator_only is (scope_hint == "large")
        if scope_hint is None:
            assert commands[1].command.startswith(_REQUEUE)

    @pytest.mark.parametrize(
        "disposition",
        ["plan_signature_hold", "backend_unsupported", "stage_unavailable"],
    )
    def test_a_local_hold_lists_requeue(self, disposition: str) -> None:
        row = _make_ticket_task(
            ticket_id=PARK_TICKET,
            client=PARK_CLIENT,
            stage=Stage.PLAN,
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition=disposition,
        )

        assert [c.command for c in _commands(row, None)] == [_REQUEUE]

    @pytest.mark.parametrize("superseded", [None, PARK_APPLIED_AT])
    def test_an_incomplete_archive_lists_its_recovery_until_superseded(
        self, superseded: object
    ) -> None:
        receipt = make_receipt(
            action="replan", proof=None, superseded_at=superseded, to_stage="plan"
        )
        row = _make_ticket_task(
            ticket_id=PARK_TICKET,
            client=PARK_CLIENT,
            stage=Stage.PLAN,
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="scope_archive_incomplete",
            scope_recoveries=[receipt],
        )
        recovery = (
            f"cw dev-queue recover-plan-scope-drift {PARK_TICKET} -c {PARK_CLIENT}"
            f" --action replan --expected-head {receipt.head_sha}"
            f" --expected-park {receipt.park_token}"
        )
        expected = [_REQUEUE] if superseded else [recovery, _REQUEUE]

        assert [c.command for c in _commands(row, None)] == expected


class TestApproveCli:
    @pytest.fixture(autouse=True)
    def _operator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Outside a dispatch worker, which may not approve.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            "cw.dev_queue.plan_signing.resolve_operator_login",
            lambda _client: _SIGNER,
        )

    def _approve(self, *extra: str) -> str:
        result = CliRunner().invoke(
            main,
            ["dev-queue", "approve", PARK_TICKET, "-c", PARK_CLIENT, *extra],
        )
        assert result.exit_code == 0, result.output
        return result.output

    def test_the_resolved_login_signs(self, tmp_path: Path) -> None:
        _parked(tmp_path)

        output = self._approve()

        assert f"Approved {PARK_TICKET} ({PARK_CLIENT}): plan -> impl" in output
        row = _row()
        assert row.plan_signature is not None
        assert row.plan_signature.actor == _SIGNER

    def test_an_unreviewed_plan_is_requeued_without_a_marker(
        self, tmp_path: Path
    ) -> None:
        _parked(tmp_path, stations=False)

        output = self._approve()

        assert "nothing was signed or approved" in output
        assert "auto-dev-plan-approved" not in output
        assert AGENT_COMMENT_MARKER not in output
        _assert_nothing_signed(_row())

    @pytest.mark.parametrize(
        "row",
        [
            {"adopted_pr_url": None, "adopted_head_sha": None},
            {"stage": Stage.REVIEW},
        ],
    )
    def test_only_an_adopted_plan_row_resolves_a_signer(
        self, tmp_path: Path, row: _RowOverrides
    ) -> None:
        _scene(tmp_path, **row)

        assert resolve_plan_signer(PARK_TICKET, PARK_CLIENT) is None

    def test_an_unknown_ticket_is_left_for_approve_to_report(
        self, tmp_path: Path
    ) -> None:
        _write_client(tmp_path)

        assert resolve_plan_signer("T-404", PARK_CLIENT) is None
        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "T-404", "-c", PARK_CLIENT]
        )
        assert result.exit_code != 0
        assert "T-404" in result.output
