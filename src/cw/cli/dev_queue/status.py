"""Dev-queue status rendering: aggregate table, lane breakdown, per-tick summary.

#2696 added the "Paused lanes:" block (each paused lane's cause, recent spawn
errors, auto-resume time and ``cw lane resume`` hint, shown with or without
tick data or tasks), the per-client "Effective config" line that compares the
last tick's cap with the configured ceiling, and the matching ``paused_lanes``
and ``effective`` keys in ``--json``.

#2516 reads the "Last dispatch tick per client:" snapshot from client-wide
ticks only (``client_tick_snapshots``), so a per-ticket ``dispatch.tick`` can
no longer overwrite a client's tick line. The same single inbox read feeds the
"Pending tickets held by dispatch" block: each PENDING row's current run of
per-ticket skips (``cw.pending_skip_streak``), e.g. a ticket skipped as
``worktree_occupied`` every tick while the client tick reads ``no_pending``.
``--json`` carries it as a per-client ``pending_skips`` list.

#2973 adds the text-only "Commit hooks:" block: clients whose repo declares
commit-stage hooks that ``git commit`` would not run, from the same probe as
``cw doctor``'s ``commit-hook/<client>`` check (machine form in
``cw doctor --json``). ``--json`` is unchanged. The probe is bounded -- a short
per-call timeout and a total budget -- so an advisory line cannot stall status.

#1586 adds live per-client ``pending``, ``running``, ``blocked``, ``completed``,
``cancelled`` and ``failed`` counts to ``--json`` (the table's columns, from
``_status_counts``) and lists every client with queue rows. ``skip_reason``,
``freshness_detail``, ``blocked_branch`` and ``effective.last_tick_cap`` stay
tick-snapshot values; the new ``tick_ts`` dates them (``null`` without a tick).
"""

from __future__ import annotations

import functools
import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import click

from cw._lock_hold import format_longest, read_window, summarize
from cw._util import format_compact_age
from cw.cli._base import handle_errors
from cw.cli._freshness import (
    _emit_freshness_subline,
    _is_freshness_failure_detail,
)
from cw.cli.config_cmds import _client_ceiling
from cw.codex_limit_window import load_codex_usage_limited_until
from cw.config import (
    _load_concurrency_overrides,
    load_clients,
    load_effective_clients,
    load_effective_config,
    load_state,
    state_dir,
)
from cw.dev_queue import list_tickets
from cw.dispatch import TICK_STALE_SECONDS
from cw.dispatch_state import ExecutorBlockedMarker, load_executor_blocked_markers
from cw.doctor.commit_hook import commit_hook_state
from cw.events import read_events
from cw.exceptions import CwError
from cw.lane_pause import (
    iso_z,
    paused_lane_views,
    render_lane_pause_lines,
    worktree_breaker_threshold,
)
from cw.models import (
    DEFAULT_LANE,
    DispatchSkipReason,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    TicketTask,
    occupies_lane_slot,
)
from cw.models.session import session_statuses_by_id
from cw.orchestrate import client_tick_snapshots
from cw.pending_skip_streak import pending_skip_streaks
from cw.reconcile.routed_result_sessions import (
    format_orphan_sessions,
    unowned_ceiling_sessions,
)
from cw.tick_snapshot import with_snapshot_ticks
from cw.usage_limit_window import render_usage_limit_lines, usage_limit_window_views
from cw.worktree import _git_dir

from ._group import _DEFAULT_DISPLAY_STATUSES, _PAUSED_LANE_MARKER, dev_queue
from ._status_counts import StatusCounts, status_counts_by_client
from .tasks import _count_needs_attn, _needs_attn_by_client

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cw.lane_pause import LanePauseView
    from cw.models import (
        ClientConfig,
        ConcurrencyOverrides,
        OrchestratorEvent,
        Session,
        SessionStatus,
    )
    from cw.orchestrate import TickSummary
    from cw.pending_skip_streak import SkipStreak

_logger = logging.getLogger(__name__)

#: Per-git-call timeout and total time budget (seconds) of the commit-hook
#: probe in text-mode status (#2973); the typical probe takes milliseconds.
_COMMIT_HOOK_PROBE_TIMEOUT: Final = 2.0
_COMMIT_HOOK_PROBE_BUDGET: Final = 5.0

_RESUMED_SINCE_TICK = " [resumed since this tick]"
_HELD_HEADER = (
    "Pending tickets held by dispatch"
    " (latest per-ticket skip; xN = consecutive per-ticket tick events):"
)
_SECONDS_PER_MINUTE = 60


def _lane_caps_for_client(
    client_name: str,
    config: OrchestratorConfig,
    clients: Mapping[str, ClientConfig],
) -> dict[str, int]:
    """Resolve each lane's effective cap for *client_name* (dev-queue status rendering).

    Mirrors dispatch_tick's no-lanes override (dispatch.py's client loop): a
    client with no declared lanes is capped at the client ceiling, not
    LaneConfig's max_parallel=1 default. Falls back to a single default-lane
    entry at the ceiling when the client isn't in *clients* -- dev-queue status
    must render even for a client dropped from config while tickets remain
    queued (see #1243), or when clients.yaml could not be loaded at all (*clients*
    is then empty). *clients* is the declared mapping, not the effective one:
    ``load_effective_clients`` rebuilds ``lanes`` from ``effective_lanes``, which
    gives a lane-less client a synthetic ``default`` lane and would change the
    cap above.
    """
    ceiling = config.per_client_ceiling.get(client_name, config.default_ceiling)
    client = clients.get(client_name)
    if client is None or not client.lanes:
        return {DEFAULT_LANE: ceiling}
    return {lane.name: lane.max_parallel for lane in client.lanes}


def _load_session_statuses() -> dict[str, SessionStatus] | None:
    """The ``{session_id: status}`` map for lane occupancy, or ``None``.

    GitHub #3774. Read-only and guarded like :func:`_unowned_ceiling_sessions`:
    an unreadable state file yields ``None``, which makes every BLOCKED_ON_USER
    row count as occupying. Status therefore never fails and never under-reports
    occupancy.
    """
    try:
        return session_statuses_by_id(load_state().sessions)
    except (OSError, ValueError, CwError):
        return None


def _parked_reason(task: TicketTask) -> str:
    """Reason for a freed parked row: blocked_reason, else disposition, else ``-``."""
    return task.blocked_reason or task.disposition or "-"


def _emit_dev_queue_lane_breakdown(
    tasks: list[TicketTask],
    client_name: str,
    config: OrchestratorConfig,
    clients: Mapping[str, ClientConfig],
    *,
    session_statuses: Mapping[str, SessionStatus] | None,
) -> None:
    """Print indented lane lines; occupant line(s) when a lane is noteworthy.

    A lane is noteworthy when it has non-RUNNING occupied status count > 0
    (blocked/signoff) OR is at/over its effective cap -- i.e. exactly when a
    reader could misdiagnose why nothing is claiming (#1243). For a
    single-default-lane client, the base + occupant lines are suppressed
    entirely unless the lane is noteworthy (unchanged quiet-case behaviour);
    for multi-/named-lane clients the base line still prints unconditionally per
    lane as before, with the occupant line added only when that lane is
    noteworthy.
    """
    lanes_seen: set[str] = {t.lane for t in tasks}
    single_default_lane = len(lanes_seen) <= 1 and lanes_seen <= {DEFAULT_LANE}
    lane_caps = _lane_caps_for_client(client_name, config, clients)
    overrides = _load_concurrency_overrides()
    by_lane: dict[str, list[TicketTask]] = {}
    for task in tasks:
        by_lane.setdefault(task.lane, []).append(task)
    for lane_name in sorted(by_lane):
        lane_tasks = by_lane[lane_name]
        pending = sum(1 for t in lane_tasks if t.status == QueueItemStatus.PENDING)
        running = sum(1 for t in lane_tasks if t.status == QueueItemStatus.RUNNING)
        blocked = sum(
            1 for t in lane_tasks if t.status == QueueItemStatus.BLOCKED_ON_USER
        )
        signoff = sum(
            1
            for t in lane_tasks
            if t.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        )
        # The one occupancy rule (#2321, #3774): a freed parked row is no occupant.
        occupants = [
            t
            for t in lane_tasks
            if occupies_lane_slot(t, session_statuses=session_statuses)
        ]
        # GitHub #3774 (R1): parked=N counts BLOCKED_ON_USER rows that free their slot.
        parked = [
            t
            for t in lane_tasks
            if t.status == QueueItemStatus.BLOCKED_ON_USER
            and not occupies_lane_slot(t, session_statuses=session_statuses)
        ]
        cap = lane_caps.get(lane_name, 1)
        at_cap = len(occupants) >= cap
        override = overrides.lanes.get(f"{lane_tasks[0].client}/{lane_name}")
        # A paused lane is noteworthy even with zero occupants -- without
        # this, a single-default-lane client with a circuit-paused lane
        # rendered as if nothing were wrong (#1630's literal bug report), and
        # #2696 dropped the "with pending work" condition so a paused lane
        # never hides.
        paused = override is not None and bool(override.paused)
        noteworthy = (blocked + signoff) > 0 or at_cap or paused
        if single_default_lane and not noteworthy:
            continue
        marker = _PAUSED_LANE_MARKER if paused else ""
        parked_token = f" parked={len(parked)}" if parked else ""
        click.echo(
            f"    lane {lane_name}:"
            f" pending={pending} running={running} blocked={blocked}"
            f" signoff={signoff}{parked_token}{marker}"
        )
        if parked:
            parked_str = ", ".join(
                f"{t.ticket_id} ({_parked_reason(t)})" for t in parked
            )
            click.echo(f"      parked (slot free): {parked_str}")
        if noteworthy and occupants:
            occupant_str = ", ".join(
                f"{t.ticket_id} ({t.status.value})" for t in occupants
            )
            # "lane full" only when actually at/over cap -- a lane with spare
            # capacity that merely has a blocked/signoff occupant is not full,
            # and mislabeling it that way reintroduces the same misdiagnosis
            # risk (#1243) on a lane that could still claim more work.
            label = "lane full" if at_cap else "lane occupants"
            click.echo(f"      {label}: {occupant_str}")


def _stale_tick_annotation(
    client_name: str,
    *,
    age: int,
    markers: dict[str, ExecutorBlockedMarker],
    now: datetime,
) -> str:
    """Render the suffix for a client whose last tick has gone stale (#1742).

    Tick age alone cannot tell a dead dispatch loop from a live one blocked
    inside an executor's review — and the operator's correct response is
    opposite between the two (restart vs. leave it alone). A live marker for
    *client_name* resolves the ambiguity, so it wins over ``[STALE]``.

    *elapsed* is measured from the marker's own ``started_at``, never from the
    tick's *age*: those are two different clocks (how long since the loop last
    reported vs. how long this review has been running).
    """
    blocked = sorted(
        (m for m in markers.values() if m.client == client_name),
        key=lambda m: m.started_at,
    )
    if not blocked:
        return f" [STALE — no tick in {age}s]"
    oldest = blocked[0]
    elapsed = int((now - oldest.started_at).total_seconds())
    more = f" (+{len(blocked) - 1} more)" if len(blocked) > 1 else ""
    return (
        f" [BLOCKED — {oldest.executor} review,"
        f" ticket {oldest.ticket_id}, {elapsed}s{more}]"
    )


def _unowned_ceiling_sessions(
    client_name: str, tasks: Sequence[TicketTask]
) -> tuple[Session, ...]:
    """Sessions counted against *client_name*'s ceiling that no occupied row owns.

    Read-only (#2524): one plain ``load_state()`` read, filtered by the shared
    pure helper, oldest first. An unreadable state file yields ``()``, so the
    annotation falls back to its generic text instead of failing status.
    """
    try:
        state = load_state()
    except (OSError, ValueError, CwError):
        return ()
    return unowned_ceiling_sessions(state.sessions, tasks, client_name)


def _running_row_divergence_annotation(
    tick_running: int,
    task_running: int,
    unowned_sessions: Sequence[Session] = (),
) -> str:
    """Render the suffix for a tick counting more sessions than RUNNING rows (#2142).

    The two numbers on this line come from two independently-computed metrics.
    ``tick.running`` is session-based by deliberate design (``dispatch/lanes.py``:
    a pre-existing DAEMON session is real host load whether or not the queue
    tracks it) and is what ``cap_full`` gates on; the table above counts task
    rows. So an excess is not a contradiction the admission math should
    resolve — but it IS the exact shape an orphaned fix-agent session produces,
    and an operator reading ``running=2/2 cap_full`` beside a single RUNNING row
    otherwise has no way to tell that from ordinary snapshot lag.

    Reporting only: this annotates the divergence, it never changes what is
    admitted. Phrased as a question because snapshot lag can produce it too.

    *unowned_sessions* (#2524) names the ceiling-counted sessions no occupied
    row owns -- e.g. one stranded after its result was already routed -- as
    ``<id> (<ticket>)``, capped at ``ORPHAN_SESSION_ID_CAP``. Empty keeps the
    original generic text.
    """
    counts = (
        f" [ORPHAN? — {tick_running} session(s) counted against the ceiling"
        f" vs {task_running} RUNNING row(s)"
    )
    if not unowned_sessions:
        return f"{counts}; run cw doctor]"
    named = format_orphan_sessions(unowned_sessions)
    return f"{counts}; no occupied row owns: {named}; run cw doctor]"


def _echo_client_rows(
    clients_seen: list[str],
    by_client: dict[str, list[TicketTask]],
    *,
    show_all: bool,
) -> dict[str, int]:
    """Print one per-client summary row and return each client's RUNNING count.

    The returned counts are what ``_running_row_divergence_annotation`` compares
    the dispatch tick's session-based ``running`` against, so the table and the
    annotation can never disagree about how many RUNNING rows a client has.
    """
    running_row_counts: dict[str, int] = {}
    for client_name in clients_seen:
        client_tasks = by_client[client_name]
        counts = StatusCounts.from_tasks(client_tasks)
        running_row_counts[client_name] = counts.running
        needs_attn = _count_needs_attn(client_tasks)
        display_tasks = (
            client_tasks
            if show_all
            else [t for t in client_tasks if t.status in _DEFAULT_DISPLAY_STATUSES]
        )
        ticket_ids = ", ".join(t.ticket_id for t in display_tasks) or "—"
        click.echo(
            f"{client_name:<20} {counts.pending:>7}  {counts.running:>7}"
            f"  {counts.blocked:>7}  {counts.completed:>9}"
            f"  {counts.cancelled:>9}  {counts.failed:>6}"
            f"  {needs_attn:>10}  {ticket_ids}"
        )
    return running_row_counts


def _declared_clients_or_empty() -> dict[str, ClientConfig]:
    """The declared clients, or none when ``clients.yaml`` cannot be loaded.

    The one ``clients.yaml`` parse of a status run (#2936); every lane-cap
    lookup and the paused-lane views share its result. Same tolerance as before
    it: an invalid file must not stop status from naming the override-held
    pauses it can still see, and a client missing from the result falls back to
    the ceiling in :func:`_lane_caps_for_client`.
    """
    try:
        return load_clients()
    except CwError:
        return {}


def _status_paused_views(
    client: str | None,
    overrides: ConcurrencyOverrides,
    config: Callable[[], OrchestratorConfig],
    declared: dict[str, ClientConfig],
) -> list[LanePauseView]:
    """Every paused lane (filtered to *client* when given), sorted (#2696).

    *config* is called only when a lane is paused, for the auto-resume knob,
    so a run with nothing paused never needs the orchestrator config.
    *declared* is :func:`_declared_clients_or_empty`'s result; the pause
    overrides are merged onto it here.
    """
    clients = load_effective_clients(declared)

    def _views(*, auto_resume_enabled: bool) -> list[LanePauseView]:
        return [
            view
            for view in paused_lane_views(
                clients, overrides, auto_resume_enabled=auto_resume_enabled
            )
            if client is None or view.client == client
        ]

    views = _views(auto_resume_enabled=True)
    if views and config().lane_circuit_auto_resume_minutes <= 0:
        views = _views(auto_resume_enabled=False)
    return views


def _echo_paused_lanes(views: list[LanePauseView], *, now: datetime) -> None:
    """Print the "Paused lanes:" block, one cause block per lane (#2696)."""
    if not views:
        return
    click.echo("")
    click.echo("Paused lanes:")
    for view in views:
        first, *rest = render_lane_pause_lines(view, now=now)
        click.echo(f"  {view.client}/{view.lane}: {first}")
        for line in rest:
            click.echo(f"  {line}")


def _echo_commit_hook_warnings(
    declared: Mapping[str, ClientConfig], client: str | None
) -> None:
    """Print the "Commit hooks:" block for clients with a hook problem (#2973).

    Text mode only, like :func:`_echo_longest_lock_holds`: the machine-readable
    form is ``cw doctor --json`` (``commit-hook/<client>``), so ``--json``
    stays unchanged. Only clients that declare commit-stage hooks and have a
    non-transient problem are listed; a git failure or timeout (``transient``)
    is hidden here, since a slow host must not print a spurious warning.

    The probe is bounded: each git call has a short timeout, probing stops
    once the total budget is spent, and one client's unexpected failure is
    logged and skipped rather than stopping status.
    """
    deadline = time.monotonic() + _COMMIT_HOOK_PROBE_BUDGET
    lines: list[str] = []
    for name, config in declared.items():
        if client is not None and name != client:
            continue
        if time.monotonic() >= deadline:
            _logger.warning(
                "commit-hook status probe skipped after %.1fs budget",
                _COMMIT_HOOK_PROBE_BUDGET,
            )
            break
        try:
            state = commit_hook_state(
                _git_dir(config), timeout=_COMMIT_HOOK_PROBE_TIMEOUT
            )
        except Exception:
            _logger.exception("commit-hook status probe failed for client %s", name)
            continue
        if state is not None and not state.ok and not state.transient:
            lines.append(f"  \u26a0 {name}: {state.detail}")
    if not lines:
        return
    click.echo("")
    click.echo("Commit hooks:")
    for line in lines:
        click.echo(line)


@dataclass(frozen=True)
class _EffectiveConfigView:
    """One client's configuration as this command loaded it (#2696).

    ``asdict`` is the ``effective`` object of ``status --json``.
    """

    ceiling: int
    ceiling_source: str
    lane_caps: dict[str, int]
    circuit_breaker_threshold: int
    worktree_breaker_threshold: int
    auto_resume_minutes: int
    auto_resume_max_minutes: int
    last_tick_cap: int | None


def _effective_config_view(
    client_name: str,
    *,
    effective: OrchestratorConfig,
    overrides: ConcurrencyOverrides,
    tick: TickSummary | None,
    clients: Mapping[str, ClientConfig],
) -> _EffectiveConfigView:
    ceiling = _client_ceiling(client_name, overrides, effective)
    threshold = effective.lane_circuit_breaker_threshold
    return _EffectiveConfigView(
        ceiling=ceiling["ceiling"],
        ceiling_source=ceiling["source"],
        lane_caps=_lane_caps_for_client(client_name, effective, clients),
        circuit_breaker_threshold=threshold,
        worktree_breaker_threshold=worktree_breaker_threshold(threshold),
        auto_resume_minutes=effective.lane_circuit_auto_resume_minutes,
        auto_resume_max_minutes=effective.lane_circuit_auto_resume_max_minutes,
        last_tick_cap=tick.cap if tick is not None else None,
    )


def _effective_config_line(client_name: str, view: _EffectiveConfigView) -> str:
    """The ``effective:`` text line, flagging a tick that used another cap."""
    caps = ",".join(f"{name}:{cap}" for name, cap in view.lane_caps.items())
    disabled = " (disabled)" if view.auto_resume_minutes == 0 else ""
    line = (
        f"  {client_name}: effective: ceiling={view.ceiling} ({view.ceiling_source})"
        f" lane_caps={caps} breaker_threshold={view.circuit_breaker_threshold}"
        f" worktree_breaker_threshold={view.worktree_breaker_threshold}"
        f" auto_resume_minutes={view.auto_resume_minutes}{disabled}"
        f" auto_resume_max_minutes={view.auto_resume_max_minutes}"
    )
    if view.last_tick_cap is not None and view.last_tick_cap != view.ceiling:
        # The loop keeps its last-good config when a reload fails (only a
        # log warning), and ``serve --max-parallel`` replaces every ceiling;
        # right after an edit the mismatch can also last one tick.
        line += (
            f" [CONFIG? last tick used cap={view.last_tick_cap},"
            f" configured ceiling={view.ceiling};"
            " reload failed/pending or serve --max-parallel]"
        )
    return line


def _echo_effective_config(
    clients_seen: list[str],
    *,
    effective: OrchestratorConfig,
    overrides: ConcurrencyOverrides,
    tick_data: dict[str, TickSummary],
    clients: Mapping[str, ClientConfig],
) -> None:
    """Print one ``effective:`` line per client in the table (#2696)."""
    click.echo("")
    click.echo(
        "Effective config (declared + runtime overrides, as loaded by this command):"
    )
    for client_name in clients_seen:
        view = _effective_config_view(
            client_name,
            effective=effective,
            overrides=overrides,
            tick=tick_data.get(client_name),
            clients=clients,
        )
        click.echo(_effective_config_line(client_name, view))


def _read_tick_events() -> list[OrchestratorEvent]:
    """Every ``dispatch.tick`` in the inbox: the one read status makes (#2516).

    Plus each idle client's suppressed-tick snapshot (#4026), so an idle
    client's tick line is not marked stale.
    """
    return with_snapshot_ticks(
        read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])
    )


def _held_by_client(
    tasks: Sequence[TicketTask],
    events: list[OrchestratorEvent],
    *,
    now: datetime,
) -> dict[str, list[SkipStreak]]:
    """Each client's PENDING rows with a per-ticket skip streak (#2516).

    Sorted longest streak first, then by ticket id.
    """
    held: dict[str, list[SkipStreak]] = {}
    for streak in pending_skip_streaks(tasks, events, now=now).values():
        held.setdefault(streak.client, []).append(streak)
    for streaks in held.values():
        streaks.sort(key=lambda s: (-s.consecutive, s.ticket_id))
    return held


def _ago(delta: timedelta) -> str:
    """Seconds below a minute, otherwise ``format_compact_age``."""
    seconds = max(int(delta.total_seconds()), 0)
    if seconds < _SECONDS_PER_MINUTE:
        return f"{seconds}s"
    return format_compact_age(delta)


def _echo_pending_skips(
    clients_seen: list[str],
    held: dict[str, list[SkipStreak]],
    *,
    now: datetime,
) -> None:
    """Print the "Pending tickets held by dispatch" block, when any (#2516)."""
    if not held:
        return
    click.echo("")
    click.echo(_HELD_HEADER)
    for client_name in clients_seen:
        for streak in held.get(client_name, []):
            stale = " [stale]" if streak.stale else ""
            click.echo(
                f"  {client_name}: {streak.ticket_id}: {streak.skip_reason}"
                f" x{streak.consecutive}"
                f" (last {_ago(now - streak.last_at)} ago){stale}"
            )


def _pending_skips_json(streaks: list[SkipStreak]) -> list[dict[str, object]]:
    """The ``pending_skips`` list of ``status --json`` (#2516).

    ``consecutive`` counts per-ticket tick events, normally one per tick.
    """
    return [
        {
            "ticket_id": s.ticket_id,
            "skip_reason": s.skip_reason,
            "consecutive": s.consecutive,
            "first_at": iso_z(s.first_at),
            "last_at": iso_z(s.last_at),
            "stale": s.stale,
        }
        for s in streaks
    ]


def _status_json(client: str | None) -> dict[str, dict[str, object]]:
    """The ``status --json`` payload: every client with a tick, pause or queue row.

    A client with a paused lane, a held PENDING row or any queue row but no
    client-wide tick appears with null tick fields and ``tick_ts``. The count
    keys are live queue-row counts (#1586). The effective config is loaded
    once, and only when an entry is emitted.
    """
    events = _read_tick_events()
    tick_data = client_tick_snapshots(events)
    tasks = list_tickets(client)
    attn_by_client = _needs_attn_by_client(tasks)
    counts_by_client = status_counts_by_client(tasks)
    held = _held_by_client(tasks, events, now=datetime.now(UTC))
    overrides = _load_concurrency_overrides()
    config = functools.cache(load_effective_config)
    declared = _declared_clients_or_empty()
    views = _status_paused_views(client, overrides, config, declared)
    names = [c for c in tick_data if client is None or c == client]
    names += sorted({v.client for v in views} - set(names))
    names += sorted({t.client for t in tasks} - set(names))
    windows = {v.client: v for v in usage_limit_window_views(client)}
    names += sorted(set(windows) - set(names))
    codex_until = load_codex_usage_limited_until()
    codex_hold = None if codex_until is None else {"until": iso_z(codex_until)}
    payload: dict[str, dict[str, object]] = {}
    for name in names:
        tick = tick_data.get(name)
        payload[name] = {
            "skip_reason": tick.skip_reason if tick is not None else None,
            "freshness_detail": tick.freshness_detail if tick is not None else None,
            "blocked_branch": tick.blocked_branch if tick is not None else None,
            "needs_attn": attn_by_client.get(name, 0),
            "tick_ts": iso_z(tick.tick_at) if tick is not None else None,
            **asdict(counts_by_client.get(name, StatusCounts())),
            "paused_lanes": [
                v.model_dump(mode="json") for v in views if v.client == name
            ],
            "effective": asdict(
                _effective_config_view(
                    name,
                    effective=config(),
                    overrides=overrides,
                    tick=tick,
                    clients=declared,
                )
            ),
            "pending_skips": _pending_skips_json(held.get(name, [])),
            "usage_limit": windows[name].to_json() if name in windows else None,
            "codex_usage_limit": codex_hold,
        }
    return payload


def _echo_tick_section(
    clients_seen: list[str],
    by_client: dict[str, list[TicketTask]],
    tasks: list[TicketTask],
    *,
    tick_data: dict[str, TickSummary],
    running_row_counts: dict[str, int],
    effective: OrchestratorConfig,
    paused_clients: set[str],
    clients: Mapping[str, ClientConfig],
) -> None:
    """Print the "Last dispatch tick per client:" section."""
    session_statuses = _load_session_statuses()
    markers = load_executor_blocked_markers()
    click.echo("")
    click.echo("Last dispatch tick per client:")
    click.echo(
        "  (snapshot from the most recent dispatch tick"
        " — not live queue state; see the table above)"
    )
    now = datetime.now(UTC)
    for client_name in clients_seen:
        if client_name not in tick_data:
            continue
        tick = tick_data[client_name]
        tick_line = (
            f"  {client_name}: claimed={tick.claimed}  pending={tick.pending}"
            f"  running={tick.running}/{tick.cap}  occupied={tick.occupied}"
            f"  skip={tick.skip_reason}"
        )
        # The tick is a snapshot and the pause list is live (#2696): a
        # lane_circuit_paused tick for a client with no paused lane left
        # predates a resume.
        if (
            tick.skip_reason == DispatchSkipReason.LANE_CIRCUIT_PAUSED
            and client_name not in paused_clients
        ):
            tick_line += _RESUMED_SINCE_TICK
        age_secs = (now - tick.tick_at).total_seconds()
        if age_secs > TICK_STALE_SECONDS:
            tick_line += _stale_tick_annotation(
                client_name, age=int(age_secs), markers=markers, now=now
            )
        # Reuses the count the table above already computed, not
        # tick.lanes: a client gated at cap_full breaks out of the lane
        # loop before any lane_stats entry is written, so tick.lanes is
        # empty in exactly the case this annotation exists for.
        task_running = running_row_counts[client_name]
        if tick.running > task_running:
            tick_line += _running_row_divergence_annotation(
                tick.running,
                task_running,
                _unowned_ceiling_sessions(client_name, tasks),
            )
        click.echo(tick_line)
        freshness_blocked = tick.skip_reason == DispatchSkipReason.FRESHNESS_GATE
        if freshness_blocked or _is_freshness_failure_detail(tick.freshness_detail):
            n_pending = sum(
                1 for t in by_client[client_name] if t.status == QueueItemStatus.PENDING
            )
            _emit_freshness_subline(
                client_name,
                tick.freshness_detail,
                tick.blocked_branch,
                n_pending,
                is_blocked=freshness_blocked,
            )
        _emit_dev_queue_lane_breakdown(
            by_client[client_name],
            client_name,
            effective,
            clients,
            session_statuses=session_statuses,
        )


@dev_queue.command(name="status")
@click.option("--client", "-c", default=None, help="Filter by client.")
@click.option("--json", "output_json", is_flag=True, help="JSON dict keyed by client.")
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="Include completed/cancelled tickets in the TICKETS column (legacy view).",
)
@handle_errors
def dev_queue_status(client: str | None, output_json: bool, show_all: bool) -> None:
    """Show dev queue status grouped by client.

    Paused lanes are listed with their cause and the ``cw lane resume`` hint
    even when the queue is empty or no dispatch tick has run (#2696).
    """
    if output_json:
        click.echo(json.dumps(_status_json(client)))
        return

    tasks = list_tickets(client)
    overrides = _load_concurrency_overrides()
    config = functools.cache(load_effective_config)
    declared = _declared_clients_or_empty()
    views = _status_paused_views(client, overrides, config, declared)
    now = datetime.now(UTC)

    if not tasks:
        click.echo("Dev queue is empty.")
        _echo_paused_lanes(views, now=now)
        _echo_usage_limit_windows(client)
        _echo_commit_hook_warnings(declared, client)
        return

    # Group by client
    clients_seen: list[str] = []
    by_client: dict[str, list[TicketTask]] = {}
    for task in tasks:
        if task.client not in by_client:
            clients_seen.append(task.client)
            by_client[task.client] = []
        by_client[task.client].append(task)

    header = (
        f"{'CLIENT':<20} {'PENDING':>7}  {'RUNNING':>7}  {'BLOCKED':>7}"
        f"  {'COMPLETED':>9}  {'CANCELLED':>9}  {'FAILED':>6}"
        f"  {'NEEDS_ATTN':>10}  TICKETS"
    )
    click.echo(header)
    click.echo("-" * 98)
    running_row_counts = _echo_client_rows(clients_seen, by_client, show_all=show_all)

    events = _read_tick_events()
    tick_data = client_tick_snapshots(events)
    _echo_paused_lanes(views, now=now)
    _echo_usage_limit_windows(client)
    _echo_commit_hook_warnings(declared, client)
    _echo_effective_config(
        clients_seen,
        effective=config(),
        overrides=overrides,
        tick_data=tick_data,
        clients=declared,
    )
    if tick_data:
        _echo_tick_section(
            clients_seen,
            by_client,
            tasks,
            tick_data=tick_data,
            running_row_counts=running_row_counts,
            effective=config(),
            paused_clients={v.client for v in views},
            clients=declared,
        )
    _echo_pending_skips(clients_seen, _held_by_client(tasks, events, now=now), now=now)

    _echo_longest_lock_holds()


def _echo_usage_limit_windows(client: str | None) -> None:
    """Print the active usage-limit windows and the codex hold, if any (#3547)."""
    lines = render_usage_limit_lines(
        usage_limit_window_views(client), load_codex_usage_limited_until()
    )
    if lines:
        click.echo("")
        for line in lines:
            click.echo(line)


def _echo_longest_lock_holds() -> None:
    """Print the last hour's longest completed lock holds, if any (#2637).

    Text mode only: ``--json`` is a dict keyed by client, so the
    machine-readable form lives in ``cw doctor --json`` (``lock-holds``). An
    absent or unreadable sidecar prints nothing.
    """
    now = datetime.now(UTC)
    summaries = summarize(read_window(state_dir(), now=now).records)
    if not summaries:
        return
    click.echo("")
    click.echo(
        f"Longest completed lock hold, last hour: {format_longest(summaries, now)}"
    )
