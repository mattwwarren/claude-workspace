"""Park a ticket whose plan cw could not copy before releasing it (#4600).

The stage-advance seam (``dev_queue/lifecycle.py``) raises
:class:`~cw.plan_copy.PlanCopyWriteError` before it changes the row. The row
stays at PLAN, uncharged, and ``cw dev-queue requeue`` retries the release. The
claim path parks with the same texts (``claim/plan_copy.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.dev_queue import transition_task_status
from cw.dev_queue.dispositions import PLAN_COPY_WRITE_FAILED_DISPOSITION
from cw.dev_queue.next_commands import dev_queue_command
from cw.events import record_event
from cw.models import OrchestratorEventType, QueueItemStatus

if TYPE_CHECKING:
    from cw.models import TicketTask
    from cw.plan_copy import PlanCopyWriteError


def write_failed_breadcrumbs(task: TicketTask, exc: PlanCopyWriteError) -> str:
    """What failed, where the ticket is held, and the retry command."""
    requeue = dev_queue_command("requeue", task)
    return (
        f"{exc.detail}; ticket held at stage '{task.stage.value}'. Fix the cw state"
        f" directory, then retry: {requeue}"
    )


def write_failed_reason(exc: PlanCopyWriteError) -> str:
    """The row's ``blocked_reason`` for this park."""
    return f"{PLAN_COPY_WRITE_FAILED_DISPOSITION}: {exc.detail}"


def park_plan_copy_write_failed(task: TicketTask, exc: PlanCopyWriteError) -> None:
    """Page for *exc*, then park *task* at its current stage. Saves nothing."""
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": PLAN_COPY_WRITE_FAILED_DISPOSITION,
            "breadcrumbs": write_failed_breadcrumbs(task, exc),
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=PLAN_COPY_WRITE_FAILED_DISPOSITION,
        # BLOCKED_ON_USER assigns pr_url unconditionally; carry the row's link.
        pr_url=task.pr_url,
        blocked_reason=write_failed_reason(exc),
        # The worker finished its stage; only cw's own write failed.
        unproductive=False,
    )
