"""Process liveness polling shared by the real-process tests (#4269).

No fixtures, so this module has no ``pytest_plugins`` entry.
"""

from __future__ import annotations

import time

import psutil

DEATH_DEADLINE_SECONDS = 10.0
DEATH_POLL_SECONDS = 0.05


def process_alive(pid: int) -> bool:
    """Portable liveness: the pid exists and is not an unreaped zombie."""
    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def wait_dead(pid: int, *, within: float = DEATH_DEADLINE_SECONDS) -> bool:
    """Poll until *pid* is dead, up to *within* seconds; the final verdict."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(DEATH_POLL_SECONDS)
    return not process_alive(pid)
