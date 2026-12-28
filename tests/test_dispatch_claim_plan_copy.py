"""Dispatch restores a missing plan, or parks the row, before a spawn (#4600)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.dev_queue import add_ticket, load_dev_queue
from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task
from cw.dispatch.claim.outcome import _park_streak, reset_park_streak
from cw.events import read_events
from cw.models import (
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
    TicketTask,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.plan_copy import plan_copy_path
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from tests._clients_yaml import write_clients_yaml
from tests._shared.review_builders import plan_body
from tests.test_plan_copy import (
    CLIENT,
    TICKET,
    break_store,
    derived_worktree,
    plan_row,
    stored_row,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.dispatch.claim.outcome import _SpawnOutcome
    from cw.models import ClientConfig, OrchestratorConfig

_FP = compute_plan_draft_fingerprint(plan_body())


class _RecordingExecutor:
    """Stands in for every harness: records what the worker would have seen."""

    def __init__(self) -> None:
        self.spawns: list[tuple[Stage, str | None, str | None]] = []

    def spawn(
        self, *, stage: Stage, task: TicketTask, worktree: Path, **_kwargs: object
    ) -> str:
        plan = worktree / ".cw" / "plan.md"
        text = plan.read_text(encoding="utf-8") if plan.exists() else None
        self.spawns.append((stage, text, task.plan_copy_fingerprint))
        return "sess-new"


class _Claim:
    """One client whose rows spawn into a plain git worktree."""

    def __init__(
        self, client: ClientConfig, config: OrchestratorConfig, worktree: Path
    ) -> None:
        self.client = client
        self.config = config
        self.worktree = worktree
        self.executor = _RecordingExecutor()

    def spawn(self, row: TicketTask) -> _SpawnOutcome:
        add_ticket(row.model_copy(update={"worktree_path": self.worktree}))
        task, _skipped = _claim_next_pending(
            CLIENT, lane="default", client=self.client, config=self.config
        )
        assert task is not None
        return _spawn_claimed_task(
            task,
            self.client,
            resolved_native_daemon=FakeNativeDaemonClient(),
            parent=None,
            emit=None,
        )


@pytest.fixture
def claim(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> _Claim:
    reset_park_streak()
    worktree = make_git_repo("ticket-wt")
    built = _Claim(sample_client_config, simple_config, worktree)
    write_clients_yaml(sample_client_config)
    monkeypatch.setattr(
        "cw.dispatch.claim.spawn.create_worktree", lambda *_a, **_kw: built.worktree
    )
    # The restore is harness-neutral: it must run whatever the preflight probes.
    monkeypatch.setattr(
        "cw.dispatch.claim.spawn.preflight_before_spawn", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "cw.dispatch.claim.spawn.resolve_executor", lambda *_a, **_kw: built.executor
    )
    return built


def _row() -> TicketTask:
    (row,) = load_dev_queue().tasks
    return row


def _breadcrumbs() -> str:
    (event,) = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    assert event.payload["paused_status"] == _row().disposition
    return str(event.payload["breadcrumbs"])


def _assert_parked_unspawned(claim: _Claim, outcome: _SpawnOutcome) -> None:
    assert claim.executor.spawns == []
    assert not outcome.spawned
    assert not outcome.spawn_error
    assert _park_streak == [0]
    row = _row()
    assert row.status is QueueItemStatus.BLOCKED_ON_USER
    assert row.unproductive_attempts == 0
    assert row.spawn_error_count == 0


@pytest.mark.parametrize("backend", ["claude-native", "codex", "opencode"])
def test_an_impl_claim_restores_the_plan_before_the_spawn(
    claim: _Claim, backend: str
) -> None:
    executors = {Stage.IMPL: StageExecutorConfig(backend=backend)}
    claim.client = claim.client.model_copy(
        update={"pipeline": StagePipelineConfig(executors=executors)}
    )

    assert claim.spawn(stored_row(claim.worktree)).spawned

    assert claim.executor.spawns == [(Stage.IMPL, plan_body(), _FP)]


@pytest.mark.parametrize("check", ["copy_missing", "fingerprint_mismatch"])
def test_a_failed_check_parks_the_row_without_a_spawn(
    claim: _Claim, check: str
) -> None:
    row = stored_row(claim.worktree)
    if check == "copy_missing":
        plan_copy_path(CLIENT, TICKET).unlink()
    else:
        row = row.model_copy(update={"plan_copy_fingerprint": "f" * 64})

    outcome = claim.spawn(row)

    _assert_parked_unspawned(claim, outcome)
    assert _row().stage is Stage.IMPL
    assert _row().disposition == "plan_missing"
    assert _row().blocked_reason == f"plan_missing: {check}"
    assert _breadcrumbs() == (
        f".cw/plan.md is missing and cw's plan copy failed check {check}; re-run"
        f" planning: cw dev-queue requeue {TICKET} -c {CLIENT} --stage plan --regress"
    )


def test_a_bypass_that_cannot_write_the_copy_parks_at_plan(claim: _Claim) -> None:
    claim.worktree = derived_worktree(claim.client)
    blocker = break_store()

    outcome = claim.spawn(plan_row(claim.worktree))

    _assert_parked_unspawned(claim, outcome)
    row = _row()
    assert (row.stage, row.disposition) == (Stage.PLAN, "plan_copy_write_failed")
    path = blocker / CLIENT / f"{TICKET}.json"
    assert row.blocked_reason is not None
    detail = row.blocked_reason.removeprefix("plan_copy_write_failed: ")
    assert detail.startswith(f"cw could not write {path} (FileExistsError: ")
    assert _breadcrumbs() == (
        f"{detail}; ticket held at stage 'plan'. Fix the cw state directory, then"
        f" retry: cw dev-queue requeue {TICKET} -c {CLIENT}"
    )


def test_a_bypass_spawns_impl_with_the_new_binding(claim: _Claim) -> None:
    claim.worktree = derived_worktree(claim.client)
    assert claim.spawn(plan_row(claim.worktree)).spawned
    assert claim.executor.spawns == [(Stage.IMPL, plan_body(), _FP)]
    assert _row().plan_copy_fingerprint == _FP


@pytest.mark.parametrize(
    ("stage", "fingerprint"), [(Stage.IMPL, None), (Stage.REVIEW, _FP)]
)
def test_an_unbound_row_and_a_later_stage_spawn_as_before(
    claim: _Claim, stage: Stage, fingerprint: str | None
) -> None:
    row = stored_row(claim.worktree).model_copy(
        update={"stage": stage, "plan_copy_fingerprint": fingerprint}
    )
    assert claim.spawn(row).spawned
    assert claim.executor.spawns == [(stage, None, fingerprint)]
