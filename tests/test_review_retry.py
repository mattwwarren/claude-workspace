"""RFC 0023 reviewer retry budget and conservative fallbacks."""

from __future__ import annotations

import json
from pathlib import Path

from cw.models.usage import SessionUsage, TokenTotals, UsageStage, UsageState
from cw.review_retry import REVIEW_FRAME_DELIVERY, measure_retry, retry_brief
from cw.usage_attribution import cost_units
from tests._review_history_helpers import session_for
from tests._shared.guard_fences import load_guard_script_module
from tests._ticket_view_helpers import make_task

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure_review_retry.py"


def test_account_once_including_subagents_and_partial_measurement() -> None:
    main = TokenTotals(input_tokens=42, cached_input_tokens=4, turns=2)
    child = TokenTotals(input_tokens=13, cache_write_input_tokens=3, turns=1)
    usage = SessionUsage(
        state=UsageState.RECORDED,
        by_model={"parent": main},
        by_stage={UsageStage.SESSION: main},
        subagents={"reviewer": child},
    )
    parent = session_for(make_task(), "parent-id", usage=usage)
    missing = session_for(make_task(), "missing-id")
    result = measure_retry(
        components={"history": None, "instructions": "é"},
        sessions=[parent, parent, missing],
        launches=1,
        valid=False,
    )
    assert result["observed"] == {
        "input": 55,
        "turns": 3,
        "output": 0,
        "cache_reads": 4,
        "cache_writes": 3,
    }
    assert result["known_bytes"] == 2
    assert result["estimated_claude_input_equivalents"] == cost_units(
        main
    ) + cost_units(child)
    assert result["usage_complete"] is False
    assert result["output_valid"] is False
    assert "parent-id" not in json.dumps(result)


def test_unchanged_reviewer_payload_and_exception_budget() -> None:
    pilot = load_guard_script_module(_SCRIPT, "measure_review_retry")
    full = pilot.compare(warm=False, compact=False)
    cold = pilot.compare(warm=False, compact=True)
    exception = pilot.compare(warm=False, compact=True, exception=True)
    warm = pilot.compare(warm=True, compact=True)
    assert cold["known_bytes"] < exception["known_bytes"] < full["known_bytes"]
    assert warm["prompt_bytes"]["resumed_history"] > 0
    assert warm["prompt_bytes"]["lookups"] == 0
    for result in (cold, warm, exception, full):
        assert result["output_valid"] is True
        assert result["observed"] is None
        assert result["estimated_claude_input_equivalents"] is None
        assert result["seeded_blockers_retained"] == 1
        assert result["role_launches"] == 1
        for key in (
            "reviewer_role",
            "reviewer_constraints_and_schema",
            "ticket_and_diff",
        ):
            assert result["prompt_bytes"][key] == full["prompt_bytes"][key]
    assert pilot._review("no diff")["findings"] == []


def test_brief_preserves_protocol_and_fallback() -> None:
    brief = retry_brief(
        role="Reviewer", head="a" * 40, basis="b" * 40, completed_roles=("Peer",)
    )
    assert f"git diff {'b' * 40}...{'a' * 40}" in brief
    assert "review.output-contract" in brief
    assert "review.round-workspace-bookkeeping" in brief
    assert "full stage instructions" in brief
    assert "independent confirmation" in brief
    assert "cw review workspace reconcile" in brief


def test_retry_brief_names_the_frame_delivery_shape() -> None:
    brief = retry_brief(
        role="Code Quality Reviewer",
        head="abc",
        basis="def",
        completed_roles=(),
    )

    assert REVIEW_FRAME_DELIVERY in brief
