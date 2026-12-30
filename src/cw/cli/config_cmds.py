"""Configuration commands: ``config`` (+ concurrency) and ``lane`` management."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict

import click
from ruamel.yaml.comments import CommentedMap

from cw.cli._base import handle_errors, main
from cw.cli._clients_doc import dump_clients_doc, load_clients_doc
from cw.cli._worker_guard import refuse_inside_dispatch_worker
from cw.config import (
    _load_concurrency_overrides,
    _save_concurrency_overrides,
    clients_file,
    clients_lock,
    concurrency_override_lock,
    get_client,
    get_effective_client,
    load_effective_config,
    load_orchestrator_config,
    show_config,
)
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.events import record_event
from cw.exceptions import CwError
from cw.lane_pause import (
    LanePauseSource,
    build_lane_pause_view,
    render_lane_pause_lines,
    utc_now_seconds,
)
from cw.models import (
    OCCUPIED_LANE_STATUSES,
    ClientConcurrencyOverride,
    ConcurrencyOverrides,
    LaneConcurrencyOverride,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
)

if TYPE_CHECKING:
    from cw.lane_pause import LanePauseView
    from cw.models import LaneConfig

# ``source`` field on LANE_PAUSED / LANE_RESUMED events emitted by an operator
# via ``cw lane pause/resume`` (vs. the circuit breaker in dispatch), and the
# persisted ``LaneConcurrencyOverride.pause_source`` of ``cw lane pause``.
# See #875, #2696.
_LANE_PAUSE_SOURCE_OPERATOR = LanePauseSource.OPERATOR.value

logger = logging.getLogger(__name__)


def _render_config_value(value: object) -> str:
    """One before/after value in setter output: ``(unset)`` or its JSON form."""
    return "(unset)" if value is None else json.dumps(value)


def _emit_lane_config_changed(
    client: str, lane: str | None, changes: dict[str, list[object]]
) -> None:
    """Record one ``lane.config_changed`` audit event for an applied change.

    Shared by ``cw lane set`` (``lane`` = the lane name), the client-ceiling
    branch of ``cw config concurrency set|clear`` (``lane`` = None), #2697, and
    ``cw guided apply|undo`` (either), #4424.
    *changes* maps each changed key to ``[old, new]``, None meaning unset.

    Called after the config file was replaced and its lock released, as
    ``cw lane add`` records ``lane.created``. A failed emit therefore must not
    read as a failed change: the failure is logged at WARNING and re-raised as
    a :class:`CwError` stating that the change WAS applied, so the operator
    neither re-runs the command nor assumes nothing happened.
    """
    try:
        record_event(
            OrchestratorEventType.LANE_CONFIG_CHANGED,
            {"client": client, "lane": lane, "changes": changes},
        )
    except Exception as exc:
        logger.warning(
            "lane.config_changed emit failed after the change was applied:"
            " client=%s lane=%s changes=%s",
            client,
            lane,
            changes,
            exc_info=True,
        )
        target = f"client '{client}'"
        if lane is not None:
            target = f"lane '{lane}' of {target}"
        elif _CEILING_KEY in changes:
            target = f"the dispatch ceiling of {target}"
        summary = ", ".join(
            f"{key}: {_render_config_value(old)} -> {_render_config_value(new)}"
            for key, (old, new) in changes.items()
        )
        msg = (
            f"The change to {target} WAS applied ({summary}), but recording its"
            f" {OrchestratorEventType.LANE_CONFIG_CHANGED.value} audit event"
            f" failed ({exc.__class__.__name__}: {exc}). Do not re-run the"
            " command; only the audit record is missing."
        )
        raise CwError(msg) from exc


@main.group("config", invoke_without_command=True, help="Show or manage configuration.")
@click.pass_context
@handle_errors
def config_group(ctx: click.Context) -> None:
    """Show or manage configuration.

    When invoked without a subcommand, shows the current configuration
    (backward-compatible with the old ``cw config`` command).
    """
    if ctx.invoked_subcommand is None:
        show_config()


@config_group.command("show", help="Show current configuration.")
@handle_errors
def config_show() -> None:
    """Show current configuration (explicit alias for ``cw config``)."""
    show_config()


@config_group.group("concurrency", help="Manage concurrency overrides.")
def config_concurrency() -> None:
    """Manage concurrency overrides (max_parallel_clients, per-client ceilings)."""


class _ClientCeiling(TypedDict):
    """One client's configured ceiling and the layer it came from."""

    name: str
    ceiling: int
    source: str


def _client_ceiling(
    name: str,
    overrides: ConcurrencyOverrides,
    effective: OrchestratorConfig,
) -> _ClientCeiling:
    """One client's configured ceiling and the layer it came from.

    Shared by ``cw config concurrency get -c`` and ``cw dev-queue status``'s
    effective-config line (#2696).

    ``load_effective_config`` owns the per-client merge.  The override model
    is only needed here to identify the source of the already-merged value.
    """
    override = overrides.clients.get(name)
    if override is not None and override.ceiling is not None:
        source = "override"
    elif name in effective.per_client_ceiling:
        source = "declared"
    else:
        source = "default"
    ceiling = effective.per_client_ceiling.get(name, effective.default_ceiling)
    return {"name": name, "ceiling": ceiling, "source": source}


@config_concurrency.command("get", help="Show concurrency configuration layers.")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.option(
    "--client",
    "-c",
    "client_name",
    default=None,
    help="Also show this client's configured ceiling (additive; existing output"
    " unchanged).",
)
@handle_errors
def config_concurrency_get(as_json: bool, client_name: str | None) -> None:
    """Show concurrency configuration: declared, override, and effective layers.

    With -c, also show that client's configured ceiling (per_client_ceiling,
    else default_ceiling). Per-client caps live in orchestrator.yaml
    per_client_ceiling and concurrency_overrides.json clients.<name>.ceiling.
    Lane max_parallel caps and the host budget also apply to real admission,
    so this is the configured ceiling, not a guaranteed slot count.
    """
    if client_name is not None:
        get_client(client_name)
    declared = load_orchestrator_config()
    overrides = _load_concurrency_overrides()
    effective = load_effective_config()
    client = (
        _client_ceiling(client_name, overrides, effective)
        if client_name is not None
        else None
    )
    if as_json:
        payload: dict[str, object] = {
            "declared": {
                "max_parallel_clients": declared.max_parallel_clients,
                "default_ceiling": declared.default_ceiling,
                "per_client_ceiling": declared.per_client_ceiling,
            },
            # mode="json": the lane overrides hold datetimes (paused_at,
            # circuit_auto_resume_at, the starved debounce stamp, #2696).
            "override": overrides.model_dump(mode="json"),
            "effective": {
                "max_parallel_clients": effective.max_parallel_clients,
                "default_ceiling": effective.default_ceiling,
                "per_client_ceiling": effective.per_client_ceiling,
            },
        }
        if client is not None:
            payload["client"] = client
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo("Declared (orchestrator.yaml):")
        click.echo(f"  max_parallel_clients: {declared.max_parallel_clients}")
        click.echo(f"  default_ceiling: {declared.default_ceiling}")
        click.echo(f"  per_client_ceiling: {declared.per_client_ceiling}")
        click.echo("")
        click.echo("Override (concurrency_overrides.json):")
        click.echo(f"  max_parallel_clients: {overrides.max_parallel_clients}")
        click.echo("")
        click.echo("Effective (merged):")
        click.echo(f"  max_parallel_clients: {effective.max_parallel_clients}")
        click.echo(f"  default_ceiling: {effective.default_ceiling}")
        click.echo(f"  per_client_ceiling: {effective.per_client_ceiling}")
        if client is not None:
            click.echo(
                f"Client {client['name']} configured ceiling: {client['ceiling']}"
                f" (source: {client['source']})"
            )


_CONCURRENCY_SET_KEYS: frozenset[str] = frozenset({"max_parallel_clients"})
# The only key `config concurrency set|clear` accepts with -c (#2697): that
# client's ClientConcurrencyOverride.ceiling.
_CEILING_KEY = "ceiling"
_CEILING_IN_WORKER_MSG = (
    "Refusing to change a client dispatch ceiling from inside a dispatch worker"
    " (.claude/cw-context.json reports headless). A worker must not raise its"
    " own client's limits. Run `cw config concurrency set ceiling=N -c CLIENT`"
    " from the orchestrator session."
)
_concurrency_client_option = click.option(
    "--client",
    "-c",
    "client_name",
    default=None,
    help="Client whose dispatch ceiling to change (key: ceiling). Without -c the"
    " host-wide max_parallel_clients is changed.",
)


def _unknown_host_key(key: str) -> CwError:
    valid = ", ".join(sorted(_CONCURRENCY_SET_KEYS))
    msg = (
        f"Unknown concurrency key {key!r}. Supported: {valid};"
        f" with -c CLIENT the only key is {_CEILING_KEY}."
    )
    return CwError(msg)


def _guard_ceiling_client(client_name: str) -> None:
    """The `-c` preconditions, in order: not a dispatch worker, a known client."""
    refuse_inside_dispatch_worker(_CEILING_IN_WORKER_MSG)
    get_client(client_name)


def _parse_ceiling(value_str: str) -> int:
    text = value_str.strip()
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        msg = (
            f"Value for {_CEILING_KEY!r} must be a positive integer, got: {value_str!r}"
        )
        raise CwError(msg)
    return int(text)


def _parse_concurrency_assignment(
    assignment: str, client_name: str | None
) -> tuple[str, int]:
    """Validate ``key=value`` for `set`: the host key without -c, ceiling with it."""
    if "=" not in assignment:
        msg = f"Expected key=value, got: {assignment!r}"
        raise CwError(msg)
    key, _, value_str = assignment.partition("=")
    key = key.strip()
    if client_name is not None:
        if key != _CEILING_KEY:
            msg = (
                f"With -c/--client the only concurrency key is {_CEILING_KEY!r},"
                f" got {key!r}."
            )
            raise CwError(msg)
        return key, _parse_ceiling(value_str)
    if key not in _CONCURRENCY_SET_KEYS:
        raise _unknown_host_key(key)
    try:
        value = int(value_str.strip())
    except ValueError as exc:
        msg = f"Value for {key!r} must be an integer, got: {value_str!r}"
        raise CwError(msg) from exc
    return key, value


def _put_client_ceiling(
    current: ConcurrencyOverrides, client: str, value: int
) -> int | None:
    """Set *client*'s ceiling to *value* and save, unless already set; return the old.

    The caller holds ``concurrency_override_lock``. The client's other override
    fields (debounce stamp, freshness counter) are kept.
    """
    entry = current.clients.get(client, ClientConcurrencyOverride())
    old = entry.ceiling
    if old != value:
        current.clients[client] = entry.model_copy(update={_CEILING_KEY: value})
        _save_concurrency_overrides(current)
    return old


def _take_client_ceiling(current: ConcurrencyOverrides, client: str) -> int | None:
    """Unset *client*'s ceiling and save, if one is set; return the old ceiling.

    The caller holds ``concurrency_override_lock``. The client's entry and its
    other fields stay.
    """
    entry = current.clients.get(client)
    old = entry.ceiling if entry is not None else None
    if entry is not None and old is not None:
        current.clients[client] = entry.model_copy(update={_CEILING_KEY: None})
        _save_concurrency_overrides(current)
    return old


@config_concurrency.command("set")
@click.argument("assignment")
@_concurrency_client_option
@handle_errors
def config_concurrency_set(assignment: str, client_name: str | None) -> None:
    """Set a concurrency override (host-wide, or one client's ceiling with -c).

    ASSIGNMENT must be in ``key=value`` form. Without -c the only key is
    max_parallel_clients (e.g. ``max_parallel_clients=4``). With -c CLIENT the
    only key is ceiling, that client's dispatch ceiling (e.g. ``ceiling=3 -c
    acme``); refused inside a dispatch worker.
    """
    if client_name is not None:
        _guard_ceiling_client(client_name)
    key, value = _parse_concurrency_assignment(assignment, client_name)

    old: int | None = None
    # bounded=True (#2501): operator command; only validation (with -c, also
    # the worker guard and the client lookup) precedes the lock. The old
    # ceiling is read, and the no-op decided, under it.
    with concurrency_override_lock(bounded=True):
        current = _load_concurrency_overrides()
        if client_name is None:
            _save_concurrency_overrides(current.model_copy(update={key: value}))
        else:
            old = _put_client_ceiling(current, client_name, value)
    if client_name is None:
        click.echo(f"Set {key}={value}")
        return
    if old == value:
        click.echo(
            f"Set ceiling={value} for client '{client_name}'"
            f" (override unchanged: {value})."
        )
        return
    _emit_lane_config_changed(client_name, None, {_CEILING_KEY: [old, value]})
    click.echo(
        f"Set ceiling={value} for client '{client_name}'"
        f" (override: {_render_config_value(old)} -> {value})."
    )


@config_concurrency.command("clear")
@click.argument("key", required=False, default=None)
@_concurrency_client_option
@handle_errors
def config_concurrency_clear(key: str | None, client_name: str | None) -> None:
    """Clear concurrency overrides (host-wide, or one client's ceiling with -c).

    Without KEY, clears all overrides.
    With KEY, clears only that specific key (e.g. ``max_parallel_clients``).
    With -c CLIENT, KEY must be ceiling; refused inside a dispatch worker.
    """
    if client_name is not None:
        _guard_ceiling_client(client_name)
        if key != _CEILING_KEY:
            msg = (
                f"With -c/--client, KEY must be {_CEILING_KEY!r}: clear one"
                " client's ceiling with"
                " `cw config concurrency clear ceiling -c CLIENT`."
            )
            raise CwError(msg)
    elif key is not None and key not in _CONCURRENCY_SET_KEYS:
        raise _unknown_host_key(key)

    # bounded=True (#2501) on both branches: operator command, only
    # validation (with -c, also the worker guard and the client lookup)
    # precedes the lock.
    if key is None:
        with concurrency_override_lock(bounded=True):
            _save_concurrency_overrides(ConcurrencyOverrides())
        click.echo("Cleared all concurrency overrides.")
        return
    old: int | None = None
    with concurrency_override_lock(bounded=True):
        current = _load_concurrency_overrides()
        if client_name is None:
            _save_concurrency_overrides(current.model_copy(update={key: None}))
        else:
            old = _take_client_ceiling(current, client_name)
    if client_name is None:
        click.echo(f"Cleared override for {key!r}.")
        return
    if old is None:
        click.echo(f"No ceiling override is set for client '{client_name}'.")
        return
    _emit_lane_config_changed(client_name, None, {_CEILING_KEY: [old, None]})
    click.echo(
        f"Cleared override for {_CEILING_KEY!r} on client '{client_name}'"
        f" (override: {_render_config_value(old)} -> (unset))."
    )


# Legacy ``cw lane <cmd> CLIENT NAME`` form: exactly two positional args.
_LANE_CLIENT_AND_NAME_POSITIONAL_COUNT = 2
_lane_client_option = click.option(
    "--client",
    "-c",
    "client_option",
    default=None,
    help="Client name (alternative to the CLIENT positional).",
)
_lane_client_and_name_argument = click.argument(
    "positional", nargs=-1, metavar="[CLIENT] NAME"
)


def _resolve_lane_client(
    client_positional: str | None, client_option: str | None
) -> str:
    """Resolve a lane subcommand's CLIENT from the positional arg or -c/--client.

    Exactly one form must be given. ``cw lane`` historically took CLIENT
    positionally only, unlike nearly every other client-scoped subcommand
    (#1607).
    """
    if client_positional is not None and client_option is not None:
        msg = "Pass CLIENT either positionally or via -c/--client, not both."
        raise CwError(msg)
    if client_positional is not None:
        return client_positional
    if client_option is not None:
        return client_option
    msg = "Missing CLIENT: pass it positionally or via -c/--client."
    raise CwError(msg)


def _resolve_lane_client_and_name(
    positional: tuple[str, ...], client_option: str | None
) -> tuple[str, str]:
    """Resolve a lane subcommand's (CLIENT, NAME) from positional args and/or -c.

    The legacy two-positional form (``CLIENT NAME``) keeps working. When
    -c/--client is given, exactly one positional (``NAME``) is expected
    instead (#1607).
    """
    if client_option is not None:
        if len(positional) != 1:
            msg = "With -c/--client, pass exactly one positional argument (NAME)."
            raise CwError(msg)
        return client_option, positional[0]
    if len(positional) != _LANE_CLIENT_AND_NAME_POSITIONAL_COUNT:
        msg = "Pass CLIENT NAME positionally, or NAME with -c/--client."
        raise CwError(msg)
    return positional[0], positional[1]


# --- Lane command group ---


@main.group("lane", help="Manage dispatch lanes.")
def lane() -> None:
    """Manage dispatch lanes for clients."""


@lane.command("ls", help="List lanes for a client.")
@click.argument("client", required=False, default=None)
@_lane_client_option
@click.option("--json", "as_json", is_flag=True, default=False)
@handle_errors
def lane_ls(client: str | None, client_option: str | None, as_json: bool) -> None:
    """List declared lanes for CLIENT (positional or -c/--client).

    A paused lane also shows why it is paused and how to resume it (#2696):
    its cause, recent spawn errors and auto-resume time under the row, and a
    ``pause`` object in ``--json`` (null for an unpaused lane).
    """
    resolved_client = _resolve_lane_client(
        client_positional=client, client_option=client_option
    )
    client_cfg = get_effective_client(resolved_client)
    lanes = client_cfg.effective_lanes
    pauses = _lane_pause_views(resolved_client, lanes)
    if as_json:
        click.echo(
            json.dumps(
                [
                    {
                        **ln.model_dump(),
                        "pause": (
                            pauses[ln.name].model_dump(mode="json")
                            if ln.name in pauses
                            else None
                        ),
                    }
                    for ln in lanes
                ],
                indent=2,
            )
        )
    else:
        click.echo(f"{'NAME':<20} {'MAX_PARALLEL':>12} {'PRIORITY':>8} {'PAUSED'}")
        click.echo("-" * 55)
        now = datetime.now(UTC)
        for ln in lanes:
            click.echo(
                f"{ln.name:<20} {ln.max_parallel:>12} {ln.priority:>8} {ln.paused!s}"
            )
            if ln.name in pauses:
                for line in render_lane_pause_lines(pauses[ln.name], now=now):
                    click.echo(f"  {line}")


def _lane_pause_views(client: str, lanes: list[LaneConfig]) -> dict[str, LanePauseView]:
    """The pause view of each paused lane in *lanes*, keyed by lane name.

    Reads the override file and, only when a lane is paused, the declared
    orchestrator config (the auto-resume knob has no runtime override).
    """
    paused = [ln for ln in lanes if ln.paused]
    if not paused:
        return {}
    overrides = _load_concurrency_overrides()
    enabled = load_orchestrator_config().lane_circuit_auto_resume_minutes > 0
    return {
        ln.name: build_lane_pause_view(
            client,
            ln.name,
            overrides.lanes.get(f"{client}/{ln.name}"),
            auto_resume_enabled=enabled,
        )
        for ln in paused
    }


@lane.command("add", help="Add a lane to a client.")
@_lane_client_and_name_argument
@_lane_client_option
@click.option("--max-parallel", type=int, default=None)
@click.option("--priority", type=int, default=None)
@handle_errors
def lane_add(
    positional: tuple[str, ...],
    client_option: str | None,
    max_parallel: int | None,
    priority: int | None,
) -> None:
    """Add a lane named NAME to CLIENT (CLIENT NAME, or NAME with -c/--client)."""
    client, name = _resolve_lane_client_and_name(
        positional=positional, client_option=client_option
    )
    effective_max_parallel = max_parallel if max_parallel is not None else 1
    effective_priority = priority if priority is not None else 0

    # bounded=True (#2501): operator command; nothing precedes the lock.
    with clients_lock(bounded=True):
        clients_path = clients_file()
        rt, doc = load_clients_doc(clients_path)
        clients_map = doc["clients"]
        if client not in clients_map:
            msg = f"Client '{client}' not found in {clients_path}"
            raise CwError(msg)
        client_entry = clients_map[client]
        if not isinstance(client_entry, dict):
            client_entry = CommentedMap()
            clients_map[client] = client_entry
        lanes_list = client_entry.get("lanes")
        if lanes_list is None:
            lanes_list = []
            client_entry["lanes"] = lanes_list
        existing_names = [
            ln["name"] if isinstance(ln, dict) else str(ln) for ln in lanes_list
        ]
        if name in existing_names:
            msg = f"Lane '{name}' already exists for client '{client}'."
            raise CwError(msg)
        new_lane: CommentedMap = CommentedMap()
        new_lane["name"] = name
        new_lane["max_parallel"] = effective_max_parallel
        new_lane["priority"] = effective_priority
        lanes_list.append(new_lane)
        dump_clients_doc(rt, doc, clients_path)

    record_event(
        OrchestratorEventType.LANE_CREATED,
        {
            "client": client,
            "lane": name,
            "max_parallel": effective_max_parallel,
            "priority": effective_priority,
        },
    )
    click.echo(f"Lane '{name}' added to client '{client}'.")


def _refuse_if_debt_autoenqueue_lane(
    client: str, client_entry: object, lane_name: str
) -> None:
    """Refuse to remove a lane that ``review.debt_autoenqueue.lane`` names (#3045).

    Reads the raw ruamel mapping, not ``ClientConfig``: the lane removal edits
    the document in place. The key is named in the error so the operator knows
    what to change first.
    """
    review = client_entry.get("review") if isinstance(client_entry, dict) else None
    autoenqueue = review.get("debt_autoenqueue") if isinstance(review, dict) else None
    target = autoenqueue.get("lane") if isinstance(autoenqueue, dict) else None
    if target == lane_name:
        msg = (
            f"Cannot remove lane '{lane_name}': client '{client}' names it in"
            " review.debt_autoenqueue.lane. Remove review.debt_autoenqueue or point"
            " it at another lane first."
        )
        raise CwError(msg)


@lane.command("rm", help="Remove a lane from a client.")
@_lane_client_and_name_argument
@_lane_client_option
@handle_errors
def lane_rm(positional: tuple[str, ...], client_option: str | None) -> None:
    """Remove lane NAME from CLIENT (CLIENT NAME, or NAME with -c/--client).

    Fails if any PENDING, RUNNING, BLOCKED_ON_USER, or AWAITING_OPERATOR_SIGNOFF
    tasks are in that lane.
    """
    client, name = _resolve_lane_client_and_name(
        positional=positional, client_option=client_option
    )
    # Composition, not a byte-identical swap: OCCUPIED_LANE_STATUSES alone
    # omits PENDING (never occupies a lane slot), but lane removal must still
    # block on PENDING work waiting in the lane (#990).
    _active_statuses = OCCUPIED_LANE_STATUSES | {QueueItemStatus.PENDING}
    # bounded=True (#2501) on both locks: operator command, only a lane-name
    # lookup precedes them. The nested clients lock is waited for while the
    # dev-queue lock is held (up to the timeout per lock).
    with dev_queue_lock(bounded=True):
        store = load_dev_queue()
        active_in_lane = [
            t
            for t in store.tasks
            if t.client == client and t.lane == name and t.status in _active_statuses
        ]
        if active_in_lane:
            ids = ", ".join(t.ticket_id for t in active_in_lane)
            msg = (
                f"Cannot remove lane '{name}': {len(active_in_lane)} active task(s)"
                f" assigned to it ({ids})."
                " Reassign or cancel them first."
            )
            raise CwError(msg)

        with clients_lock(bounded=True):
            clients_path = clients_file()
            rt, doc = load_clients_doc(clients_path)
            clients_map = doc["clients"]
            if client not in clients_map:
                msg = f"Client '{client}' not found."
                raise CwError(msg)
            client_entry = clients_map[client]
            lanes_list = (
                client_entry.get("lanes") if isinstance(client_entry, dict) else None
            )
            if lanes_list is None:
                msg = f"Client '{client}' has no lanes declared."
                raise CwError(msg)
            new_lanes = [
                ln
                for ln in lanes_list
                if not (isinstance(ln, dict) and ln.get("name") == name)
            ]
            if len(new_lanes) == len(lanes_list):
                msg = f"Lane '{name}' not found for client '{client}'."
                raise CwError(msg)
            _refuse_if_debt_autoenqueue_lane(client, client_entry, name)
            client_entry["lanes"] = new_lanes
            dump_clients_doc(rt, doc, clients_path)

    click.echo(f"Lane '{name}' removed from client '{client}'.")


@lane.command("pause", help="Pause a lane.")
@_lane_client_and_name_argument
@_lane_client_option
@handle_errors
def lane_pause(positional: tuple[str, ...], client_option: str | None) -> None:
    """Pause lane NAME for CLIENT (stops new dispatches to this lane).

    CLIENT NAME positionally, or NAME with -c/--client.
    """
    client, name = _resolve_lane_client_and_name(
        positional=positional, client_option=client_option
    )
    client_cfg = get_client(client)
    declared_names = [ln.name for ln in client_cfg.effective_lanes]
    if name not in declared_names:
        msg = f"Lane '{name}' is not declared for client '{client}'."
        raise CwError(msg)

    lane_key = f"{client}/{name}"
    # bounded=True (#2501): operator command; only a read-only lane lookup
    # precedes the lock.
    with concurrency_override_lock(bounded=True):
        current = _load_concurrency_overrides()
        lane_override = current.lanes.get(lane_key, LaneConcurrencyOverride())
        # An operator pause is sticky (#2696): it records who and when, and
        # drops any circuit-breaker schedule or half-open probe so the dispatch
        # loop never auto-resumes it. Re-pausing restamps ``paused_at``.
        updated_lane = lane_override.model_copy(
            update={
                "paused": True,
                "paused_at": utc_now_seconds(),
                "pause_source": _LANE_PAUSE_SOURCE_OPERATOR,
                "pause_trigger": None,
                "circuit_auto_resume_at": None,
                "circuit_half_open": False,
            }
        )
        current.lanes[lane_key] = updated_lane
        _save_concurrency_overrides(current)

    record_event(
        OrchestratorEventType.LANE_PAUSED,
        {"client": client, "lane": name, "source": _LANE_PAUSE_SOURCE_OPERATOR},
    )
    click.echo(f"Lane '{name}' paused for client '{client}'.")


@lane.command("resume", help="Resume a paused lane.")
@_lane_client_and_name_argument
@_lane_client_option
@handle_errors
def lane_resume(positional: tuple[str, ...], client_option: str | None) -> None:
    """Resume paused lane NAME for CLIENT (CLIENT NAME, or NAME with -c/--client)."""
    client, name = _resolve_lane_client_and_name(
        positional=positional, client_option=client_option
    )
    client_cfg = get_client(client)
    declared_names = [ln.name for ln in client_cfg.effective_lanes]
    if name not in declared_names:
        msg = f"Lane '{name}' is not declared for client '{client}'."
        raise CwError(msg)

    lane_key = f"{client}/{name}"
    # bounded=True (#2501): operator command; only a read-only lane lookup
    # precedes the lock.
    with concurrency_override_lock(bounded=True):
        current = _load_concurrency_overrides()
        lane_override = current.lanes.get(lane_key, LaneConcurrencyOverride())
        # Resume also clears the circuit-breaker counter: resume is the sole
        # recovery path for a tripped lane, so a stale count must not re-trip
        # the breaker on the next spawn error. See GitHub #875. It must
        # likewise clear the lane-starved-notify debounce stamp (#1630): a
        # stale ``lane_starved_notify_next_eligible_at`` left over from the
        # prior episode would otherwise silently suppress the *next* trip's
        # first attention notification until that old window expires.
        # #2696: it also clears the worktree counter and the recorded pause
        # cause. It is not a half-open probe -- an explicit resume says the
        # fault is fixed -- so the flag is cleared and a later failure charges
        # the ticket as before. ``circuit_trip_streak`` is kept: only a real
        # spawn success resets it, so a resume without a fix gets a longer
        # next auto-resume cool-down.
        updated_lane = lane_override.model_copy(
            update={
                "paused": False,
                "consecutive_spawn_errors": 0,
                "consecutive_worktree_errors": 0,
                "lane_starved_notify_next_eligible_at": None,
                "paused_at": None,
                "pause_source": None,
                "pause_trigger": None,
                "recent_spawn_errors": [],
                "circuit_auto_resume_at": None,
                "circuit_half_open": False,
            }
        )
        current.lanes[lane_key] = updated_lane
        _save_concurrency_overrides(current)

    record_event(
        OrchestratorEventType.LANE_RESUMED,
        {"client": client, "lane": name, "source": _LANE_PAUSE_SOURCE_OPERATOR},
    )
    click.echo(f"Lane '{name}' resumed for client '{client}'.")
