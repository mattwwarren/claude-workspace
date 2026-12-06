"""Self-tests for ``tests/_shared/cpu_bounds.py`` (#4045).

Most cases drive the helper with a fake clock that the callable advances, so no
real CPU is burned and nothing is flaky. The two real-clock cases pin the
property the helper exists for: waiting is not counted, spinning is.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from tests._shared.cpu_bounds import cpu_seconds, run_within_cpu_budget

if TYPE_CHECKING:
    from collections.abc import Callable

_N = 420_000
_LINEAR_S_AT_N = 0.5
_QUADRATIC_S_AT_N = 16.0
_CEILING_S = 2.0
_K_LINEAR = _LINEAR_S_AT_N / _N
_K_QUADRATIC = _QUADRATIC_S_AT_N / (_N * _N)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _linear(clock: _FakeClock, n: int, factor: float = 1.0) -> Callable[[], int]:
    def run() -> int:
        clock.now += n * _K_LINEAR * factor
        return n

    return run


def _quadratic(clock: _FakeClock, n: int) -> Callable[[], int]:
    def run() -> int:
        clock.now += n * n * _K_QUADRATIC
        return n

    return run


def test_linear_cost_at_real_size_passes() -> None:
    clock = _FakeClock()
    assert (
        run_within_cpu_budget(_linear(clock, _N), ceiling_s=_CEILING_S, clock=clock)
        == _N
    )


def test_linear_cost_inflated_one_and_a_half_times_still_passes() -> None:
    clock = _FakeClock()
    run_within_cpu_budget(
        _linear(clock, _N, factor=1.5), ceiling_s=_CEILING_S, clock=clock
    )


def test_quadratic_cost_at_real_size_fails() -> None:
    clock = _FakeClock()
    with pytest.raises(AssertionError, match=r"CPU 16\.000s >= ceiling 2\.000s"):
        run_within_cpu_budget(_quadratic(clock, _N), ceiling_s=_CEILING_S, clock=clock)


def test_linear_passes_and_quadratic_fails_when_input_doubles() -> None:
    clock = _FakeClock()
    run_within_cpu_budget(_linear(clock, 2 * _N), ceiling_s=_CEILING_S, clock=clock)
    with pytest.raises(AssertionError):
        run_within_cpu_budget(
            _quadratic(clock, 2 * _N), ceiling_s=_CEILING_S, clock=clock
        )


def test_cost_exactly_at_ceiling_fails() -> None:
    clock = _FakeClock()

    def spend_exactly_ceiling() -> None:
        clock.now += _CEILING_S

    with pytest.raises(AssertionError):
        run_within_cpu_budget(spend_exactly_ceiling, ceiling_s=_CEILING_S, clock=clock)


def test_returns_the_callable_result() -> None:
    assert run_within_cpu_budget(lambda: "result", ceiling_s=1.0) == "result"


def test_cpu_seconds_reports_fake_clock_delta() -> None:
    clock = _FakeClock()
    clock.now = 5.0

    def advance() -> str:
        clock.now += 0.25
        return "done"

    result, spent = cpu_seconds(advance, clock=clock)
    assert result == "done"
    assert spent == pytest.approx(0.25)


def test_sleeping_is_not_counted_as_cpu() -> None:
    """Waiting is what host load inflates; the CPU figure must not include it."""
    _, spent = cpu_seconds(lambda: time.sleep(0.2))
    assert spent < 0.1


def test_spinning_is_counted_as_cpu() -> None:
    minimum_s = 0.02

    def spin() -> None:
        start = time.thread_time()
        while time.thread_time() - start < minimum_s:
            pass

    _, spent = cpu_seconds(spin)
    assert spent >= minimum_s
