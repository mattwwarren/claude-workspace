"""Tests for ``cw.queue_peek.ladder`` -- the WAIT / PEEK / STOP ladder."""

from __future__ import annotations

import pytest

from cw import queue_peek
from cw.models import Stage

# ---------------------------------------------------------------------------
# recommend / peek-stop ladder
# ---------------------------------------------------------------------------


class TestRecommend:
    def test_no_transcript_returns_peek(self) -> None:
        rec, reason = queue_peek.recommend(None, None, None, 1, has_timestamps=False)
        assert rec == "PEEK"
        assert "no transcript" in reason

    def test_merged_pr_idle_returns_stop(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_POST_PR_MIN + 1.0,
            pr_state="MERGED",
            sentinel_status=None,
            unproductive_attempts=1,
        )
        assert rec == "STOP"
        assert "merged" in reason.lower()

    def test_merged_pr_not_idle_returns_wait(self) -> None:
        """PR merged but worker still active → falls through to stall check."""
        rec, _ = queue_peek.recommend(
            idle_min=0.0,
            pr_state="MERGED",
            sentinel_status=None,
            unproductive_attempts=1,
        )
        # idle_min = 0.0, not > IDLE_POST_PR_MIN, so doesn't STOP — falls to stall check
        assert rec == "WAIT"

    def test_shipped_open_pr_healthy_returns_wait(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=2.0,
            pr_state="OPEN",
            sentinel_status="shipped",
            unproductive_attempts=1,
        )
        assert rec == "WAIT"
        assert "CI" in reason

    def test_shipped_open_pr_stalled_returns_peek(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state="OPEN",
            sentinel_status="shipped",
            unproductive_attempts=1,
        )
        assert rec == "PEEK"
        assert "CI" in reason

    def test_high_raw_attempts_low_unproductive_attempts_does_not_stop(self) -> None:
        """#1727 shape: a ticket can accumulate many raw claims (attempts)
        while making real progress on each one — the ladder's STOP-by-
        attempt-count branch must key off unproductive_attempts, not raw
        attempts, so an all-productive run is never advised STOP here."""
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=0,
        )
        assert rec != "STOP"
        assert "systemic" not in reason

    def test_high_unproductive_attempts_returns_stop(self) -> None:
        # idle_min load-bearing for the liveness gate (#2044) — must be
        # stale, not "demonstrably writing".
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
        )
        assert rec == "STOP"
        assert "systemic" in reason

    def test_long_idle_no_pr_returns_stop_or_peek(self) -> None:
        rec, _ = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=1,
        )
        assert rec == "STOP-OR-PEEK"

    def test_moderate_idle_no_pr_returns_peek(self) -> None:
        rec, _ = queue_peek.recommend(
            idle_min=queue_peek.IDLE_PEEK_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=1,
        )
        assert rec == "PEEK"

    def test_high_attempts_with_usage_limit_signal_does_not_stop(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            usage_limit_detected=True,
        )
        assert rec != "STOP"
        assert "usage-limit" in reason

    def test_high_attempts_without_usage_limit_signal_still_stops(self) -> None:
        """Regression guard for test_high_unproductive_attempts_returns_stop:
        omitting/False usage_limit_detected preserves the existing STOP
        behavior. idle_min load-bearing for the liveness gate (#2044)."""
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            usage_limit_detected=False,
        )
        assert rec == "STOP"
        assert "systemic" in reason

    def test_high_attempts_with_child_active_does_not_stop(self) -> None:
        """#2028 comment 4, Instance 2 (session da8f1b20): age_m 5.1, idle_m
        1.3, unproductive attempt 3 — STOP fired via the attempt-count arm
        even though idle_m was barely elevated, because that arm never
        consulted child activity. child_active=True must suppress it and
        fall through to _stall_check instead."""
        rec, reason = queue_peek.recommend(
            idle_min=1.3,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=3,
            child_active=True,
        )
        assert rec != "STOP"
        assert "systemic" not in reason

    def test_high_attempts_with_child_active_instance_3_does_not_stop(self) -> None:
        """#2028 comment 4, Instance 3 (session 7176f757): age_m 14.2,
        idle_m 9.0, unproductive attempt 4 — same arm, same gap."""
        rec, reason = queue_peek.recommend(
            idle_min=9.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=4,
            child_active=True,
        )
        assert rec != "STOP"
        assert "systemic" not in reason

    def test_high_attempts_without_child_active_still_stops(self) -> None:
        """Regression guard: omitting/False child_active preserves the
        existing STOP-by-attempt-count behavior — a genuinely wedged session
        with no active child must still be flagged. idle_min load-bearing
        for the liveness gate (#2044)."""
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            child_active=False,
        )
        assert rec == "STOP"
        assert "systemic" in reason


class TestReachedDeepStage:
    """_reached_deep_stage — pipeline-order gate for stage_high_water (#1361)."""

    def test_review_is_deep(self) -> None:
        assert queue_peek._reached_deep_stage(Stage.REVIEW) is True

    def test_finalize_is_deep(self) -> None:
        assert queue_peek._reached_deep_stage(Stage.FINALIZE) is True

    def test_impl_is_not_deep(self) -> None:
        assert queue_peek._reached_deep_stage(Stage.IMPL) is False

    def test_plan_is_not_deep(self) -> None:
        assert queue_peek._reached_deep_stage(Stage.PLAN) is False

    def test_harden_is_not_deep(self) -> None:
        assert queue_peek._reached_deep_stage(Stage.HARDEN) is False

    def test_none_is_not_deep(self) -> None:
        assert queue_peek._reached_deep_stage(None) is False

    def test_stage_order_is_pipeline_order_not_lexicographic(self) -> None:
        """_STAGE_ORDER must be pipeline order (HARDEN..FINALIZE), NOT the
        lexicographic order plain StrEnum '<' comparison would give — this
        documents the exact trap a naive '<'/'>' comparison would create."""
        order = queue_peek._STAGE_ORDER
        assert (
            order.index(Stage.HARDEN)
            < order.index(Stage.PLAN)
            < order.index(Stage.IMPL)
            < order.index(Stage.REVIEW)
            < order.index(Stage.FINALIZE)
        )
        # Plain StrEnum '<' is lexicographic on the string values and gives
        # the opposite (wrong) answer for this pair.
        assert (Stage.FINALIZE < Stage.HARDEN) is True


class TestScoreSessionStageHighWater:
    """_score_session's attempt-count STOP branch gated on stage_high_water
    (#1361): a ticket that demonstrably reached REVIEW or later falls
    through to the stall-check ladder instead of hard-stopping."""

    def test_high_attempts_with_deep_high_water_falls_through_not_stop(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            stage_high_water=Stage.REVIEW,
        )
        assert rec != "STOP"
        assert "systemic" not in reason

    def test_high_attempts_with_shallow_high_water_still_stops(self) -> None:
        # idle_min load-bearing for the liveness gate (#2044).
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            stage_high_water=Stage.IMPL,
        )
        assert rec == "STOP"
        assert "systemic" in reason

    def test_high_attempts_with_none_high_water_still_stops(self) -> None:
        # idle_min load-bearing for the liveness gate (#2044).
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            stage_high_water=None,
        )
        assert rec == "STOP"
        assert "systemic" in reason

    def test_merged_pr_stuck_stops_even_with_finalize_high_water(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=queue_peek.IDLE_POST_PR_MIN + 1.0,
            pr_state="MERGED",
            sentinel_status=None,
            unproductive_attempts=1,
            stage_high_water=Stage.FINALIZE,
        )
        assert rec == "STOP"
        assert "merged" in reason.lower()

    def test_grinding_but_idle_stalled_falls_through_to_nonwait(self) -> None:
        rec, _ = queue_peek.recommend(
            idle_min=queue_peek.IDLE_STALL_MIN + 1.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            stage_high_water=Stage.REVIEW,
        )
        assert rec == "STOP-OR-PEEK"

    def test_high_attempts_usage_limit_and_shallow_stage_falls_through(self) -> None:
        """The new usage_limit_detected flag and the existing stage_high_water
        gate don't double-negate or crash when both independently apply."""
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
            stage_high_water=Stage.IMPL,
            usage_limit_detected=True,
        )
        assert rec != "STOP"
        assert "systemic" not in reason


class TestLivenessGate:
    """_gate_stop_on_liveness — a single verdict-level check applied to every
    STOP-flavored recommendation, regardless of which _score_session arm
    proposed it (#2044)."""

    def test_high_attempts_live_idle_does_not_stop(self) -> None:
        """#2044 primary example (7c159163): idle_min=0.0, no child_active,
        unproductive-attempts arm fires — must be downgraded."""
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=5,
        )
        assert rec != "STOP"
        assert "unproductive attempt" in reason
        assert "indicates active writing" in reason

    def test_high_attempts_stale_idle_still_stops(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=20.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=5,
        )
        assert rec == "STOP"
        assert "systemic" in reason

    @pytest.mark.parametrize(
        ("idle_min", "expected"),
        [
            pytest.param(None, "STOP", id="no-signal-does-not-suppress"),
            pytest.param(queue_peek.IDLE_LIVE_MAX_MIN, "PEEK", id="at-threshold"),
            pytest.param(
                queue_peek.IDLE_LIVE_MAX_MIN + 0.1, "STOP", id="just-above-threshold"
            ),
        ],
    )
    def test_idle_boundary_on_the_retry_loop_arm(
        self, idle_min: float | None, expected: str
    ) -> None:
        """Unknown idle mirrors _reached_deep_stage: no signal keeps the STOP."""
        rec, _ = queue_peek.recommend(
            idle_min=idle_min,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=queue_peek.STOP_UNPRODUCTIVE_ATTEMPTS_MIN,
        )
        assert rec == expected

    def test_gate_does_not_touch_non_stop_verdicts(self) -> None:
        rec, reason = queue_peek.recommend(
            idle_min=0.0,
            pr_state=None,
            sentinel_status=None,
            unproductive_attempts=1,
        )
        assert rec in {"WAIT", "PEEK"}
        assert "indicates active writing" not in reason

    def test_gate_leaves_stall_check_stop_or_peek_unaffected(self) -> None:
        """_stall_check's STOP-OR-PEEK path already requires
        idle_min > IDLE_STALL_MIN (15) to fire — well above
        IDLE_LIVE_MAX_MIN (2.0), so the new gate is a no-op here."""
        idle_min = queue_peek.IDLE_STALL_MIN + 1.0
        pr_state = None
        direct_rec, direct_reason = queue_peek._stall_check(idle_min, pr_state, None)
        rec, reason = queue_peek.recommend(
            idle_min=idle_min,
            pr_state=pr_state,
            sentinel_status=None,
            unproductive_attempts=1,
        )
        assert rec == direct_rec == "STOP-OR-PEEK"
        assert reason == direct_reason


_WAIT_ON = "gate job `tests`"


class TestIdleOnlyVerdicts:
    """#4636: the ladder reads idle time and evidence, never age."""

    def test_no_assistant_activity_returns_peek(self) -> None:
        assert queue_peek.recommend(None, None, None, 1) == (
            "PEEK",
            "no assistant activity on record — verify session is alive",
        )

    @pytest.mark.parametrize("pr_state", ["OPEN", "CLOSED", "UNKNOWN"])
    def test_long_idle_with_pr_returns_peek_never_stop(self, pr_state: str) -> None:
        idle = queue_peek.IDLE_STALL_MIN + 1.0
        assert queue_peek.recommend(idle, pr_state, None, 1) == (
            "PEEK",
            f"idle 16min with PR {pr_state} — check the session",
        )

    def test_long_idle_with_pr_starts_above_the_threshold(self) -> None:
        rec, _ = queue_peek.recommend(queue_peek.IDLE_STALL_MIN, "OPEN", None, 1)
        assert rec == "WAIT"

    def test_short_idle_returns_wait(self) -> None:
        assert queue_peek.recommend(3.0, None, None, 1) == (
            "WAIT",
            "idle 3min — below the stall thresholds",
        )


class TestObservedWait:
    """#4636: an observed wait changes the idle verdicts and nothing else."""

    @pytest.mark.parametrize("idle_min", [16.0, 600.0])
    def test_idle_stall_is_a_peek_naming_the_wait(self, idle_min: float) -> None:
        assert queue_peek.recommend(idle_min, None, None, 1)[0] == "STOP-OR-PEEK"

        got = queue_peek.recommend(idle_min, None, None, 1, waiting_on=_WAIT_ON)

        assert got == (
            "PEEK",
            f"idle {idle_min:.0f}min, no PR — waiting on {_WAIT_ON}",
        )

    @pytest.mark.parametrize(
        ("idle_min", "pr_state", "attempts", "usage_limit", "expected"),
        [
            pytest.param(16.0, "MERGED", 1, False, "STOP", id="merged-pr"),
            pytest.param(16.0, None, 3, False, "STOP", id="retry-loop"),
            pytest.param(None, None, 3, False, "STOP", id="retry-loop-no-idle"),
            pytest.param(16.0, None, 3, True, "PEEK", id="retry-loop-usage-limit"),
            pytest.param(1.0, None, 3, False, "PEEK", id="retry-loop-live"),
            pytest.param(3.0, None, 1, False, "WAIT", id="below-thresholds"),
        ],
    )
    def test_other_verdicts_ignore_the_wait(
        self,
        idle_min: float | None,
        pr_state: str | None,
        attempts: int,
        usage_limit: bool,
        expected: str,
    ) -> None:
        plain = queue_peek.recommend(
            idle_min, pr_state, None, attempts, usage_limit_detected=usage_limit
        )
        assert plain[0] == expected

        waiting = queue_peek.recommend(
            idle_min,
            pr_state,
            None,
            attempts,
            usage_limit_detected=usage_limit,
            waiting_on=_WAIT_ON,
        )

        assert waiting == plain

    @pytest.mark.parametrize(
        ("idle_min", "pr_state", "status", "has_timestamps"),
        [
            pytest.param(16.0, "OPEN", None, True, id="idle-with-pr"),
            pytest.param(16.0, "OPEN", "shipped", True, id="shipped-pr-open"),
            pytest.param(None, None, None, True, id="no-activity"),
            pytest.param(None, None, None, False, id="no-timestamps"),
        ],
    )
    def test_other_idle_peeks_gain_the_wait(
        self,
        idle_min: float | None,
        pr_state: str | None,
        status: str | None,
        has_timestamps: bool,
    ) -> None:
        plain_rec, plain_reason = queue_peek.recommend(
            idle_min, pr_state, status, 1, has_timestamps=has_timestamps
        )
        assert plain_rec == "PEEK"

        got = queue_peek.recommend(
            idle_min,
            pr_state,
            status,
            1,
            has_timestamps=has_timestamps,
            waiting_on=_WAIT_ON,
        )

        assert got == ("PEEK", f"{plain_reason}; waiting on {_WAIT_ON}")

    def test_moderate_idle_names_the_wait(self) -> None:
        got = queue_peek.recommend(8.0, None, None, 1, waiting_on=_WAIT_ON)
        assert got == ("PEEK", f"idle 8min, no PR — waiting on {_WAIT_ON}")
