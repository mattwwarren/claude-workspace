"""Tests for the pure pipeline-stage cost fold :mod:`cw.usage_attribution` (#4103)."""

from __future__ import annotations

import pytest

from cw.models import Session, Stage
from cw.models.usage import SessionUsage, UsageStage, UsageState
from cw.usage_attribution import (
    TOTAL_STAGE,
    UNKNOWN_STAGE,
    Attribution,
    StageCostRow,
    build_attribution,
    carry_units,
    cost_units,
    is_claude_record,
)
from tests._shared.session_seeding import _make_claude_usage, _make_usage, _sess, _tot


def _claude(
    inp: int = 100,
    out: int = 10,
    *,
    turns: int = 1,
    start: int | None = None,
    subagents: int = 0,
    transcripts: int = 0,
    state: UsageState = UsageState.RECORDED,
) -> SessionUsage:
    """Claude record: *inp* uncached input, *out* output, optional subagents."""
    return _make_claude_usage(
        _tot(inp, out, turns=turns),
        state=state,
        start_context_tokens=start,
        subagents={"m": _tot(subagents, 0)} if subagents else None,
        subagent_transcripts=transcripts,
    )


def _codex(inp: int = 100, out: int = 10) -> SessionUsage:
    return _make_usage(
        by_model={"gpt-5": _tot(inp, out)}, by_stage={UsageStage.IMPL: _tot(inp, out)}
    )


def _unavailable(*, subagents: int = 0) -> SessionUsage:
    return _make_usage(
        state=UsageState.UNAVAILABLE,
        subagents={"m": _tot(subagents, 0)} if subagents else None,
        subagent_transcripts=1 if subagents else 0,
    )


def _row(attribution: Attribution, stage: str) -> StageCostRow:
    (row,) = [r for r in attribution.stages if r.stage == stage]
    return row


def _review(sid: str, usage: SessionUsage | None, **overrides: object) -> Session:
    return _sess(sid, usage, stage=Stage.REVIEW, **overrides)


class TestUnits:
    def test_cost_units_weights_each_token_kind(self) -> None:
        totals = _tot(1000, 10, cached=600, write=300)
        # uncached 100*1 + write 300*2 + cached 600*0.1 + output 10*5
        assert cost_units(totals) == pytest.approx(810)

    def test_carry_units(self) -> None:
        assert carry_units(1000, 1) == pytest.approx(2000)
        assert carry_units(1000, 11) == pytest.approx(3000)


class TestPartition:
    def test_sessions_partition_by_record_kind(self) -> None:
        sessions = [
            _review("c", _claude()),
            _review("x", _codex()),
            _review("n", None),
            _review("u", _unavailable()),
        ]
        assert [is_claude_record(s.usage) for s in sessions] == [
            True,
            False,
            False,
            False,
        ]
        row = _row(build_attribution(sessions), "review")
        assert (
            row.sessions,
            row.costed_sessions,
            row.unweighted_sessions,
            row.no_usage_sessions,
        ) == (4, 1, 1, 2)
        assert row.cost_units == pytest.approx(150)

    def test_unavailable_record_with_subagents_adds_no_units(self) -> None:
        sessions = [_review("c", _claude()), _review("u", _unavailable(subagents=999))]
        row = _row(build_attribution(sessions), "review")
        assert row.no_usage_sessions == 1
        assert row.subagent_cost_units == 0
        assert row.subagent_transcripts == 0
        assert row.cost_units == pytest.approx(150)

    def test_partial_claude_record_is_costed(self) -> None:
        sessions = [_review("p", _claude(state=UsageState.PARTIAL))]
        row = _row(build_attribution(sessions), "review")
        assert row.costed_sessions == 1
        assert row.cost_units == pytest.approx(150)


class TestStageRows:
    def test_rows_follow_stage_enum_order_then_unknown(self) -> None:
        sessions = [
            _sess("u", _claude()),
            _sess("f", _claude(), stage=Stage.FINALIZE),
            _sess("p", _claude(), stage=Stage.PLAN),
            _sess("r", _claude(), stage=Stage.REVIEW),
        ]
        stages = [r.stage for r in build_attribution(sessions).stages]
        assert stages == ["plan", "review", "finalize", UNKNOWN_STAGE]

    def test_unavailable_only_stage_has_null_unit_sums(self) -> None:
        sessions = [
            _review("u", _unavailable(subagents=5)),
            _review("n", None),
            _sess("p", _claude(), stage=Stage.PLAN),
        ]
        row = _row(build_attribution(sessions), "review")
        assert row.cost_units is None
        assert row.main_cost_units is None
        assert row.subagent_cost_units is None
        assert row.carry_cost_units is None
        for ratio in (
            row.cost_share,
            row.carry_share,
            row.subagent_share,
            row.subagents_per_session,
        ):
            assert ratio is None
        assert row.sessions_per_ticket == pytest.approx(1.0)
        counts = (
            row.sessions,
            row.costed_sessions,
            row.unweighted_sessions,
            row.no_usage_sessions,
            row.carry_sessions,
            row.subagent_transcripts,
        )
        assert counts == (2, 0, 0, 2, 0, 0)
        assert all(type(n) is int for n in counts)

    def test_costed_session_without_subagents_has_zero_subagent_units(self) -> None:
        row = _row(build_attribution([_review("c", _claude())]), "review")
        assert row.subagent_cost_units == 0
        assert row.subagent_share == 0
        assert row.subagents_per_session == 0


class TestCarry:
    def test_carry_covers_only_sessions_with_a_start_context(self) -> None:
        sessions = [
            _review("a", _claude(inp=1000, out=0, turns=11, start=100)),
            _review("b", _claude(inp=5000, out=0)),
        ]
        row = _row(build_attribution(sessions), "review")
        assert row.carry_sessions == 1
        # 100 * (2 + 0.1 * 10) = 300, over session a's main units only (1000).
        assert row.carry_cost_units == pytest.approx(300)
        assert row.carry_share == pytest.approx(0.3)

        none_have_it = _row(build_attribution([sessions[1]]), "review")
        assert none_have_it.carry_sessions == 0
        assert none_have_it.carry_cost_units is None
        assert none_have_it.carry_share is None

    def test_carry_share_above_one_is_not_clamped(self) -> None:
        row = _row(
            build_attribution([_review("a", _claude(inp=100, out=0, start=1000))]),
            "review",
        )
        assert row.carry_share == pytest.approx(20.0)


class TestShares:
    def test_subagent_share_cost_share_and_subagents_per_session(self) -> None:
        sessions = [
            _review("a", _claude(inp=100, out=0, subagents=100, transcripts=3)),
            _review("b", _claude(inp=200, out=0, transcripts=1)),
            _sess("p", _claude(inp=600, out=0), stage=Stage.PLAN),
        ]
        attribution = build_attribution(sessions)
        review = _row(attribution, "review")
        plan = _row(attribution, "plan")
        assert review.main_cost_units == pytest.approx(300)
        assert review.subagent_cost_units == pytest.approx(100)
        assert review.cost_units == pytest.approx(400)
        assert review.subagent_share == pytest.approx(0.25)
        assert review.subagent_transcripts == 4
        assert review.subagents_per_session == pytest.approx(2.0)
        assert review.cost_share == pytest.approx(0.4)
        assert plan.cost_share == pytest.approx(0.6)
        assert sum(r.cost_share or 0 for r in attribution.stages) == pytest.approx(1)
        assert attribution.total.cost_units == pytest.approx(1000)


class TestTickets:
    def test_tickets_counts_distinct_client_ticket_pairs(self) -> None:
        sessions = [
            _review("a", _claude(), client="c1", name="c1/auto-dev/T-1"),
            _review("b", _claude(), client="c2", name="c2/auto-dev/T-1"),
            _review("c", _claude(), client="c1", name="c1/auto-dev/T-1"),
        ]
        row = _row(build_attribution(sessions), "review")
        assert row.tickets == 2
        assert row.ticket_sessions == 3
        assert row.sessions_per_ticket == pytest.approx(1.5)

    def test_ticket_sessions_skips_unticketed_and_keeps_unavailable(self) -> None:
        sessions = [
            _review("a", _claude(), name="client-a/auto-dev/T-1"),
            _review("b", _unavailable(), name="client-a/auto-dev/T-1"),
            _review("c", _claude(), name="client-a/fix-T-1"),
        ]
        row = _row(build_attribution(sessions), "review")
        assert row.tickets == 1
        assert row.ticket_sessions == 2

    def test_no_ticketed_session_gives_null_sessions_per_ticket(self) -> None:
        row = _row(
            build_attribution([_review("c", _claude(), name="client-a/fix-T-1")]),
            "review",
        )
        assert (row.tickets, row.ticket_sessions) == (0, 0)
        assert row.sessions_per_ticket is None


class TestTotal:
    def test_total_row_stage_is_all(self) -> None:
        total = build_attribution([_review("a", _claude())]).total
        assert total.stage == TOTAL_STAGE == "all"
        assert total.cost_share == pytest.approx(1.0)

    def test_total_tickets_are_distinct_across_stages(self) -> None:
        sessions = [
            _sess("p", _claude(), stage=Stage.PLAN, name="client-a/auto-dev/T-1"),
            _review("r", _claude(), name="client-a/auto-dev/T-1"),
            _review("s", _claude(), name="client-a/auto-dev/T-2"),
        ]
        attribution = build_attribution(sessions)
        assert sum(r.tickets for r in attribution.stages) == 3
        assert attribution.total.tickets == 2

    def test_total_sessions_per_ticket_uses_distinct_count(self) -> None:
        sessions = [
            _sess("p", _claude(), stage=Stage.PLAN, name="client-a/auto-dev/T-1"),
            _review("r", _claude(), name="client-a/auto-dev/T-1"),
            _review("s", _claude(), name="client-a/auto-dev/T-2"),
        ]
        total = build_attribution(sessions).total
        assert total.ticket_sessions == 3
        assert total.sessions_per_ticket == pytest.approx(1.5)

    def test_empty_input_gives_no_rows_and_null_total(self) -> None:
        attribution = build_attribution([])
        assert attribution.stages == ()
        total = attribution.total
        assert total.stage == TOTAL_STAGE
        assert (total.sessions, total.costed_sessions, total.tickets) == (0, 0, 0)
        for value in (
            total.cost_units,
            total.main_cost_units,
            total.subagent_cost_units,
            total.carry_cost_units,
            total.cost_share,
            total.carry_share,
            total.subagent_share,
            total.subagents_per_session,
            total.sessions_per_ticket,
        ):
            assert value is None
