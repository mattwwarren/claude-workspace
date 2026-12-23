"""``cw config stops``: the operator stops that apply to each lane (#4420).

Read-only. Shows the three boundaries ADR-0027 names, where each value came
from, and the stops cw cannot apply. ``impl_gate`` and ``review_gate`` come from
:mod:`cw.stage_stops`; the stop before finalize is the pre-existing
``finalize_gate`` / ``signoff`` pair, read through its own resolvers so this
display cannot drift from what dispatch does.

``cw dev-queue move`` shares :func:`fewer_stops_warning`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final, Literal, TypedDict

import click
import yaml

from cw.cli._base import handle_errors
from cw.cli.config_cmds import config_group
from cw.config import get_client, load_clients, load_effective_config
from cw.dispatch.review_gates import resolve_signoff
from cw.exceptions import ConfigValidationError
from cw.executor import resolve_pipeline_stages
from cw.models import Stage, TicketTask
from cw.queue_rows import resolve_hold_finalize
from cw.stage_stops import resolve_stage_gate, unenforceable_stops

if TYPE_CHECKING:
    from cw.models import ClientConfig, LaneConfig, OrchestratorConfig

STOPS_SCHEMA_VERSION: Final = 1

_NOTES: Final = (
    "A stop is approval to start the next stage. It does not limit actions inside"
    " a stage: the implementation stage pushes the branch before a review stop"
    " applies. Set impl_gate to stop before that push.",
    "Interactive /auto-dev runs outside cw's control; these stops do not apply to it.",
    "Ticket-level settings (--hold-finalize, --signoff, scope_hint: large) are not"
    " shown.",
    "cw spawn refuses the /auto-dev monolith only when a lane has impl_gate or"
    " review_gate. finalize_gate and signoff do not refuse it, and a monolith spawn"
    " is not held by them.",
)
_PROBLEM_TEXT: Final = {
    "absent": "is not in this lane's pipeline",
    "first": "is the first stage of this lane's pipeline",
}

_Source = Literal["lane", "client", "global", "default"]


class StopValue(TypedDict):
    """One key's effective value and the layer that supplied it."""

    value: str | None
    source: _Source


class FinalizeStops(TypedDict):
    """The two keys that can stop a ticket before finalize."""

    finalize_gate: StopValue
    signoff: StopValue


class Stops(TypedDict):
    """The three stop boundaries of one lane."""

    impl: StopValue
    review: StopValue
    finalize: FinalizeStops


class StopWarning(TypedDict):
    """A configured stop that does not do what it says on this lane."""

    code: str
    message: str


class LaneStops(TypedDict):
    """One lane's effective stops."""

    lane: str
    declared: bool
    stops: Stops
    warnings: list[StopWarning]


class ClientStops(TypedDict):
    """One client's stops, with no lane override and then per lane."""

    client: str
    stops: Stops
    lanes: list[LaneStops]


def _probe(client: ClientConfig, lane: str) -> TicketTask:
    """A row with no ticket-level setting, for the row-shaped resolvers."""
    # ticket_id="" is the documented "no associated ticket" sentinel.
    return TicketTask(ticket_id="", client=client.name, lane=lane, stage=Stage.REVIEW)


def _finalize_value(
    value: str | None, *, on_lane: bool, on_client: bool = False
) -> StopValue:
    if value is None:
        return {"value": None, "source": "default"}
    if on_lane:
        return {"value": value, "source": "lane"}
    return {"value": value, "source": "client" if on_client else "global"}


def _stage_value(client: ClientConfig, lane: str, stage: Stage) -> StopValue:
    gate = resolve_stage_gate(client, lane, stage)
    return {"value": gate.value, "source": gate.source}


def effective_stops(
    client: ClientConfig, lane: LaneConfig | None, config: OrchestratorConfig
) -> Stops:
    """The stops on *lane*, or those of a lane that sets nothing when ``None``."""
    name = lane.name if lane is not None else ""
    probe = _probe(client, name)
    clients = {client.name: client}
    return {
        "impl": _stage_value(client, name, Stage.IMPL),
        "review": _stage_value(client, name, Stage.REVIEW),
        "finalize": {
            "finalize_gate": _finalize_value(
                resolve_hold_finalize(probe, clients, config),
                on_lane=lane is not None and lane.finalize_gate is not None,
                on_client=client.finalize_gate is not None,
            ),
            "signoff": _finalize_value(
                resolve_signoff(probe, clients, config),
                on_lane=lane is not None and lane.signoff is not None,
            ),
        },
    }


def _finalize_keys(stops: Stops) -> list[str]:
    """The finalize keys that are set, in display order."""
    finalize = stops["finalize"]
    pairs = (
        ("finalize_gate", finalize["finalize_gate"]),
        ("signoff", finalize["signoff"]),
    )
    return [key for key, stop in pairs if stop["value"] is not None]


def finalize_stop_applies(stages: list[Stage]) -> bool:
    """Dispatch applies the stop before finalize only after a review stage."""
    return Stage.REVIEW in stages


def _lane_warnings(client: ClientConfig, lane: str, stops: Stops) -> list[StopWarning]:
    stages = resolve_pipeline_stages(_probe(client, lane), client)
    warnings: list[StopWarning] = [
        {
            "code": f"stop_unenforceable_{gap.problem}",
            "message": (
                f"{gap.key}: manual cannot be enforced: stage '{gap.stage.value}'"
                f" {_PROBLEM_TEXT[gap.problem]}. Dispatch refuses this lane's"
                " tickets until the key is removed or the stage is added."
            ),
        }
        for gap in unenforceable_stops(client, lane, stages)
    ]
    if not finalize_stop_applies(stages):
        warnings.extend(
            {
                "code": "finalize_stop_without_review",
                "message": (
                    f"{key} has no effect: this lane's pipeline has no review"
                    " stage, so the stop before finalize is never applied."
                ),
            }
            for key in _finalize_keys(stops)
        )
    return warnings


def client_stops(client: ClientConfig, config: OrchestratorConfig) -> ClientStops:
    """*client*'s effective stops: with no lane override, then lane by lane."""
    lanes: list[LaneStops] = []
    for lane in client.effective_lanes:
        stops = effective_stops(client, lane, config)
        lanes.append(
            {
                "lane": lane.name,
                "declared": bool(client.lanes),
                "stops": stops,
                "warnings": _lane_warnings(client, lane.name, stops),
            }
        )
    return {
        "client": client.name,
        "stops": effective_stops(client, None, config),
        "lanes": lanes,
    }


def _stopped_boundaries(
    client: ClientConfig, lane_name: str, config: OrchestratorConfig
) -> list[str]:
    lane = next((x for x in client.effective_lanes if x.name == lane_name), None)
    stops = effective_stops(client, lane, config)
    stages = resolve_pipeline_stages(_probe(client, lane_name), client)
    boundaries = {
        "implementation": stops["impl"]["value"] is not None,
        "review": stops["review"]["value"] is not None,
        "finalize": finalize_stop_applies(stages) and bool(_finalize_keys(stops)),
    }
    return [name for name, stopped in boundaries.items() if stopped]


def fewer_stops_warning(
    client: ClientConfig, ticket_id: str, *, from_lane: str, to_lane: str
) -> str | None:
    """The warning for a lane move that drops a stop, or ``None`` (#4420).

    Stops are read from the row's current lane, so the move itself changes them.
    The move is already saved, so an unloadable config returns a notice instead
    of raising.
    """
    try:
        config = load_effective_config()
    except (ConfigValidationError, yaml.YAMLError, OSError) as exc:
        return (
            f"Warning: the stops of lane '{from_lane}' and lane '{to_lane}' could"
            f" not be compared: {exc}"
        )
    kept = _stopped_boundaries(client, to_lane, config)
    lost = [b for b in _stopped_boundaries(client, from_lane, config) if b not in kept]
    if not lost:
        return None
    return (
        f"Warning: lane '{to_lane}' has fewer stops than lane '{from_lane}': no stop"
        f" before {', '.join(lost)} applies to {ticket_id} now."
    )


def _shown(stop: StopValue) -> str:
    return f"{stop['value'] or 'none'} ({stop['source']})"


def _stop_lines(stops: Stops) -> list[str]:
    finalize = stops["finalize"]
    return [
        f"    before implementation: {_shown(stops['impl'])}",
        f"    before review: {_shown(stops['review'])}",
        "    before finalize:"
        f" finalize_gate={_shown(finalize['finalize_gate'])},"
        f" signoff={_shown(finalize['signoff'])}",
    ]


def _render(clients: list[ClientStops]) -> list[str]:
    lines: list[str] = []
    for client in clients:
        lines += [client["client"], "  client-level", *_stop_lines(client["stops"])]
        for lane in client["lanes"]:
            lines += [f"  lane {lane['lane']}", *_stop_lines(lane["stops"])]
            lines += [f"    warning: {w['message']}" for w in lane["warnings"]]
    return [*lines, "Notes:", *(f"  - {note}" for note in _NOTES)]


@config_group.command(
    name="stops",
    help="Show the stops before implementation, review and finalize for each lane.",
)
@click.option("--client", "-c", default=None, help="Show only this client.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@handle_errors
def config_stops(client: str | None, as_json: bool) -> None:
    """Show each lane's effective stops, their source and any that cannot apply."""
    if client is not None:
        selected = [get_client(client)]
    else:
        selected = [cfg for _, cfg in sorted(load_clients().items())]
    config = load_effective_config()
    clients = [client_stops(cfg, config) for cfg in selected]
    if as_json:
        payload = {
            "schema_version": STOPS_SCHEMA_VERSION,
            "clients": clients,
            "notes": list(_NOTES),
        }
        click.echo(json.dumps(payload, indent=2))
        return
    for line in _render(clients):
        click.echo(line)
