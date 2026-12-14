"""Stable policy evidence across independent operator processes."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from cw._flock import acquire_flock
from cw._lock_guard import LockRank
from cw.config import (
    _guarded_state_lock,
    get_effective_client,
    load_orchestrator_config,
    load_state,
    refuse_real_state_write,
    state_dir,
)
from cw.dev_queue.storage import dev_queue_lock, load_dev_queue
from cw.exceptions import CwError
from cw.models import (
    QueueItemStatus,
    Session,
    SessionStatus,
    Stage,
    TicketTask,
    resolve_feature_branch,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def authority_config() -> dict[str, Any]:
    """Canonicalize unordered forwarding sets without reordering pipeline stages."""
    config = load_orchestrator_config(create=False, strict_root=True)
    data = config.model_dump(mode="json")
    forward = data["operator_channel_forward"]
    for name in ("event_types", "task_transition_statuses"):
        forward[name] = sorted(forward[name])
    return data


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class _Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    owner: str
    authority: str
    outcomes: bool
    review_recovery: bool = False
    retired: list[str] = []
    delivered: str | None = None
    reservation: str | None = None
    receipts: dict[str, str] = {}


def binding_path(client: str, ticket: str) -> Path:
    return state_dir() / "operator-continuity" / (_digest(client, ticket) + ".json")


def authority_digest(client: str) -> str:
    return _digest(
        get_effective_client(client).model_dump(mode="json"), authority_config()
    )


def recovery_instructions(task: TicketTask, stage: Stage) -> str:
    """Only the trusted local grant can opt a native loop into recovery."""
    if stage != Stage.REVIEW or task.base_branch or task.adopted_pr_url:
        return ""
    path = binding_path(task.client, task.ticket_id)
    if not path.exists():
        return ""
    grant = _Binding.model_validate_json(path.read_text())
    if not grant.review_recovery or grant.authority != authority_digest(task.client):
        return ""
    if task.branch and task.branch != resolve_feature_branch(
        task.ticket_id, get_effective_client(task.client)
    ):
        return ""
    return """

Native full loop recovery was requested for this ticket. Never apply to
confirmation, delta or engine rounds. Keep all ordinary gates and the full
roster. At workspace init also pass --client with the client from cw-context.
On resume, before launching any pending retry, require exactly one successful
cw review workspace reconcile --claim-retry --client "$CLIENT" --ticket "$TICKET"
--round-id "$PERSISTED_ROUND_ID" (one command using the original round ID).
A failed claim blocks dispatch. Follow the returned retry brief once, then
repeat the normal reconciliation, adjudication and independent confirmation.

On a first malformed or truncated frame with no prior re-prompt, persist
the failure and finish collecting peers. Only if every other role succeeded,
park before adjudication and before workspace finish. Keep the round open.
Emit the normal blocked sentinel with stage stage3_review, reason agent_block,
retry_eligible false and details exactly "review_protocol_retry <round_id> <role>"
using the actual workspace ID and role. Never auto-retry or report success.
Other failures follow normal Stage 3 rules."""


@contextmanager
def scope_lock(client: str, ticket: str) -> Iterator[Path]:
    path = binding_path(client, ticket)
    directory = path.parent
    refuse_real_state_write(path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    with _guarded_state_lock(
        "operator_scope",
        lock,
        LockRank.STATE,
        lambda fd: acquire_flock(fd, lock, lock_name="operator_scope", bounded=False),
    ):
        yield path


def reservation(root: Path, round_id: str, task: TicketTask) -> str:
    return _digest(
        str(root.resolve()),
        round_id,
        task.created_at.isoformat(),
        task.lane,
        task.branch,
        task.base_branch,
    )


def matches_worker(task: TicketTask, session: Session, root: Path) -> bool:
    """Join the current queue owner and native worker file, never a provider ID."""
    try:
        context = json.loads((root / ".claude/cw-context.json").read_bytes())
        if task.snapshot_digest:
            snapshot = json.loads((root / ".cw/context.json").read_bytes())
            if (
                not isinstance(snapshot, dict)
                or snapshot.get("snapshot_digest") != task.snapshot_digest
            ):
                return False
    except (OSError, ValueError):
        return False
    branch = resolve_feature_branch(task.ticket_id, get_effective_client(task.client))
    return (
        isinstance(context, dict)
        and context.get("ticket_id") == task.ticket_id
        and context.get("session_id") == task.session_id == session.id
        and context.get("client") == task.client == session.client
        and context.get("worktree_path") == str(root.resolve())
        and session.worktree_path == root
        and session.stage == task.stage == Stage.REVIEW
        and session.branch in (None, branch)
        and task.branch in (None, branch)
        and not task.adopted_pr_url
        and not task.base_branch
    )


@contextmanager
def claim_guard(root: Path, claim: tuple[str, str, str] | None) -> Iterator[None]:
    """A grant cannot outlive its queue entry or authorize a cancelled launch."""
    if claim is None:
        yield
        return

    client, ticket, round_id = claim
    with scope_lock(client, ticket) as path, dev_queue_lock():
        binding = _Binding.model_validate_json(path.read_text())
        rows = [
            row
            for row in load_dev_queue().tasks
            if row.client == client and row.ticket_id == ticket
        ]
        if (
            len(rows) != 1
            or rows[0].status != QueueItemStatus.RUNNING
            or not binding.review_recovery
            or binding.authority != authority_digest(client)
            or binding.reservation != reservation(root, round_id, rows[0])
        ):
            msg = "stale or revoked recovery"
            raise CwError(msg)
        owners = [s for s in load_state().sessions if s.id == rows[0].session_id]
        if (
            len(owners) != 1
            or owners[0].status in {SessionStatus.COMPLETED, SessionStatus.TIMED_OUT}
            or not matches_worker(rows[0], owners[0], root)
        ):
            msg = "missing or mismatched recovery worker"
            raise CwError(msg)
        yield
