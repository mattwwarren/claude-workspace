"""The scope-drift decision view for ``cw dev-queue show`` (#3772).

A row parked ``plan_scope_drift`` at IMPL is waiting on one decision: approve
the new paths. This module names who makes it (the operator session by default,
a human only on an explicit opt-in gate, ADR-0020), which paths a verified
grant already carries, which paths are new, and the command that records the
decision. It runs no git and never raises on a malformed park.

An adopted park a recovery can act on also lists the zero-grant actions open on
it (#4042). A park restored by an invalidated retry points at its guarded grant
or at ``show``, never at an unguarded one. Everything here reads files only: no
lock, no write, no subprocess.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Final, Literal

import yaml

from cw.dev_queue.next_commands import (
    SCOPE_DRIFT_PATHS_PLACEHOLDER,
    dev_queue_command,
    row_carries_human_opt_in,
)
from cw.dev_queue.scope_drift_guard import is_scope_drift_park, scope_park_snapshot
from cw.dev_queue.scope_recovery_snapshot import recovery_snapshot
from cw.exceptions import CwError
from cw.models.scope_recovery import restored_park
from cw.models.ticket_view import (
    ScopeDecisionView,
    ScopeRecoveryActionView,
    ScopeRecoveryView,
)
from cw.scope_grants import parse_drift_extra_files
from cw.scope_recovery_facts import read_recovery_facts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.dev_queue.scope_drift_guard import ScopeParkSnapshot
    from cw.models import ClientConfig, Session
    from cw.models.scope_recovery import ScopeRecoveryAction
    from cw.models.tasks.ticket_task import TicketTask

_HUMAN_PREFIX = "escalate to the human: "
# Listed in this order when open.
_RECOVERY_ACTIONS: Final[tuple[ScopeRecoveryAction, ...]] = (
    "replan",
    "retry-original-plan",
)


def _carried_paths(task: TicketTask) -> list[str]:
    """Sorted union of the paths of this row's own grants (display only)."""
    own = [
        grant
        for grant in task.scope_grants
        if grant.client == task.client
        and grant.ticket_id == task.ticket_id
        and grant.row_created_at == task.created_at
    ]
    return sorted({path for grant in own for path in grant.paths})


def _recovery_view(
    task: TicketTask, rows: Sequence[TicketTask]
) -> ScopeRecoveryView | None:
    """The recovery of an adopted park, or None when no recovery can act on it.

    Config and the parking session are read live. None unless this row provably
    owns the park.
    """
    if task.adopted_pr_url is None:
        return None
    try:
        snapshot = recovery_snapshot(task, read_recovery_facts(task), rows)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        return None
    owned = snapshot.owned
    if owned is None:
        return None
    actions = [
        ScopeRecoveryActionView(
            action=action,
            command=dev_queue_command(
                "recover-plan-scope-drift",
                task,
                "--action",
                action,
                "--expected-head",
                shlex.quote(owned.head_sha),
                "--expected-park",
                snapshot.token,
            ),
        )
        for action in _RECOVERY_ACTIONS
        if snapshot.refusal(action) is None
    ]
    return ScopeRecoveryView(park_token=snapshot.token, actions=actions)


def _restored_park_command(task: TicketTask, grant: ScopeParkSnapshot | None) -> str:
    """The one supported next step of a restored park: its guarded grant, else show."""
    head = task.adopted_head_sha
    if grant is None or head is None:
        return dev_queue_command("show", task, "--json")
    return dev_queue_command(
        "approve",
        task,
        "--scope-drift",
        shlex.quote(",".join(grant.paths)),
        "--expected-head",
        shlex.quote(head),
        "--expected-park",
        grant.token,
    )


def build_scope_decision(
    task: TicketTask,
    *,
    human_owner: bool,
    details: str | None,
    client_cfg: ClientConfig | None = None,
    session: Session | None = None,
    rows: Sequence[TicketTask] | None = None,
) -> ScopeDecisionView | None:
    """The decision view for a scope-drift park, or ``None`` outside one.

    ``human_owner`` is the opt-in ``show`` already resolved for this row; it is
    not resolved again here. The owner is ``"human"`` when that opt-in or the
    row's own opt-in holds, otherwise ``"operator"``. *rows* is the whole queue;
    without it no recovery is listed, since ownership cannot be judged.
    """
    if not is_scope_drift_park(task):
        return None
    owner: Literal["operator", "human"] = (
        "human" if human_owner or row_carries_human_opt_in(task) else "operator"
    )
    new_paths = parse_drift_extra_files(details or "")
    paths_arg = shlex.quote(",".join(new_paths)) if new_paths else None
    command = dev_queue_command(
        "approve", task, "--scope-drift", paths_arg or SCOPE_DRIFT_PATHS_PLACEHOLDER
    )
    snapshot = scope_park_snapshot(
        task, client_cfg, human_owner=owner == "human", session=session
    )
    if restored_park(task) is not None:
        command = _restored_park_command(task, snapshot)
    next_action = f"{_HUMAN_PREFIX}{command}" if owner == "human" else command
    return ScopeDecisionView(
        owner=owner,
        carried_paths=_carried_paths(task),
        new_paths=new_paths,
        next_action=next_action,
        park_token=None if snapshot is None else snapshot.token,
        recovery=None if rows is None else _recovery_view(task, rows),
    )
