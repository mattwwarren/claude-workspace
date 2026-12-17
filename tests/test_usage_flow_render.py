"""Tests for cw.usage_flow_render -- flow text and JSON (#4244)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING

from cw.event_archive_retention import EventHistory
from cw.models.usage import UsageStage, UsageState
from cw.orchestrator_rollout import OrchestratorSummary
from cw.usage_flow import FlowReport, FlowTokens, build_flow_report
from cw.usage_flow_baseline import compare_to_baseline, load_baseline
from cw.usage_flow_render import flow_lines, flow_to_json
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    WINDOW_END,
    WINDOW_START,
    _build,
    flow_session,
    ledger_recorded,
    must_fix_entry,
    sentinel,
)
from tests._shared.session_seeding import _make_claude_usage, _make_usage, _tot
from tests._shared.workflow_text import _REPO_ROOT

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
        assert (
            "not recorded (unknown, never zero): human_replies_per_ticket\n" in text
            or text.endswith(
                "not recorded (unknown, never zero): human_replies_per_ticket"
            )
        )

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


# --- stage-local recovery and the baseline comparison (#4259) ---------------------

_M0 = _REPO_ROOT / "docs" / "rfc-0024-m0-baseline-2026-12.json"
_STAGE_LOCAL_TITLE = "Stage-local recovery"


def _line(text: str, start: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(start))


class TestStageLocalText:
    def test_unknown_counts_print_unknown(self) -> None:
        text = _text(_report(flow_session("s")))

        assert _STAGE_LOCAL_TITLE in text
        row = _line(text.split(_STAGE_LOCAL_TITLE, 1)[1], "  T01")
        assert row.split()[1:] == ["unknown"] * 7
        assert "MUST_FIX by rule/kind (new Plan Reviewer findings): unknown" in text
        assert "IMPL repair outcomes: unknown" in text

    def test_recorded_counts_and_fleet_maps(self) -> None:
        s = flow_session("s")
        events = [
            ledger_recorded(must_fix=[must_fix_entry("C1.4", effective="SHOULD_FIX")]),
            ledger_recorded(action="revision"),
            ledger_recorded(action="decision_park"),
        ]

        text = _text(_build(completed=[s], dispatched=[s], events=events))

        section = text.split(_STAGE_LOCAL_TITLE, 1)[1]
        assert _line(section, "  T01").split()[1:] == [
            "1",  # plan rounds
            "1",  # revisions (recorded)
            "0",  # deadlock parks
            "1",  # decision parks
            "1",  # would-be downgrades
            "0",  # applied downgrades
            "unknown",  # repair turns
        ]
        assert "MUST_FIX by rule/kind (new Plan Reviewer findings): C1.4/gap: 1" in text

    def test_the_m0_columns_stay_separate(self) -> None:
        text = _text(_report(flow_session("s")))

        header = _line(text, "  ticket  dispatches")
        for name in (
            "station calls",
            "dispatches",
            "requeues (proxy)",
            "resolutions (proxy)",
        ):
            assert header.count(name) == 1, name
        assert "unique human replies: unknown" in text


def _accepted() -> FlowReport:
    s = flow_session(
        "s",
        usage=_make_usage(
            by_model={"m": _tot(1, 1)},
            by_stage={UsageStage.PLAN: _tot(100, 10, cached=40)},
        ),
        last_result=sentinel("stage_complete"),
    )
    return _report(s)


def _compared(report: FlowReport) -> FlowReport:
    comparison = compare_to_baseline(report, load_baseline(_M0))
    return dataclasses.replace(report, comparison=comparison)


class TestComparisonText:
    def test_no_baseline_prints_nothing(self) -> None:
        report = _accepted()

        assert "Comparison with baseline" not in _text(report)
        assert flow_to_json(report)["comparison"] is None

    def test_the_comparison_block(self) -> None:
        text = _text(_compared(_accepted()))

        assert (
            "Comparison with baseline 2026-12-12T14:14:30+00:00 to"
            " 2026-12-13T11:44:23+00:00 (baseline schema_version 1):"
        ) in text
        assert "delta = current - baseline; >= marks a lower bound" in text
        row = _line(text, "  planning uncached input per accepted plan")
        assert row.split()[-3:] == ["2,771,096", "60", "-2,771,036"]
        assert _line(text, "  accepted plans").split()[-3:] == ["8", "1", "-7"]
        assert _line(text, "  regressions").split()[-3:] == ["0", "0", "+0"]

    def test_a_lower_bound_side_has_an_unknown_delta(self) -> None:
        accepted = flow_session(
            "s",
            usage=_make_usage(
                by_model={"m": _tot(1, 1)},
                by_stage={UsageStage.PLAN: _tot(100, 10, cached=40)},
            ),
            last_result=sentinel("stage_complete"),
        )
        claude = flow_session("c", ticket=None, usage=_make_claude_usage(_tot(9, 1)))
        report = _build(completed=[accepted, claude], dispatched=[accepted])

        text = _text(_compared(report))

        row = _line(text, "  planning output per accepted plan")
        assert row.split()[-3:] == ["434,033", ">=10", "unknown"]
        row = _line(text, "  all stages output per accepted plan")
        assert row.split()[-1].startswith("-")


class TestComparisonJson:
    def test_the_comparison_object(self) -> None:
        payload = flow_to_json(_compared(_accepted()))

        comparison = payload["comparison"]
        assert isinstance(comparison, dict)
        assert comparison["baseline"] == {
            "schema_version": 1,
            "window": {
                "start": "2026-12-12T14:14:30+00:00",
                "end": "2026-12-13T11:44:23+00:00",
            },
        }
        figures = comparison["figures"]
        assert list(figures) == [
            "planning",
            "all_stages",
            "accepted_plans",
            "regressions",
        ]
        assert figures["planning"] == {
            "baseline": {
                "uncached_input_tokens": 2771096,
                "output_tokens": 434033,
                "cached_input_tokens": 18768288,
                "lower_bound": False,
            },
            "current": {
                "uncached_input_tokens": 60,
                "output_tokens": 10,
                "cached_input_tokens": 40,
                "lower_bound": False,
            },
            "delta": {
                "uncached_input_tokens": 60 - 2771096,
                "output_tokens": 10 - 434033,
                "cached_input_tokens": 40 - 18768288,
            },
        }
        assert figures["accepted_plans"] == {"baseline": 8, "current": 1, "delta": -7}
        assert figures["regressions"] == {"baseline": 0, "current": 0, "delta": 0}

    def test_unknown_sides_are_null(self) -> None:
        payload = flow_to_json(_compared(_report()))

        comparison = payload["comparison"]
        assert isinstance(comparison, dict)
        planning = comparison["figures"]["planning"]
        assert planning["current"] is None
        assert planning["delta"] is None


def test_m0_path_exists() -> None:
    assert Path(_M0).is_file()
