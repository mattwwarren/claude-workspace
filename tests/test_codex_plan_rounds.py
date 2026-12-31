"""Tests for cw.codex_plan._rounds: the PLAN review rounds loop (#4254).

Every test drives ``run_codex_plan_stage`` through the codex PLAN harness. A
station reply that names ledger ids reads them from the prompt it answers
(``reviewer_reply``), because the ids carry a random lineage prefix. The
``station_findings_doc`` findings are unanchored, so after the first binding
pass a restated MUST_FIX with no cause is outside the delta and does not
gate: persistence is modelled by a reply that keeps the original id open.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from cw.codex_plan._result import PLAN_MD_RELATIVE_PATH, write_plan_draft
from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_review import CODEX_MODEL_CAPACITY
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import LeadingBlock, compute_plan_draft_fingerprint
from cw.plan_ledger import FindingStatus
from cw.plan_review import PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX
from tests._shared.plan_round_harness import (
    LARGE,
    PLAN,
    REVISED,
)
from tests._shared.plan_round_harness import (
    MUST_FIX as _MUST_FIX,
)
from tests._shared.plan_round_harness import (
    PARKED_AT as _PARKED_AT,
)
from tests._shared.plan_round_harness import (
    REDISPATCHED_AT as _REDISPATCHED_AT,
)
from tests._shared.plan_round_harness import (
    RESOLVED_AT as _RESOLVED_AT,
)
from tests._shared.plan_round_harness import (
    assert_cw_posted_nothing as _assert_cw_posted_nothing,
)
from tests._shared.plan_round_harness import (
    conforming as _conforming,
)
from tests._shared.plan_round_harness import (
    decision as _decision,
)
from tests._shared.plan_round_harness import (
    elsewhere as _elsewhere,
)
from tests._shared.plan_round_harness import (
    errored as _errored,
)
from tests._shared.plan_round_harness import (
    gap as _gap,
)
from tests._shared.plan_round_harness import (
    ledger as _ledger,
)
from tests._shared.plan_round_harness import (
    must_fix as _must_fix,
)
from tests._shared.plan_round_harness import (
    must_fix_in_summary as _must_fix_in_summary,
)
from tests._shared.plan_round_harness import (
    open_reply as _open,
)
from tests._shared.plan_round_harness import (
    redispatch as _redispatch,
)
from tests._shared.plan_round_harness import (
    revision as _revision,
)
from tests._shared.plan_round_harness import (
    revision_calls as _revision_calls,
)
from tests._shared.plan_round_harness import (
    snapshot as _snapshot,
)
from tests._shared.plan_round_harness import (
    stations as _stations,
)
from tests._shared.plan_round_harness import (
    take as _take,
)
from tests._shared.review_builders import reviewer_reply
from tests._tool_fakes import (
    revise_turn_result,
    station_findings_doc,
    stdin_contains,
)
from tests.test_codex_plan_run import (
    TICKET,
    Harness,
    add_turn,
    harness,
    stage_events,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests._tool_fakes import CodexAnswer, CodexReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_CLIENT = "test"
_RESOLVE = f"cw dev-queue resolve {TICKET} -c {_CLIENT} --file <decisions.md>"
_FINDING_REF = re.compile(r"\[MUST_FIX\] (PF-\S+)")


def _disputing(
    plan_markdown: str, evidence: str
) -> Callable[[list[str], str | None], CodexAnswer]:
    """A revision reply that disputes every finding its prompt lists.

    The ids are random per lineage, so the reply reads them from the prompt.
    """

    def reply(_argv: list[str], stdin: str | None) -> CodexAnswer:
        disputes = [
            {"id": finding_id, "evidence": evidence}
            for finding_id in _FINDING_REF.findall(stdin or "")
        ]
        assert disputes, "the revision prompt listed no finding"
        return revise_turn_result(plan_markdown, disputes=disputes)

    return reply


def _revise_with(h: Harness, reply: CodexReply, *, times: int | None = 1) -> None:
    h.runner.add(stdin_contains(REVISION_HEADER), reply, times=times)


def _gap_line(record: Any) -> str:
    return (
        f"- {PLAN_REVIEWER} [{record.original_severity}] {record.id}"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
    )


def _shown_severity(record: Any) -> str:
    """The severity a decision line shows: the delta's downgrade, if any."""
    shown: str = (
        record.effective_severity if record.outside_delta else record.original_severity
    )
    return shown


def _decision_section(record: Any) -> str:
    return (
        f"{PLAN_REVIEWER} open decisions:\n"
        f"- {PLAN_REVIEWER} (decision) [{_shown_severity(record)}] {record.id}"
        f" {record.summary} — {record.consequence}\n"
        f"Record each choice with: {_RESOLVE}"
    )


def test_success_in_round_three(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), _open(), _open(), reviewer_reply()])
    for index in range(3):
        _revision(h, revise_turn_result(_take(index)), times=1)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_revision_calls(h)) == 3
    assert "Add widget take 2." in h.plan_md()
    ledger = _ledger()
    assert ledger.completed
    assert ledger.round == 4
    assert _gap(ledger).status is FindingStatus.RESOLVED
    _assert_cw_posted_nothing(h)


def test_unresolved_at_the_cap_parks_unconverged(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), _open(), _open(), _open()])
    for index in range(3):
        _revision(h, revise_turn_result(_take(index)), times=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_unconverged"
    assert len(_revision_calls(h)) == 3
    ledger = _ledger()
    assert result.blocker.details.startswith(
        "plan review unresolved after 3 revisions:\n- Plan Reviewer [MUST_FIX] PF-"
    )
    assert "open decisions" not in result.blocker.details
    assert _gap_line(_gap(ledger)) in result.blocker.details
    _assert_cw_posted_nothing(h)
    assert _errored()[-1]["error_kind"] == "plan_review_unconverged"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert not ledger.completed


def test_deadlock_before_the_cap_on_an_unchanged_section(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    # The decision appears in the same review that stamps the deadlock, so
    # the deadlock wins over the decision park and still lists it.
    late_decision = reviewer_reply(
        default_status="open", severity=_MUST_FIX, plan_fields={"kind": "decision"}
    )
    _stations(h, reviewer=[_must_fix_in_summary(), _open(), late_decision])
    # The second revision changes the file, but not the finding's section.
    _revision(h, revise_turn_result(REVISED), times=1)
    _revision(h, revise_turn_result(_elsewhere(REVISED)), times=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_deadlock"
    assert len(_revision_calls(h)) == 2
    assert f"blocking findings posted: {PLAN_REVIEWER}" in result.friction_highlights
    ledger = _ledger()
    gap = _gap(ledger)
    assert ledger.deadlocked_ids == (gap.id,)
    section = _decision_section(_decision(ledger))
    head = (
        f"{PLAN_REVIEWER} deadlock on {gap.id}. Release it with: {_RESOLVE}\n"
        f"{_gap_line(gap)}\n  Reviewer evidence: "
    )
    assert result.blocker.details.startswith(head)
    assert "  Planner dispute: none\n  Rule: section unchanged across" in (
        result.blocker.details
    )
    assert result.blocker.details.endswith(f"\n{section}")
    _assert_cw_posted_nothing(h)
    assert _errored()[-1]["error_kind"] == "plan_review_deadlock"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


def test_a_dispute_held_twice_parks_with_both_sides(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), _open(), _open()])
    _revise_with(h, _disputing(_take(1), "round one evidence"))
    _revise_with(h, _disputing(_take(2), "round two evidence"))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_deadlock"
    assert len(_revision_calls(h)) == 2
    gap = _gap(_ledger())
    assert gap.dispute_count == 2
    assert gap.dispute_evidence == ("round one evidence", "round two evidence")
    # cw posts no comment, so the blocker is where both sides are read.
    details = result.blocker.details
    assert f"  Reviewer evidence: {gap.evidence}" in details
    assert "  Planner dispute: round one evidence" in details
    assert "  Planner dispute: round two evidence" in details
    assert "  Rule: dispute held 2 times" in details
    _assert_cw_posted_nothing(h)


@freeze_time(_PARKED_AT)
def test_the_same_dispute_across_dispatches_deadlocks(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), _open(), _open(), _open()])
    _revise_with(h, _disputing(_take(1), "round one evidence"))
    _revise_with(h, revise_turn_result("", returncode=1))
    with patch("cw.codex_plan._text_turn._is_model_capacity_error", return_value=True):
        first = h.run()
    assert first.blocker is not None
    assert first.blocker.reason == CODEX_MODEL_CAPACITY
    before = _ledger()
    assert not before.completed
    assert _gap(before).dispute_count == 1
    _redispatch(h)
    _revise_with(h, _disputing(_take(2), "round two evidence"))
    second = h.run()
    assert second.blocker is not None
    assert second.blocker.reason == "plan_review_deadlock"
    after = _ledger()
    assert after.lineage_id == before.lineage_id
    assert not after.completed
    gap = _gap(after)
    assert gap.dispute_count == 2
    assert gap.dispute_evidence == ("round one evidence", "round two evidence")
    _assert_cw_posted_nothing(h)


def test_a_row_resolution_releases_the_deadlock_and_reaches_the_reviewer(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, times=1)
    _stations(h, reviewer=[_must_fix(), _open(), _open()])
    _revise_with(h, _disputing(_take(1), "round one evidence"))
    _revise_with(h, _disputing(_take(2), "round two evidence"))
    with freeze_time(_PARKED_AT):
        first = h.run()
    assert first.blocker is not None
    assert first.blocker.reason == "plan_review_deadlock"
    parked = _ledger()
    assert parked.deadlocked_ids == (_gap(parked).id,)
    assert _gap(parked).dispute_count == 2
    assert parked.deadlock_parked_at is not None
    resolution = OperatorResolution(
        text="use redis", recorded_at=_RESOLVED_AT, actor="op", round=1
    )
    _redispatch(h, operator_resolutions=[resolution])
    resolved = _conforming(_take(3))
    _revise_with(h, revise_turn_result(resolved))
    add_turn(h.runner, resolved, times=1)
    _stations(h, reviewer=[_open(), reviewer_reply()])
    _revise_with(h, revise_turn_result(_conforming(_take(4))))
    with freeze_time(_REDISPATCHED_AT):
        second = h.run()
    assert second.status == "stage_complete"
    released = _ledger()
    assert released.deadlocked_ids == ()
    assert released.deadlock_parked_at is None
    gap = _gap(released)
    assert gap.status is FindingStatus.RESOLVED
    assert gap.dispute_count == 0
    reviewer_prompts = [
        str(call["stdin"])
        for call in h.runner.calls
        if f"You are the {PLAN_REVIEWER}" in str(call["stdin"])
    ]
    assert "## Operator Resolutions\n\n- Round 1: use redis" in reviewer_prompts[-1]
    assert "## Operator Resolutions" not in reviewer_prompts[0]


def test_a_missing_status_blocks_like_a_rejected_finding(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), station_findings_doc(PLAN_REVIEWER)])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert result.blocker.retry_eligible is False
    assert result.blocker.details.startswith(
        f"{PLAN_REVIEWER} returned invalid statuses: "
    )
    assert len(_revision_calls(h)) == 1
    assert h.entries() == []
    assert h.draft_path().exists()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    ledger = _ledger()
    assert not ledger.completed
    assert _gap(ledger).status is FindingStatus.OPEN


def test_a_new_finding_on_unchanged_text_without_cause_completes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply(severity=_MUST_FIX)])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_revision_calls(h)) == 1
    ledger = _ledger()
    old, new = ledger.findings
    assert old.status is FindingStatus.RESOLVED
    assert new.original_severity == _MUST_FIX
    assert new.outside_delta
    assert new.effective_severity == "SHOULD_FIX"
    token = (
        f"{PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} {new.id}"
        " reason=outside_changed_sections MUST_FIX->SHOULD_FIX"
    )
    assert token in result.friction_highlights


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "resolutions"])
def test_a_dispute_only_revision_advances_the_round(
    harness: Callable[..., Harness], bound: bool
) -> None:
    """#4601: every asked finding disputed, so the draft may stay as it was."""
    row = OperatorResolution(
        text="use redis",
        recorded_at=datetime(2026, 11, 9, tzinfo=UTC),
        actor="o",
        round=1,
    )
    h = harness(task_updates={"operator_resolutions": [row] if bound else []})
    # A revision under resolutions needs the conformance section already there.
    draft = _conforming(PLAN) if bound else PLAN
    add_turn(h.runner, draft)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revise_with(h, _disputing(draft, "the plan already says so"))
    result = h.run()
    (revision,) = _revision_calls(h)
    assert ("- Round 1: use redis" in str(revision["stdin"])) is bound
    assert result.status == "stage_complete"
    assert "Add the widget." in h.plan_md()
    reviewer_calls = [
        c for c in h.runner.calls if f"You are the {PLAN_REVIEWER}" in str(c["stdin"])
    ]
    assert len(reviewer_calls) == 2
    ledger = _ledger()
    gap = _gap(ledger)
    assert ledger.round == 2
    assert gap.status is FindingStatus.RESOLVED
    assert gap.dispute_evidence == ("the plan already says so",)
    assert gap.dispute_count == 0


def test_a_failed_revision_record_is_codex_error(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED))
    with patch(
        "cw.codex_plan._rounds.record_revision_disputes",
        side_effect=OSError("disk full"),
    ):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    assert result.blocker.details == "plan ledger not recorded: OSError"
    assert len(_revision_calls(h)) == 1
    assert h.draft_path().exists()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


def test_no_revision_runs_when_the_reviewed_draft_cannot_be_written(
    harness: Callable[..., Harness],
) -> None:
    """The turn edits the draft in place, so there is nothing to hand it."""
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    with patch("cw.codex_plan._rounds._write_draft_best_effort", return_value=None):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"
    assert "so no revision ran" in result.blocker.details
    assert _revision_calls(h) == []


def test_a_revised_draft_cw_cannot_adopt_is_artifact_missing(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED))
    with patch(
        "cw.codex_plan._text_turn.adopt_draft", side_effect=OSError("disk full")
    ):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"
    assert "the revision turn left" in result.blocker.details
    assert len(_revision_calls(h)) == 1
    # The turn's edit is not kept: the reviewed draft is back.
    draft = h.draft_path().read_text(encoding="utf-8")
    assert PLAN.strip() in draft
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


def test_a_soundness_must_fix_after_a_revision_blocks_at_once(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(
        h,
        reviewer=[_must_fix(), reviewer_reply()],
        soundness=_must_fix(PLAN_SOUNDNESS_REVIEWER),
    )
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unsound"
    assert len(_revision_calls(h)) == 1
    assert PLAN_SOUNDNESS_REVIEWER in result.blocker.details
    _assert_cw_posted_nothing(h)
    assert not _ledger().completed


def test_the_resolutions_revision_is_not_charged_to_the_budget(
    harness: Callable[..., Harness],
) -> None:
    row = OperatorResolution(
        text="use redis",
        recorded_at=datetime(2026, 11, 9, tzinfo=UTC),
        actor="op",
        round=1,
    )
    h = harness(task_updates={"operator_resolutions": [row]})
    write_plan_draft(h.worktree, PLAN, book=LeadingBlock(applied="none"))
    _snapshot(h)
    _revise_with(h, revise_turn_result(_conforming(PLAN)))
    add_turn(h.runner, _conforming(PLAN))
    _stations(h, reviewer=[_must_fix(), _open(), _open(), _open()])
    for index in range(3):
        _revise_with(h, revise_turn_result(_conforming(_take(index))))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_unconverged"
    calls = _revision_calls(h)
    assert len(calls) == 4
    marker = "## Review findings to address (MUST_FIX)"
    assert [marker in str(call["stdin"]) for call in calls] == [
        False,
        True,
        True,
        True,
    ]
    assert len(h.plan_calls) == 1


def test_an_approved_draft_fast_path_runs_a_binding_round(
    harness: Callable[..., Harness],
) -> None:
    approved = {
        "plan_approved_at": datetime(2026, 11, 10, tzinfo=UTC),
        "plan_approved_fingerprint": compute_plan_draft_fingerprint(LARGE),
    }
    h = harness(task_updates=approved)
    write_plan_draft(h.worktree, LARGE, book=LeadingBlock(scan_round=1, applied="none"))
    _snapshot(h)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revise_with(h, _disputing(LARGE, "the approved plan already says so"))
    result = h.run()
    assert h.plan_calls == []
    assert result.status == "stage_complete"
    assert len(_revision_calls(h)) == 1
    skipped = [
        p
        for _, p, _ in stage_events()
        if p.get("stage", "") == "s1_ambiguity_scan_skipped"
    ]
    assert len(skipped) == 1
    ledger = _ledger()
    assert ledger.round == 2
    assert ledger.completed
    assert _gap(ledger).status is FindingStatus.RESOLVED


@freeze_time(_PARKED_AT)
def test_a_redispatch_that_resolves_a_deadlocked_finding_completes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix_in_summary(), _open(), _open()])
    # The second revision changes the file, but not the finding's section.
    _revision(h, revise_turn_result(REVISED), times=1)
    _revision(h, revise_turn_result(_elsewhere(REVISED)), times=1)
    first = h.run()
    assert first.blocker is not None
    assert first.blocker.reason == "plan_review_deadlock"
    parked = _ledger()
    assert parked.deadlocked_ids == (_gap(parked).id,)
    assert parked.deadlock_parked_at is not None
    _redispatch(h)
    _stations(h, reviewer=[reviewer_reply()])
    second = h.run()
    assert second.status == "stage_complete"
    done = _ledger()
    assert done.deadlocked_ids == ()
    assert done.deadlock_parked_at is None
    assert done.completed
    assert done.lineage_id == parked.lineage_id
    assert _gap(done).status is FindingStatus.RESOLVED
