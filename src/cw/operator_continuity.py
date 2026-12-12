"""Single-ticket operator capability. The queue and review workspace own all work.

A trusted launcher rotates the secret on handoff. Only its digest, request
receipts and the last successful delivery are persisted. The scope lock
linearizes handoff with authorization, action and channel write, in that order
before queue and review locks. No scheduler or session transcript.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from cw.atomic import atomic_write_text
from cw.config import (
    load_orchestrator_config,
    load_state,
)
from cw.continuity_config import (
    _Binding,
    _digest,
    authority_digest,
    matches_worker,
    reservation,
    scope_lock,
)
from cw.dev_queue import dev_queue_lock, load_dev_queue, requeue_ticket, resolve_client
from cw.dev_queue.crud import add_ticket_if_absent, build_queued_task
from cw.dev_queue.next_commands import is_human_kept_gate, next_commands
from cw.exceptions import CwError
from cw.models import DEFAULT_LANE, QueueItemStatus, Stage
from cw.reconcile._shared import resolve_session_for_task
from cw.review_workspace import inspect_review, retry_role
from cw.ticket_view import ViewSources, next_command_facts

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import TicketTask

_MIN_TOKEN_LENGTH = 32
_BLOCKED = {QueueItemStatus.BLOCKED_ON_USER, QueueItemStatus.AWAITING_OPERATOR_SIGNOFF}
_OUTCOMES = {QueueItemStatus.COMPLETED, QueueItemStatus.CANCELLED}


@dataclass(frozen=True)
class _Snapshot:
    data: dict[str, Any]
    root: Path | None = None
    attention: str | None = None
    episode: str | None = None


def _recovery_park(result: dict[str, Any] | None, review: dict[str, object]) -> bool:
    if not result or result.get("status") != "blocked":
        return False
    blocker = result.get("blocker")
    return (
        isinstance(blocker, dict)
        and blocker.get("stage") == "stage3_review"
        and blocker.get("reason") == "agent_block"
        and blocker.get("details")
        == f"review_protocol_retry {review['round_id']} {review['retry_role']}"
    )


@dataclass(frozen=True)
class Operator:
    client: str
    ticket: str
    token: str = field(repr=False)

    def _task(self) -> TicketTask:
        config = load_orchestrator_config(create=False, strict_root=True)
        prefix, sep, _ = self.ticket.partition("-")
        override = None if sep and prefix in config.linear_prefix_map else self.client
        if (
            not self.ticket
            or resolve_client(self.ticket, config, override) != self.client
        ):
            msg = "ticket_scope_mismatch"
            raise CwError(msg)
        return build_queued_task(self.ticket, self.client, lane=DEFAULT_LANE)

    @classmethod
    def grant(
        cls,
        client: str,
        ticket: str,
        token: str,
        *,
        outcomes: bool = True,
        review_recovery: bool = False,
    ) -> Operator:
        """Host control plane only. Use a new high-entropy secret for each owner."""
        if len(token) < _MIN_TOKEN_LENGTH:
            msg = "fresh_token_required"
            raise CwError(msg)
        operator = cls(client, ticket, token)
        with scope_lock(client, ticket) as path:
            # Initialize the same routing defaults that queue admission will use.
            load_orchestrator_config(strict_root=True)
            operator._task()
            binding = _Binding(
                owner=_digest(token),
                authority=authority_digest(client),
                outcomes=outcomes,
                review_recovery=review_recovery,
            )
            if path.exists():
                previous = _Binding.model_validate_json(path.read_text())
                binding.retired = [*previous.retired, previous.owner]
                if binding.owner in binding.retired:
                    msg = "fresh_token_required"
                    raise CwError(msg)
                binding.receipts = previous.receipts
                if review_recovery and previous.authority == binding.authority:
                    binding.reservation = previous.reservation
            atomic_write_text(path, binding.model_dump_json())
        return operator

    def _authorize(self, path: Path, ticket: str) -> _Binding:
        if self.ticket != ticket or not self.token or not path.is_file():
            msg = "unauthorized"
            raise CwError(msg)
        binding = _Binding.model_validate_json(path.read_text())
        if not secrets.compare_digest(binding.owner, _digest(self.token)):
            msg = "unauthorized"
            raise CwError(msg)
        if binding.authority != authority_digest(self.client):
            msg = "authority_changed"
            raise CwError(msg)
        return binding

    def _snapshot(self, binding: _Binding) -> _Snapshot:
        rows = [
            row
            for row in load_dev_queue().tasks
            if row.client == self.client and row.ticket_id == self.ticket
        ]
        data: dict[str, Any] = {
            "version": 1,
            "client": self.client,
            "ticket": self.ticket,
            "revision": _digest(
                binding.authority, [row.model_dump(mode="json") for row in rows]
            ),
            "status": "absent",
            "actions": [],
            "uncertainty": None,
        }
        if not rows:
            self._task()
            data["actions"] = ["enqueue"]
            return _Snapshot(data)
        if len(rows) != 1:
            data.update(status="ambiguous", uncertainty="multiple_rows")
            return _Snapshot(data, attention="decision_required")
        task = rows[0]
        session = resolve_session_for_task(task, load_state())
        if session and session.client != self.client:
            data["uncertainty"] = "foreign_session"
            session = None
        facts = next_command_facts(
            task,
            ViewSources(
                config=load_orchestrator_config(create=False, strict_root=True)
            ),
        )
        commands = next_commands(
            task,
            session=session,
            operator_opt_in=facts.operator_opt_in,
            pipeline_position=facts.position,
            finalize_in_pipeline=facts.finalize_in_pipeline,
        )
        data.update(
            stage=task.stage.value,
            status=task.status.value,
            human_gate=is_human_kept_gate(task),
            manual_options=len(commands),
        )
        attention = None
        if task.status in _BLOCKED or task.status == QueueItemStatus.FAILED:
            attention = "human_gate" if data["human_gate"] else task.status.value
        elif task.status in _OUTCOMES and binding.outcomes:
            attention = task.status.value
        root = None
        if task.stage == Stage.REVIEW:
            if (
                not session
                or session.stage != Stage.REVIEW
                or not session.worktree_path
                or not matches_worker(task, session, session.worktree_path)
            ):
                data["uncertainty"] = "missing_review_owner"
            else:
                root = session.worktree_path
                review = inspect_review(root, ticket=self.ticket, client=self.client)
                data.update(
                    review=review,
                    uncertainty=review["uncertainty"],
                    revision=_digest(
                        data["revision"], review["revision"], str(root), session.status
                    ),
                )
                if (
                    binding.review_recovery
                    and _recovery_park(session.last_result, review)
                    and task.blocked_reason == "agent_block"
                    and review["retry_role"]
                    and not data["uncertainty"]
                    and task.status == QueueItemStatus.BLOCKED_ON_USER
                    and not data["human_gate"]
                ):
                    data["actions"] = ["retry_role"]
                    attention = "reviewer_protocol_failure"
        data["reason"] = attention
        episode = _digest(
            task.created_at.isoformat(),
            task.session_id,
            task.stage,
            task.attempts,
            task.status,
            task.disposition,
            task.blocked_reason,
            str(task.completed_at),
        )
        return _Snapshot(data, root, attention, episode)

    def view(self, ticket: str) -> dict[str, Any]:
        with scope_lock(self.client, self.ticket) as path:
            binding = self._authorize(path, ticket)
            return self._snapshot(binding).data

    def action(
        self, ticket: str, action: str, revision: str, request_id: str
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id) or action not in {
            "enqueue",
            "retry_role",
        }:
            msg = "invalid_request"
            raise CwError(msg)
        key = _digest(request_id)
        fingerprint = _digest(action, revision)
        with scope_lock(self.client, self.ticket) as path:
            binding = self._authorize(path, ticket)
            result: dict[str, Any] = {
                "version": 1,
                "client": self.client,
                "ticket": ticket,
                "action": action,
            }
            if key in binding.receipts:
                if binding.receipts[key] != fingerprint:
                    msg = "request_conflict"
                    raise CwError(msg)
                return {**result, "replayed": True}
            if action == "enqueue":
                self._check(self._snapshot(binding), revision, action)
                add_ticket_if_absent(self._task())
            else:

                def reserve() -> None:
                    # Re-read the original row under requeue's lock after all
                    # liveness, pipeline and status gates and before mutation.
                    current = self._authorize(path, ticket)
                    snapshot = self._snapshot(current)
                    self._check(snapshot, revision, action)
                    if snapshot.root is None:
                        msg = "missing_workspace"
                        raise CwError(msg)
                    review = snapshot.data["review"]
                    retry = retry_role(
                        snapshot.root,
                        ticket=ticket,
                        client=self.client,
                        role=review["retry_role"],
                        revision=review["revision"],
                    )
                    binding.reservation = reservation(
                        snapshot.root,
                        review["round_id"],
                        next(
                            t
                            for t in load_dev_queue().tasks
                            if t.client == self.client and t.ticket_id == ticket
                        ),
                    )
                    result["brief"] = retry.retry_brief

                self._check(self._snapshot(binding), revision, action)
                requeue_ticket(ticket, self.client, before_requeue=reserve)
            binding.receipts[key] = fingerprint
            atomic_write_text(path, binding.model_dump_json())
            return {**result, "replayed": False}

    @staticmethod
    def _check(snapshot: _Snapshot, revision: str, action: str) -> None:
        if revision != snapshot.data["revision"]:
            msg = "stale_revision"
            raise CwError(msg)
        if action not in snapshot.data["actions"]:
            msg = "action_not_permitted"
            raise CwError(msg)

    def deliver(self, send: Callable[[dict[str, Any]], bool]) -> None:
        """Reconcile once after subscribing or on a scoped event. Never on a timer."""
        with scope_lock(self.client, self.ticket) as path:
            binding = self._authorize(path, self.ticket)
            # Queue transition events can precede the atomic save.
            with dev_queue_lock():
                snapshot = self._snapshot(binding)
            revision = snapshot.data["revision"]
            episode = snapshot.episode or revision
            if not snapshot.attention or binding.delivered == episode:
                return
            if send(
                {
                    "client": self.client,
                    "ticket": self.ticket,
                    "revision": revision,
                    "reason": snapshot.attention,
                }
            ):
                binding.delivered = episode
                atomic_write_text(path, binding.model_dump_json())
