"""The lane-neutral decision-park leaves (RFC 0024 P4 and P8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from cw.models.operator_resolution import OperatorResolution
from cw.plan_ledger import DecisionPark
from cw.plan_review import (
    ALT_OTHER,
    PlanSettlement,
    answered_decision_ids,
    decision_item_id,
    decision_items,
    decision_park_heading,
    parse_item_id,
    source_times,
)
from tests._shared.plan_ledger_builders import make_ledger_finding
from tests._shared.plan_park_builders import PARK_BODY, settlement_claim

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
