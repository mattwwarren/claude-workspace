"""Operator stops before implementation and before review (#4420, RFC 0026 B1).

``impl_gate: manual`` and ``review_gate: manual`` hold a ticket at the previous
stage until a person releases it (ADR-0027). A lane's value wins, then the
client's, else there is no stop. The stop before finalize is the older
``finalize_gate`` / ``signoff`` pair, resolved elsewhere and unchanged.

A leaf: it imports no ``cw.dev_queue``, ``cw.dispatch`` or ``cw.executor``, so
the seam in ``dev_queue/lifecycle.py`` can call it. Pure config, no I/O and no
subprocess, so it is safe under any lock (ADR-0019).
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from cw.exceptions import CwError
from cw.models import Stage

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import ClientConfig, LaneConfig, TicketTask

#: The stages an operator can stop a ticket before, and the key for each.
STOP_KEYS: Final[dict[Stage, Literal["impl_gate", "review_gate"]]] = {
    Stage.IMPL: "impl_gate",
    Stage.REVIEW: "review_gate",
}


class StageGate(NamedTuple):
    """An effective stop value and the layer that supplied it."""

    value: Literal["manual"] | None
    source: Literal["lane", "client", "default"]


class UnenforceableStop(NamedTuple):
    """A configured stop the lane's pipeline gives cw no place to apply."""

    key: str
    stage: Stage
    problem: Literal["absent", "first"]


def _configured(
    layer: ClientConfig | LaneConfig, stage: Stage
) -> Literal["manual"] | None:
    if stage is Stage.IMPL:
        return layer.impl_gate
    return layer.review_gate if stage is Stage.REVIEW else None


def resolve_stage_gate(client: ClientConfig, lane: str, stage: Stage) -> StageGate:
    """Resolve the stop before *stage* on *lane*: lane, then client, then none.

    A lane name the client does not declare falls through to the client.
    """
    for lane_cfg in client.effective_lanes:
        if lane_cfg.name == lane and (value := _configured(lane_cfg, stage)):
            return StageGate(value, "lane")
    if value := _configured(client, stage):
        return StageGate(value, "client")
    return StageGate(None, "default")


def is_stage_stopped(client: ClientConfig, lane: str, stage: Stage) -> bool:
    """True iff a ticket on *lane* needs a person before it enters *stage*."""
    return resolve_stage_gate(client, lane, stage).value is not None


def unenforceable_stops(
    client: ClientConfig, lane: str, stages: Sequence[Stage]
) -> list[UnenforceableStop]:
    """The configured stops that name no boundary inside *stages*.

    A stop holds a ticket at the previous stage, so its stage must be in the
    lane's resolved pipeline and must not be the first one.
    """
    gaps: list[UnenforceableStop] = []
    for stage, key in STOP_KEYS.items():
        if not is_stage_stopped(client, lane, stage):
            continue
        if stage not in stages:
            gaps.append(UnenforceableStop(key, stage, "absent"))
        elif stage is stages[0]:
            gaps.append(UnenforceableStop(key, stage, "first"))
    return gaps


class StageStopHeldError(CwError):
    """A move into *target* that no person has released.

    ``source`` is the config layer (``lane`` or ``client``) that set the stop.
    """

    def __init__(self, task: TicketTask, target: Stage, source: str) -> None:
        self.target = target
        self.key = STOP_KEYS[target]
        self.source = source
        self.release_command = (
            f"cw dev-queue approve {shlex.quote(task.ticket_id)}"
            f" -c {shlex.quote(task.client)}"
        )
        super().__init__(
            f"Ticket '{task.ticket_id}' cannot enter stage '{target.value}':"
            f" {self.key}: manual stops it. Release it with"
            f" `{self.release_command}`."
        )


def require_stage_entry(
    task: TicketTask, client: ClientConfig, target: Stage, *, operator_release: bool
) -> None:
    """Raise :class:`StageStopHeldError` when *target* is stopped and unreleased.

    Reads the row's current lane, so moving a ticket or editing the config
    changes which stops apply to it.
    """
    gate = resolve_stage_gate(client, task.lane, target)
    if gate.value is not None and not operator_release:
        raise StageStopHeldError(task, target, gate.source)
