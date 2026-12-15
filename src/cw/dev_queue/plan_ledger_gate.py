"""Plan findings ledger gate for the approved-draft fast paths (#4254).

A plan row whose ledger still holds an open blocking gap or decision must not
advance on an approval: ``approve``, the auto-adopt gate recipe and the
claim-time IMPL bypass all ask this leaf. A pending row goes back to PLAN only
when its PLAN lane can clear the ledger (a codex or claude-native lane, both of
which record plan reviews on it, RFC 0024 P8); a reviewed plan on any other
lane (opencode) is refused, not requeued, because no run on that lane could
clear it.

The ``cw.plan_ledger`` and ``cw.executor`` imports are deferred into the
functions: both reach back into ``cw.dev_queue``, whose ``__init__`` imports
``approval``, and ``approval`` imports this module.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from cw.dev_queue.next_commands import dev_queue_command
from cw.exceptions import ApproveGateError
from cw.models import CLAUDE_NATIVE_BACKEND, CODEX_BACKEND, Stage

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger(__name__)

PLAN_LEDGER_PENDING_KEY: Final = "plan_ledger_pending"
"""``approve_ticket`` result key: True iff the ledger caused the PLAN requeue."""


def plan_ledger_pending(task: TicketTask) -> bool:
    """True when the row's ledger holds blocking state, or cannot be read."""
    if task.plan_ledger_digest is None:
        return False
    from cw.plan_ledger import LedgerError, approval_pending, read_ledger

    try:
        ledger = read_ledger(task)
    except (LedgerError, OSError) as exc:
        _log.warning(
            "plan ledger unreadable, treated as pending ticket_id=%s client=%s"
            " error=%s",
            task.ticket_id,
            task.client,
            type(exc).__name__,
        )
        return True
    return ledger is not None and approval_pending(ledger)


#: The PLAN backends whose runs record plan reviews on the findings ledger.
_LEDGER_LANES: Final = frozenset({CODEX_BACKEND, CLAUDE_NATIVE_BACKEND})


def plan_lane_clears_ledger(task: TicketTask, client: ClientConfig) -> bool:
    """True when *task*'s PLAN lane records plan reviews on the ledger.

    The codex and claude-native lanes do; opencode runs no plan stations.
    """
    from cw.executor import resolve_executor_config

    return resolve_executor_config(Stage.PLAN, task, client).backend in _LEDGER_LANES


def plan_ledger_holds(
    task: TicketTask, client: ClientConfig, *, reviewed: Callable[[], bool]
) -> bool:
    """True iff the ledger sends this PLAN row back to PLAN; refuses a dead end."""
    if not plan_ledger_pending(task):
        return False
    if plan_lane_clears_ledger(task, client):
        return True
    if not reviewed():
        return False
    approve = dev_queue_command("approve", task)
    override = dev_queue_command("requeue", task, "--stage", Stage.IMPL.value)
    msg = (
        f"Cannot approve ticket '{task.ticket_id}': the plan findings ledger holds"
        " an open blocking finding or decision, or could not be read, and this"
        " row's PLAN lane has no plan-review lane that can clear it. Nothing was"
        " changed. Either set the lane's plan backend to codex or claude-native"
        " (`cw dev-queue move` only moves a PENDING row) and run"
        f" `{approve}` again, or override the ledger with `{override}` (needs a"
        " signed-off plan and no returned plan awaiting signature)."
    )
    raise ApproveGateError(msg)
