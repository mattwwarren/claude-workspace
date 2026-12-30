"""The lane-neutral decision-park leaves (RFC 0024 P4 and P8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest
from pydantic import ValidationError

from cw.models.operator_resolution import OperatorResolution
from cw.plan_ledger import DecisionPark
from cw.plan_review import (
    ALT_OTHER,
    ParkBinding,
    PlanSettlement,
    answered_decision_ids,
    bind_advisory_resolutions,
    bind_park_resolutions,
    decision_item_id,
    decision_items,
    decision_park_heading,
    names_item,
    parse_item_id,
    source_times,
)
from tests._shared.plan_ledger_builders import make_ledger, make_ledger_finding
from tests._shared.plan_park_builders import PARK_BODY, settlement_claim

if TYPE_CHECKING:
    from cw.plan_ledger import LedgerFinding

_PARKED = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_AFTER = _PARKED + timedelta(hours=1)


_DECISION_PARK = DecisionPark(ordinal=1, parked_at=_PARKED, finding_ids=("PF-x-1",))
_SECOND_PARK = DecisionPark(ordinal=2, parked_at=_PARKED, finding_ids=("PF-x-1",))
_BODY_1 = f"{PARK_BODY}\n\n{decision_park_heading(1)}\n"
_BODY_2 = f"{PARK_BODY}\n\n{decision_park_heading(2)}\n"
_FRESH = {"row:1": _AFTER}


@pytest.mark.parametrize(
    ("claim", "times", "body", "park", "answered"),
    [
        ("A1", _FRESH, _BODY_1, _DECISION_PARK, {"PF-x-1"}),
        ("R2.A1", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("P1", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("A2", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("A1", {"row:1": _PARKED}, _BODY_1, _DECISION_PARK, set()),
        ("A1", {}, _BODY_1, _DECISION_PARK, set()),
        ("A1", _FRESH, PARK_BODY, _DECISION_PARK, set()),
        ("A1", _FRESH, None, _DECISION_PARK, set()),
        ("R2.A1", _FRESH, _BODY_2, _SECOND_PARK, {"PF-x-1"}),
        ("A1", _FRESH, _BODY_2, _SECOND_PARK, set()),
        ("R2.A1", _FRESH, _BODY_1, _SECOND_PARK, set()),
    ],
    ids=[
        "answered",
        "ordinal-mismatch",
        "premise-letter",
        "number-out-of-range",
        "source-at-park-time",
        "unknown-source",
        "not-the-decision-park",
        "no-park-body",
        "qualified-at-two",
        "bare-at-two",
        "heading-of-another-ordinal",
    ],
)
def test_answered_decision_ids(
    claim: str,
    times: dict[str, datetime],
    body: str | None,
    park: DecisionPark,
    answered: set[str],
) -> None:
    claims = [settlement_claim(claim, "ADOPTED", "row:1")]
    assert answered_decision_ids(park, claims, times, body) == answered


def test_parse_item_id() -> None:
    assert parse_item_id("A1") == (1, "A", 1)
    assert parse_item_id("R3.P12") == (3, "P", 12)
    assert parse_item_id("Q1") is None


def test_source_times_reads_rows_and_comment_times() -> None:
    naive = OperatorResolution(
        text="x",
        recorded_at=_PARKED.replace(tzinfo=None),
        actor="op",
        round=2,
    )
    comments: list[dict[str, object]] = [
        {"id": "c1", "createdAt": "2026-12-15T11:00:00Z"},
        {"id": "c2", "createdAt": "not a time"},
        {"id": "c3"},
    ]
    assert source_times([naive], comments) == {
        "row:2": _PARKED,
        "c1": _AFTER,
    }


def test_decision_items_never_carry_finding_ids() -> None:
    record = make_ledger_finding(
        "PF-abcdef12-7",
        kind="decision",
        summary="  ",
        suggested_fix="fix\nit",
        consequence="why",
        evidence="ev",
    )
    (item,) = decision_items([record])
    assert item == {
        "question": "(no summary)",
        "plan_assumption": "fix it",
        "alternatives": ["(a) fix it", ALT_OTHER],
        "why_it_matters": "why",
        "ticket_evidence": "ev",
    }
    assert "PF-" not in json.dumps(item)


@pytest.mark.parametrize(
    ("ordinal", "number", "expected"),
    [(1, 1, "A1"), (1, 12, "A12"), (2, 1, "R2.A1"), (7, 3, "R7.A3")],
)
def test_decision_item_id_round_trips(ordinal: int, number: int, expected: str) -> None:
    item_id = decision_item_id(ordinal, number)
    assert item_id == expected
    assert parse_item_id(item_id) == (ordinal, "A", number)


def test_plan_settlement_is_strict_frozen_and_closed() -> None:
    claim = settlement_claim("A1", "ADOPTED", "row:1")
    with pytest.raises(ValidationError):
        PlanSettlement.model_validate(
            {"item_id": "A1", "token": "x", "source": "row:1", "extra": 1}
        )
    with pytest.raises(ValidationError):
        PlanSettlement.model_validate({"item_id": 1, "token": "x", "source": "s"})
    field = "token"
    with pytest.raises(ValidationError):
        setattr(claim, field, "other")


# --- bind_park_resolutions: which items the resolution text answers (#4506) --------

_ONE = ("PF-x-1",)
_TWO = ("PF-x-1", "PF-x-2")
_LEDGER_IDS = ("PF-6d868d0a-3", "PF-6d868d0a-4")
_RULING: Final = (
    "# Resolution for #4506, plan round 1\n"
    "\n"
    "## A1: how far should one bound resolution reach when a decision park"
    " holds more than one item?\n"
    "\n"
    "Take alternative (b). The ticket's second acceptance bullet says a decision"
    " with no recorded answer still parks, and park-wide binding would let a"
    " resolution that answers one item attribute itself to every other item in"
    " the same park, so an unanswered decision would pass without ever being"
    " answered. That is the failure the ticket must not introduce."
)


def _park(
    ids: tuple[str, ...] = _TWO, ordinal: int = 1, session_id: str | None = "sess-1"
) -> DecisionPark:
    return DecisionPark(
        ordinal=ordinal, parked_at=_PARKED, finding_ids=ids, session_id=session_id
    )


def _expect(answered: set[str], conflicted: set[str]) -> ParkBinding:
    return ParkBinding(frozenset(answered), frozenset(conflicted))


def _resolution(
    text: str,
    *,
    session_id: str | None = "sess-1",
    at: datetime = _AFTER,
    round_: int = 1,
) -> OperatorResolution:
    return OperatorResolution(
        text=text,
        recorded_at=at,
        actor="op",
        round=round_,
        parked_session_id=session_id,
    )


@pytest.mark.parametrize(
    ("text", "answered", "conflicted"),
    [
        ("A1: (b)", {1}, set()),
        ("A1: (b)\nA2: ADOPTED", {1, 2}, set()),
        ("## A1: which store?\n\nTake alternative (b).", {1}, set()),
        ("## A1: which store?\nA1: (b)", {1}, set()),
        ("**A1.** (a)", {1}, set()),
        ("**A1**: (a)", {1}, set()),
        ("- A1) (a)", {1}, set()),
        ("1. A1: (b)", {1}, set()),
        ("  1) __A1__ (b)", {1}, set()),
        ("A1 (b)", {1}, set()),
        ("A1: (b)\nA1: (b), confirmed", {1}, set()),
        ("A1: Do not take (a); take (b).", {1}, set()),
        ("A1: (a)\nA1: (b)", {1}, set()),
        ("A1: (b)\nA2: (a)\nA1: (a)", {2}, {1}),
        ("A1: (b)\nA2: (a)\nA1: (b)", {1, 2}, set()),
        ("A1: Take  (b)\nA2: (a)\n**A1.** take (B)", {1, 2}, set()),
        ("A1: (b)\nA2: (a)\nA1:", {1, 2}, set()),
        ("I will answer A2 later.", set(), set()),
        ("A2: (b)\n> A1: which store?", {2}, set()),
        ('The question "A1: which store?" is open.', set(), set()),
        ('"A1: which store?"', set(), set()),
        ("A10: (b)", set(), set()),
        ("R2.A1: (b)", set(), set()),
        ("R1.A1: (b)", set(), set()),
        ("A1.5: x", set(), set()),
        ("A1-A3: x", set(), set()),
        ("a1: (b)", set(), set()),
        ("## 1. Config key name\nUse widget.key.", set(), set()),
        ("A1:", set(), set()),
        ("A1:\nA1:", set(), set()),
        ("A1: ?", set(), set()),
        ("A1: \u2014", set(), set()),
        ("A1:\nA2: (b)", {2}, set()),
        ("A5: (a)\nA1: (b)", {1}, set()),
        ("A1 and A2: (b)", {1}, set()),
        ("A1:\n\nTake (b).", {1}, set()),
        ("## A1: which?\n(a)\nA2: (a)\n## A1: which?\n(b)", {2}, {1}),
    ],
)
def test_bind_park_resolutions_grammar(
    text: str, answered: set[int], conflicted: set[int]
) -> None:
    binding = bind_park_resolutions(_park(), [_resolution(text)])
    assert binding.answered == {_TWO[n - 1] for n in answered}
    assert binding.conflicted == {_TWO[n - 1] for n in conflicted}


@pytest.mark.parametrize(
    ("park", "text", "answered"),
    [
        (_park(ordinal=2), "A1: (b)", set()),
        (_park(ordinal=2), "R2.A1: (b)", {"PF-x-1"}),
        (_park(ordinal=2), "## R2.A2: which?\n\n(a)", {"PF-x-2"}),
        (_park(_LEDGER_IDS), "PF-6d868d0a-3: (b)", {"PF-6d868d0a-3"}),
        (_park(_LEDGER_IDS), "PF-6d868d0a-30: (b)", set()),
        (_park(_ONE), "Use the row store.", {"PF-x-1"}),
        (_park(_ONE), "Take (a). No, take (b).", {"PF-x-1"}),
        (_park(_ONE), "A1:", set()),
        (_park(_ONE, ordinal=2), "A1: (b)", {"PF-x-1"}),
    ],
    ids=[
        "bare-id-on-park-two",
        "qualified-id",
        "qualified-heading",
        "ledger-id",
        "ledger-id-prefix",
        "one-item-unnamed",
        "one-item-prose-contradiction",
        "one-item-empty",
        "one-item-foreign-id",
    ],
)
def test_bind_park_resolutions_names_follow_the_park(
    park: DecisionPark, text: str, answered: set[str]
) -> None:
    binding = bind_park_resolutions(park, [_resolution(text)])
    assert binding == _expect(answered, set())


@pytest.mark.parametrize("ids", [_ONE, _TWO], ids=["one-item", "two-items"])
def test_the_operator_ruling_wording_binds(ids: tuple[str, ...]) -> None:
    binding = bind_park_resolutions(_park(ids), [_resolution(_RULING)])
    assert binding == _expect({"PF-x-1"}, set())


@pytest.mark.parametrize(
    ("park", "resolution"),
    [
        (_park(_ONE), _resolution("A1: (b)", session_id="sess-2")),
        (_park(_ONE), _resolution("A1: (b)", session_id=None)),
        (_park(_ONE, session_id=None), _resolution("A1: (b)")),
        (_park(_ONE, session_id=None), _resolution("A1: (b)", session_id=None)),
        (_park(_ONE), _resolution("A1: (b)", at=_PARKED)),
        (_park(_ONE), _resolution("A1: (b)", at=_PARKED - timedelta(hours=1))),
    ],
    ids=[
        "other-session",
        "resolution-without-session",
        "park-without-session",
        "neither-has-a-session",
        "at-park-time",
        "before-the-park",
    ],
)
def test_only_a_resolution_recorded_on_the_park_binds(
    park: DecisionPark, resolution: OperatorResolution
) -> None:
    assert bind_park_resolutions(park, [resolution]) == _expect(set(), set())


_CONFLICT = "A1: (a)\nA2: (a)\nA1: (b)"


@pytest.mark.parametrize(
    ("older", "newer", "answered", "conflicted"),
    [
        ("A1: (a)", "A1: (b)", {"PF-x-1"}, set()),
        (_CONFLICT, "A1: (b)", {"PF-x-1", "PF-x-2"}, set()),
        ("A1: (b)", _CONFLICT, {"PF-x-2"}, {"PF-x-1"}),
        (_CONFLICT, "Thanks.", {"PF-x-2"}, {"PF-x-1"}),
        ("A1: (b)", "A1:", {"PF-x-1"}, set()),
    ],
    ids=[
        "both-clean",
        "clean-after-conflict",
        "conflict-after-clean",
        "newer-names-nothing",
        "newer-is-empty",
    ],
)
def test_the_newest_resolution_naming_an_item_decides_it(
    older: str, newer: str, answered: set[str], conflicted: set[str]
) -> None:
    entries = [
        _resolution(newer, at=_AFTER + timedelta(hours=1), round_=2),
        _resolution(older),
    ]
    assert bind_park_resolutions(_park(), entries) == _expect(answered, conflicted)


def test_binding_does_not_show_the_operator_saw_the_question() -> None:
    """The stated limit: a parked-session resolution binds whatever it says."""
    unrelated = _resolution("Keep the changelog entry short.")
    assert bind_park_resolutions(_park(_ONE), [unrelated]).answered == {"PF-x-1"}


# --- bind_advisory_resolutions: decisions an advisory run raised (#4506) -----------


def _advisory_decision(**updates: object) -> LedgerFinding:
    data: dict[str, object] = {"kind": "decision", "advisory_raised_at": _PARKED}
    return make_ledger_finding("PF-x-4", **(data | updates))


def _bind_advisory(
    decision: LedgerFinding,
    *resolutions: OperatorResolution,
    park: DecisionPark | None = None,
) -> ParkBinding:
    ledger = make_ledger(decision, make_ledger_finding("PF-x-6"), decision_park=park)
    return bind_advisory_resolutions(ledger, [decision], resolutions)


@pytest.mark.parametrize(
    ("text", "answered", "conflicted"),
    [
        ("PF-x-4: (b)", {"PF-x-4"}, set()),
        ("## PF-x-4: which store?\n\nTake (b).", {"PF-x-4"}, set()),
        ("Use the row store.", set(), set()),
        ("A1: (b)", set(), set()),
        ("R2.A1: confirmed", set(), set()),
        ("I will answer PF-x-4 later.", set(), set()),
        ("> PF-x-4: (b)", set(), set()),
        ("PF-x-40: (b)", set(), set()),
        ("PF-x-4:", set(), set()),
        ("PF-x-4:\nA1: (b)", set(), set()),
        ("PF-x-4:\n- **R2.P1.** CONFIRMED", set(), set()),
        ("PF-x-4:\nPF-x-6: fix it", set(), set()),
        ("PF-x-4: (a)\nPF-x-6: fix it\nPF-x-4: (b)", set(), {"PF-x-4"}),
        ("PF-x-4: (a)\nA1: (a)\nPF-x-4: (b)", set(), {"PF-x-4"}),
        ("PF-x-9: (b)", set(), set()),
    ],
)
def test_bind_advisory_resolutions(
    text: str, answered: set[str], conflicted: set[str]
) -> None:
    # Another park's session: the id and the time are the whole match.
    entry = _resolution(text, session_id="sess-9")
    assert _bind_advisory(_advisory_decision(), entry) == _expect(answered, conflicted)


@pytest.mark.parametrize("at", [_PARKED, _PARKED - timedelta(hours=1)])
def test_an_answer_not_newer_than_the_advisory_finding_is_ignored(at: datetime) -> None:
    entry = _resolution("PF-x-4: (b)", at=at)
    assert _bind_advisory(_advisory_decision(), entry) == _expect(set(), set())


@pytest.mark.parametrize(
    ("updates", "park"),
    [
        ({"advisory_raised_at": None}, None),
        ({"reopen_evidence": "broken again", "status": "reopened"}, None),
        ({}, _park(("PF-x-4",), session_id=None)),
    ],
    ids=["undated", "reopened", "in-the-newest-park"],
)
def test_an_ineligible_advisory_finding_is_not_answered(
    updates: dict[str, object], park: DecisionPark | None
) -> None:
    decision = _advisory_decision(**updates)
    entry = _resolution("PF-x-4: (b)")
    assert _bind_advisory(decision, entry, park=park) == _expect(set(), set())


def test_a_park_not_holding_the_advisory_finding_does_not_hide_it() -> None:
    entry = _resolution("PF-x-4: (b)")
    bound = _bind_advisory(_advisory_decision(), entry, park=_park(("PF-x-6",)))
    assert bound == _expect({"PF-x-4"}, set())


def test_a_ledger_with_no_finding_reads_any_resolution_text() -> None:
    """The first review after a scan park: a resolution, but no finding yet."""
    entry = _resolution("A1: (b)\n\n: none")
    ledger = make_ledger(findings=())
    assert bind_advisory_resolutions(ledger, (), [entry]) == _expect(set(), set())


def test_a_newer_answer_decides_a_conflicted_advisory_finding() -> None:
    older = _resolution("PF-x-4: (a)\nPF-x-6: fix it\nPF-x-4: (b)")
    newer = _resolution("PF-x-4: (b)", at=_AFTER + timedelta(hours=1), round_=2)
    bound = _bind_advisory(_advisory_decision(), newer, older)
    assert bound == _expect({"PF-x-4"}, set())


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("R2.A1: use redis", True),
        ("  - **R2.A1**: use redis", True),
        ("### R2.A1\n\nuse redis", True),
        ("1. R2.A1 use redis", True),
        ("R2.A1", False),
        ("R2.A1:\nR2.A2: use disk", False),
        ("R2.A10: use redis", False),
        ("A1: use redis", False),
        ("see R2.A1: use redis", False),
        ("", False),
        # #4601: the resolutions marker is metadata, never an item's answer.
        ("R2.A1:\n<!-- auto-dev-preflight-resolutions -->", False),
        ("R2.A1: <!-- auto-dev-preflight-resolutions -->", False),
        ("R2.A1: use redis\n<!-- auto-dev-preflight-resolutions -->", True),
        ("R2.A1: use redis <!-- auto-dev-preflight-resolutions -->", True),
    ],
)
def test_names_item_needs_the_exact_id_and_an_answer(text: str, named: bool) -> None:
    assert names_item(text, "R2.A1") is named
