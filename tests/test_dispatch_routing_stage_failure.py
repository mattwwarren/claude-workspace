"""Tests for the same-stage retries in cw.dispatch.routing.stage_failure (#4171).

The provider-overload retry's own cases live in ``tests/test_dispatch.py``
(``TestApplyStagedDecision``); this module covers the codex usage-limit retry
that joined it in the ``_SAME_STAGE_RETRIES`` table.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from cw.dev_queue import save_dev_queue
from cw.dispatch import apply_staged_decision
from cw.events import read_events
from cw.models import (
    ClientConfig,
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    TicketTask,
)
from tests._shared.dispatch_fixtures import seed_codex_usage_limit_window
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from pathlib import Path

_LOGGER = "cw.dispatch"


def _running(stage: Stage) -> TicketTask:
    task = _make_ticket_task(
        ticket_id="CUL-1",
        client="test-client",
        status=QueueItemStatus.RUNNING,
        stage=stage,
        session_id="sess-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    return task


def _clients(tmp_path: Path) -> dict[str, ClientConfig]:
    return {"test-client": ClientConfig(name="test-client", workspace_path=tmp_path)}


def _blocked(reason: str, stage: str) -> dict[str, object]:
    return {
        "status": "blocked",
        "blocker": {"stage": stage, "reason": reason, "retry_eligible": True},
    }


def _requeued() -> list[dict[str, object]]:
    events = read_events(event_types=[OrchestratorEventType.TICKET_REQUEUED])
    return [dict(event.payload) for event in events]


class TestCodexUsageLimitRetry:
    @pytest.mark.parametrize(
        ("stage", "sentinel_stage"),
        [
            (Stage.PLAN, "stage1_plan"),
            (Stage.IMPL, "stage2_impl"),
            (Stage.REVIEW, "stage3_review"),
            (Stage.FINALIZE, "s4_finalize"),
        ],
    )
    def test_a_live_hold_requeues_at_the_same_stage_uncharged(
        self, tmp_path: Path, stage: Stage, sentinel_stage: str
    ) -> None:
        seed_codex_usage_limit_window(datetime.now(UTC) + timedelta(hours=1))
        task = _running(stage)

        apply_staged_decision(
            task,
            "blocked",
            _blocked("codex_usage_limit", sentinel_stage),
            _clients(tmp_path),
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == stage
        assert (task.unproductive_attempts, task.regress_attempts) == (0, 0)
        assert task.session_id is None
        assert task.stage_base_ref is None
        assert _requeued() == [
            {
                "ticket_id": "CUL-1",
                "client": "test-client",
                "from_stage": stage.value,
                "to_stage": stage.value,
                "reason": "codex_usage_limit_retry",
                "blocker_reason": "codex_usage_limit",
                "session_id": "sess-1",
                "unproductive_attempts": 0,
            }
        ]

    def test_no_live_hold_charges_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        task = _running(Stage.IMPL)

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            apply_staged_decision(
                task,
                "blocked",
                _blocked("codex_usage_limit", "stage2_impl"),
                _clients(tmp_path),
            )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL
        assert task.unproductive_attempts == 1
        assert _requeued()[0]["reason"] == "codex_usage_limit_retry"
        assert (
            "dispatch: codex usage limit on CUL-1 but no codex hold is live (arm "
            "write failed, hold cleared, or reset already passed); requeuing at "
            "impl with an attempt charged"
        ) in caplog.messages

    def test_a_lapsed_hold_charges(self, tmp_path: Path) -> None:
        seed_codex_usage_limit_window(datetime.now(UTC) - timedelta(seconds=1))
        task = _running(Stage.REVIEW)

        apply_staged_decision(
            task,
            "blocked",
            _blocked("codex_usage_limit", "stage3_review"),
            _clients(tmp_path),
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.unproductive_attempts == 1

    def test_provider_overload_still_charges_under_a_codex_hold(
        self, tmp_path: Path
    ) -> None:
        seed_codex_usage_limit_window(datetime.now(UTC) + timedelta(hours=1))
        task = _running(Stage.IMPL)

        apply_staged_decision(
            task,
            "blocked",
            _blocked("provider_overload", "stage2_impl"),
            _clients(tmp_path),
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.unproductive_attempts == 1
        assert _requeued()[0]["reason"] == "provider_overload_retry"

    def test_a_non_blocked_status_with_the_reason_still_parks(
        self, tmp_path: Path
    ) -> None:
        task = _running(Stage.IMPL)

        apply_staged_decision(
            task,
            "merge_gate_blocked",
            {
                "status": "merge_gate_blocked",
                "blocker": {"stage": "stage2_impl", "reason": "codex_usage_limit"},
            },
            _clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert _requeued() == []
