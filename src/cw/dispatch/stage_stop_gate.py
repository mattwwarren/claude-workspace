"""Park a ticket the dispatcher may not move past an operator stop (#4420).

The stage-advance seam (``dev_queue/lifecycle.py``) raises
:class:`~cw.stage_stops.StageStopHeldError` before it changes the row. The two
dispatch advance sites catch it and call this helper: the row stays at the
earlier stage, keeps its session and pages the operator at once. The
disposition is not a ``HOLD_DISPOSITIONS`` member, so the page is not buffered
into the digest and ``cw dev-queue drain --held`` cannot release it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.dev_queue import STAGE_STOP_HELD_DISPOSITION, transition_task_status
from cw.events import record_event
from cw.models import OrchestratorEventType, QueueItemStatus

if TYPE_CHECKING:
    from cw.models import TicketTask
    from cw.stage_stops import StageStopHeldError


def park_stage_stop(task: TicketTask, stop: StageStopHeldError) -> None:
    """Page for *stop*, then park *task* at its current stage. Saves nothing."""
    breadcrumbs = (
        f"{stop.key}: manual (from {stop.source}) stops lane '{task.lane}' before"
        f" {stop.target.value}. Release this one stop with `{stop.release_command}`."
    )
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": STAGE_STOP_HELD_DISPOSITION,
            "breadcrumbs": breadcrumbs,
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=STAGE_STOP_HELD_DISPOSITION,
        # BLOCKED_ON_USER assigns pr_url unconditionally; carry the row's link.
        pr_url=task.pr_url,
        # The worker finished its stage; only the operator's stop holds the row.
        unproductive=False,
    )
