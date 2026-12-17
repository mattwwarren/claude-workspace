"""Tests for cw.usage_flow_stage_local -- the stage-local recovery counts (#4259)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.event_archive_retention import EventHistory
from cw.models import OrchestratorEventType, Stage
from cw.models.usage import UsageStage
from cw.usage_flow_render import flow_to_json
from cw.usage_flow_stage_local import StageLocalCounts, sum_counts
from tests._shared.flow_builders import (
    WINDOW_START,
    _build,
    _one,
    event,
    flow_session,
    ledger_recorded,
    must_fix_entry,
    sentinel,
)
from tests._shared.json_walk import json_strings
from tests._shared.session_seeding import _make_claude_usage, _make_usage, _tot

if TYPE_CHECKING:
    from cw.models import Session
    from cw.models.usage import SessionUsage

_LEDGER_FIELDS = (
    "plan_rounds",
    "plan_revisions_recorded",
    "decision_parks",
    "must_fix_by_rule_and_kind",
    "would_be_downgrades",
    "applied_downgrades",
)


def _ledger(row_counts: StageLocalCounts) -> dict[str, object]:
    return {name: getattr(row_counts, name) for name in _LEDGER_FIELDS}


def _codex_impl_usage(*, repair: bool = False) -> SessionUsage:
    by_stage = {UsageStage.IMPL: _tot(10, 1, turns=1)}
    if repair:
        by_stage[UsageStage.IMPL_REPAIR] = _tot(5, 1, turns=1)
    return _make_usage(by_model={"m": _tot(1, 1)}, by_stage=by_stage)


def _impl(
    sid: str,
    *,
    usage: SessionUsage | None = None,
    friction: list[str] | None = None,
    result: bool = True,
    ticket: str = "T-1",
) -> Session:
    last_result: dict[str, object] | None = None
    if result:
        last_result = {"status": "stage_complete", "ticket_id": ticket}
        if friction is not None:
            last_result["friction_highlights"] = friction
    return flow_session(
        sid, ticket=ticket, stage=Stage.IMPL, usage=usage, last_result=last_result
    )


class TestUnknown:
    def test_no_ledger_event_leaves_every_ledger_figure_unknown(self) -> None:
        s = flow_session("s")

        counts = _one(_build(completed=[s], dispatched=[s])).stage_local

        assert set(_ledger(counts).values()) == {None}
        assert counts.deadlock_parks is None
        assert counts.impl_repair_turns is None
        assert counts.impl_repair_outcomes is None

    def test_uncovered_events_leave_every_ledger_figure_unknown(self) -> None:
        s = flow_session("s")
        history = EventHistory(
            events=(ledger_recorded(),), oldest=None, spawned_session_ids=frozenset()
        )

        counts = _one(_build(dispatched=[s], history=history)).stage_local

        assert set(_ledger(counts).values()) == {None}
        assert counts.deadlock_parks is None

    def test_with_a_ledger_event_an_absent_count_is_zero(self) -> None:
        s = flow_session("s")

        counts = _one(
            _build(dispatched=[s], events=[ledger_recorded(binding=False)])
        ).stage_local

        assert counts.plan_rounds == 0
        assert counts.plan_revisions_recorded == 0
        assert counts.decision_parks == 0
        assert counts.deadlock_parks == 0
        assert counts.must_fix_by_rule_and_kind == {}
        assert counts.would_be_downgrades == 0
        assert counts.applied_downgrades == 0


class TestLedgerCounts:
    def test_rounds_count_binding_reviews_only(self) -> None:
        events = [
            ledger_recorded(),
            ledger_recorded(binding=False),
            ledger_recorded(),
            ledger_recorded(action="revision"),
        ]

        counts = _one(_build(events=events)).stage_local

        assert counts.plan_rounds == 2
        assert counts.plan_revisions_recorded == 1

    def test_downgrades_split_on_the_rule_bar(self) -> None:
        down = must_fix_entry("C1.4", effective="SHOULD_FIX")
        delta = must_fix_entry(effective="SHOULD_FIX", outside_delta=True)
        kept = must_fix_entry("C1.4")
        events = [
            ledger_recorded(must_fix=[down, delta, kept]),
            ledger_recorded(rule_bar_active=True, must_fix=[down, down, delta]),
        ]

        counts = _one(_build(events=events)).stage_local

        assert counts.would_be_downgrades == 1
        assert counts.applied_downgrades == 2

    def test_must_fix_keys_are_rule_and_kind(self) -> None:
        events = [
            ledger_recorded(
                must_fix=[
                    must_fix_entry("C1.4"),
                    must_fix_entry("C1.4"),
                    must_fix_entry(None),
                    must_fix_entry("other", "decision"),
                    must_fix_entry("../etc/passwd", "secret"),
                    must_fix_entry("C1.4", effective="SHOULD_FIX", outside_delta=True),
                ]
            ),
            ledger_recorded(binding=False, must_fix=[must_fix_entry("C2.1")]),
        ]

        counts = _one(_build(events=events)).stage_local

        assert counts.must_fix_by_rule_and_kind == {
            "C1.4/gap": 3,
            "C2.1/gap": 1,
            "none/gap": 1,
            "other/decision": 1,
            "other/other": 1,
        }

    def test_a_malformed_must_fix_list_counts_nothing(self) -> None:
        recorded = OrchestratorEventType.PLAN_LEDGER_RECORDED
        events = [
            event(recorded, ticket_id="T-1", action="review", binding=True, must_fix=x)
            for x in (["junk"], "not-a-list", None)
        ]

        counts = _one(_build(events=events)).stage_local

        assert counts.must_fix_by_rule_and_kind == {}
        assert counts.plan_rounds == 3

    def test_claude_and_codex_parks_each_count_once(self) -> None:
        events = [
            ledger_recorded(decision_park=True),
            ledger_recorded(action="decision_park"),
            ledger_recorded(),
        ]

        assert _one(_build(events=events)).stage_local.decision_parks == 2

    def test_deadlocks_come_from_the_sentinel(self) -> None:
        a = flow_session(
            "a", last_result=sentinel("blocked", "plan_review_deadlock", "x")
        )
        b = flow_session(
            "b", last_result=sentinel("blocked", "plan_review_deadlock", "y")
        )

        counts = _one(_build(completed=[a, b])).stage_local

        assert counts.deadlock_parks == 2
        assert counts.plan_rounds is None


class TestImplRepair:
    @pytest.mark.parametrize("outcome", ["repaired", "refused", "turn_failed"])
    def test_a_token_gives_a_turn_and_its_outcome(self, outcome: str) -> None:
        s = _impl(
            "s",
            usage=_codex_impl_usage(repair=True),
            friction=["other note", f"impl_gate_repair:{outcome}"],
        )

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns == 1
        assert counts.impl_repair_outcomes == {outcome: 1}

    @pytest.mark.parametrize("result", [True, False])
    def test_repair_usage_with_no_token_is_unknown(self, *, result: bool) -> None:
        s = _impl("s", usage=_codex_impl_usage(repair=True), result=result)

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns == 1
        assert counts.impl_repair_outcomes == {"unknown": 1}

    @pytest.mark.parametrize(
        "token",
        ["impl_gate_repair:Weird Text", "impl_gate_repair:", "impl_gate_repair:a/b"],
    )
    def test_an_odd_suffix_is_other(self, token: str) -> None:
        s = _impl("s", usage=_codex_impl_usage(), friction=[token])

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns == 1
        assert counts.impl_repair_outcomes == {"other": 1}

    def test_a_codex_impl_session_with_no_repair_is_zero(self) -> None:
        s = _impl("s", usage=_codex_impl_usage(), friction=["note"])

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns == 0
        assert counts.impl_repair_outcomes == {}

    def test_a_codex_impl_session_with_no_result_is_not_observed(self) -> None:
        s = _impl("s", usage=_codex_impl_usage(), result=False)

        assert _one(_build(completed=[s])).stage_local.impl_repair_turns is None

    def test_a_claude_impl_session_alone_is_unknown(self) -> None:
        s = _impl("s", usage=_make_claude_usage(_tot(10, 1)), friction=["note"])

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns is None
        assert counts.impl_repair_outcomes is None

    def test_a_plan_session_is_not_an_impl_session(self) -> None:
        s = flow_session(
            "s",
            usage=_codex_impl_usage(repair=True),
            last_result={"friction_highlights": ["impl_gate_repair:repaired"]},
        )

        assert _one(_build(completed=[s])).stage_local.impl_repair_turns is None

    def test_one_turn_per_session(self) -> None:
        s = _impl(
            "s",
            usage=_codex_impl_usage(repair=True),
            friction=["impl_gate_repair:repaired", "impl_gate_repair:refused"],
        )

        counts = _one(_build(completed=[s])).stage_local

        assert counts.impl_repair_turns == 1
        assert counts.impl_repair_outcomes == {"repaired": 1}


class TestTotals:
    def test_totals_sum_the_rows_with_a_value(self) -> None:
        a = _impl("a", ticket="A-1", usage=_codex_impl_usage(repair=True))
        b = _impl(
            "b",
            ticket="B-1",
            usage=_codex_impl_usage(),
            friction=["impl_gate_repair:repaired"],
        )
        c = flow_session("c", ticket="C-1")
        events = [
            ledger_recorded("A-1", must_fix=[must_fix_entry("C1.4")]),
            ledger_recorded("B-1", must_fix=[must_fix_entry("C1.4")]),
            ledger_recorded("B-1", action="revision"),
        ]

        report = _build(completed=[a, b, c], dispatched=[a, b, c], events=events)
        totals = report.totals.stage_local

        assert totals.plan_rounds == 2
        assert totals.plan_revisions_recorded == 1
        assert totals.must_fix_by_rule_and_kind == {"C1.4/gap": 2}
        assert totals.impl_repair_turns == 2
        assert totals.impl_repair_outcomes == {"repaired": 1, "unknown": 1}
        assert report.tickets[2].stage_local.plan_rounds is None

    def test_totals_are_unknown_when_no_row_has_a_value(self) -> None:
        report = _build(completed=[flow_session("s")])

        assert report.totals.stage_local == StageLocalCounts()

    def test_sum_counts_of_nothing_is_unknown(self) -> None:
        assert sum_counts([]) == StageLocalCounts()


def test_no_identifier_or_text_reaches_the_output() -> None:
    events = [
        ledger_recorded(
            "SECRET-1",
            client="secret-client",
            must_fix=[must_fix_entry("C1.4", "SECRET kind text")],
            summary="SECRET summary",
        )
    ]
    s = flow_session(
        "secret-session",
        ticket="SECRET-1",
        client="secret-client",
        stage=Stage.IMPL,
        usage=_codex_impl_usage(repair=True),
        last_result={"friction_highlights": ["impl_gate_repair:repaired"]},
        started_at=WINDOW_START,
    )

    payload = flow_to_json(_build(completed=[s], dispatched=[s], events=events))

    text = json.dumps(payload)
    assert "secret" not in text.lower()
    assert all("SECRET" not in item for item in json_strings(payload))
