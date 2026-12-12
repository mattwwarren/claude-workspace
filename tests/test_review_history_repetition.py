"""Replay the RFC 0023 five moved and three unavailable bases."""

from __future__ import annotations

from collections import Counter

import pytest

from cw.models.engine_round import EngineRoundBasis
from cw.review_history import build_review_history
from cw.review_history.inputs import HistoryInputs
from cw.review_history_render import render_review_history
from tests._review_convergence_helpers import (
    ROSTER,
    fresh_ledger,
    record,
    round_finding,
)
from tests._ticket_view_helpers import make_task


def _full(base: str, reason: str) -> EngineRoundBasis:
    return EngineRoundBasis(mode="full", diff_base=base, full_reason=reason)


def test_replay_base_changed_preserves_legacy_basis() -> None:
    causes: Counter[str] = Counter()
    for i in range(8):
        ledger, _ = record(
            fresh_ledger(),
            round_finding(),
            sha="1" * 40,
            basis=_full("a" * 40, "first_round") if i < 5 else None,
        )
        ledger, _ = record(
            ledger,
            sha="2" * 40,
            basis=_full("b" * 40, "base_changed"),
        )
        before = ledger.model_dump_json()
        result = build_review_history(HistoryInputs(task=make_task(), ledger=ledger))
        assert result.rounds[0].read_cause == "initial_read"
        cause = result.rounds[1].read_cause
        assert cause
        assert result.rounds[1].read_mode == "full"
        assert result.summary.reads_by_cause
        counts = result.summary.reads_by_cause[cause]
        assert counts.full_reads == 1
        assert counts.repeated_roles == len(ROSTER)
        assert cause in render_review_history(result)
        assert ledger.model_dump_json() == before
        causes[cause] += 1
    assert causes == {"base_changed": 5, "missing_prior_basis": 3}


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("base_changed", "base_change_unverified"),
        ("backend_changed", "backend_changed"),
        ("private", "other"),
    ],
)
def test_read_reason_and_protocol_attempts(reason: str, expected: str) -> None:
    ledger, _ = record(
        fresh_ledger(), round_finding(), sha="old", basis=_full("a", "first_round")
    )
    ledger, _ = record(ledger, sha="new", basis=_full("a", reason))
    inputs = HistoryInputs(
        task=make_task(),
        ledger=ledger,
        sentinel={
            "friction_highlights": [
                "reviewer_reprompted: Code Reviewer (frame_missing)",
                "reviewer_failed: Code Reviewer (truncated_response)",
                "reviewer_reprompted: Code Reviewer (protocol_retry)",
            ]
        },
    )
    result = build_review_history(inputs)
    assert result.summary.reviewer_protocol_retries == 2
    assert "sentinel" in result.sources
    assert "reviewer_protocol_retries: 2" in render_review_history(result)
    assert result.rounds[-1].read_cause == expected
    assert len(result.rounds) == 2


def test_independent_confirmation_is_not_a_protocol_retry() -> None:
    ledger, _ = record(fresh_ledger(confirm="codex"), sha="head")
    ledger, _ = record(ledger, sha="head", kind="confirm")
    result = build_review_history(HistoryInputs(task=make_task(), ledger=ledger))
    assert result.rounds[-1].read_cause == "independent_confirmation"
    assert result.summary.reviewer_protocol_retries is None
