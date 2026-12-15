"""Tests for cw.usage_flow -- the per-ticket flow fold (#4244)."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from cw.event_archive_retention import EventHistory
from cw.models import Stage
from cw.models.usage import UsageStage, UsageState
from cw.orchestrator_rollout import OrchestratorSummary
from cw.usage_flow import (
    OPEN_DECISIONS_DETAILS_HEADER,
    FlowReport,
    FlowTokens,
    TicketFlow,
    build_flow_report,
)
from cw.usage_flow_render import flow_lines, flow_to_json
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    IN_WINDOW,
    MUST_FIX_LINE,
    WINDOW_END,
    WINDOW_START,
    constraint,
    flow_session,
    requeued,
    resolution,
    sentinel,
    spawned,
    stage_changed,
)
from tests._shared.json_walk import json_strings
from tests._shared.session_seeding import _make_claude_usage, _make_usage, _tot
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from cw.models import OrchestratorEvent, Session

# --- the Output schema, written out independently of the code ----------------

#: The stage keys the committed RFC 0024 M0 baseline was frozen with.
M0_STAGE_KEYS = {
    "plan",
    "plan_station",
    "impl",
    "review_role",
    "fix",
    "finalize",
    "engine_aggregate",
    "tracker_io",
    "session",
}
STAGE_KEYS = M0_STAGE_KEYS | {"impl_repair", "engine_turn"}
TOKEN_KEYS = {"uncached_input_tokens", "output_tokens", "cached_input_tokens"}
TICKET_KEYS = {
    "ticket",
    "dispatches",
    "in_flight",
    "completed_sessions",
    "incomplete_sessions",
    "unsplit_sessions",
    "station_calls",
    "review_role_calls",
    "plan_revisions_proxy",
    "automated_requeues_proxy",
    "requeue_reasons",
    "recorded_resolutions_proxy",
    "operator_constraints",
    "plan_stage_constraints",
    "unique_human_replies",
    "regressions",
    "accepted_plan",
    "plan_outcomes",
    "terminal_must_fix",
    "terminal_must_fix_unparsed",
    "stages",
    "tokens",
}
TOTALS_KEYS = (TICKET_KEYS - {"ticket", "accepted_plan"}) | {
    "tickets",
    "accepted_plans",
}
UNATTRIBUTED_KEYS = {
    "completed_sessions",
    "incomplete_sessions",
    "unsplit_sessions",
    "stages",
    "tokens",
}
ORCHESTRATOR_KEYS = {
    "question_replies",
    "typed_messages",
    "kickoff_messages_excluded",
    "questions_asked",
    "tokens",
}
NOT_RECORDED_KEYS = {
    "plan_rounds",
    "deadlock_parks",
    "decision_parks",
    "must_fix_by_rule_and_kind",
    "would_be_downgrades",
    "applied_downgrades",
    "impl_repair_turns",
    "impl_repair_outcomes",
    "human_replies_per_ticket",
}
TOP_KEYS = {
    "schema_version",
    "window",
    "events_covered",
    "sessions_missing",
    "tickets",
    "totals",
    "unattributed",
    "per_accepted_plan",
    "orchestrator",
    "not_recorded",
}


def _check_tokens(value: object) -> None:
    if value is not None:
        assert isinstance(value, dict)
        assert set(value) == TOKEN_KEYS


def _check_stages(value: object, stage_keys: set[str] = STAGE_KEYS) -> None:
    assert isinstance(value, dict)
    assert set(value) == stage_keys
    for item in value.values():
        _check_tokens(item)


def assert_flow_schema(payload: object, stage_keys: set[str] = STAGE_KEYS) -> None:
    """Every Output-schema key at every level, and no other key."""
    assert isinstance(payload, dict)
    assert set(payload) == TOP_KEYS
    assert payload["schema_version"] == 1
    assert set(payload["window"]) == {"start", "end"}
    for row in payload["tickets"]:
        assert set(row) == TICKET_KEYS
        _check_stages(row["stages"], stage_keys)
        _check_tokens(row["tokens"])
    assert set(payload["totals"]) == TOTALS_KEYS
    _check_stages(payload["totals"]["stages"], stage_keys)
    assert set(payload["unattributed"]) == UNATTRIBUTED_KEYS
    _check_stages(payload["unattributed"]["stages"], stage_keys)
    assert set(payload["per_accepted_plan"]) == {"planning", "all_stages"}
    for value in payload["per_accepted_plan"].values():
        _check_tokens(value)
    assert set(payload["orchestrator"]) == ORCHESTRATOR_KEYS
    _check_tokens(payload["orchestrator"]["tokens"])
    assert set(payload["not_recorded"]) == NOT_RECORDED_KEYS


# --- builders -----------------------------------------------------------------


def _covered(
    dispatched: Iterable[Session], events: Iterable[OrchestratorEvent] = ()
) -> EventHistory:
    return EventHistory(
        events=tuple(events),
        oldest=BEFORE_WINDOW,
        spawned_session_ids=frozenset(s.id for s in dispatched),
    )


def _build(
    *,
    completed: Sequence[Session] = (),
    dispatched: Sequence[Session] = (),
    events: Iterable[OrchestratorEvent] = (),
    history: EventHistory | None = None,
    orchestrator: OrchestratorSummary | None = None,
) -> FlowReport:
    return build_flow_report(
        completed=completed,
        dispatched=dispatched,
        known_session_ids=frozenset(s.id for s in (*completed, *dispatched)),
        history=history if history is not None else _covered(dispatched, events),
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        orchestrator=orchestrator,
    )


def _plan_usage(plan_turns: int, *, stations: int = 0, reviews: int = 0) -> object:
    by_stage = {UsageStage.PLAN: _tot(100, 10, cached=40, turns=plan_turns)}
    if stations:
        by_stage[UsageStage.PLAN_STATION] = _tot(50, 5, cached=10, turns=stations)
    if reviews:
        by_stage[UsageStage.REVIEW_ROLE] = _tot(20, 2, cached=0, turns=reviews)
    return _make_usage(by_model={"m": _tot(1, 1)}, by_stage=by_stage)


def _one(report: FlowReport) -> TicketFlow:
    assert len(report.tickets) == 1
    return report.tickets[0]


# --- per-ticket counts ------------------------------------------------------


class TestCallCounts:
    def test_station_and_review_calls(self) -> None:
        s = flow_session("s1", usage=_plan_usage(1, stations=3, reviews=4))

        row = _one(_build(completed=[s], dispatched=[s]))

        assert row.station_calls == 3
        assert row.review_role_calls == 4
        assert row.dispatches == 1
        assert row.completed_sessions == 1

    @pytest.mark.parametrize(("turns", "revisions"), [(0, 0), (1, 0), (2, 1), (3, 2)])
    def test_revisions_are_plan_turns_after_the_scan(
        self, turns: int, revisions: int
    ) -> None:
        s = flow_session("s1", usage=_plan_usage(turns))

        assert _one(_build(completed=[s])).plan_revisions_proxy == revisions

    def test_revisions_sum_per_session(self) -> None:
        a = flow_session("a", usage=_plan_usage(3))
        b = flow_session("b", usage=_plan_usage(2))

        assert _one(_build(completed=[a, b])).plan_revisions_proxy == 3

    def test_in_flight_counts_as_a_dispatch_and_adds_no_usage(self) -> None:
        done = flow_session("a", usage=_plan_usage(1, stations=1))
        running = flow_session("b", completed_at=None, usage=_plan_usage(5))
        late = flow_session("c", completed_at=WINDOW_END, usage=_plan_usage(5))

        row = _one(_build(completed=[done], dispatched=[done, running, late]))

        assert row.dispatches == 3
        assert row.in_flight == 2
        assert row.completed_sessions == 1
        assert row.plan_revisions_proxy == 0


class TestLabels:
    def test_first_dispatch_order_and_stable_under_reordering(self) -> None:
        early = [
            flow_session(sid, ticket="Z-9", started_at=IN_WINDOW) for sid in ("e", "f")
        ]
        late = flow_session(
            "l", ticket="A-1", started_at=IN_WINDOW + timedelta(hours=1)
        )

        first = _build(dispatched=[*early, late])
        second = _build(dispatched=[late, *early])

        assert [t.ticket for t in first.tickets] == ["T01", "T02"]
        assert [t.dispatches for t in first.tickets] == [2, 1]
        assert flow_to_json(first) == flow_to_json(second)

    def test_same_ticket_id_in_two_clients_is_two_rows(self) -> None:
        a = flow_session("a", client="client-a")
        b = flow_session("b", client="client-b")

        assert len(_build(dispatched=[a, b]).tickets) == 2

    def test_event_only_rows_come_last(self) -> None:
        s = flow_session("s", ticket="T-2", started_at=IN_WINDOW)
        only = requeued("A-0", at=WINDOW_START)

        report = _build(dispatched=[s], events=[only])

        assert [(t.ticket, t.dispatches) for t in report.tickets] == [
            ("T01", 1),
            ("T02", 0),
        ]
        assert report.tickets[1].automated_requeues_proxy == 1


class TestUnknownRules:
    def test_no_usage_gives_none(self) -> None:
        s = flow_session("s", usage=None)

        row = _one(_build(completed=[s]))

        assert row.station_calls is None
        assert row.review_role_calls is None
        assert row.plan_revisions_proxy is None
        assert row.tokens is None
        assert row.incomplete_sessions == 1
        assert set(row.stages.values()) == {None}

    def test_partial_session_is_a_lower_bound(self) -> None:
        usage = _make_usage(
            state=UsageState.PARTIAL,
            by_model={"m": _tot(1, 1)},
            by_stage={UsageStage.PLAN_STATION: _tot(10, 1, turns=2)},
            unavailable_turns=1,
        )
        row = _one(_build(completed=[flow_session("s", usage=usage)]))

        assert row.incomplete_sessions == 1
        assert row.station_calls == 2
        assert ">=2" in "\n".join(
            flow_lines(_build(completed=[flow_session("s", usage=usage)]))
        )

    def test_only_claude_records_give_none_call_counts(self) -> None:
        s = flow_session("s", usage=_make_claude_usage(_tot(100, 10, cached=50)))

        row = _one(_build(completed=[s]))

        assert row.station_calls is None
        assert row.review_role_calls is None
        assert row.plan_revisions_proxy is None
        assert row.unsplit_sessions == 1
        assert row.stages[UsageStage.SESSION] == FlowTokens(50, 10, 50)
        assert row.tokens == FlowTokens(50, 10, 50)

    def test_mixed_row_is_a_lower_bound_with_unsplit(self) -> None:
        codex = flow_session("a", usage=_plan_usage(1, stations=2))
        claude = flow_session("b", usage=_make_claude_usage(_tot(1, 1)))

        report = _build(completed=[codex, claude])
        row = _one(report)

        assert row.station_calls == 2
        assert row.unsplit_sessions == 1
        assert row.incomplete_sessions == 0
        text = "\n".join(flow_lines(report))
        assert ">=2" in text

    def test_stage_with_no_record_is_none(self) -> None:
        usage = _make_usage(
            by_model={"m": _tot(1, 1)},
            by_stage={UsageStage.IMPL: _tot(10, 1, turns=1)},
        )
        row = _one(_build(completed=[flow_session("s", usage=usage)]))

        assert row.plan_revisions_proxy is None
        assert row.stages[UsageStage.PLAN] is None
        assert row.stages[UsageStage.IMPL] == FlowTokens(10, 1, 0)


class TestSchema:
    def test_empty_report_has_every_key(self) -> None:
        payload = flow_to_json(_build())

        assert_flow_schema(payload)
        assert payload["tickets"] == []
        assert payload["totals"]["tickets"] == 0
        assert payload["totals"]["dispatches"] == 0
        assert payload["totals"]["station_calls"] is None
        assert payload["orchestrator"] == dict.fromkeys(ORCHESTRATOR_KEYS)
        assert set(payload["not_recorded"].values()) == {None}

    def test_full_report_has_every_key(self) -> None:
        s = flow_session(
            "s",
            usage=_plan_usage(2, stations=1, reviews=1),
            last_result=sentinel("stage_complete"),
        )
        fix = flow_session("f", ticket=None, usage=_plan_usage(1))
        summary = OrchestratorSummary(1, 2, 1, 3, FlowTokens(1, 2, 3))

        payload = flow_to_json(
            _build(
                completed=[s, fix],
                dispatched=[s],
                events=[requeued(), resolution(), constraint()],
                orchestrator=summary,
            )
        )

        assert_flow_schema(payload)
        assert payload["totals"]["unique_human_replies"] == 3
        assert json.loads(json.dumps(payload)) == payload


class TestEventCoverage:
    def test_missing_spawn_makes_event_figures_none(self) -> None:
        s = flow_session("s")
        history = EventHistory(
            events=(requeued(),), oldest=BEFORE_WINDOW, spawned_session_ids=frozenset()
        )

        report = _build(dispatched=[s], history=history)
        row = _one(report)

        assert report.events_covered is False
        assert report.sessions_missing is None
        assert row.automated_requeues_proxy is None
        assert row.requeue_reasons is None
        assert row.recorded_resolutions_proxy is None
        assert row.operator_constraints is None
        assert row.plan_stage_constraints is None
        assert row.regressions is None
        assert row.accepted_plan is None
        assert report.totals.accepted_plans is None
        assert report.per_accepted_plan.planning is None

    def test_uncovered_events_add_no_rows(self) -> None:
        history = EventHistory(
            events=(requeued("T-9"),),
            oldest=WINDOW_START + timedelta(seconds=1),
            spawned_session_ids=frozenset(),
        )

        report = _build(history=history)

        assert report.tickets == ()
        assert report.totals.tickets == 0

    @pytest.mark.parametrize("oldest", [None, WINDOW_START + timedelta(seconds=1)])
    def test_history_starting_after_the_window_start(self, oldest: object) -> None:
        s = flow_session("s")
        history = EventHistory(
            events=(), oldest=oldest, spawned_session_ids=frozenset({"s"})
        )

        report = _build(dispatched=[s], history=history)

        assert report.events_covered is False
        assert _one(report).automated_requeues_proxy is None

    def test_history_starting_at_the_window_start_is_covered(self) -> None:
        s = flow_session("s")
        history = EventHistory(
            events=(), oldest=WINDOW_START, spawned_session_ids=frozenset({"s"})
        )

        report = _build(dispatched=[s], history=history)

        assert report.events_covered is True
        assert _one(report).automated_requeues_proxy == 0
        assert _one(report).requeue_reasons == {}
        assert _one(report).regressions == 0

    def test_fix_and_interactive_sessions_do_not_break_coverage(self) -> None:
        fix = flow_session("f", ticket=None, usage=_plan_usage(1))

        report = _build(completed=[fix])

        assert report.events_covered is True
        assert report.tickets == ()
        assert report.unattributed.completed_sessions == 1

    def test_sessions_missing_counts_unknown_spawn_ids(self) -> None:
        s = flow_session("s")
        orphan = spawned("ghost")
        known = spawned("s")

        report = _build(dispatched=[s], events=[orphan, known])

        assert report.sessions_missing == 1


class TestEventCounts:
    def test_duplicate_resolution_digests_count_once(self) -> None:
        s = flow_session("s")
        events = [
            resolution(digest="x"),
            resolution(digest="x"),
            resolution(digest="y"),
        ]

        assert (
            _one(_build(dispatched=[s], events=events)).recorded_resolutions_proxy == 2
        )

    def test_plan_stage_constraints_are_separate(self) -> None:
        s = flow_session("s")
        events = [
            constraint(kind="operator", digest="a"),
            constraint(kind="operator", digest="a"),
            constraint(kind="adopted_assumption", digest="b"),
            constraint(kind="non_goal", digest="c"),
            constraint(kind="plan_decision", digest="d"),
            constraint(kind="something_else", digest="e"),
        ]

        row = _one(_build(dispatched=[s], events=events))

        assert row.operator_constraints == 1
        assert row.plan_stage_constraints == 3

    def test_requeue_reasons_with_other_bucket(self) -> None:
        s = flow_session("s")
        events = [
            requeued(reason="cli_requeue"),
            requeued(reason="cli_requeue"),
            requeued(reason="Has Spaces/and slash"),
            requeued(reason=7),
        ]

        row = _one(_build(dispatched=[s], events=events))

        assert row.automated_requeues_proxy == 4
        assert row.requeue_reasons == {"cli_requeue": 2, "other": 2}

    def test_regressions_count(self) -> None:
        s = flow_session("s")
        events = [
            stage_changed(old="review", new="impl", direction="regress"),
            stage_changed(old="impl", new="review"),
        ]

        assert _one(_build(dispatched=[s], events=events)).regressions == 1


class TestPlanOutcomes:
    def test_registered_unregistered_and_freeform_reasons(self) -> None:
        sessions = [
            flow_session("a", last_result=sentinel("blocked", "plan_unsound")),
            flow_session("b", last_result=sentinel("blocked", "codex_error")),
            flow_session("c", last_result=sentinel("blocked", "made_up_reason")),
            flow_session("d", last_result=sentinel("blocked", "x_private")),
            flow_session("e", last_result=sentinel("stage_complete")),
            flow_session("f", last_result=sentinel("not_a_status")),
            flow_session("g", last_result=None),
            flow_session("h", last_result=sentinel("blocked")),
            flow_session("i", stage=Stage.IMPL, last_result=sentinel("shipped")),
        ]

        row = _one(_build(completed=sessions))

        assert row.plan_outcomes == {
            "codex_error": 1,
            "other": 4,
            "plan_unsound": 1,
            "stage_complete": 1,
            "unknown": 1,
        }

    def test_terminal_must_fix_counts_only_plan_reviewer_lines(self) -> None:
        details = "\n".join(
            [
                f"{MUST_FIX_LINE}one",
                f"{MUST_FIX_LINE}two",
                "- Plan Soundness [MUST_FIX] three",
                "- Plan Reviewer [SHOULD_FIX] four",
            ]
        )
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_unreviewable", details)
        )
        b = flow_session(
            "b", last_result=sentinel("blocked", "plan_unsound", f"{MUST_FIX_LINE}x")
        )

        row = _one(_build(completed=[a, b]))

        assert row.terminal_must_fix == 2
        assert row.terminal_must_fix_unparsed == 0

    def test_unparsed_block_is_not_zero(self) -> None:
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_unreviewable", "prose only")
        )

        row = _one(_build(completed=[a]))

        assert row.terminal_must_fix is None
        assert row.terminal_must_fix_unparsed == 1

    def test_parsed_and_unparsed_is_a_lower_bound(self) -> None:
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_unreviewable", "prose")
        )
        b = flow_session(
            "b",
            last_result=sentinel("blocked", "plan_unreviewable", f"{MUST_FIX_LINE}y"),
        )

        report = _build(completed=[a, b])

        assert _one(report).terminal_must_fix == 1
        assert _one(report).terminal_must_fix_unparsed == 1
        assert "terminal MUST_FIX: >=1" in "\n".join(flow_lines(report))

    @pytest.mark.parametrize(
        "reason",
        ["plan_unreviewable", "plan_review_unconverged", "plan_review_deadlock"],
    )
    def test_terminal_must_fix_counts_the_review_round_reasons(
        self, reason: str
    ) -> None:
        details = f"{MUST_FIX_LINE}PF-x-1 gap one\n{MUST_FIX_LINE}PF-x-2 gap two"
        a = flow_session("a", last_result=sentinel("blocked", reason, details))

        row = _one(_build(completed=[a]))

        assert row.terminal_must_fix == 2
        assert row.terminal_must_fix_unparsed == 0

    def test_a_decisions_only_block_is_not_unparsed(self) -> None:
        details = "\n".join(
            [
                OPEN_DECISIONS_DETAILS_HEADER,
                "- Plan Reviewer (decision) [MUST_FIX] PF-x-1 pick one \u2014 blocks",
                "Record each choice with: cw dev-queue resolve T -c C --file d.md",
            ]
        )
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_unreviewable", details)
        )

        row = _one(_build(completed=[a]))

        assert row.terminal_must_fix is None
        assert row.terminal_must_fix_unparsed == 0

    def test_mixed_gap_and_decision_details_count_only_gap_lines(self) -> None:
        details = "\n".join(
            [
                "Plan Reviewer MUST_FIX findings:",
                f"{MUST_FIX_LINE}PF-x-1 gap \u2014 consequence (fix: f)",
                OPEN_DECISIONS_DETAILS_HEADER,
                "- Plan Reviewer (decision) [MUST_FIX] PF-x-2 pick \u2014 blocks",
            ]
        )
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_review_unconverged", details)
        )

        row = _one(_build(completed=[a]))

        assert row.terminal_must_fix == 1
        assert row.terminal_must_fix_unparsed == 0

    def test_no_unreviewable_block_is_none(self) -> None:
        a = flow_session("a", last_result=sentinel("stage_complete"))

        assert _one(_build(completed=[a])).terminal_must_fix is None


class TestAcceptedPlans:
    def test_from_sentinel(self) -> None:
        s = flow_session("s", last_result=sentinel("stage_complete"))

        report = _build(completed=[s], dispatched=[s])

        assert _one(report).accepted_plan is True
        assert report.totals.accepted_plans == 1

    def test_from_stage_change(self) -> None:
        s = flow_session("s", last_result=sentinel("blocked", "plan_unsound"))

        report = _build(dispatched=[s], completed=[s], events=[stage_changed()])

        assert _one(report).accepted_plan is True

    def test_both_sources_count_once(self) -> None:
        s = flow_session("s", last_result=sentinel("stage_complete"))

        report = _build(completed=[s], dispatched=[s], events=[stage_changed()])

        assert report.totals.accepted_plans == 1

    def test_non_plan_stage_complete_is_not_acceptance(self) -> None:
        s = flow_session("s", stage=Stage.IMPL, last_result=sentinel("stage_complete"))

        report = _build(completed=[s], dispatched=[s])

        assert _one(report).accepted_plan is False
        assert report.totals.accepted_plans == 0
        assert report.per_accepted_plan.planning is None
        assert report.per_accepted_plan.all_stages is None

    def test_per_accepted_plan_divides_pooled_spend(self) -> None:
        a = flow_session(
            "a",
            ticket="T-1",
            usage=_plan_usage(1, stations=1),
            last_result=sentinel("stage_complete"),
        )
        b = flow_session(
            "b",
            ticket="T-2",
            usage=_plan_usage(2),
            last_result=sentinel("blocked", "plan_unsound"),
        )
        fix = flow_session("f", ticket=None, usage=_plan_usage(1))

        report = _build(completed=[a, b, fix], dispatched=[a, b])

        # plan: 3 sessions x (60 uncached, 10 out, 40 cached); station: 40/5/10.
        assert report.per_accepted_plan.planning == FlowTokens(220, 35, 130)
        assert report.per_accepted_plan.all_stages == FlowTokens(220, 35, 130)
        assert report.totals.completed_sessions == 3


class TestPrivacy:
    def test_no_identifier_or_text_reaches_the_output(self) -> None:
        hidden = "zz-hidden"
        s = flow_session(
            f"{hidden}-session",
            ticket=f"{hidden}-ticket",
            client=f"{hidden}-client",
            usage=_plan_usage(2),
            last_result=sentinel(
                "blocked",
                "plan_unreviewable",
                f"{MUST_FIX_LINE}{hidden} finding text /home/{hidden}",
            ),
        )
        client, ticket = f"{hidden}-client", f"{hidden}-ticket"
        events = [
            requeued(ticket, client=client, reason=f"{hidden}_reason"),
            resolution(ticket, client=client, digest=f"{hidden}d", actor=hidden),
            constraint(ticket, client=client, digest=f"{hidden}c", actor=hidden),
            stage_changed(ticket, client=client),
            spawned(f"{hidden}-session", ticket, client=client),
        ]

        report = _build(completed=[s], dispatched=[s], events=events)

        assert hidden not in json.dumps(flow_to_json(report))
        assert hidden not in "\n".join(flow_lines(report))


def test_unknown_message_counts_leave_human_replies_unknown() -> None:
    summary = OrchestratorSummary(None, None, None, None, FlowTokens(1, 2, 3))

    assert _build(orchestrator=summary).totals.unique_human_replies is None


def test_no_rollout_leaves_the_orchestrator_unknown() -> None:
    report = _build()

    assert report.orchestrator is None
    assert report.totals.unique_human_replies is None
    assert flow_to_json(report)["orchestrator"] == dict.fromkeys(ORCHESTRATOR_KEYS)


_BASELINE_JSON = _REPO_ROOT / "docs" / "rfc-0024-m0-baseline-2026-12.json"
_BASELINE_MD = _REPO_ROOT / "docs" / "rfc-0024-m0-baseline-2026-12.md"
_TOTAL_LINE_RE = re.compile(r"^- ([a-z_]+): ([0-9,]+)$")
_NULLABLE_COUNTS = (
    "station_calls",
    "review_role_calls",
    "plan_revisions_proxy",
    "automated_requeues_proxy",
    "recorded_resolutions_proxy",
    "operator_constraints",
    "plan_stage_constraints",
    "regressions",
    "terminal_must_fix",
    "terminal_must_fix_unparsed",
)


def _total(values: Iterable[int | None]) -> int | None:
    """``None`` only when every input is ``None``."""
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _total_map(maps: Iterable[dict[str, int] | None]) -> dict[str, int] | None:
    present = [m for m in maps if m is not None]
    if not present:
        return None
    merged: Counter[str] = Counter()
    for item in present:
        merged.update(item)
    return dict(merged)


def _total_tokens(parts: Iterable[dict[str, int] | None]) -> dict[str, int] | None:
    present = [p for p in parts if p is not None]
    if not present:
        return None
    return {key: sum(p[key] for p in present) for key in TOKEN_KEYS}


class TestCommittedBaseline:
    """The committed RFC 0024 M0 baseline (#4244)."""

    @pytest.fixture
    def baseline(self) -> dict[str, object]:
        payload = json.loads(_BASELINE_JSON.read_text())
        assert isinstance(payload, dict)
        return payload

    def test_schema(self, baseline: dict[str, object]) -> None:
        assert_flow_schema(baseline, M0_STAGE_KEYS)

    def test_labels_are_opaque(self, baseline: dict[str, object]) -> None:
        tickets = baseline["tickets"]
        assert isinstance(tickets, list)
        labels = [row["ticket"] for row in tickets]

        assert all(re.fullmatch(r"T\d{2}", label) for label in labels)
        assert labels == sorted(labels)

    def test_rows_plus_unattributed_equal_totals(
        self, baseline: dict[str, object]
    ) -> None:
        tickets, totals, unattributed = (
            baseline["tickets"],
            baseline["totals"],
            baseline["unattributed"],
        )
        assert isinstance(tickets, list)
        assert isinstance(totals, dict)
        assert isinstance(unattributed, dict)

        assert totals["tickets"] == len(tickets)
        for key in ("dispatches", "in_flight"):
            assert totals[key] == sum(r[key] for r in tickets)
        for key in _NULLABLE_COUNTS:
            assert totals[key] == _total(r[key] for r in tickets), key
        for key in ("requeue_reasons", "plan_outcomes"):
            assert totals[key] == _total_map(r[key] for r in tickets), key
        for key in ("completed_sessions", "incomplete_sessions", "unsplit_sessions"):
            assert totals[key] == sum(r[key] for r in tickets) + unattributed[key]
        rows = [*tickets, unattributed]
        assert totals["tokens"] == _total_tokens(r["tokens"] for r in rows)
        for stage in M0_STAGE_KEYS:
            parts = (r["stages"][stage] for r in rows)
            assert totals["stages"][stage] == _total_tokens(parts), stage
        assert totals["accepted_plans"] == sum(1 for r in tickets if r["accepted_plan"])

    def test_not_recorded_is_all_null(self, baseline: dict[str, object]) -> None:
        not_recorded = baseline["not_recorded"]
        assert isinstance(not_recorded, dict)

        assert set(not_recorded.values()) == {None}

    def test_no_path_home_or_address_characters(
        self, baseline: dict[str, object]
    ) -> None:
        offending = [s for s in json_strings(baseline) if set(s) & {"/", "~", "@"}]

        assert offending == []

    def test_markdown_totals_match_the_json(self, baseline: dict[str, object]) -> None:
        totals = baseline["totals"]
        assert isinstance(totals, dict)
        section = _BASELINE_MD.read_text().split("## Fleet totals", 1)[1]
        section = section.split("\n## ", 1)[0]

        found = {
            m.group(1): int(m.group(2).replace(",", ""))
            for line in section.splitlines()
            if (m := _TOTAL_LINE_RE.match(line))
        }

        assert len(found) >= 10
        assert found == {key: totals[key] for key in found}
