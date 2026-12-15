"""The ``LedgerVerdict`` contract and the blocking-findings renderer (P8)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from cw.codex_plan._revise import render_blocking_findings
from cw.codex_plan._stations import StationBlock
from cw.gh import BLOCKING_FINDINGS_HEADER
from cw.plan_review import (
    LEGAL_REASONS,
    BlockingSection,
    CloseReceipt,
    DecisionItem,
    Disposition,
    LedgerVerdict,
    NextAction,
    ReviseReceipt,
    VerdictReason,
    disposition_of,
    render_blocking_comment,
    render_blocking_sections,
    render_deadlock_comment,
    render_deadlock_sections,
)


def test_the_disposition_and_reason_vocabularies_are_closed() -> None:
    assert {d.value for d in Disposition} == {
        "proceed",
        "revise",
        "ambiguities_pending_resolution",
        "plan_review_deadlock",
        "plan_review_unconverged",
        "plan_unsound",
        "plan_unreviewable",
    }
    assert {r.value for r in VerdictReason} == {
        "clean",
        "advisory",
        "open_gaps",
        "open_decisions",
        "deadlock",
        "budget_spent",
        "soundness_must_fix",
        "invalid_statuses",
        "reviewer_not_ok",
        "reviewer_output_unparseable",
    }
    assert set(LEGAL_REASONS) == set(Disposition)


@pytest.mark.parametrize(
    ("action", "reason"),
    [(a, r) for a, reasons in LEGAL_REASONS.items() for r in sorted(reasons)],
)
def test_every_legal_pair_validates(action: Disposition, reason: VerdictReason) -> None:
    verdict = LedgerVerdict(action=action, reason=reason)
    assert verdict.decision_items == []
    assert verdict.decision_item_ids == []
    assert verdict.park_ordinal is None
    assert verdict.park_heading is None


@pytest.mark.parametrize(
    ("action", "reason"),
    [(a, r) for a in Disposition for r in VerdictReason if r not in LEGAL_REASONS[a]],
)
def test_an_illegal_pair_is_refused(action: Disposition, reason: VerdictReason) -> None:
    with pytest.raises(ValidationError):
        LedgerVerdict(action=action, reason=reason)


def test_park_fields_only_on_the_park() -> None:
    with pytest.raises(ValidationError):
        LedgerVerdict(action=Disposition.REVISE, reason="open_gaps", park_ordinal=1)
    parked = LedgerVerdict(
        action=Disposition.AMBIGUITIES_PENDING_RESOLUTION,
        reason="open_decisions",
        park_ordinal=1,
        park_heading="### Decision park 1",
        decision_item_ids=["A1"],
    )
    assert parked.park_ordinal == 1


def test_the_verdict_is_closed_frozen_and_ordered() -> None:
    with pytest.raises(ValidationError):
        LedgerVerdict.model_validate({"action": "proceed", "reason": "clean", "x": 1})
    verdict = LedgerVerdict(action=Disposition.PROCEED, reason="clean")
    field = "marker"
    with pytest.raises(ValidationError):
        setattr(verdict, field, "m")
    assert list(LedgerVerdict.model_fields) == [
        "action",
        "reason",
        "ids",
        "asked_ids",
        "friction",
        "decision_items",
        "decision_item_ids",
        "park_ordinal",
        "park_heading",
        "marker",
        "comment",
        "details",
        "open_findings",
        "round",
        "revisions_used",
    ]


def test_a_comment_never_starts_with_the_header() -> None:
    with pytest.raises(ValidationError):
        LedgerVerdict(
            action=Disposition.REVISE,
            reason="open_gaps",
            comment=f"{BLOCKING_FINDINGS_HEADER}\n\nbody",
        )


def test_the_receipts_and_items_have_their_shapes() -> None:
    assert list(DecisionItem.model_fields) == [
        "question",
        "plan_assumption",
        "alternatives",
        "why_it_matters",
        "ticket_evidence",
    ]
    assert list(ReviseReceipt.model_fields) == [
        "asked_ids",
        "disputed_ids",
        "friction",
        "revisions_used",
    ]
    assert list(CloseReceipt.model_fields) == ["completed"]


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (NextAction.PROCEED, Disposition.PROCEED),
        (NextAction.REVISE, Disposition.REVISE),
        (NextAction.DECISION_PARK, Disposition.AMBIGUITIES_PENDING_RESOLUTION),
        (NextAction.DEADLOCK, Disposition.PLAN_REVIEW_DEADLOCK),
        (NextAction.UNCONVERGED, Disposition.PLAN_REVIEW_UNCONVERGED),
    ],
)
def test_disposition_of_every_next_action(
    action: NextAction, expected: Disposition
) -> None:
    assert disposition_of(action) is expected


_SECTIONS = [
    BlockingSection("Plan Reviewer", ("- a", "- b"), "Plan Reviewer open decisions:"),
    BlockingSection("Plan Soundness Reviewer", ("- c",)),
]


def test_the_comment_is_the_header_then_the_sections() -> None:
    body = render_blocking_sections(_SECTIONS)
    assert not body.startswith(BLOCKING_FINDINGS_HEADER)
    assert render_blocking_comment(_SECTIONS) == f"{BLOCKING_FINDINGS_HEADER}\n\n{body}"
    blocks: list[Any] = [
        StationBlock(
            "x",
            "d",
            retry_eligible=False,
            role=s.role,
            must_fix=s.must_fix,
            decision_section=s.decision_section,
        )
        for s in _SECTIONS
    ]
    assert render_blocking_findings(blocks) == render_blocking_comment(_SECTIONS)
    assert body == (
        "### Plan Reviewer — MUST_FIX\n\n- a\n- b\n\n"
        "Plan Reviewer open decisions:\n\n"
        "### Plan Soundness Reviewer — MUST_FIX\n\n- c\n"
    )


def test_the_deadlock_comment_names_the_release_command() -> None:
    body = render_deadlock_sections("cw dev-queue resolve T -c C --file f", ["- e"], "")
    assert body == (
        "### Plan Reviewer — deadlock\n\n"
        "Release it with: cw dev-queue resolve T -c C --file f\n\n- e\n"
    )
    assert (
        render_deadlock_comment("cw dev-queue resolve T -c C --file f", ["- e"], "")
        == f"{BLOCKING_FINDINGS_HEADER}\n\n{body}"
    )
