"""Large-plan approval on the codex PLAN lane: the dev-queue row only (#4654).

``cw dev-queue approve`` binds the approval to one plan fingerprint, and only
that exact fingerprint completes a large plan. No ticket comment approves, keeps
or ends an approval: the retired approval-token comment, an operator's later note
and the audit comment ``approve`` prints all leave the outcome unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from freezegun import freeze_time

from cw.cli.dev_queue._plan_marker import _plan_approved_marker
from cw.codex_plan._result import PLAN_MD_RELATIVE_PATH, write_plan_draft
from cw.codex_plan._resume import APPROVED_FINGERPRINT_MATCH
from cw.plan_fingerprint import (
    LeadingBlock,
    compute_body_sha,
    compute_plan_draft_fingerprint,
    format_last_evaluated,
)
from tests._shared.plan_approval_builders import OPERATOR, VIEW, parked_with_token
from tests._shared.ticket_context import issue_envelope_json, observed_issue_envelope
from tests.test_codex_plan_run import (
    LARGE_PLAN,
    Harness,
    add_stations,
    add_turn,
    harness,
    stage_events,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_NOW = "2026-11-10 12:00:00"
_APPROVED_AT = datetime(2026, 11, 10, tzinfo=UTC)
_AFTER = "2026-11-11T09:00:00Z"
_ORIGINALLY_APPROVED = LARGE_PLAN.replace("Add the widget.", "Add the original widget.")
_MISMATCH = "plan_approval_fingerprint_mismatch"
_SKIPPED = "s1_ambiguity_scan_skipped"


def _drafted(h: Harness, *, comments: tuple[tuple[str, str, str], ...] = ()) -> None:
    """``LARGE_PLAN`` as the draft on disk, over an unchanged ticket body."""
    body_sha = compute_body_sha(observed_issue_envelope()["body"])
    book = LeadingBlock(
        applied="none", last_evaluated=format_last_evaluated("none", body_sha)
    )
    write_plan_draft(h.worktree, LARGE_PLAN, book=book)
    h.gh.reply(*VIEW, stdout=issue_envelope_json(comments))


def _approval(plan: str) -> dict[str, object]:
    return {
        "plan_approved_at": _APPROVED_AT,
        "plan_approved_fingerprint": compute_plan_draft_fingerprint(plan),
    }


def _skipped() -> list[dict[str, Any]]:
    return [p for _, p, _ in stage_events() if p.get("stage") == _SKIPPED]


@pytest.mark.parametrize("operator_ids", [(OPERATOR,), None], ids=["ids", "no-ids"])
@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
def test_an_old_approval_token_comment_approves_nothing(
    harness: Callable[..., Harness],
    resumed: bool,
    operator_ids: tuple[str, ...] | None,
) -> None:
    """A row with no approval parks, whoever posted the token after the park."""
    h = parked_with_token(harness(), LARGE_PLAN, operator_ids=operator_ids)
    if not resumed:
        h.draft_path().unlink()
    add_stations(add_turn(h.runner, LARGE_PLAN, tier="large"))
    result = h.run()
    assert len(h.plan_calls) == 1
    assert result.status == "plan_pending_approval"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert not [f for f in result.friction_highlights if "comment_approval" in f]


@freeze_time(_NOW)
def test_a_changed_fingerprint_parks_again_with_no_newer_comment(
    harness: Callable[..., Harness],
) -> None:
    """Nothing but the approved fingerprint approves: no comment-recency rule."""
    h = harness(task_updates=_approval(_ORIGINALLY_APPROVED))
    _drafted(h)
    add_stations(add_turn(h.runner, LARGE_PLAN, tier="large"))
    result = h.run()
    assert _skipped() == []
    assert len(h.plan_calls) == 1
    assert result.status == "plan_pending_approval"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    mismatch = [f for f in result.friction_highlights if f.startswith(_MISMATCH)]
    assert mismatch == [
        f"{_MISMATCH}: approved={compute_plan_draft_fingerprint(_ORIGINALLY_APPROVED)} "
        f"current={compute_plan_draft_fingerprint(LARGE_PLAN)}"
    ]


@pytest.mark.parametrize(
    "comment",
    [
        "a later operator note",
        _plan_approved_marker(compute_plan_draft_fingerprint(LARGE_PLAN)),
    ],
    ids=["operator-comment", "unmarked-audit-comment"],
)
@freeze_time(_NOW)
def test_a_newer_comment_does_not_end_a_matching_row_approval(
    harness: Callable[..., Harness], comment: str
) -> None:
    h = harness(task_updates=_approval(LARGE_PLAN))
    _drafted(h, comments=(("c1", comment, _AFTER),))
    add_stations(h.runner)
    result = h.run()
    assert h.plan_calls == []
    assert result.status == "stage_complete"
    assert [e["reason"] for e in _skipped()] == [APPROVED_FINGERPRINT_MATCH]
