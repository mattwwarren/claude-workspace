"""Operator-channel bridge state reset (#3976).

``cw.cw_operator_events`` keeps its subscriber list, cursors and next offset on
module objects, and ``cw.operator_attention`` keeps the process-wide stuck-scan
worker (the scan runs on its own thread; join it with
``cw.operator_attention.wait_for_stuck_scan``), so a test that drives
``poll_and_forward_operator_channel`` must reset them. Non-autouse
(``tests/test_shared_layer.py`` pins function-scope autouse fixtures to
``autouse_isolation``): opt in with
``pytestmark = pytest.mark.usefixtures("operator_channel_state")``.

The older private copies in ``test_cw_operator_events.py``,
``test_cw_operator_events_digest.py`` and ``test_channels_queue_events.py``
predate this module and are not migrated here.
"""

from __future__ import annotations

import sys
import threading
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator


def _clear_operator_bus() -> None:
    import cw.cw_operator_events as operator_mod

    with operator_mod._lock:
        operator_mod._subscribers.clear()
    with operator_mod._file_lock:
        operator_mod._event_offset[0] = 0


def stop_stuck_scan_thread() -> None:
    """Join the process-wide stuck-scan worker; fail if any scan thread survives."""
    module = sys.modules.get("cw.operator_attention")
    if module is None:
        return
    assert module._worker.stop(), "operator stuck-scan did not stop"
    alive = [t for t in threading.enumerate() if t.name == module._WORKER_NAME]
    assert not alive, f"operator-stuck-scan thread(s) still alive: {alive}"


@pytest.fixture
def operator_channel_state(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Empty bus state and a fresh stuck-scan worker, before and after the test.

    Stops the worker at teardown so neither a scan nor its thread outlives the
    test's tmp state.
    """
    from cw.cw_operator_events import broadcast
    from cw.operator_attention import PendingStuckScanner, StuckScanWorker

    _clear_operator_bus()
    worker = StuckScanWorker(PendingStuckScanner(), broadcast)
    monkeypatch.setattr("cw.operator_attention._worker", worker)
    yield
    assert worker.stop()
    _clear_operator_bus()
