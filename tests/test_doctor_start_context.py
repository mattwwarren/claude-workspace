"""Leaf tests for the advisory ``start-context`` doctor check (#4102, RFC 0022 M2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cw.doctor.start_context import _check_start_context
from freezegun import freeze_time

from cw.doctor._shared import CheckResult
from cw.models import CwState, Session, SessionStatus, Stage
from cw.models.usage import SessionUsage, UsageState
from tests._shared.session_seeding import _make_daemon_session, _usage

_NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _usage_with_start_context(n: int | None) -> SessionUsage:
    return _usage(1, 1).model_copy(update={"start_context_tokens": n})


def _session(
    *,
    client: str = "acme",
    lane: str | None = "fast",
    stage: Stage | None = Stage.IMPL,
    start_context: int | None = 10_000,
    age_days: float = 1,
    completed: bool = True,
) -> Session:
    anchor = _NOW - timedelta(days=age_days)
    overrides: dict[str, object] = {
        "client": client,
        "lane": lane,
        "stage": stage,
        "usage": _usage_with_start_context(start_context),
        "started_at": anchor - timedelta(minutes=5),
    }
    if completed:
        overrides["status"] = SessionStatus.COMPLETED
        overrides["completed_at"] = anchor
    return _make_daemon_session(**overrides)


def _state(*sessions: Session) -> CwState:
    return CwState(sessions=list(sessions))


@freeze_time("2026-12-07T12:00:00Z")
class TestStartContextCheck:
    def test_state_none_is_skipped(self) -> None:
        assert _check_start_context(None) == [
            CheckResult("start-context", ok=True, detail="skipped: state did not load")
        ]

    def test_no_sessions_says_so(self) -> None:
        results = _check_start_context(CwState())

        assert len(results) == 1
        assert results[0].name == "start-context"
        assert results[0].ok is True
        assert results[0].warn is False
        assert "no recorded sessions" in results[0].detail

    @pytest.mark.parametrize(
        "session",
        [
            _session(start_context=None),
            _session(start_context=None).model_copy(update={"usage": None}),
            _session().model_copy(
                update={"usage": SessionUsage(state=UsageState.UNAVAILABLE)}
            ),
        ],
        ids=["start_context_none", "usage_none", "usage_unavailable"],
    )
    def test_sessions_without_start_context_do_not_count(
        self, session: Session
    ) -> None:
        results = _check_start_context(_state(session))

        assert len(results) == 1
        assert "no recorded sessions" in results[0].detail

    def test_one_line_per_client_lane_stage(self) -> None:
        state = _state(
            _session(client="acme", lane="fast", stage=Stage.IMPL),
            _session(client="acme", lane="fast", stage=Stage.IMPL),
            _session(client="acme", lane="fast", stage=Stage.IMPL),
            _session(client="acme", lane="fast", stage=Stage.PLAN),
            _session(client="beta", lane=None, stage=None),
        )

        names = [r.name for r in _check_start_context(state)]

        assert names == [
            "start-context/acme/fast/impl",
            "start-context/acme/fast/plan",
            "start-context/beta/none/unknown",
        ]

    def test_median_and_count_in_detail(self) -> None:
        state = _state(
            _session(start_context=10_000),
            _session(start_context=30_000),
            _session(start_context=20_000),
        )

        (result,) = _check_start_context(state)

        assert result.detail == (
            "median start context 20,000 tokens over 3 session(s) in the last 7d"
        )

    def test_even_count_median_is_rounded_int(self) -> None:
        state = _state(
            _session(start_context=10_001),
            _session(start_context=10_002),
        )

        (result,) = _check_start_context(state)

        assert result.detail == (
            "median start context 10,002 tokens over 2 session(s) in the last 7d"
        )

    def test_window_excludes_old_sessions(self) -> None:
        state = _state(
            _session(start_context=50_000, age_days=8),
            _session(start_context=7_000, age_days=6),
        )

        (result,) = _check_start_context(state)

        assert result.detail == (
            "median start context 7,000 tokens over 1 session(s) in the last 7d"
        )

    def test_window_anchor_falls_back_to_started_at(self) -> None:
        # Running session: no completed_at, so started_at anchors the window.
        recent = _make_daemon_session(
            client="acme",
            lane="fast",
            stage=Stage.IMPL,
            status=SessionStatus.ACTIVE,
            usage=_usage_with_start_context(4_000),
            started_at=_NOW - timedelta(days=2),
        )

        (result,) = _check_start_context(_state(recent))

        assert result.name == "start-context/acme/fast/impl"

    @pytest.mark.parametrize(
        "state",
        [
            CwState(),
            _state(_session(start_context=None)),
            _state(_session(start_context=9_000), _session(client="beta", stage=None)),
        ],
        ids=["empty", "no_start_context", "mixed"],
    )
    def test_every_line_is_ok_and_never_warns(self, state: CwState) -> None:
        results = _check_start_context(state)

        assert results
        assert all(r.ok is True and r.warn is False for r in results)
