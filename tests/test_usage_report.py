"""Tests for the pure usage-report layer :mod:`cw.usage_report` (#3551)."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw import UNKNOWN_VERSION
from cw.event_archive_retention import EventHistory
from cw.exceptions import CwError
from cw.models import Session, SessionStatus, Stage
from cw.models.usage import (
    USAGE_UNKNOWN_MODEL,
    SessionUsage,
    TokenTotals,
    UsageStage,
    UsageState,
    UsageUnavailableReason,
)
from cw.usage_flow import FlowReport, build_flow_report
from cw.usage_flow_render import flow_to_json
from cw.usage_report import (
    CostState,
    UsageReport,
    UsageWindow,
    _is_path_like,
    build_usage_report,
    format_report,
    model_label,
    report_to_json,
    resolve_window,
    select_dispatched_sessions,
    select_sessions,
    sum_token_totals,
    window_anchor,
)
from tests._shared.session_seeding import (
    _make_claude_usage,
    _make_usage,
    _sess,
    _tot,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_START = datetime(2026, 12, 1, tzinfo=UTC)
_END = datetime(2026, 12, 8, tzinfo=UTC)
_MID = datetime(2026, 12, 4, 12, tzinfo=UTC)
_WINDOW = UsageWindow(start=_START, end=_END)

_TOKEN_KEYS = {
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
    "turns",
}

_COST_UNIT_KEYS = {
    "name",
    "uncached_input",
    "cache_write",
    "cache_read",
    "output",
    "applies_to",
}

_ATTRIBUTION_ROW_KEYS = {
    "stage",
    "sessions",
    "costed_sessions",
    "unweighted_sessions",
    "no_usage_sessions",
    "cost_units",
    "main_cost_units",
    "subagent_cost_units",
    "cost_share",
    "carry_cost_units",
    "carry_sessions",
    "carry_share",
    "subagent_share",
    "subagent_transcripts",
    "subagents_per_session",
    "tickets",
    "ticket_sessions",
    "sessions_per_ticket",
}

_UNIT_SUM_KEYS = (
    "cost_units",
    "main_cost_units",
    "subagent_cost_units",
    "carry_cost_units",
)

_ATTRIBUTION_TITLE = "Pipeline stage cost (input-token equivalents, not dollars):"


def _attribution_notes(carry: int, costed: int) -> list[str]:
    return [
        "  Weights: uncached input 1x, cache write 2x, cache read 0.1x, output 5x."
        " Every cache write is weighted at the one-hour 2x because the record"
        " does not split tiers.",
        '  Only Claude transcript records are weighted. "no ratios" and'
        ' "no usage" sessions are left out of cost and share figures, never'
        " counted as zero; n/a means nothing to compute from.",
        "  Cost includes subagent spend. Carry = start context x (2 + 0.1 x"
        f" (turns - 1)), estimated for {carry} of {costed} costed sessions;"
        " carry share is carry over their main-session cost.",
        "  Carry share is an upper-leaning estimate that can exceed 100% for a"
        " short session that starts on a warm cache. It is not clamped.",
        "  sessions/ticket counts every session with a ticket id, whatever its"
        " usage state; fix-agent and other unticketed sessions are left out.",
    ]


def _attribution_section(text: str) -> list[str]:
    """Lines from the attribution title up to the next blank line."""
    lines = text.splitlines()
    start = lines.index(_ATTRIBUTION_TITLE)
    end = next(
        (i for i in range(start, len(lines)) if not lines[i].strip()), len(lines)
    )
    return lines[start:end]


def _one(model: str = "m", inp: int = 100, out: int = 50) -> SessionUsage:
    return _make_usage(by_model={model: _tot(inp, out)})


def _build(sessions: list[Session], *, identifiers: bool = False) -> UsageReport:
    return build_usage_report(sessions, _WINDOW, include_identifiers=identifiers)


class TestResolveWindow:
    def test_days_default_anchored_on_now(self) -> None:
        now = datetime(2026, 12, 6, 12, tzinfo=UTC)
        window = resolve_window(now=now, days=None, since=None, until=None)
        assert window.end == now
        assert window.start == now - timedelta(days=7)

    def test_explicit_days(self) -> None:
        now = datetime(2026, 12, 6, 12, tzinfo=UTC)
        window = resolve_window(now=now, days=2, since=None, until=None)
        assert window.start == now - timedelta(days=2)

    def test_since_and_until_explicit(self) -> None:
        now = datetime(2026, 12, 20, tzinfo=UTC)
        window = resolve_window(now=now, days=None, since=_START, until=_END)
        assert (window.start, window.end) == (_START, _END)

    def test_until_defaults_to_now(self) -> None:
        now = datetime(2026, 12, 6, tzinfo=UTC)
        window = resolve_window(now=now, days=None, since=_START, until=None)
        assert window.end == now

    def test_until_not_after_since_raises_cwerror(self) -> None:
        with pytest.raises(CwError, match="until"):
            resolve_window(now=_END, days=None, since=_END, until=_START)
        with pytest.raises(CwError, match="until"):
            resolve_window(now=_END, days=None, since=_START, until=_START)

    def test_non_utc_offset_bounds_normalised_to_utc(self) -> None:
        since = datetime.fromisoformat("2026-12-01T00:00:00+14:00")
        until = datetime.fromisoformat("2026-12-05T00:00:00-05:00")
        window = resolve_window(now=_END, days=None, since=since, until=until)
        assert window.start == datetime(2026, 11, 30, 10, tzinfo=UTC)
        assert window.end == datetime(2026, 12, 5, 5, tzinfo=UTC)
        assert window.start.utcoffset() == timedelta(0)
        assert window.end.utcoffset() == timedelta(0)


class TestNaiveDatetimesReadAsUtc:
    """A naive value is UTC, not local time (checked under a +14:00 host zone)."""

    @pytest.fixture
    def plus14_host_zone(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        monkeypatch.setenv("TZ", "Pacific/Kiritimati")
        time.tzset()
        yield None
        monkeypatch.undo()
        time.tzset()

    def test_naive_window_bounds_read_as_utc(self, plus14_host_zone: None) -> None:
        window = resolve_window(
            now=_END,
            days=None,
            since=datetime.fromisoformat("2026-12-01T00:00:00"),
            until=datetime.fromisoformat("2026-12-05T00:00:00"),
        )
        assert window == UsageWindow(
            start=datetime(2026, 12, 1, tzinfo=UTC),
            end=datetime(2026, 12, 5, tzinfo=UTC),
        )

    def test_naive_session_anchor_read_as_utc(self, plus14_host_zone: None) -> None:
        naive = datetime.fromisoformat("2026-12-01T00:00:00")
        session = _sess("a", None, anchor=naive, completed_at=naive)
        assert window_anchor(session) == datetime(2026, 12, 1, tzinfo=UTC)


class TestWindowMembership:
    def test_start_inclusive_end_exclusive(self) -> None:
        at_start = _sess("a", _one(), anchor=_START)
        at_end = _sess("b", _one(), anchor=_END)
        just_before = _sess("c", _one(), anchor=_START - timedelta(seconds=1))
        chosen = select_sessions([at_start, at_end, just_before], _WINDOW)
        assert [s.id for s in chosen] == ["a"]

    def test_completed_at_wins_over_started_at(self) -> None:
        session = _sess("a", _one(), anchor=_MID, started_at=_START - timedelta(days=9))
        assert window_anchor(session) == _MID
        assert select_sessions([session], _WINDOW) == [session]

    def test_inflight_session_anchors_on_started_at(self) -> None:
        session = _sess(
            "a",
            None,
            status=SessionStatus.ACTIVE,
            started_at=_MID,
            completed_at=None,
        )
        assert window_anchor(session) == _MID
        assert select_sessions([session], _WINDOW) == [session]

    def test_out_of_window_excluded(self) -> None:
        old = _sess("a", _one(), anchor=_START - timedelta(days=30))
        assert select_sessions([old], _WINDOW) == []


class TestSessionCounts:
    def test_recorded_partial_unavailable_none_partition(self) -> None:
        sessions = [
            _sess("r", _one()),
            _sess(
                "p",
                _make_usage(
                    state=UsageState.PARTIAL,
                    by_model={"m": _tot(10, 5)},
                    unavailable_turns=2,
                ),
            ),
            _sess(
                "u",
                _make_usage(
                    state=UsageState.UNAVAILABLE,
                    unavailable_reason=UsageUnavailableReason.NO_OUTPUT,
                ),
            ),
            _sess("n", None),
        ]
        counts = _build(sessions).counts
        assert (
            counts.in_window,
            counts.recorded,
            counts.partial,
            counts.unavailable,
            counts.no_usage,
            counts.counted,
        ) == (4, 1, 1, 1, 1, 2)
        assert dict(counts.unavailable_by_reason) == {"no_output": 1}

    def test_unavailable_grouped_by_reason(self) -> None:
        sessions = [
            _sess(
                f"u{i}",
                _make_usage(state=UsageState.UNAVAILABLE, unavailable_reason=reason),
            )
            for i, reason in enumerate(
                [
                    UsageUnavailableReason.NO_OUTPUT,
                    UsageUnavailableReason.NO_OUTPUT,
                    UsageUnavailableReason.TURN_FAILED,
                ]
            )
        ]
        assert dict(_build(sessions).counts.unavailable_by_reason) == {
            "no_output": 2,
            "turn_failed": 1,
        }

    def test_unavailable_without_reason_is_unknown(self) -> None:
        session = _sess("u", _make_usage(state=UsageState.UNAVAILABLE))
        assert dict(_build([session]).counts.unavailable_by_reason) == {"unknown": 1}

    def test_partial_with_reason_not_in_unavailable_by_reason(self) -> None:
        session = _sess(
            "p",
            _make_usage(
                state=UsageState.PARTIAL,
                by_model={"m": _tot(1, 1)},
                unavailable_turns=1,
                unavailable_reason=UsageUnavailableReason.TURN_FAILED,
            ),
        )
        assert dict(_build([session]).counts.unavailable_by_reason) == {}

    def test_partial_unavailable_turns_summed(self) -> None:
        sessions = [
            _sess(
                f"p{n}",
                _make_usage(
                    state=UsageState.PARTIAL,
                    by_model={"m": _tot(1, 1)},
                    unavailable_turns=n,
                ),
            )
            for n in (2, 3)
        ]
        assert _build(sessions).counts.partial_unavailable_turns == 5

    def test_unavailable_and_none_add_zero_tokens_but_are_counted(self) -> None:
        sessions = [
            _sess("r", _one(inp=10, out=5)),
            _sess("u", _make_usage(state=UsageState.UNAVAILABLE)),
            _sess("n", None),
        ]
        report = _build(sessions)
        assert report.counts.in_window == 3
        assert report.grand is not None
        assert report.grand.input_tokens + report.grand.output_tokens == 15


class TestGrandTotal:
    def test_equals_sum_of_session_total_tokens(self) -> None:
        sessions = [
            _sess("a", _make_usage(by_model={"m1": _tot(10, 5), "m2": _tot(20, 1)})),
            _sess("b", _one(inp=7, out=3)),
        ]
        report = _build(sessions)
        expected = sum(s.usage.total_tokens or 0 for s in sessions if s.usage)
        assert report.grand is not None
        assert report.grand.input_tokens + report.grand.output_tokens == expected

    def test_includes_partial_tokens(self) -> None:
        session = _sess(
            "p",
            _make_usage(
                state=UsageState.PARTIAL,
                by_model={"m": _tot(40, 2)},
                unavailable_turns=1,
            ),
        )
        report = _build([session])
        assert report.grand is not None
        assert report.grand.input_tokens == 40

    def test_none_when_no_session_has_tokens(self) -> None:
        report = _build([_sess("n", None)])
        assert report.grand is None
        assert report.counts.counted == 0

    def test_subagents_excluded(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(10, 5)},
                subagents={"m": _tot(1000, 1000)},
            ),
        )
        report = _build([session])
        assert report.grand is not None
        assert report.grand.input_tokens == 10
        assert report_to_json(report)["includes_subagents"] is False


class TestByModel:
    def test_sums_all_token_fields_per_model(self) -> None:
        sessions = [
            _sess(
                "a",
                _make_usage(
                    by_model={
                        "m": _tot(100, 50, cached=40, write=10, reasoning=5, turns=2)
                    }
                ),
            ),
            _sess(
                "b",
                _make_usage(
                    by_model={"m": _tot(10, 5, cached=4, write=1, reasoning=2)}
                ),
            ),
        ]
        (row,) = _build(sessions).models
        assert row.model == "m"
        assert row.sessions == 2
        assert row.totals == TokenTotals(
            input_tokens=110,
            cached_input_tokens=44,
            cache_write_input_tokens=11,
            output_tokens=55,
            reasoning_tokens=7,
            turns=3,
        )

    def test_sorted_by_total_desc_then_name(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={
                    "zeta": _tot(10, 0),
                    "alpha": _tot(10, 0),
                    "big": _tot(500, 0),
                }
            ),
        )
        assert [r.model for r in _build([session]).models] == ["big", "alpha", "zeta"]

    def test_priced_uses_cost_breakdown_sum(self) -> None:
        sessions = [
            _sess("a", _one("m"), cost={"m": 1.25}),
            _sess("b", _one("m"), cost={"m": 0.5}),
        ]
        (row,) = _build(sessions).models
        assert row.cost_state is CostState.PRICED
        assert row.cost_usd == pytest.approx(1.75)
        assert row.priced_sessions == 2

    def test_unpriced_model_has_no_cost(self) -> None:
        (row,) = _build([_sess("a", _one("m"))]).models
        assert row.cost_state is CostState.UNPRICED
        assert row.cost_usd is None
        assert row.priced_sessions == 0

    def test_unknown_model_never_priced(self) -> None:
        (row,) = _build(
            [
                _sess(
                    "a",
                    _one(USAGE_UNKNOWN_MODEL),
                    cost={USAGE_UNKNOWN_MODEL: 1.0},
                )
            ]
        ).models
        assert row.model == USAGE_UNKNOWN_MODEL
        assert row.cost_state is CostState.UNPRICED
        assert row.cost_usd is None

    def test_partially_priced_model_is_partial_state_with_counts(self) -> None:
        sessions = [
            _sess("a", _one("m"), cost={"m": 2.0}),
            _sess("b", _one("m")),
        ]
        (row,) = _build(sessions).models
        assert row.cost_state is CostState.PARTIAL
        assert row.cost_usd == pytest.approx(2.0)
        assert (row.priced_sessions, row.sessions) == (1, 2)

    def test_cost_breakdown_key_absent_from_by_model_ignored(self) -> None:
        session = _sess("a", _one("m"), cost={"m": 1.0, "ghost": 99.0})
        report = _build([session])
        assert [r.model for r in report.models] == ["m"]
        assert report.models[0].cost_usd == pytest.approx(1.0)

    def test_row_sessions_counts_distinct_sessions_not_additive(self) -> None:
        sessions = [
            _sess("a", _make_usage(by_model={"m1": _tot(1, 1), "m2": _tot(1, 1)})),
            _sess("b", _one("m1")),
        ]
        report = _build(sessions)
        by_name = {r.model: r.sessions for r in report.models}
        assert by_name == {"m1": 2, "m2": 1}
        assert sum(by_name.values()) > report.counts.counted == 2


class TestByStage:
    def test_sums_in_enum_order(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(30, 6)},
                by_stage={
                    UsageStage.FIX: _tot(10, 2),
                    UsageStage.PLAN: _tot(20, 4),
                },
            ),
        )
        other = _sess(
            "b",
            _make_usage(
                by_model={"m": _tot(5, 1)},
                by_stage={UsageStage.PLAN: _tot(5, 1)},
            ),
        )
        stages = _build([session, other]).stages
        assert [r.stage for r in stages] == [UsageStage.PLAN, UsageStage.FIX]
        assert stages[0].totals.input_tokens == 25
        assert stages[0].sessions == 2
        assert stages[1].sessions == 1

    def test_stage_sum_equals_model_sum_for_codex_shaped_usage(self) -> None:
        sessions = [
            _sess(
                "a",
                _make_usage(
                    by_model={"m1": _tot(30, 6), "m2": _tot(4, 1)},
                    by_stage={
                        UsageStage.IMPL: _tot(24, 5),
                        UsageStage.REVIEW_ROLE: _tot(10, 2),
                    },
                ),
            )
        ]
        report = _build(sessions)
        model_sum = sum(
            r.totals.input_tokens + r.totals.output_tokens for r in report.models
        )
        stage_sum = sum(
            r.totals.input_tokens + r.totals.output_tokens for r in report.stages
        )
        assert model_sum == stage_sum == 41

    def test_only_stages_with_data(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(1, 1)},
                by_stage={UsageStage.IMPL: _tot(1, 1)},
            ),
        )
        assert [r.stage for r in _build([session]).stages] == [UsageStage.IMPL]


class TestModelLabel:
    def test_plain_model_passes(self) -> None:
        for raw in ("gpt-5.1-codex", "claude-opus-4-1", "llama3:8b", "m_1"):
            assert model_label(raw, include_identifiers=False) == raw

    def test_unknown_literal_passes_allowlist(self) -> None:
        assert model_label(USAGE_UNKNOWN_MODEL, include_identifiers=False) == "unknown"

    def test_path_like_or_slashed_model_becomes_other(self) -> None:
        for raw in ("/home/x/m.gguf", "acme/model", "-lead", "has space", ""):
            assert model_label(raw, include_identifiers=False) == "other"

    def test_include_identifiers_still_redacts_path_like_model(self) -> None:
        raw = "/home/x/m.gguf"
        assert model_label(raw, include_identifiers=True) == "other"

    def test_flag_off_non_allowlisted_non_path_merges_to_other(self) -> None:
        assert model_label("has space", include_identifiers=False) == "other"

    def test_flag_on_non_allowlisted_non_path_shows_raw(self) -> None:
        assert model_label("has space", include_identifiers=True) == "has space"

    def test_flag_on_allowlisted_shows_itself(self) -> None:
        assert model_label("gpt-5.1-codex", include_identifiers=True) == "gpt-5.1-codex"

    @pytest.mark.parametrize("raw", ["/", "a\\b", "~/x", "./x", "acme/model"])
    def test_is_path_like_true(self, raw: str) -> None:
        assert _is_path_like(raw) is True

    @pytest.mark.parametrize("raw", ["has space", "gpt-5.1-codex", "m_1", "unknown"])
    def test_is_path_like_false(self, raw: str) -> None:
        assert _is_path_like(raw) is False

    def test_reconciles_with_flag_on_and_path_like_model_present(self) -> None:
        sessions = [
            _sess("a", _make_usage(by_model={"/p/one.gguf": _tot(10, 1)})),
            _sess("b", _make_usage(by_model={"m": _tot(5, 1)})),
        ]
        report = _build(sessions, identifiers=True)
        assert {r.model: r.totals.input_tokens for r in report.models} == {
            "other": 10,
            "m": 5,
        }
        assert sum(r.totals.input_tokens for r in report.models) == 15

    def test_other_bucket_merges_rows_and_cost_state(self) -> None:
        sessions = [
            _sess(
                "a",
                _make_usage(
                    by_model={"/p/one.gguf": _tot(10, 1), "acme/two": _tot(20, 2)}
                ),
                cost={"/p/one.gguf": 1.0, "acme/two": 2.0},
            ),
            _sess("b", _make_usage(by_model={"acme/two": _tot(5, 1)})),
        ]
        report = _build(sessions)
        (row,) = report.models
        assert row.model == "other"
        assert row.totals.input_tokens == 35
        assert row.sessions == 2
        assert row.cost_state is CostState.PARTIAL
        assert row.priced_sessions == 1
        assert row.cost_usd == pytest.approx(3.0)

    def test_other_row_sessions_is_distinct_sessions_with_a_merged_model(self) -> None:
        session = _sess(
            "a",
            _make_usage(by_model={"/a": _tot(1, 1), "/b": _tot(1, 1), "m": _tot(1, 1)}),
        )
        rows = {r.model: r.sessions for r in _build([session]).models}
        assert rows == {"other": 1, "m": 1}

    def test_other_row_mixed_priced_unpriced_session_counts_unpriced(self) -> None:
        session = _sess(
            "a",
            _make_usage(by_model={"/a": _tot(1, 1), "/b": _tot(1, 1)}),
            cost={"/a": 5.0},
        )
        (row,) = _build([session]).models
        assert row.cost_state is CostState.UNPRICED
        assert row.cost_usd is None
        assert row.priced_sessions == 0

    def test_other_merge_does_not_change_grand_total(self) -> None:
        sessions = [
            _sess("a", _make_usage(by_model={"/a": _tot(10, 1), "m": _tot(3, 1)}))
        ]
        merged = _build(sessions)
        raw = _build(sessions, identifiers=True)
        assert merged.grand == raw.grand


class TestIdentifiers:
    def test_clients_and_tickets_absent_by_default(self) -> None:
        report = _build([_sess("a", _one())])
        assert report.clients is None
        assert report.tickets is None
        assert report.identifiers_included is False

    def test_clients_and_tickets_present_with_flag(self) -> None:
        sessions = [
            _sess("a", _one(inp=10, out=0), client="c1", name="c1/auto-dev/T-1"),
            _sess("b", _one(inp=20, out=0), client="c1", name="c1/auto-dev/T-2"),
            _sess("c", _one(inp=5, out=0), client="c2", name="c2/auto-dev/T-1"),
        ]
        report = _build(sessions, identifiers=True)
        assert report.clients is not None
        assert report.tickets is not None
        assert [(r.key, r.sessions) for r in report.clients] == [("c1", 2), ("c2", 1)]
        assert [(r.key, r.sessions) for r in report.tickets] == [("T-2", 1), ("T-1", 2)]
        assert report.tickets[1].totals.input_tokens == 15

    def test_unattributed_ticket_is_none_bucket(self) -> None:
        session = _sess("a", _one(), name="client-a/fix-T-9")
        report = _build([session], identifiers=True)
        assert report.tickets is not None
        assert [r.key for r in report.tickets] == [None]

    def test_group_rows_sorted_total_desc_then_key_none_last(self) -> None:
        sessions = [
            _sess("a", _one(inp=10, out=0), name="c/auto-dev/T-b"),
            _sess("b", _one(inp=10, out=0), name="c/auto-dev/T-a"),
            _sess("c", _one(inp=10, out=0), name="c/fix-T-x"),
            _sess("d", _one(inp=99, out=0), name="c/auto-dev/T-z"),
        ]
        report = _build(sessions, identifiers=True)
        assert report.tickets is not None
        assert [r.key for r in report.tickets] == ["T-z", "T-a", "T-b", None]

    def test_sessions_without_tokens_not_grouped(self) -> None:
        report = _build([_sess("n", None)], identifiers=True)
        assert report.clients == ()
        assert report.tickets == ()


class TestFormatReport:
    def test_no_price_marker_not_zero_dollars(self) -> None:
        text = format_report(_build([_sess("a", _one("m"))]))
        assert "no price" in text
        assert "$0.00" not in text

    def test_priced_text(self) -> None:
        text = format_report(_build([_sess("a", _one("m"), cost={"m": 1.5})]))
        assert "$1.50" in text

    def test_partial_price_text(self) -> None:
        sessions = [_sess("a", _one("m"), cost={"m": 2.0}), _sess("b", _one("m"))]
        assert "$2.00 (priced 1 of 2 sessions)" in format_report(_build(sessions))

    def test_unavailable_lines_name_reasons(self) -> None:
        sessions = [
            _sess(
                "a",
                _make_usage(
                    state=UsageState.UNAVAILABLE,
                    unavailable_reason=UsageUnavailableReason.TURN_FAILED,
                ),
            ),
            _sess("b", _make_usage(state=UsageState.UNAVAILABLE)),
            _sess("c", None),
            _sess(
                "d",
                _make_usage(
                    state=UsageState.PARTIAL,
                    by_model={"m": _tot(1, 1)},
                    unavailable_turns=3,
                ),
            ),
        ]
        text = format_report(_build(sessions))
        assert "turn_failed: 1" in text
        assert "unknown: 1" in text
        assert "no usage recorded: 1" in text
        assert "partial: 1 sessions (tokens counted; 3 turns reported no usage)" in text

    def test_no_stage_section_without_stage_data(self) -> None:
        text = format_report(_build([_sess("a", _one())]))
        assert "By stage" not in text
        assert "By model" in text

    def test_empty_window_message(self) -> None:
        text = format_report(_build([]))
        assert "no sessions in window" in text

    def test_no_counted_usage_message(self) -> None:
        text = format_report(_build([_sess("n", None)]))
        assert "no recorded usage in window" in text

    def test_subagent_footer(self) -> None:
        text = format_report(_build([_sess("a", _one())]))
        assert "subagent spend is not included" in text
        assert "dollars are per model only" in text

    def test_stage_rows_have_no_dollar_figure(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(1, 1)}, by_stage={UsageStage.IMPL: _tot(1, 1)}
            ),
            cost={"m": 7.0},
        )
        text = format_report(_build([session]))
        stage_section = text.split("By stage", 1)[1]
        assert "$" not in stage_section.split("subagent spend", 1)[0]

    def test_unattributed_ticket_renders_as_none_marker(self) -> None:
        text = format_report(
            _build([_sess("a", _one(), name="c/fix-T-1")], identifiers=True)
        )
        assert "(none)" in text
        assert "By ticket" in text

    def test_input_column_labelled_incl_cached(self) -> None:
        assert "input (incl. cached)" in format_report(_build([_sess("a", _one())]))


def _obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def _rows(payload: dict[str, object], key: str) -> list[dict[str, object]]:
    rows = payload[key]
    assert isinstance(rows, list)
    return [_obj(r) for r in rows]


class TestReportToJson:
    def test_stable_key_set(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(1, 1)}, by_stage={UsageStage.IMPL: _tot(1, 1)}
            ),
        )
        payload = report_to_json(_build([session]))
        assert set(payload) == {
            "schema_version",
            "window",
            "sessions",
            "totals",
            "includes_subagents",
            "identifiers_included",
            "by_model",
            "by_stage",
            "by_cw_version",
            "by_effort",
            "archived_files_not_shown",
            "attribution",
        }
        assert payload["schema_version"] == 1
        attribution = _obj(payload["attribution"])
        assert set(attribution) == {"cost_unit", "by_pipeline_stage", "total"}
        assert set(_obj(attribution["cost_unit"])) == _COST_UNIT_KEYS
        (stage_cost_row,) = _rows(attribution, "by_pipeline_stage")
        assert set(stage_cost_row) == _ATTRIBUTION_ROW_KEYS
        assert set(_obj(attribution["total"])) == _ATTRIBUTION_ROW_KEYS
        assert set(_obj(payload["sessions"])) == {
            "in_window",
            "recorded",
            "partial",
            "unavailable",
            "no_usage",
            "counted",
            "unavailable_by_reason",
            "partial_unavailable_turns",
        }
        assert set(_obj(payload["window"])) == {"start", "end"}
        assert set(_obj(payload["totals"])) == _TOKEN_KEYS
        model_row = _rows(payload, "by_model")[0]
        assert set(model_row) == {
            "model",
            "sessions",
            *_TOKEN_KEYS,
            "cost_usd",
            "cost_state",
            "priced_sessions",
        }
        stage_row = _rows(payload, "by_stage")[0]
        assert set(stage_row) == {"stage", "sessions", *_TOKEN_KEYS}

    def test_group_row_key_sets_with_flag(self) -> None:
        payload = report_to_json(_build([_sess("a", _one())], identifiers=True))
        assert payload["identifiers_included"] is True
        client_row = _rows(payload, "by_client")[0]
        ticket_row = _rows(payload, "by_ticket")[0]
        assert set(client_row) == {"client", "sessions", *_TOKEN_KEYS}
        assert set(ticket_row) == {"ticket", "sessions", *_TOKEN_KEYS}
        assert ticket_row["ticket"] == "T-a"

    def test_enums_serialized_as_strings_and_json_dumps_roundtrip(self) -> None:
        session = _sess(
            "a",
            _make_usage(
                by_model={"m": _tot(1, 1)}, by_stage={UsageStage.IMPL: _tot(1, 1)}
            ),
        )
        payload = report_to_json(_build([session]))
        decoded = json.loads(json.dumps(payload))
        assert decoded["by_stage"][0]["stage"] == "impl"
        assert decoded["by_model"][0]["cost_state"] == "unpriced"
        assert decoded["by_model"][0]["cost_usd"] is None
        assert decoded["window"]["start"] == "2026-12-01T00:00:00+00:00"

    def test_total_tokens_is_input_plus_output(self) -> None:
        payload = report_to_json(_build([_sess("a", _one(inp=7, out=3))]))
        assert _obj(payload["totals"])["total_tokens"] == 10

    def test_totals_null_when_nothing_counted(self) -> None:
        payload = report_to_json(_build([_sess("n", None)]))
        assert payload["totals"] is None
        assert payload["by_model"] == []

    def test_by_client_keys_only_with_flag(self) -> None:
        payload = report_to_json(_build([_sess("a", _one())]))
        assert "by_client" not in payload
        assert "by_ticket" not in payload

    def test_unattributed_ticket_is_json_null(self) -> None:
        payload = report_to_json(
            _build([_sess("a", _one(), name="c/fix-T-1")], identifiers=True)
        )
        assert _rows(payload, "by_ticket")[0]["ticket"] is None

    def test_archived_files_not_shown_carried(self) -> None:
        report = build_usage_report([], _WINDOW, archived_files_not_shown=3)
        assert report_to_json(report)["archived_files_not_shown"] == 3


def _review_mix() -> list[Session]:
    """A costed review session and an unavailable-only plan stage."""
    return [
        _sess(
            "c",
            _make_claude_usage(
                _tot(1000, 10, turns=2),
                start_context_tokens=100,
                subagents={"m": _tot(500, 0)},
                subagent_transcripts=2,
            ),
            stage=Stage.REVIEW,
        ),
        _sess(
            "u",
            _make_usage(state=UsageState.UNAVAILABLE, subagents={"m": _tot(9, 9)}),
            stage=Stage.PLAN,
        ),
    ]


class TestAttribution:
    def test_attribution_cost_unit_values(self) -> None:
        payload = report_to_json(_build([_sess("a", _one())]))
        cost_unit = _obj(_obj(payload["attribution"])["cost_unit"])
        assert cost_unit == {
            "name": "input_token_equivalent",
            "uncached_input": 1.0,
            "cache_write": 2.0,
            "cache_read": 0.1,
            "output": 5.0,
            "applies_to": "claude_transcript_records",
        }

    def test_attribution_title_and_notes_verbatim(self) -> None:
        text = format_report(_build(_review_mix()))
        section = _attribution_section(text)
        assert section[:6] == [_ATTRIBUTION_TITLE, *_attribution_notes(1, 1)]
        assert "By stage" not in "\n".join(section)
        header = section[6].split()
        assert header[:2] == ["stage", "sessions"]
        assert header[-1] == "sessions/ticket"
        assert [line.split()[0] for line in section[7:]] == ["plan", "review", "all"]

    def test_attribution_json_values(self) -> None:
        attribution = _obj(report_to_json(_build(_review_mix()))["attribution"])
        review = _rows(attribution, "by_pipeline_stage")[1]
        # main 1000 + 50, subagent 500; carry 100 * (2 + 0.1 * 1) = 210.
        assert review["stage"] == "review"
        assert review["main_cost_units"] == pytest.approx(1050)
        assert review["subagent_cost_units"] == pytest.approx(500)
        assert review["cost_units"] == pytest.approx(1550)
        assert review["carry_cost_units"] == pytest.approx(210)
        assert review["carry_share"] == pytest.approx(0.2)
        assert review["cost_share"] == pytest.approx(1.0)
        assert review["subagents_per_session"] == pytest.approx(2.0)
        total = _obj(attribution["total"])
        assert total["stage"] == "all"
        assert total["sessions"] == 2
        assert total["tickets"] == 2
        assert total["sessions_per_ticket"] == pytest.approx(1.0)

    def test_unavailable_only_stage_emits_json_null_unit_sums(self) -> None:
        payload = json.loads(json.dumps(report_to_json(_build(_review_mix()))))
        plan = payload["attribution"]["by_pipeline_stage"][0]
        assert plan["stage"] == "plan"
        for key in _UNIT_SUM_KEYS:
            assert plan[key] is None
        assert plan["cost_share"] is None
        assert plan["no_usage_sessions"] == 1
        assert plan["costed_sessions"] == 0

    def test_costed_rows_render_every_figure_under_its_column(self) -> None:
        section = _attribution_section(format_report(_build(_review_mix())))
        # Header names hold single spaces; columns are two or more apart.
        assert re.split(r"\s{2,}", section[6].strip()) == [
            "stage",
            "sessions",
            "costed",
            "no ratios",
            "no usage",
            "cost",
            "cost share",
            "carry share",
            "subagent share",
            "subagents/session",
            "tickets",
            "sessions/ticket",
        ]
        # cost 1000 + 10 * 5 main + 500 subagent; carry 210 of 1050 main;
        # subagent 500 of 1550; 2 transcripts over 1 costed session.
        costs = ["1,550", "100.0%", "20.0%", "32.3%", "2.0"]
        assert section[8].split() == ["review", "1", "1", "0", "0", *costs, "1", "1.0"]
        assert section[9].split() == ["all", "2", "1", "0", "1", *costs, "2", "1.0"]

    def test_unavailable_only_stage_renders_na(self) -> None:
        section = _attribution_section(format_report(_build(_review_mix())))
        plan = section[7].split()
        assert plan[0] == "plan"
        # stage, sessions, costed, no ratios, no usage, then cost and the shares.
        assert plan[1:5] == ["1", "0", "0", "1"]
        assert plan[5:10] == ["n/a"] * 5
        for cell in plan[5:10]:
            assert cell not in {"0", "0.0%", "0.0"}

    def test_attribution_prints_without_recorded_usage(self) -> None:
        report = _build([_sess("n", None, stage=Stage.REVIEW)])
        assert report.grand is None
        text = format_report(report)
        assert "no recorded usage in window" in text
        section = _attribution_section(text)
        assert section[1:6] == _attribution_notes(0, 0)
        assert [line.split()[0] for line in section[7:]] == ["review", "all"]

    def test_empty_window_has_no_attribution_section(self) -> None:
        text = format_report(_build([]))
        assert _ATTRIBUTION_TITLE not in text

    def test_footer_names_the_token_tables(self) -> None:
        text = format_report(_build([_sess("a", _one())]))
        assert text.endswith(
            "note: dollars are per model only; subagent spend is not included"
            " in the token tables"
        )


class TestPrivacy:
    def test_default_text_and_json_contain_no_seeded_identifier_strings(self) -> None:
        session = _sess(
            "sess-secret-id",
            _make_usage(
                by_model={"/home/secret/model.gguf": _tot(10, 5), "m": _tot(1, 1)},
                by_stage={UsageStage.IMPL: _tot(11, 6)},
                effort_levels=["/home/secret/effort"],
            ),
            name="secretclient/auto-dev/SECRET-77",
            client="secretclient",
            branch="feature/secret-branch",
            workspace_path=Path("/home/secret/workspace"),
            worktree_path=Path("/home/secret/worktree"),
            lane="secret-lane",
            stage=Stage.REVIEW,
        )
        report = _build([session])
        blob = format_report(report) + json.dumps(report_to_json(report))
        for needle in (
            "secretclient",
            "SECRET-77",
            "sess-secret-id",
            "secret-branch",
            "/home/secret",
            "secret-lane",
            "model.gguf",
        ):
            assert needle not in blob
        assert "other" in blob

    def test_flag_never_emits_paths_branches_or_session_names(self) -> None:
        session = _sess(
            "sess-secret-id",
            _make_usage(
                by_model={"m": _tot(100, 50)}, effort_levels=["/home/secret/effort"]
            ),
            name="secretclient/auto-dev/SECRET-77",
            client="secretclient",
            branch="feature/secret-branch",
            workspace_path=Path("/home/secret/workspace"),
            worktree_path=Path("/home/secret/worktree"),
            stage=Stage.REVIEW,
        )
        report = _build([session], identifiers=True)
        section = "\n".join(_attribution_section(format_report(report)))
        assert "secretclient" not in section
        assert "SECRET-77" not in section
        blob = format_report(report) + json.dumps(report_to_json(report))
        assert "secretclient" in blob
        assert "SECRET-77" in blob
        for needle in (
            "sess-secret-id",
            "secret-branch",
            "/home/secret",
            "secretclient/auto-dev",
        ):
            assert needle not in blob


def _effort(*levels: str, inp: int = 8, out: int = 2) -> SessionUsage:
    return _make_usage(by_model={"m": _tot(inp, out)}, effort_levels=levels)


def _run_groups(
    sessions: list[Session], key: str, *, identifiers: bool = False
) -> list[dict[str, object]]:
    return _rows(report_to_json(_build(sessions, identifiers=identifiers)), key)


class TestRunGroups:
    """``by_cw_version`` and ``by_effort`` (#4674)."""

    def test_rows_group_by_version_and_effort_with_every_token_key(self) -> None:
        usage = _make_usage(
            by_model={"m": _tot(20, 5, cached=9, write=4, reasoning=2, turns=3)},
            effort_levels=["high"],
        )
        sessions = [
            _sess("a", usage, cw_version="1.2.0"),
            _sess("b", _effort("high"), cw_version="1.2.0"),
            _sess("c", None, cw_version="1.2.0"),
            _sess("d", _effort("low", inp=1, out=1), cw_version="1.1.0"),
        ]
        tokens = {
            "input_tokens": 28,
            "cached_input_tokens": 9,
            "cache_write_input_tokens": 4,
            "output_tokens": 7,
            "reasoning_tokens": 2,
            "total_tokens": 35,
            "turns": 4,
        }

        versions = _run_groups(sessions, "by_cw_version")
        efforts = _run_groups(sessions, "by_effort")

        assert versions[0] == {
            "cw_version": "1.2.0",
            "sessions": 3,
            "counted_sessions": 2,
            **tokens,
        }
        assert [r["cw_version"] for r in versions] == ["1.2.0", "1.1.0"]
        assert efforts[0] == {
            "effort": "high",
            "sessions": 2,
            "counted_sessions": 2,
            **tokens,
        }
        assert [r["effort"] for r in efforts] == ["high", "low", None]

    def test_a_legacy_session_keeps_its_tokens_in_the_null_row(self) -> None:
        sessions = [
            _sess("old", _one(inp=10, out=5)),
            _sess("new", _effort("high"), cw_version="1.0.0"),
        ]

        for key, name in (("by_cw_version", "cw_version"), ("by_effort", "effort")):
            [row] = [r for r in _run_groups(sessions, key) if r[name] is None]
            assert row["sessions"] == 1
            assert row["counted_sessions"] == 1
            assert row["total_tokens"] == 15

    def test_a_group_with_nothing_counted_has_null_tokens(self) -> None:
        unavailable = _make_usage(
            state=UsageState.UNAVAILABLE, effort_levels=["medium"]
        )
        sessions = [_sess("u", unavailable, cw_version="1.0.0")]
        nulls = dict.fromkeys(_TOKEN_KEYS)

        assert _run_groups(sessions, "by_cw_version") == [
            {"cw_version": "1.0.0", "sessions": 1, "counted_sessions": 0, **nulls}
        ]
        assert _run_groups(sessions, "by_effort") == [
            {"effort": "medium", "sessions": 1, "counted_sessions": 0, **nulls}
        ]

    def test_row_order(self) -> None:
        """Tokens descending, null last within a tie, uncounted groups last."""
        sessions = [
            _sess("none", None, cw_version="1.0.0"),
            _sess("legacy", _one(inp=8, out=2)),
            _sess("two", _one(inp=8, out=2), cw_version="2.0.0"),
            _sess("three", _one(inp=20, out=10), cw_version="3.0.0"),
        ]

        rows = _run_groups(sessions, "by_cw_version")

        assert [r["cw_version"] for r in rows] == ["3.0.0", "2.0.0", None, "1.0.0"]

    def test_a_counted_group_with_zero_tokens_precedes_an_uncounted_one(self) -> None:
        sessions = [
            _sess("none", None, cw_version="1.0.0"),
            _sess("zero", _one(inp=0, out=0), cw_version="2.0.0"),
        ]

        rows = _run_groups(sessions, "by_cw_version")

        assert [(r["cw_version"], r["total_tokens"]) for r in rows] == [
            ("2.0.0", 0),
            ("1.0.0", None),
        ]

    def test_the_source_tree_sentinel_folds_into_the_null_row(self) -> None:
        sessions = [
            _sess("tree", _one(inp=1, out=1), cw_version=UNKNOWN_VERSION),
            _sess("old", _one(inp=1, out=1)),
        ]

        [row] = _run_groups(sessions, "by_cw_version")

        assert row["cw_version"] is None
        assert row["sessions"] == 2

    def test_two_levels_share_one_key_whatever_the_stored_order(self) -> None:
        sessions = [
            _sess("a", _effort("high", "medium")),
            _sess("b", _effort("medium", "high")),
        ]

        [row] = _run_groups(sessions, "by_effort")

        assert row["effort"] == "high+medium"
        assert row["sessions"] == 2

    def test_a_codex_shaped_record_has_unknown_effort(self) -> None:
        usage = _make_usage(
            by_model={"m": _tot(3, 1)}, by_stage={UsageStage.IMPL: _tot(3, 1)}
        )

        [row] = _run_groups([_sess("a", usage)], "by_effort")

        assert row["effort"] is None
        assert row["total_tokens"] == 4

    @pytest.mark.parametrize("identifiers", [False, True])
    def test_a_path_like_effort_shows_as_other(self, identifiers: bool) -> None:
        sessions = [_sess("a", _effort("/home/x/effort", "~/y"))]

        [row] = _run_groups(sessions, "by_effort", identifiers=identifiers)

        assert row["effort"] == "other"

    def test_a_non_allowlisted_effort_stays_other_with_identifiers(self) -> None:
        sessions = [_sess("a", _effort("two words"))]

        [row] = _run_groups(sessions, "by_effort", identifiers=True)

        assert row["effort"] == "other"

    def test_subagent_tokens_are_excluded(self) -> None:
        usage = _make_usage(
            by_model={"m": _tot(3, 1)},
            subagents={"m": _tot(1000, 1000)},
            effort_levels=["high"],
        )
        sessions = [_sess("a", usage, cw_version="1.0.0")]

        for key in ("by_cw_version", "by_effort"):
            [row] = _run_groups(sessions, key)
            assert row["total_tokens"] == 4

    def test_rows_reconcile_with_the_window_and_the_grand_total(self) -> None:
        sessions = [
            _sess("a", _effort("high"), cw_version="1.0.0"),
            _sess("b", _one(), cw_version="1.1.0"),
            _sess("c", None),
            _sess("d", _make_usage(state=UsageState.UNAVAILABLE), cw_version="1.2.0"),
        ]
        payload = report_to_json(_build(sessions))

        for key in ("by_cw_version", "by_effort"):
            rows = _rows(payload, key)
            assert sum(int(str(r["sessions"])) for r in rows) == len(sessions)
            totals = [r["total_tokens"] for r in rows if r["total_tokens"] is not None]
            assert (
                sum(int(str(t)) for t in totals)
                == _obj(payload["totals"])["total_tokens"]
            )

    def test_no_sessions_gives_empty_lists(self) -> None:
        payload = report_to_json(_build([]))

        assert payload["by_cw_version"] == []
        assert payload["by_effort"] == []


class TestSumTokenTotals:
    def test_sums_every_field(self) -> None:
        total = sum_token_totals(
            [_tot(1, 2, cached=3, write=4, reasoning=5, turns=6), _tot(1, 1, turns=1)]
        )
        assert total == TokenTotals(
            input_tokens=2,
            cached_input_tokens=3,
            cache_write_input_tokens=4,
            output_tokens=3,
            reasoning_tokens=5,
            turns=7,
        )

    def test_empty_is_zero(self) -> None:
        assert sum_token_totals([]) == TokenTotals()


def _flow(sessions: list[Session]) -> FlowReport:
    return build_flow_report(
        completed=sessions,
        dispatched=sessions,
        known_session_ids=frozenset(s.id for s in sessions),
        history=EventHistory(
            events=(),
            oldest=_START,
            spawned_session_ids=frozenset(s.id for s in sessions),
        ),
        window_start=_START,
        window_end=_END,
        orchestrator=None,
    )


class TestFlowSection:
    """The optional ``--flow`` section (#4244)."""

    def test_absent_flow_leaves_json_and_text_unchanged(self) -> None:
        report = _build([_sess("a", _one())])

        assert report.flow is None
        assert "flow" not in report_to_json(report)
        assert "Flow (" not in format_report(report)

    @pytest.mark.parametrize(
        "sessions",
        [
            pytest.param([], id="no-sessions"),
            pytest.param([_sess("a", None)], id="no-usage"),
            pytest.param([_sess("a", _one())], id="usage"),
        ],
    )
    def test_flow_key_and_section_on_every_path(self, sessions: list[Session]) -> None:
        report = build_usage_report(sessions, _WINDOW, flow=_flow(sessions))

        payload = report_to_json(report)
        assert payload["flow"] == flow_to_json(_flow(sessions))
        assert "Flow (" in format_report(report)


class TestSelectDispatchedSessions:
    def test_ticket_name_and_started_at_end_exclusive(self) -> None:
        inside = _sess("in", None, anchor=_START)
        at_end = _sess("end", None, anchor=_END)
        before = _sess("pre", None, anchor=_START - timedelta(seconds=1))
        fix = _sess("fix", None, name="client-a/fix-T-1")
        interactive = _sess("ui", None, name="client-a/impl")
        naive = _sess("naive", None, anchor=_MID.replace(tzinfo=None))
        completed_late = _sess(
            "late", None, started_at=_MID, completed_at=_END + timedelta(days=1)
        )

        picked = select_dispatched_sessions(
            [inside, at_end, before, fix, interactive, naive, completed_late], _WINDOW
        )

        assert [s.id for s in picked] == ["in", "naive", "late"]
