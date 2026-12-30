"""Tests for cw.dispatch_serve — in-process dispatch loop supervisor."""

from __future__ import annotations

import logging
import os
import signal
from unittest.mock import patch

import pytest

from cw.config import dispatch_loop_lock
from cw.dispatch_reexec import REEXEC_EXIT_CODE, SUPERVISOR_PID_ENV, ReexecControl
from cw.dispatch_serve import (
    _SERVE_BACKOFF_CAP_SECONDS,
    _SERVE_CRASH_WINDOW_SECONDS,
    _SERVE_HEALTHY_RUN_SECONDS,
    _SERVE_INITIAL_BACKOFF_SECONDS,
    _SERVE_MAX_CRASHES,
    _prune_crash_window,
    run_dispatch_serve,
)
from cw.exceptions import (
    ConfigValidationError,
    DispatchLoopLockedError,
    DispatchServeError,
    VersionDriftError,
)

# ---------------------------------------------------------------------------
# TestRunDispatchServeConstants
# ---------------------------------------------------------------------------


class TestRunDispatchServeConstants:
    def test_max_crashes(self) -> None:
        assert _SERVE_MAX_CRASHES == 5

    def test_crash_window(self) -> None:
        assert _SERVE_CRASH_WINDOW_SECONDS == 300

    def test_initial_backoff(self) -> None:
        assert _SERVE_INITIAL_BACKOFF_SECONDS == 5.0

    def test_backoff_cap(self) -> None:
        assert _SERVE_BACKOFF_CAP_SECONDS == 60.0

    def test_healthy_run(self) -> None:
        assert _SERVE_HEALTHY_RUN_SECONDS == 60.0


# ---------------------------------------------------------------------------
# TestPruneCrashWindow
# ---------------------------------------------------------------------------


class TestPruneCrashWindow:
    def test_empty_list(self) -> None:
        assert _prune_crash_window([], 1000.0) == []

    def test_all_inside_window(self) -> None:
        now = 1000.0
        times = [800.0, 850.0, 900.0]
        result = _prune_crash_window(times, now)
        assert result == times

    def test_all_outside_window(self) -> None:
        now = 1000.0
        times = [100.0, 200.0, 300.0]
        result = _prune_crash_window(times, now)
        assert result == []

    def test_boundary_exclusive(self) -> None:
        # cutoff = now - 300; exact-cutoff entry is kept (>= is inclusive)
        now = 1000.0
        cutoff = now - _SERVE_CRASH_WINDOW_SECONDS  # 700.0
        times = [cutoff - 1, cutoff, cutoff + 1]
        result = _prune_crash_window(times, now)
        assert result == [cutoff, cutoff + 1]

    def test_mixed(self) -> None:
        now = 1000.0
        inside = [750.0, 900.0]
        outside = [100.0, 699.9]
        result = _prune_crash_window(outside + inside, now)
        assert sorted(result) == sorted(inside)


# ---------------------------------------------------------------------------
# TestRunDispatchServeCleanExit
# ---------------------------------------------------------------------------


class TestRunDispatchServeCleanExit:
    def test_clean_return_exits_without_restart(self) -> None:
        """A normal return from run_dispatch_loop should stop the supervisor."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1

        with patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop):
            run_dispatch_serve()

        assert call_count == 1

    def test_keyboard_interrupt_exits_cleanly(self) -> None:
        """KeyboardInterrupt from the loop propagates as a clean stop."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            raise KeyboardInterrupt

        with patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop):
            run_dispatch_serve()

        assert call_count == 1

    def test_system_exit_propagates(self) -> None:
        """SystemExit raised inside the loop is re-raised by the supervisor."""

        def _fake_loop(**_kwargs: object) -> None:
            raise SystemExit(42)

        with (
            pytest.raises(SystemExit) as exc_info,
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
        ):
            run_dispatch_serve()

        assert exc_info.value.code == 42

    def test_kwargs_forwarded_to_loop(self) -> None:
        """All kwargs are forwarded to run_dispatch_loop."""
        captured: list[dict[str, object]] = []

        def _fake_loop(**kwargs: object) -> None:
            captured.append(dict(kwargs))

        with patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop):
            run_dispatch_serve(
                max_parallel=3,
                use_plan=True,
                parent="sess-abc",
                emit=print,
                auto_ff=False,
                client="acme",
            )

        assert len(captured) == 1
        kw = captured[0]
        assert kw["max_parallel"] == 3
        assert kw["use_plan"] is True
        assert kw["parent"] == "sess-abc"
        assert kw["emit"] is print
        assert kw["auto_ff"] is False
        assert kw["client"] == "acme"


# ---------------------------------------------------------------------------
# TestRunDispatchServeCrashRestart
# ---------------------------------------------------------------------------


class TestRunDispatchServeCrashRestart:
    def test_crash_triggers_restart(self) -> None:
        """A single crash is followed by one restart then clean exit."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                msg = "boom"
                raise RuntimeError(msg)
            # Second call returns cleanly.

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
        ):
            run_dispatch_serve()

        assert call_count == 2

    def test_max_restarts_zero_exits_on_first_crash(self) -> None:
        """max_restarts=0 means no restarts — give up after the first crash."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "bang"
            raise RuntimeError(msg)

        with (
            pytest.raises(DispatchServeError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
        ):
            run_dispatch_serve(max_restarts=0)

        assert call_count == 1

    def test_max_restarts_one_allows_one_restart(self) -> None:
        """max_restarts=1 allows exactly 1 restart before giving up."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "crash"
            raise RuntimeError(msg)

        with (
            pytest.raises(DispatchServeError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
        ):
            run_dispatch_serve(max_restarts=1)

        assert call_count == 2

    def test_error_logged_on_crash(self, caplog: pytest.LogCaptureFixture) -> None:
        """An ERROR log is emitted on each crash."""
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                msg = "oops"
                raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            caplog.at_level(logging.ERROR, logger="cw.dispatch_serve"),
        ):
            run_dispatch_serve()

        assert any("crashed" in r.message for r in caplog.records)

    @pytest.mark.parametrize(
        ("error", "suffix"),
        [
            pytest.param(
                ConfigValidationError("orchestrator.yaml: 'old_key' was removed"),
                ": orchestrator.yaml: 'old_key' was removed",
                id="config-error-named",
            ),
            pytest.param(RuntimeError("free text"), "", id="other-error-not-named"),
        ],
    )
    def test_crash_line_names_only_a_config_error(
        self, caplog: pytest.LogCaptureFixture, error: Exception, suffix: str
    ) -> None:
        """#4597: a rejected config key is named; the retry is unchanged."""
        outcomes: list[Exception | None] = [error, None]

        def _fake_loop(**_kwargs: object) -> None:
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
            caplog.at_level(logging.ERROR, logger="cw.dispatch_serve"),
        ):
            run_dispatch_serve()

        assert outcomes == []
        assert caplog.messages == [
            f"dispatch_serve: loop crashed (restart #1, run_duration=0.0s){suffix}"
        ]


# ---------------------------------------------------------------------------
# TestRunDispatchServeBackoff
# ---------------------------------------------------------------------------


class TestRunDispatchServeBackoff:
    def test_initial_backoff(self) -> None:
        """First crash sleeps for _SERVE_INITIAL_BACKOFF_SECONDS."""
        sleep_calls: list[float] = []
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                msg = "first crash"
                raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
        ):
            run_dispatch_serve()

        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS)

    def test_backoff_doubles_on_second_crash(self) -> None:
        """Second crash waits double the initial backoff."""
        sleep_calls: list[float] = []
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                msg = "crash"
                raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
        ):
            run_dispatch_serve()

        assert len(sleep_calls) == 2
        # First sleep = initial (5s), second sleep = initial * 2 (10s)
        assert sleep_calls[0] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS)
        assert sleep_calls[1] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS * 2)

    def test_backoff_capped(self) -> None:
        """Backoff never exceeds _SERVE_BACKOFF_CAP_SECONDS."""
        sleep_calls: list[float] = []
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            # Crash until we've recorded enough sleeps to reach the cap.
            # With initial=5, doublings: 5, 10, 20, 40, 60, 60...
            if call_count <= 6:
                msg = "crash"
                raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
            patch("cw.dispatch_serve.time.time", return_value=0.0),
            patch(
                "cw.dispatch_serve._prune_crash_window",
                side_effect=lambda times, _now: times[-3:],  # keep < 5 to avoid cap
            ),
        ):
            run_dispatch_serve()

        assert all(s <= _SERVE_BACKOFF_CAP_SECONDS for s in sleep_calls)
        # At least one sleep should have hit the cap (60.0)
        assert any(s == pytest.approx(_SERVE_BACKOFF_CAP_SECONDS) for s in sleep_calls)

    def test_healthy_run_resets_backoff(self) -> None:
        """After a healthy run (>= _SERVE_HEALTHY_RUN_SECONDS), backoff resets."""
        sleep_calls: list[float] = []
        call_count = 0
        # Call 1: short crash (0.5s) → sleep initial (5s), backoff → 10s
        # Call 2: healthy crash (70s) → sleep 10s, backoff resets → 5s
        # Call 3: short crash (0.5s) → sleep 5s (reset confirmed), backoff → 10s
        # Call 4: clean return → exit
        monotonic_times = [
            0.0,
            0.5,  # call 1: 0.5s run → crash
            0.0,
            70.0,  # call 2: 70s run → crash (healthy, resets backoff)
            0.0,
            0.5,  # call 3: 0.5s run → crash (backoff should be 5s after reset)
            0.0,
            0.0,  # call 4: clean return
        ]
        monotonic_iter = iter(monotonic_times)

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count <= 3:
                msg = "crash"
                raise RuntimeError(msg)
            # Call 4 returns cleanly

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch(
                "cw.dispatch_serve.time.monotonic",
                side_effect=monotonic_iter,
            ),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
            patch("cw.dispatch_serve.time.time", return_value=0.0),
            patch(
                "cw.dispatch_serve._prune_crash_window",
                side_effect=lambda times, _now: times[-3:],
            ),
        ):
            run_dispatch_serve()

        # crash 1 (short 0.5s):   sleep initial=5.0, backoff → 10.0
        # crash 2 (healthy 70s):  sleep 10.0,        backoff resets → 5.0
        # crash 3 (short 0.5s):   sleep 5.0 (reset), backoff → 10.0
        assert len(sleep_calls) == 3
        assert sleep_calls[0] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS)
        assert sleep_calls[1] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS * 2)
        assert sleep_calls[2] == pytest.approx(_SERVE_INITIAL_BACKOFF_SECONDS)

    def test_no_backoff_reset_below_healthy_threshold(self) -> None:
        """Runs shorter than _SERVE_HEALTHY_RUN_SECONDS do NOT reset backoff."""
        sleep_calls: list[float] = []
        call_count = 0
        monotonic_times = [
            0.0,
            0.1,  # call 1: 0.1s run → crash
            0.0,
            59.9,  # call 2: 59.9s run → crash (just below healthy threshold)
            0.0,
            0.0,  # call 3: clean exit
        ]
        monotonic_iter = iter(monotonic_times)

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                msg = "crash"
                raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch(
                "cw.dispatch_serve.time.monotonic",
                side_effect=monotonic_iter,
            ),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
            patch("cw.dispatch_serve.time.time", return_value=0.0),
            patch(
                "cw.dispatch_serve._prune_crash_window",
                side_effect=lambda times, _now: times[-3:],
            ),
        ):
            run_dispatch_serve()

        # Both runs were unhealthy; backoff must keep doubling
        assert sleep_calls[1] == pytest.approx(sleep_calls[0] * 2)


# ---------------------------------------------------------------------------
# TestRunDispatchServeCrashCap
# ---------------------------------------------------------------------------


class TestRunDispatchServeCrashCap:
    def test_fifth_crash_in_window_triggers_exit(self) -> None:
        """5 crashes in the window hits the cap and exits with code 1."""
        call_count = 0
        real_times = [float(i) for i in range(20)]
        time_iter = iter(real_times)

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "crash"
            raise RuntimeError(msg)

        with (
            pytest.raises(DispatchServeError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.time", side_effect=time_iter),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
        ):
            run_dispatch_serve()

        assert call_count == _SERVE_MAX_CRASHES

    def test_crash_outside_window_does_not_count(self) -> None:
        """Crashes older than the window don't count toward the cap."""
        call_count = 0
        # Time jumps 400s between crashes (outside the 300s window).
        current_time = 0.0

        def _fake_time() -> float:
            return current_time

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count, current_time
            call_count += 1
            if call_count <= 3:
                current_time += 400.0  # well outside the window
                msg = "crash"
                raise RuntimeError(msg)
            # 4th call returns cleanly

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.time", side_effect=_fake_time),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
        ):
            run_dispatch_serve()  # Should NOT exit(1)

        assert call_count == 4

    def test_critical_log_on_crash_cap(self, caplog: pytest.LogCaptureFixture) -> None:
        """CRITICAL log is emitted when the crash cap is hit."""
        call_count = 0
        real_times = [float(i) for i in range(20)]
        time_iter = iter(real_times)

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "crash"
            raise RuntimeError(msg)

        with (
            pytest.raises(DispatchServeError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.time", side_effect=time_iter),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
            caplog.at_level(logging.CRITICAL, logger="cw.dispatch_serve"),
        ):
            run_dispatch_serve()

        assert any("giving up" in r.message for r in caplog.records)

    def test_critical_log_on_max_restarts(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """CRITICAL log is emitted when max_restarts is exhausted."""

        def _fake_loop(**_kwargs: object) -> None:
            msg = "crash"
            raise RuntimeError(msg)

        with (
            pytest.raises(DispatchServeError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.time", return_value=0.0),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
            caplog.at_level(logging.CRITICAL, logger="cw.dispatch_serve"),
        ):
            run_dispatch_serve(max_restarts=0)

        assert any("max_restarts" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# TestVersionDriftError
# ---------------------------------------------------------------------------


class TestVersionDriftError:
    """VersionDriftError exits cleanly without incrementing the crash counter."""

    def test_version_drift_exits_without_crash_count(self) -> None:
        """VersionDriftError causes run_dispatch_serve to return, not loop.

        max_restarts=0 means any real crash immediately raises DispatchServeError.
        Returning cleanly from a VersionDriftError proves the crash counter was
        never incremented — the external supervisor handles the process restart.
        """
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "version drift"
            raise VersionDriftError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            patch("cw.dispatch_serve.time.monotonic", return_value=0.0),
        ):
            run_dispatch_serve(max_restarts=0)  # must not raise

        assert call_count == 1


# ---------------------------------------------------------------------------
# TestRunDispatchServeSingletonLock — #1362 dispatch-loop singleton lock
# ---------------------------------------------------------------------------


class TestRunDispatchServeSingletonLock:
    """serve fails fast on DispatchLoopLockedError and forwards ``force`` (#1362)."""

    def test_dispatch_loop_locked_error_propagates_without_restart(self) -> None:
        """A DispatchLoopLockedError fails fast — no retry/backoff, no swallow."""
        call_count = 0
        sleep_calls: list[float] = []

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "dispatch loop already running (pid 999999: cw dev-queue run)"
            raise DispatchLoopLockedError(msg)

        with (
            pytest.raises(DispatchLoopLockedError),
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep", side_effect=sleep_calls.append),
        ):
            run_dispatch_serve()

        assert call_count == 1
        assert sleep_calls == []

    def test_force_forwarded_to_every_restart(self) -> None:
        """force=True is forwarded into every run_dispatch_loop call across restarts."""
        captured_force: list[object] = []
        call_count = 0

        def _fake_loop(**kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            captured_force.append(kwargs.get("force"))
            if call_count == 1:
                msg = "crash"
                raise RuntimeError(msg)
            # Second call returns cleanly.

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
        ):
            run_dispatch_serve(force=True)

        assert call_count == 2
        assert captured_force == [True, True]

    def test_no_deadlock_against_own_previous_iteration_on_restart(self) -> None:
        """A crashed iteration releases the lock before the supervisor restarts.

        Uses the REAL ``dispatch_loop_lock()`` inside the fake loop: the first
        call raises while holding the lock, the second must be able to acquire
        it again — proving the crash path released it (no self-deadlock).
        """
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            with dispatch_loop_lock():
                if call_count == 1:
                    msg = "crash"
                    raise RuntimeError(msg)
                # Second call acquires cleanly and returns.

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
        ):
            run_dispatch_serve()

        assert call_count == 2


# ---------------------------------------------------------------------------
# TestSupervisedReexec — the child side of `serve --supervised` (#3726)
# ---------------------------------------------------------------------------


class TestSupervisedReexec:
    """A supervised child exits 75 at an idle point; unsupervised is unchanged."""

    @pytest.fixture
    def supervised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SUPERVISOR_PID_ENV, str(os.getppid()))

    @pytest.fixture(autouse=True)
    def _unsupervised_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SUPERVISOR_PID_ENV, raising=False)

    @pytest.mark.usefixtures("supervised")
    def test_supervised_loop_return_after_sighup_exits_ex_tempfail(self) -> None:
        def _fake_loop(**kwargs: object) -> None:
            control = kwargs["reexec"]
            assert isinstance(control, ReexecControl)
            control.request(signal.SIGHUP, None)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            pytest.raises(SystemExit) as info,
        ):
            run_dispatch_serve()
        assert info.value.code == REEXEC_EXIT_CODE

    @pytest.mark.usefixtures("supervised")
    def test_supervised_version_drift_exits_ex_tempfail_without_sleep(self) -> None:
        def _fake_loop(**_kwargs: object) -> None:
            msg = "version drift"
            raise VersionDriftError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep") as sleep,
            pytest.raises(SystemExit) as info,
        ):
            run_dispatch_serve()
        assert info.value.code == REEXEC_EXIT_CODE
        sleep.assert_not_called()

    def test_unsupervised_version_drift_unchanged_sleeps_and_returns(self) -> None:
        def _fake_loop(**_kwargs: object) -> None:
            msg = "version drift"
            raise VersionDriftError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep") as sleep,
        ):
            run_dispatch_serve()
        sleep.assert_called_once_with(_SERVE_INITIAL_BACKOFF_SECONDS)

    @pytest.mark.usefixtures("supervised")
    def test_sighup_during_crash_backoff_exits_without_reentering_loop(self) -> None:
        controls: list[ReexecControl] = []

        def _fake_loop(**kwargs: object) -> None:
            control = kwargs["reexec"]
            assert isinstance(control, ReexecControl)
            controls.append(control)
            msg = "crash"
            raise RuntimeError(msg)

        def _sleep(_seconds: float) -> None:
            controls[-1].request(signal.SIGHUP, None)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep", side_effect=_sleep),
            pytest.raises(SystemExit) as info,
        ):
            run_dispatch_serve()
        assert info.value.code == REEXEC_EXIT_CODE
        assert len(controls) == 1

    def test_reexec_kwarg_passed_only_when_supervised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[dict[str, object]] = []

        def _fake_loop(**kwargs: object) -> None:
            captured.append(dict(kwargs))

        with patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop):
            run_dispatch_serve()
            monkeypatch.setenv(SUPERVISOR_PID_ENV, str(os.getppid()))
            run_dispatch_serve()
        assert "reexec" not in captured[0]
        assert isinstance(captured[1]["reexec"], ReexecControl)
        assert {k: v for k, v in captured[1].items() if k != "reexec"} == captured[0]

    @pytest.mark.usefixtures("supervised")
    def test_supervised_crash_budget_still_enforced_in_child(self) -> None:
        call_count = 0

        def _fake_loop(**_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            msg = "crash"
            raise RuntimeError(msg)

        with (
            patch("cw.dispatch_serve.run_dispatch_loop", _fake_loop),
            patch("cw.dispatch_serve.time.sleep"),
            pytest.raises(DispatchServeError),
        ):
            run_dispatch_serve(max_restarts=1)
        assert call_count == 2
