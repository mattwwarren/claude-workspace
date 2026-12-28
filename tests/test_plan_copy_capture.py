"""Every path that moves a row past PLAN records cw's plan copy first (#4600).

The success half shows the copy and the row's ``plan_copy_fingerprint`` on each
path, and where the field is cleared. The failure half shows the hold: a plan
cw could not copy does not leave PLAN, and nothing is charged for it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.config import dev_queue_file, save_state
from cw.dev_queue import (
    _stage_regress,
    approve_ticket,
    dev_queue_lock,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.dispositions import (
    HOLD_DISPOSITIONS,
    PLAN_COPY_WRITE_FAILED_DISPOSITION,
)
from cw.dev_queue.lifecycle import _stamp_salvage_stage
from cw.dispatch import apply_staged_decision
from cw.dispatch.claim import spawn as spawn_mod
from cw.events import read_events
from cw.models import (
    ClientConfig,
    CwState,
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
)
from cw.plan_copy import PlanCopyWriteError, plan_copy_path, restore_plan_copy
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.reconcile._shared import _apply_sentinel_to_task
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._reconcile_helpers import run_gate_recipes_prefetched
from tests._shared.review_builders import plan_body, stub_fetch_plan
from tests._shared.session_seeding import (
    _make_daemon_session,
    _plan_pending_payload,
    _seed_sessions,
)
from tests.test_plan_copy import (
    CLIENT,
    STAGES,
    TICKET,
    break_store,
    derived_worktree,
    plan_row,
    write_plan,
)
from tests.test_reconcile_gate_recipes import (
    _GATE_LANES,
    _NOW,
    _config,
    _make_session,
    _make_task,
    _plan_result,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

_SESSION = "sess-copy"
_FP = compute_plan_draft_fingerprint(plan_body())
_STALE = "0" * 64
_BACKENDS = ["claude-native", "codex", "opencode"]
_PR_URL = "https://example.test/pr/1"


def _client(backend: str = "claude-native", workspace: Path | None = None) -> Any:
    executors = {stage: StageExecutorConfig(backend=backend) for stage in STAGES[1:3]}
    return ClientConfig.model_validate(
        {
            "name": CLIENT,
            "workspace_path": workspace or "/nonexistent/ws",
            "default_branch": "main",
            "pipeline": StagePipelineConfig(stages=STAGES, executors=executors),
        }
    )


def _result(status: str, reached: str = "stage1_plan", tier: str = "small") -> Any:
    return {
        "status": status,
        "stage_reached": reached,
        "scope": {"tier": tier, "forbidden_touched": False},
        "health": {"recommendation": "PROCEED"},
    }


def _running(worktree: Path | None, **overrides: object) -> TicketTask:
    fields: dict[str, object] = {
        "status": QueueItemStatus.RUNNING,
        "session_id": _SESSION,
        **overrides,
    }
    return plan_row(worktree, **fields)


def _route(
    task: TicketTask, result: dict[str, Any], client: ClientConfig | None = None
) -> bool:
    save_dev_queue(DevQueueStore(tasks=[task]))
    config = client or _client()
    return apply_staged_decision(task, result["status"], result, {CLIENT: config})


def _row() -> TicketTask:
    (row,) = load_dev_queue().tasks
    return row


def _copied_plan() -> str:
    text = json.loads(plan_copy_path(CLIENT, TICKET).read_bytes())["plan"]
    assert isinstance(text, str)
    return text


def _no_copy() -> bool:
    return not plan_copy_path(CLIENT, TICKET).exists()


def _pages() -> list[dict[str, Any]]:
    events = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    return [event.payload for event in events]


@pytest.fixture
def parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PLAN row parked for approval, its session, and its worktree."""
    client = _client(workspace=tmp_path)
    write_clients_yaml(client)
    stub_fetch_plan(
        monkeypatch, None, target="cw.dev_queue.lifecycle.fetch_approved_plan_comment"
    )
    worktree = derived_worktree(client)
    _park(worktree)
    return worktree


def _park(worktree: Path, fingerprint: str | None = None, **overrides: object) -> None:
    fields: dict[str, object] = {
        "status": QueueItemStatus.BLOCKED_ON_USER,
        "disposition": "plan_pending_approval",
        **overrides,
    }
    save_dev_queue(DevQueueStore(tasks=[_running(worktree, **fields)]))
    result: dict[str, object] = {"status": "plan_pending_approval"}
    if fingerprint is not None:
        result["plan_draft_fingerprint"] = fingerprint
    _seed_sessions(
        _make_daemon_session(
            id=_SESSION,
            name=f"{CLIENT}/auto-dev/{TICKET}",
            client=CLIENT,
            last_result=result,
        )
    )


# --- captures ------------------------------------------------------------------


@pytest.mark.parametrize("backend", _BACKENDS)
@pytest.mark.parametrize("status", ["plan_pending_approval", "stage_complete"])
def test_an_automatic_advance_records_the_copy_before_the_row_is_saved(
    tmp_path: Path, backend: str, status: str
) -> None:
    write_plan(tmp_path)
    task = _running(tmp_path)

    assert _route(task, _result(status), _client(backend)) is True

    assert _row().stage is Stage.PLAN  # routing saves nothing itself
    assert _copied_plan() == plan_body()
    assert (task.stage, task.plan_copy_fingerprint) == (Stage.IMPL, _FP)
    assert task.plan_approved_fingerprint is None


def test_a_later_stage_result_walks_across_plan_and_records_the_copy(
    tmp_path: Path,
) -> None:
    write_plan(tmp_path)
    task = _running(tmp_path, stage=Stage.HARDEN)

    _route(task, _result("blocked", "stage2_impl"))

    assert (task.stage, task.plan_copy_fingerprint) == (Stage.IMPL, _FP)
    assert _copied_plan() == plan_body()


def test_an_approve_records_the_promoted_draft(parked: Path) -> None:
    draft = "# Reconciled plan\n"
    (parked / ".cw" / "plan-draft.md").write_text(draft, encoding="utf-8")
    _park(parked, compute_plan_draft_fingerprint(draft))

    approve_ticket(TICKET, CLIENT)

    assert _copied_plan() == draft
    row = _row()
    assert row.stage is Stage.IMPL
    assert row.plan_copy_fingerprint == compute_plan_draft_fingerprint(draft)


def test_a_marked_plan_restores_although_the_approval_names_the_draft(
    parked: Path,
) -> None:
    """Codex approves the unmarked draft while ``plan.md`` carries the markers."""
    _park(parked, compute_plan_draft_fingerprint(plan_body(spec=False)))

    approve_ticket(TICKET, CLIENT)

    row = _row()
    assert row.plan_copy_fingerprint == _FP
    assert row.plan_approved_fingerprint not in (None, _FP)
    (parked / ".cw" / "plan.md").unlink()
    assert restore_plan_copy(row, parked) is True


@pytest.mark.parametrize("stage", [Stage.HARDEN, Stage.PLAN])
def test_a_requeue_past_plan_records_the_copy(parked: Path, stage: Stage) -> None:
    _park(parked, stage=stage)

    requeue_ticket(TICKET, CLIENT, stage_override="impl")

    row = _row()
    assert (row.stage, row.plan_copy_fingerprint) == (Stage.IMPL, _FP)
    assert _copied_plan() == plan_body()


def test_the_claim_bypass_records_the_copy_and_mirrors_it(tmp_path: Path) -> None:
    client = _client(workspace=tmp_path)
    worktree = derived_worktree(client)
    task = _running(None, session_id=None)
    save_dev_queue(DevQueueStore(tasks=[task]))

    spawn_mod._apply_plan_bypass_if_available(task, client, worktree)

    for row in (task, _row()):
        assert (row.stage, row.plan_copy_fingerprint) == (Stage.IMPL, _FP)
    assert _copied_plan() == plan_body()


@pytest.mark.parametrize(
    "result",
    [
        _result("plan_pending_approval", tier="large"),
        _result("blocked"),
        _result("no_op"),
        _result("ambiguities_pending_resolution"),
    ],
    ids=["large", "blocked", "no_op", "ambiguities"],
)
def test_a_row_that_is_not_released_records_nothing(
    tmp_path: Path, result: dict[str, Any]
) -> None:
    write_plan(tmp_path)
    task = _running(tmp_path)
    _route(task, result)
    assert task.stage is Stage.PLAN
    assert task.plan_copy_fingerprint is None
    assert _no_copy()


# --- clears --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "kept"), [(Stage.HARDEN, None), (Stage.PLAN, None), (Stage.IMPL, _FP)]
)
def test_only_a_regress_to_plan_or_before_drops_the_binding(
    target: Stage, kept: str | None
) -> None:
    task = plan_row(None, stage=Stage.REVIEW, plan_copy_fingerprint=_FP)
    _stage_regress(task, target)
    assert task.plan_copy_fingerprint == kept


@pytest.mark.parametrize(("stage", "kept"), [(Stage.PLAN, None), (Stage.IMPL, _FP)])
def test_a_same_stage_plan_requeue_drops_the_binding(
    parked: Path, stage: Stage, kept: str | None
) -> None:
    _park(parked, stage=stage, plan_copy_fingerprint=_FP)
    requeue_ticket(TICKET, CLIENT)
    assert _row().plan_copy_fingerprint == kept


@pytest.mark.parametrize(
    ("stage", "kept"),
    [(Stage.HARDEN, None), (Stage.PLAN, None), (Stage.IMPL, _FP)],
)
def test_a_salvage_from_plan_or_before_drops_the_binding(
    tmp_path: Path, stage: Stage, kept: str | None
) -> None:
    write_plan(tmp_path)
    task = plan_row(tmp_path, stage=stage, plan_copy_fingerprint=_FP)
    _stamp_salvage_stage(task)
    assert task.plan_copy_fingerprint == kept
    assert _no_copy()


@pytest.mark.parametrize("broken", [False, True], ids=["store-ok", "store-broken"])
def test_a_release_with_no_plan_advances_and_drops_an_earlier_binding(
    tmp_path: Path, broken: bool
) -> None:
    write_plan(tmp_path)
    task = _running(tmp_path)
    _route(task, _result("stage_complete"))
    assert task.plan_copy_fingerprint == _FP

    if broken:
        plan_copy_path(CLIENT, TICKET).unlink()
        plan_copy_path(CLIENT, TICKET).parent.rmdir()
        plan_copy_path(CLIENT, TICKET).parent.parent.rmdir()
        break_store()
    (tmp_path / ".cw" / "plan.md").unlink()
    again = _running(tmp_path, plan_copy_fingerprint=_STALE)
    _route(again, _result("stage_complete"))

    assert (again.stage, again.status) == (Stage.IMPL, QueueItemStatus.PENDING)
    assert again.plan_copy_fingerprint is None


# --- the write-failure hold ----------------------------------------------------


def _assert_held(task: TicketTask) -> None:
    assert (task.stage, task.status) == (Stage.PLAN, QueueItemStatus.BLOCKED_ON_USER)
    assert task.disposition == PLAN_COPY_WRITE_FAILED_DISPOSITION
    assert task.plan_copy_fingerprint is None
    assert task.session_id == _SESSION
    assert task.pr_url == _PR_URL
    assert task.unproductive_attempts == 0
    assert task.blocked_reason is not None
    prefix = (
        f"plan_copy_write_failed: cw could not write {plan_copy_path(CLIENT, TICKET)} ("
    )
    assert task.blocked_reason.startswith(prefix)
    detail = task.blocked_reason.removeprefix("plan_copy_write_failed: ")
    assert _pages() == [
        {
            "session_id": _SESSION,
            "session_name": "",
            "client": CLIENT,
            "ticket_id": TICKET,
            "claude_session_id": None,
            "paused_status": "plan_copy_write_failed",
            "breadcrumbs": (
                f"{detail}; ticket held at stage 'plan'. Fix the cw state"
                " directory, then retry: cw dev-queue requeue"
                f" {TICKET} -c {CLIENT}"
            ),
            "crashed": False,
            "lane": "default",
        }
    ]


@pytest.mark.parametrize(
    ("stage", "result"),
    [
        (Stage.PLAN, _result("plan_pending_approval")),
        (Stage.PLAN, _result("stage_complete")),
        (Stage.HARDEN, _result("stage_complete", "stage2_impl")),
    ],
    ids=["rule-1", "rule-3", "walk"],
)
def test_routing_holds_the_row_at_plan(
    tmp_path: Path, stage: Stage, result: dict[str, Any]
) -> None:
    write_plan(tmp_path)
    break_store()
    task = _running(tmp_path, stage=stage, pr_url=_PR_URL)
    if stage is Stage.HARDEN:
        # A hop's PENDING transition drops the link of a row that adopted no PR.
        task.adopted_pr_url = _PR_URL
    assert _route(task, result) is True
    _assert_held(task)


def test_a_late_result_for_a_parked_row_holds_it_too(tmp_path: Path) -> None:
    write_clients_yaml(_client(workspace=tmp_path))
    write_plan(tmp_path)
    break_store()
    task = _running(
        tmp_path,
        status=QueueItemStatus.BLOCKED_ON_USER,
        disposition="stalled",
        pr_url=_PR_URL,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    session = _make_daemon_session(
        id=_SESSION, name=f"{CLIENT}/auto-dev/{TICKET}", client=CLIENT
    )
    payload = _plan_pending_payload(ticket_id=TICKET)
    payload["scope"] = {**payload["scope"], "tier": "small"}

    outcome = _apply_sentinel_to_task(
        TICKET, session, AutoDevResult.model_validate(payload)
    )

    assert outcome.routed is True
    _assert_held(_row())


@pytest.mark.parametrize("verb", ["approve", "requeue"])
def test_an_operator_release_fails_and_saves_nothing(parked: Path, verb: str) -> None:
    blocker = break_store()
    before = dev_queue_file().read_bytes()

    def _release() -> None:
        if verb == "approve":
            approve_ticket(TICKET, CLIENT)
        else:
            requeue_ticket(TICKET, CLIENT, stage_override="impl")

    with pytest.raises(PlanCopyWriteError, match="stays at stage 'plan'"):
        _release()
    assert dev_queue_file().read_bytes() == before
    released = read_events(event_types=[OrchestratorEventType.TICKET_APPROVED])
    assert released == []

    blocker.unlink()
    _release()
    assert (_row().stage, _row().plan_copy_fingerprint) == (Stage.IMPL, _FP)


def test_a_retried_approve_keeps_the_promoted_draft(parked: Path) -> None:
    draft = plan_body() + "\nreconciled"
    draft_path = parked / ".cw" / "plan-draft.md"
    draft_path.write_text(draft, encoding="utf-8")
    _park(parked, compute_plan_draft_fingerprint(draft))
    blocker = break_store()
    with pytest.raises(PlanCopyWriteError):
        approve_ticket(TICKET, CLIENT)
    assert not draft_path.exists()

    blocker.unlink()
    approve_ticket(TICKET, CLIENT)

    assert _row().stage is Stage.IMPL
    assert _copied_plan() == draft


def test_a_gate_recipe_approve_records_the_failure_and_latches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(
        ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
    )
    stub_fetch_plan(monkeypatch, plan_body())
    write_plan(tmp_path / "wt")
    break_store()
    row = _make_task(stage=Stage.PLAN, worktree_path=tmp_path / "wt")
    save_dev_queue(DevQueueStore(tasks=[row]))
    save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

    assert run_gate_recipes_prefetched(now=_NOW, config=_config()) == []

    stored = _row()
    assert (stored.stage, stored.status) == (
        Stage.PLAN,
        QueueItemStatus.BLOCKED_ON_USER,
    )
    assert stored.gate_recipe_failed_at == _NOW
    (failed,) = read_events(
        event_types=[OrchestratorEventType.GATE_AUTO_APPROVE_FAILED]
    )
    assert "cw could not write" in str(failed.payload["error"])


def test_a_requeue_retries_a_held_release(parked: Path, tmp_path: Path) -> None:
    blocker = break_store()
    client = _client(workspace=tmp_path)
    task = _running(parked)
    _route(task, _result("stage_complete"), client)
    save_dev_queue(DevQueueStore(tasks=[task]))
    blocker.unlink()

    requeue_ticket(TICKET, CLIENT)
    assert (_row().stage, _row().status) == (Stage.PLAN, QueueItemStatus.PENDING)

    with dev_queue_lock():
        store = load_dev_queue()
        store.tasks[0].status = QueueItemStatus.RUNNING
        save_dev_queue(store)
    spawn_mod._apply_plan_bypass_if_available(_row(), client, parked)
    assert (_row().stage, _row().plan_copy_fingerprint) == (Stage.IMPL, _FP)


def test_the_hold_pages_at_once_and_is_never_drained() -> None:
    assert PLAN_COPY_WRITE_FAILED_DISPOSITION == "plan_copy_write_failed"
    assert PLAN_COPY_WRITE_FAILED_DISPOSITION not in HOLD_DISPOSITIONS
