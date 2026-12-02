"""CPU-time bounds for algorithmic (ReDoS / quadratic) guards (#4045).

A wall-clock ceiling on a regex or parser guard inflates with host load: the
process is runnable but not scheduled, and that delay lands in the wall figure.
At a load average of 70-100 a ~0.3 s linear run measured 2.2 s. Thread CPU time
excludes runnable-but-descheduled time, so an absolute ceiling in CPU seconds
keeps its meaning under load while a quadratic regression still costs seconds.

``time.thread_time`` rather than ``process_time``: a daemon thread left by an
earlier test in the same xdist worker would add its CPU to the process figure.
The guarded calls are single-threaded, so the thread clock is exact.

``clock`` is injectable so the helper's own self-tests are deterministic.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable


def cpu_seconds[T](
    fn: Callable[[], T], *, clock: Callable[[], float] = time.thread_time
) -> tuple[T, float]:
    """Call ``fn`` and return its result with the CPU seconds it consumed."""
    start = clock()
    result = fn()
    return result, clock() - start


def run_within_cpu_budget[T](
    fn: Callable[[], T],
    *,
    ceiling_s: float,
    clock: Callable[[], float] = time.thread_time,
) -> T:
    """Call ``fn``; fail unless it spent under ``ceiling_s`` CPU seconds."""
    result, spent = cpu_seconds(fn, clock=clock)
    assert spent < ceiling_s, f"CPU {spent:.3f}s >= ceiling {ceiling_s:.3f}s"
    return result
