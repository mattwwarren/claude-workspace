"""Tests for cw.codex_plan._rounds: the PLAN review rounds loop (#4254).

Every test drives ``run_codex_plan_stage`` through the codex PLAN harness. A
station reply that names ledger ids reads them from the prompt it answers
(``reviewer_reply``), because the ids carry a random lineage prefix. The
``station_findings_doc`` findings are unanchored, so after the first binding
pass a restated MUST_FIX with no cause is outside the delta and does not
gate: persistence is modelled by a reply that keeps the original id open.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from cw.codex_plan._result import (
    PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX,
    PLAN_MD_RELATIVE_PATH,
    write_plan_draft,
)
from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_review import CODEX_MODEL_CAPACITY
from cw.codex_runner import CodexRunResult
from cw.dev_queue import load_dev_queue
from cw.models import Stage
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import LeadingBlock, compute_plan_draft_fingerprint
from cw.plan_ledger import FindingKind, FindingStatus, PlanLedger
from tests._codex_review_helpers import seed_codex_stage_run
from tests._shared.review_builders import reviewer_reply
from tests._shared.ticket_context import issue_envelope_json
from tests._tool_fakes import (
    revise_turn_result,
    station_findings_doc,
    stdin_contains,
)
from tests.test_codex_plan_revise import (
    LARGE,
    PLAN,
    REVISED,
    _errored,
    _ledger,
    _must_fix,
    _revision,
    _revision_calls,
    _stations,
)
from tests.test_codex_plan_run import (
    SID,
    TICKET,
    Harness,
    add_turn,
    harness,
    stage_events,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests._tool_fakes import CodexReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_MUST_FIX = "MUST_FIX"
_CLIENT = "test"
_RESOLVE = f"cw dev-queue resolve {TICKET} -c {_CLIENT} --file <decisions.md>"
_VIEW = ("issue", "view", TICKET, "--json", "title,body,url,comments")
_FINDING_REF = re.compile(r"\[MUST_FIX\] (PF-\S+)")
_CONFORMANCE = "## Pre-flight Resolution Conformance\n\n- R1 [SATISFIED]\n\n"
_PARKED_AT = "2026-12-15 10:00:00"
_REDISPATCHED_AT = "2026-12-15 12:00:00"
_RESOLVED_AT = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)


def _take(index: int) -> str:
    """A plan whose text differs for every *index* (a different section hash)."""
    return PLAN.replace("Add the widget.", f"Add widget take {index}.")


def _conforming(text: str) -> str:
    """*text* with the conformance section a resolutions-bound revision needs."""
    return text.replace("## Ambiguities", f"{_CONFORMANCE}## Ambiguities")


def _open() -> CodexReply:
    return reviewer_reply(default_status="open")


def _document(result: CodexRunResult) -> dict[str, Any]:
    assert result.output_file_content is not None
    document: dict[str, Any] = json.loads(result.output_file_content)
    return document


def _gap_and_decision() -> CodexRunResult:
    """One review holding a MUST_FIX gap and an open MUST_FIX decision."""
    document = _document(_must_fix())
    decision = _document(
        station_findings_doc(
            PLAN_REVIEWER, severity=_MUST_FIX, plan_fields={"kind": "decision"}
        )
    )
    decision["findings"][0]["summary"] = "Which store holds the widget?"
    document["findings"].extend(decision["findings"])
    return CodexRunResult(
        returncode=0, stdout="", stderr="", output_file_content=json.dumps(document)
    )


def _disputing(
    plan_markdown: str, evidence: str
) -> Callable[[list[str], str | None], CodexRunResult]:
    """A revision reply that disputes every finding its prompt lists.

    The ids are random per lineage, so the reply reads them from the prompt.
    """

    def reply(_argv: list[str], stdin: str | None) -> CodexRunResult:
        disputes = [
            {"id": finding_id, "evidence": evidence}
            for finding_id in _FINDING_REF.findall(stdin or "")
        ]
        assert disputes, "the revision prompt listed no finding"
        return CodexRunResult(
            returncode=0,
            stdout="",
            stderr="",
            output_file_content=json.dumps(
                {"plan_markdown": plan_markdown, "disputes": disputes}
            ),
        )

    return reply


def _revise_with(h: Harness, reply: CodexReply, *, times: int | None = 1) -> None:
    h.runner.add(stdin_contains(REVISION_HEADER), reply, times=times)


def _gap(ledger: PlanLedger) -> Any:
    (gap,) = [f for f in ledger.findings if f.kind is FindingKind.GAP]
    return gap


def _decision(ledger: PlanLedger) -> Any:
    (decision,) = [f for f in ledger.findings if f.kind is FindingKind.DECISION]
    return decision


def _gap_line(record: Any) -> str:
    return (
        f"- {PLAN_REVIEWER} [{record.original_severity}] {record.id}"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
    )


def _decision_section(record: Any) -> str:
    return (
        f"{PLAN_REVIEWER} open decisions:\n"
        f"- {PLAN_REVIEWER} (decision) [{record.original_severity}] {record.id}"
        f" {record.summary} — {record.consequence}\n"
        f"Record each choice with: {_RESOLVE}"
    )


def _comment(h: Harness) -> str:
    (entry,) = h.entries()
    return "".join(entry.parts)


def _row() -> Any:
    (task,) = load_dev_queue().tasks
    return task


def _snapshot(h: Harness) -> None:
    """The GitHub snapshot read a resumed round makes (no comments)."""
    h.gh.reply(*_VIEW, stdout=issue_envelope_json())


def _redispatch(h: Harness, **updates: object) -> None:
    """A second dispatch of the same row: its ledger digest and resolutions kept.

    The first dispatch's draft stays in the worktree, so the second one is a
    resumed round. *updates* override row fields.
    """
    row = _row()
    seed_codex_stage_run(
        worktree=h.worktree,
        stage=Stage.PLAN,
        ticket_id=TICKET,
        session_id=SID,
        task_updates={
            "plan_ledger_digest": row.plan_ledger_digest,
            "operator_resolutions": row.operator_resolutions,
            **updates,
        },
    )
    _snapshot(h)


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
    (entry,) = h.entries()
    assert entry.entry.marker.startswith("plan-")


def test_unresolved_at_the_cap_parks_unconverged(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_gap_and_decision(), _open(), _open(), _open()])
    for index in range(3):
        _revision(h, revise_turn_result(_take(index)), times=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_unconverged"
    assert len(_revision_calls(h)) == 3
    ledger = _ledger()
    section = _decision_section(_decision(ledger))
    assert result.blocker.details.startswith(
        "plan review unresolved after 3 revisions:\n- Plan Reviewer [MUST_FIX] PF-"
    )
    assert result.blocker.details.endswith(f"\n{section}")
    text = _comment(h)
    assert text.startswith("## Blocking Review Findings\n\n")
    assert f"### {PLAN_REVIEWER} — MUST_FIX\n\n{_gap_line(_gap(ledger))}" in text
    assert text.endswith(f"\n\n{section}\n")
    assert _errored()[-1]["error_kind"] == "plan_review_unconverged"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert not ledger.completed


def test_deadlock_before_the_cap_on_an_unchanged_section(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_gap_and_decision(), _open(), _open()])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_deadlock"
    assert len(_revision_calls(h)) == 2
    assert f"blocking findings posted: {PLAN_REVIEWER}" in result.friction_highlights
    ledger = _ledger()
    gap = _gap(ledger)
    assert ledger.deadlocked_ids == (gap.id,)
    section = _decision_section(_decision(ledger))
    assert result.blocker.details == (
        f"{PLAN_REVIEWER} deadlock on {gap.id}. Release it with: {_RESOLVE}\n"
        f"{_gap_line(gap)}\n{section}"
    )
    assert _comment(h) == (
        "## Blocking Review Findings\n\n"
        f"### {PLAN_REVIEWER} — deadlock\n\n"
        f"Release it with: {_RESOLVE}\n\n"
        f"{_gap_line(gap)}\n"
        f"  Reviewer evidence: {gap.evidence}\n"
        "  Planner dispute: none\n"
        "  Rule: section unchanged across 2 post-revision reviews\n\n"
        f"{section}\n"
    )
    (entry,) = h.entries()
    assert entry.entry.marker.startswith("blocking-")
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
    text = _comment(h)
    assert "  Planner dispute: round one evidence\n" in text
    assert "  Planner dispute: round two evidence\n" in text
    assert "  Rule: dispute held 2 times\n" in text
    assert "section unchanged" not in text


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
    assert "  Rule: dispute held 2 times\n" in "".join(h.entries()[-1].parts)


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


def test_an_open_decision_blocks_with_no_revision(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(
        h,
        reviewer=[
            station_findings_doc(
                PLAN_REVIEWER, severity=_MUST_FIX, plan_fields={"kind": "decision"}
            )
        ],
    )
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert result.blocker.retry_eligible is False
    assert _revision_calls(h) == []
    ledger = _ledger()
    assert result.blocker.details == _decision_section(_decision(ledger))
    assert h.entries() == []
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert not ledger.completed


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


def test_a_dispute_only_revision_advances_the_round(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revise_with(h, _disputing(PLAN, "the plan already says so"))
    result = h.run()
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
    text = _comment(h)
    assert f"### {PLAN_SOUNDNESS_REVIEWER} — MUST_FIX" in text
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
    _revise_with(h, revise_turn_result(LARGE))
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
    _stations(h, reviewer=[_must_fix(), _open(), _open()])
    _revision(h, revise_turn_result(REVISED))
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
