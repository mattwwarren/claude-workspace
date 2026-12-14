"""Tests for cw.blocked_result — the shared typed blocked AutoDevResult."""

from __future__ import annotations

from typing import TYPE_CHECKING, get_args

import pytest

from cw.auto_dev_result import AutoDevResult, StageReached
from cw.blocked_result import (
    _FIXED_HEALTH,
    BLOCKED_RESULT_SCHEMA_VERSION,
    LIVENESS_UNAVAILABLE,
    LOCAL_EXECUTOR_FAILURE_ACTION,
    UNEXPECTED_ERROR,
    _blocked_scope,
    make_blocked,
    resolve_tier,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_early_exit_scope_health_constants() -> None:
    """_blocked_scope and _FIXED_HEALTH values satisfy stage2_impl invariants."""
    assert _blocked_scope.tier == "small"
    assert _blocked_scope.lines_actual == 0
    assert _FIXED_HEALTH.lowest_agent_confidence == "LOW"


# ---------------------------------------------------------------------------
# make_blocked scope per stage marker (#2512)
# ---------------------------------------------------------------------------

_PRE_IMPL_MARKERS = ("stage1_plan", "stage1_pre_flight")


@pytest.mark.parametrize("marker", _PRE_IMPL_MARKERS)
def test_make_blocked_pre_impl_markers_null_lines_actual(
    marker: StageReached, tmp_path: Path
) -> None:
    """A pre-impl marker needs null lines_actual (§3.3); it must not raise."""
    result = make_blocked(
        ticket_id="T-PRE",
        worktree=tmp_path,
        reason="unexpected_error",
        stage_reached=marker,
    )

    assert result.scope.lines_actual is None
    assert result.stage_reached == marker
    assert result.blocker is not None
    assert result.blocker.stage == marker
    if marker == "stage1_pre_flight":
        assert result.next_actions == ["manual_intervention"]
    AutoDevResult.model_validate(result.model_dump(mode="json"))


@pytest.mark.parametrize(
    "marker", ["stage2_impl", "stage3_review", "stage4a_merge_gate"]
)
def test_make_blocked_post_impl_markers_keep_zero_lines_actual(
    marker: StageReached, tmp_path: Path
) -> None:
    result = make_blocked(
        ticket_id="T-POST",
        worktree=tmp_path,
        reason="unexpected_error",
        stage_reached=marker,
    )

    assert result.scope.lines_actual == 0
    assert result.stage_reached == marker


def test_make_blocked_is_total_over_every_stage_reached(tmp_path: Path) -> None:
    """Every StageReached value builds a valid blocked result (#2512)."""
    for marker in get_args(StageReached):
        result = make_blocked(
            ticket_id="T-ALL",
            worktree=tmp_path,
            reason="unexpected_error",
            stage_reached=marker,
        )

        AutoDevResult.model_validate(result.model_dump(mode="json"))
        assert (result.scope.lines_actual is None) is (marker in _PRE_IMPL_MARKERS)


def test_resolve_tier_defaults_small_and_honors_large() -> None:
    assert resolve_tier(None) == "small"
    assert resolve_tier("small") == "small"
    assert resolve_tier("large") == "large"


def test_wire_constants_are_pinned() -> None:
    """These strings are persisted or emitted, so a rename is a contract change."""
    assert UNEXPECTED_ERROR == "unexpected_error"
    assert LIVENESS_UNAVAILABLE == "liveness_unavailable"
    assert LOCAL_EXECUTOR_FAILURE_ACTION == "user_resolve_local_executor_failure"
    assert BLOCKED_RESULT_SCHEMA_VERSION == 4


def test_make_blocked_default_next_actions_and_override(tmp_path: Path) -> None:
    pre_flight = make_blocked(
        ticket_id="T-1",
        worktree=tmp_path,
        reason=UNEXPECTED_ERROR,
        stage_reached="stage1_pre_flight",
    )
    assert pre_flight.next_actions == ["manual_intervention"]

    impl = make_blocked(ticket_id="T-1", worktree=tmp_path, reason=UNEXPECTED_ERROR)
    assert impl.next_actions == [LOCAL_EXECUTOR_FAILURE_ACTION]

    overridden = make_blocked(
        ticket_id="T-1",
        worktree=tmp_path,
        reason=UNEXPECTED_ERROR,
        stage_reached="stage1_pre_flight",
        next_actions=["sync_local_main"],
    )
    assert overridden.next_actions == ["sync_local_main"]
