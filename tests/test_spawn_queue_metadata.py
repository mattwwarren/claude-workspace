"""Tests for ``cw.stage_verification.spawn_queue_metadata`` (#4255).

The spawn-derived ``plan_obligations`` key: its value for each row state, and
that the other derived keys are still present beside it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.context_queue_metadata import (
    MERGE_CONFLICT_KEY,
    OPERATOR_DIRECTIONS_KEY,
    PLAN_OBLIGATIONS_KEY,
    REGRESS_REVIEW_FINDINGS_KEY,
)
from cw.models import Stage
from cw.plan_ledger import LedgerFinding
from cw.stage_verification.spawn_queue_metadata import (
    queue_metadata_for_spawn,
    with_plan_obligations,
)
from tests._shared.plan_ledger_builders import (
    make_ledger_finding,
    seed_ledger,
    untrusted_digest,
)
from tests._ticket_view_helpers import ACME, ACME_TICKET, make_task

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import TicketTask

OPEN_ONE = make_ledger_finding("PF-aaaaaaaa-1", summary="OPEN-ONE")
OPEN_TWO = make_ledger_finding("PF-aaaaaaaa-2", summary="OPEN-TWO")
RESOLVED = make_ledger_finding("PF-aaaaaaaa-3", summary="RESOLVED", status="resolved")


def _row(stage: Stage, *findings: LedgerFinding, digest: bool = True) -> TicketTask:
    """A row at *stage* whose digest points at a ledger holding *findings*."""
    if not digest:
        return make_task(stage=stage)
    stored = seed_ledger(*findings, ticket_id=ACME_TICKET, client=ACME)
    return make_task(stage=stage, plan_ledger_digest=stored)


def _metadata(row: TicketTask, repo: Path) -> dict[str, object]:
    return queue_metadata_for_spawn(row, worktree=repo, base_branch="main")


@pytest.fixture
def repo(make_git_repo: Callable[[str], Path]) -> Path:
    return make_git_repo("wt-obligations")


@pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW])
def test_an_impl_or_review_row_carries_the_open_obligations(
    stage: Stage, repo: Path
) -> None:
    row = _row(stage, OPEN_ONE, OPEN_TWO, RESOLVED)

    value = _metadata(row, repo)[PLAN_OBLIGATIONS_KEY]

    assert isinstance(value, dict)
    assert set(value) == {"text", "count"}
    assert value["count"] == 2
    text = str(value["text"])
    assert "PF-aaaaaaaa-1" in text
    assert "PF-aaaaaaaa-2" in text
    assert "PF-aaaaaaaa-3" not in text


@pytest.mark.parametrize("stage", [Stage.PLAN, Stage.FINALIZE])
def test_another_stage_has_the_key_set_to_null(stage: Stage, repo: Path) -> None:
    row = _row(stage, OPEN_ONE)

    metadata = _metadata(row, repo)

    assert PLAN_OBLIGATIONS_KEY in metadata
    assert metadata[PLAN_OBLIGATIONS_KEY] is None


def test_another_stage_does_not_read_the_ledger(repo: Path) -> None:
    row = make_task(stage=Stage.PLAN, plan_ledger_digest="e" * 64)

    assert _metadata(row, repo)[PLAN_OBLIGATIONS_KEY] is None


def test_no_digest_is_null(repo: Path) -> None:
    row = _row(Stage.IMPL, digest=False)

    assert _metadata(row, repo)[PLAN_OBLIGATIONS_KEY] is None


def test_an_all_resolved_ledger_is_null(repo: Path) -> None:
    row = _row(Stage.IMPL, RESOLVED)

    assert _metadata(row, repo)[PLAN_OBLIGATIONS_KEY] is None


@pytest.mark.parametrize("reason", ["missing", "mismatch", "invalid", "too_new"])
def test_an_untrusted_ledger_is_an_error_marker(reason: str, repo: Path) -> None:
    row = make_task(stage=Stage.IMPL, plan_ledger_digest=untrusted_digest(reason))

    assert _metadata(row, repo)[PLAN_OBLIGATIONS_KEY] == {"error": reason}


def test_the_other_derived_keys_are_still_present(repo: Path) -> None:
    row = _row(Stage.IMPL, OPEN_ONE)

    metadata = _metadata(row, repo)

    for key in (
        OPERATOR_DIRECTIONS_KEY,
        REGRESS_REVIEW_FINDINGS_KEY,
        MERGE_CONFLICT_KEY,
    ):
        assert key in metadata


def test_with_plan_obligations_keeps_the_given_keys() -> None:
    row = _row(Stage.PLAN, OPEN_ONE)

    result = with_plan_obligations({"a": 1}, row)

    assert result == {"a": 1, PLAN_OBLIGATIONS_KEY: None}
