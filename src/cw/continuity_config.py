"""Stable policy evidence across independent operator processes."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from cw.config import get_effective_client, load_orchestrator_config, state_dir
from cw.models import Stage, TicketTask

if TYPE_CHECKING:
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
