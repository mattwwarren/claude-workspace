"""Process start-time reader shared by the liveness and loop-identity code.

Why a module of its own: ``cw.launch_marker`` imports
``cw.dispatch_loop_identity``, which needs this reader, so the reader cannot
live in ``launch_marker`` without closing an import cycle. This leaf imports
only ``psutil``.
"""

from __future__ import annotations

import psutil


def read_process_start_time_ns(pid: int) -> int | None:
    """Return the process start-time in ns, or None if unreadable.

    Uses ``psutil.Process(pid).create_time()`` (epoch seconds as a float) on all
    platforms — no ``/proc`` field parsing or ``sys.platform`` branch — so macOS
    and Linux share one code path (issue #921). The float is converted to integer
    nanoseconds to preserve the historical ``int | None`` contract. Returns None
    when the PID is gone or inaccessible — the caller treats None as "process not
    alive".
    """
    try:
        return int(psutil.Process(pid).create_time() * 1_000_000_000)
    except (psutil.Error, ValueError):
        return None
