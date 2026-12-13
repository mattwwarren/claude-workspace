"""Tests for cw.usage_flow_render -- flow text and JSON (#4244)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.event_archive_retention import EventHistory
from cw.models.usage import UsageStage, UsageState
from cw.orchestrator_rollout import OrchestratorSummary
from cw.usage_flow import FlowReport, FlowTokens, build_flow_report
from cw.usage_flow_render import flow_lines, flow_to_json
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    WINDOW_END,
    WINDOW_START,
    flow_session,
    sentinel,
)
from tests._shared.session_seeding import _make_usage, _tot

if TYPE_CHECKING:
    from cw.models import Session


def _report(
    *sessions: Session,
    covered: bool = True,
    orchestrator: OrchestratorSummary | None = None,
) -> FlowReport:
    items = list(sessions)
    return build_flow_report(
        completed=items,
        dispatched=items,
        known_session_ids=frozenset(),
        history=EventHistory(
            events=(),
            oldest=BEFORE_WINDOW if covered else None,
            spawned_session_ids=frozenset(s.id for s in items),
        ),
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        orchestrator=orchestrator,
    )


def _text(report: FlowReport) -> str:
    return "\n".join(flow_lines(report))


class TestText:
    def test_none_renders_unknown(self) -> None:
        text = _text(_report(flow_session("s", usage=None), covered=False))

        row = next(line for line in text.splitlines() if line.startswith("  T01"))
        assert row.split()[1:] == [
            "1",  # dispatches
            "0",  # in flight
            "1",  # completed
            "unknown",  # station calls
            "unknown",  # review calls
            "unknown",  # revisions
            "unknown",  # requeues
            "unknown",  # resolutions
            "unknown",  # operator constraints
            "unknown",  # plan constraints
            "unknown",  # regressions
            "unknown",  # accepted plan
        ]

    def test_lower_bound_renders_with_ge(self) -> None:
        usage = _make_usage(
            state=UsageState.PARTIAL,
            by_model={"m": _tot(1, 1)},
            by_stage={UsageStage.PLAN: _tot(1_000, 10, cached=0, turns=3)},
        )

        text = _text(_report(flow_session("s", usage=usage)))

        assert ">=2" in text
        assert ">=1,000" in text

    def test_proxy_columns_say_proxy(self) -> None:
        text = _text(_report(flow_session("s")))

        assert "revisions (proxy)" in text
        assert "requeues (proxy)" in text
        assert "resolutions (proxy)" in text

    def test_orchestrator_and_per_plan_lines(self) -> None:
        summary = OrchestratorSummary(6, 3, 1, 6, FlowTokens(10, 2, 30))
        s = flow_session(
            "s",
            usage=_make_usage(
                by_model={"m": _tot(1, 1)},
                by_stage={UsageStage.PLAN: _tot(100, 10, cached=40)},
            ),
            last_result=sentinel("stage_complete"),
        )

        text = _text(_report(s, orchestrator=summary))

        assert "question replies: 6" in text
        assert "typed messages: 3 (kickoff excluded: 1)" in text
        assert "planning: uncached 60, output 10, cached 40" in text
        assert "not recorded (unknown, never zero): plan_rounds" in text

    def test_unknown_orchestrator(self) -> None:
        text = _text(_report())

        assert "question replies: unknown" in text
        assert "events covered: yes" in text


class TestJson:
    def test_keys_are_stable_whatever_the_content(self) -> None:
        empty = flow_to_json(_report(covered=False))
        full = flow_to_json(_report(flow_session("s", usage=None)))

        empty_totals, full_totals = empty["totals"], full["totals"]
        assert isinstance(empty_totals, dict)
        assert isinstance(full_totals, dict)

        assert list(empty) == list(full)
        assert list(empty_totals) == list(full_totals)

    def test_stage_keys_follow_usage_stage_order(self) -> None:
        payload = flow_to_json(_report())
        totals = payload["totals"]
        assert isinstance(totals, dict)

        assert list(totals["stages"]) == [s.value for s in UsageStage]
