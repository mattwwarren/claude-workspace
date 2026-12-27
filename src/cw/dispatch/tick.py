"""One dispatch tick: preflight gates, per-client snapshot, and lane dispatch.

Part of the ``cw.dispatch`` package split (#1311, part 2): the ``dispatch_tick``
orchestration and its per-tick helpers, carved out of ``_legacy`` so the tick
path and the event loop live in separate submodules."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from cw.collision import detect_wave_collisions
from cw.config import (
    load_effective_clients,
    load_state,
)
from cw.dev_queue import (
    dev_queue_lock,
    load_dev_queue,
    load_plan,
)
from cw.exceptions import SessionsLockTimeoutError
from cw.executor_diagnostics import cleanup_expired_diagnostics
from cw.models import (
    DEFAULT_DISK_PRESSURE_MIN_FREE_GB,
    DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION,
    DEFAULT_DISK_PRESSURE_MIN_FREE_INODES,
    ClientConfig,
    QueueItemStatus,
    counts_toward_client_ceiling,
    occupies_lane_slot,
)
from cw.models.session import session_statuses_by_id
from cw.native_daemon import get_native_daemon_client
from cw.worktree import active_tick_fetch

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from cw.dispatch.lanes import _ClientDispatchResult
    from cw.models import (
        ClientConfig,
        CwState,
        DevQueueStore,
        LaneConfig,
        OrchestratorConfig,
        SessionStatus,
    )
    from cw.native_daemon import NativeDaemonClient
    from cw.worktree import FetchWarningKey, UnresolvablePathWarningKey
from cw.dispatch.claimed_comments import sweep_claimed_comments
from cw.dispatch.gating import (
    _apply_disk_pressure_gate,
    _apply_ssh_key_gate,
    _emit_availability_skip,
    _emit_stale_skip,
    _emit_usage_limit_skip_events,
    _reconcile_usage_limited,
    _resolve_availability_once,
    _resolve_freshness,
)
from cw.dispatch.host_capacity import HostCapacityContext, resolve_host_capacity
from cw.dispatch.lanes import (
    _dispatch_client_lanes,
    _record_client_freshness_block,
    _reset_client_freshness_blocks,
)
from cw.dispatch.outbox_drain import launch_outbox_drains

_log = logging.getLogger("cw.dispatch")


@dataclass(frozen=True)
class DispatchTickResult:
    """Return value of :func:`dispatch_tick`.

    ``spawned`` — number of sessions started this tick.
    ``usage_limit_detected`` — True if a usage limit was detected this tick
    (either from spawn-time :class:`~cw.exceptions.UsageLimitError` or from
    :attr:`~cw.reconcile.ReconcileReport.usage_limited`). The caller
    (:func:`run_dispatch_loop`) uses this to set the back-off window.
    ``--once`` mode intentionally does not back off (single tick, no loop state).
    ``usage_limit_clients`` — the clients that hit a usage limit THIS tick,
    each mapped to the reset instant its spawn-time message named (#1409).
    None as a value means "nothing parsed", which :func:`run_dispatch_loop`
    reads as "use the flat back-off" for that client. Keyed per client, never
    a single fleet-wide instant: one client's multi-hour parsed reset must not
    park clients that never hit a limit. On the reconcile-derived path — which
    early-returns above the client loop and carries no client name at all —
    every known client is present with a None value, the behavior-preserving
    reading of the pre-#1409 fleet-wide scalar.
    """

    spawned: int
    usage_limit_detected: bool = False
    usage_limit_clients: Mapping[str, datetime | None] = field(default_factory=dict)


def _combine_usage_limit_reset_at(
    already_detected: bool,
    current: datetime | None,
    new: datetime | None,
) -> datetime | None:
    """Fold a detection into ONE client's running reset value (#1409).

    *already_detected* is whether this client already has an entry this tick.
    First detection takes *new* as is. On a later one, an unparsed side (None)
    on EITHER end collapses that client to None: the flat
    ``usage_limit_backoff_seconds`` is today's behavior, so a mixed result is
    never worse than the status quo. Otherwise the later instant wins.

    Scoped to a single client (review round 1). The fold used to run ACROSS
    clients, on the reasoning that "the fleet is limited until the last of
    them lifts" — which stopped being true the moment windows became
    per-client. Today the lane loop breaks on a client's first usage limit, so
    the repeat-detection arms are a guard against that invariant changing, not
    a live path.

    Reconcile-derived detections never reach here — :func:`dispatch_tick`
    early-returns above the client loop for those.
    """
    if not already_detected:
        return new
    if current is None or new is None:
        return None
    return max(current, new)


def _window_is_open(windows: Mapping[str, datetime], name: str, now: datetime) -> bool:
    """Is *name*'s back-off window still open at *now*? (#2276)

    The one definition of "this client is limited": the spawn gate and the
    reconcile fallback both consult it, so the two cannot disagree about which
    windows are live.
    """
    return (until := windows.get(name)) is not None and now < until


def _apply_usage_limit_gate(
    clients: dict[str, ClientConfig],
    usage_limited_until: Mapping[str, datetime],
    *,
    config: OrchestratorConfig,
    state: CwState,
) -> tuple[dict[str, ClientConfig], bool]:
    """Drop clients whose back-off window is still open (#1409).

    Returns ``(still_eligible, every_client_was_limited)``. Each skipped
    client gets its usual ``dispatch.tick`` event with
    ``skip_reason=USAGE_LIMITED``; the rest dispatch normally in the same
    tick, which is the whole point of keying the window per client.

    The second element exists to preserve one pre-#1409 behavior exactly: when
    the window covered the entire fleet the tick returned
    ``usage_limit_detected=False`` BEFORE the reconcile gate, so a still-open
    window was never mistaken for a fresh detection and re-armed (which would
    extend it). The caller reproduces that early return.
    """
    now = datetime.now(UTC)
    limited = {
        name: client
        for name, client in clients.items()
        if _window_is_open(usage_limited_until, name, now)
    }
    if not limited:
        return clients, False
    _emit_usage_limit_skip_events(limited, config, state)
    eligible = {name: client for name, client in clients.items() if name not in limited}
    return eligible, not eligible


def _reset_freshness_latch_unless_degraded(client_name: str) -> None:
    """Reset *client_name*'s freshness-block latch unless its fetch degraded (#2910).

    A fetch the tick's fetch gate timed out or skipped leaves freshness
    unknown: the latch is neither incremented nor reset, so the expiry writes
    nothing to the concurrency-override file.
    """
    gate = active_tick_fetch()
    if gate is not None and gate.degraded(client_name):
        return
    _reset_client_freshness_blocks(client_name)


def _tick_clients(
    client_filter: str | None,
) -> tuple[dict[str, ClientConfig], tuple[str, ...]]:
    """This tick's clients (narrowed by *client_filter*) and every known name.

    Launches the outbox drains for the narrowed clients and looks up their
    reported comment ids. Extracted from
    ``dispatch_tick`` (#3706) to keep it under the PLR statement cap.
    """
    clients = load_effective_clients()
    # Captured before ``client_filter`` narrows the loop: a reconcile-derived
    # limit is fleet-wide, so it arms every KNOWN client, not just the filtered
    # one -- matching what the pre-#1409 single scalar did on that path.
    known_client_names = tuple(clients)
    if client_filter is not None:
        clients = {client_filter: clients[client_filter]}
    # Outbox drains (#3706): before every early return, so a usage-limited fleet
    # still drains. A gh drain needs no lane, worktree or git.
    launch_outbox_drains(clients)
    # Reported comment ids (#4598): completions are consumed by now and nothing
    # has been claimed yet, so a settled id is in place before any spawn.
    sweep_claimed_comments(clients)
    return clients, known_client_names


def _sweep_expired_diagnostics(config: OrchestratorConfig) -> None:
    """Best-effort retention sweep of per-session diagnostics bundles (#1239).

    Runs OUTSIDE ``sessions_lock`` (pure filesystem rmtree, no state mutation)
    and swallows every error, mirroring :func:`_reconcile_usage_limited`'s
    broad-catch posture: a cleanup failure (permission, race with a concurrent
    tick) must never abort the tick — the sweep just retries next tick.
    Extracted from ``dispatch_tick`` to keep it under the PLR branch/statement
    caps. Paired test: tests/test_dispatch.py
    test_dispatch_tick_cleanup_failure_does_not_abort_tick.
    """
    try:
        cleanup_expired_diagnostics(retention_hours=config.diagnostics_retention_hours)
    except Exception:  # noqa: BLE001 — best-effort retention sweep must never abort the tick; see docstring
        _log.exception("diagnostics cleanup failed during dispatch_tick; continuing")


def _build_plan_order(*, use_plan: bool) -> dict[str, list[str]]:
    """Build the per-client ticket priority ordering from the persisted plan.

    Returns an empty mapping when ``use_plan`` is False or no plan is found;
    otherwise maps each client to its plan-ordered ticket ids.
    """
    plan_order_by_client: dict[str, list[str]] = {}
    if use_plan:
        plan = load_plan()
        if plan is not None:
            for plan_task in plan.tasks:
                plan_order_by_client.setdefault(plan_task.client, []).append(
                    plan_task.ticket_id,
                )
    return plan_order_by_client


class _ClientTickSnapshot(NamedTuple):
    """A client's per-tick numeric fields for dispatch.tick skip events.

    ``running_count`` / ``client_ceiling`` / ``pending_count`` are plain
    ``int``s naming distinct concepts (running sessions, per-client cap,
    queued tasks) — named fields (vs. a bare positional tuple) prevent a
    transposition mypy can't catch (e.g. swapping running/pending) while
    still unpacking positionally at the call site like a plain tuple.
    """

    running_count: int
    client_ceiling: int
    queue_snapshot: DevQueueStore
    pending_count: int


def _client_tick_snapshot(
    client: ClientConfig,
    *,
    state: CwState,
    config: OrchestratorConfig,
) -> _ClientTickSnapshot:
    """Compute a client's per-tick numeric fields for dispatch.tick skip events.

    Extracted from :func:`dispatch_tick`'s loop body so both preflight gates
    (availability, freshness) can emit a dispatch.tick skip event with all four
    numeric fields populated. Single dev-queue lock acquisition — the returned
    ``queue_snapshot`` is reused by the caller for stale-task and per-lane
    counts.
    """
    running_count = sum(
        1 for s in state.sessions if counts_toward_client_ceiling(s, client.name)
    )
    client_ceiling = config.per_client_ceiling.get(client.name, config.default_ceiling)
    with dev_queue_lock():
        queue_snapshot = load_dev_queue()
    pending_count = sum(
        1
        for t in queue_snapshot.tasks
        if t.client == client.name and t.status == QueueItemStatus.PENDING
    )
    return _ClientTickSnapshot(
        running_count=running_count,
        client_ceiling=client_ceiling,
        queue_snapshot=queue_snapshot,
        pending_count=pending_count,
    )


def _resolve_host_budget_snapshot(
    state: CwState, queue: DevQueueStore, config: OrchestratorConfig
) -> HostCapacityContext:
    """Resolve this tick's host-capacity numbers, once, before the client loop (#1444).

    ``.remaining`` is ``None`` (feature off, no-op fold downstream) when
    ``config.host_session_budget`` is unset; otherwise ``budget - running``,
    floor unclamped (a negative value simply means every client is
    host-capacity-gated this tick). Extracted from :func:`dispatch_tick` to
    keep it within the PLR0912/PLR0915 ceilings (CLAUDE.md).
    """
    host_running, host_budget = resolve_host_capacity(state, queue, config)
    host_slots_remaining = None if host_budget is None else host_budget - host_running
    return HostCapacityContext(
        running=host_running, budget=host_budget, remaining=host_slots_remaining
    )


def _dispatch_client_with_host_budget(
    client: ClientConfig,
    effective_lanes: list[LaneConfig],
    queue_snapshot: DevQueueStore,
    *,
    session_statuses: Mapping[str, SessionStatus],
    running_count: int,
    client_ceiling: int,
    cap: int,
    pending_count: int,
    cap_full: bool,
    running_by_lane: dict[str, int],
    priority_ids: list[str] | None,
    config: OrchestratorConfig,
    resolved_native_daemon: NativeDaemonClient,
    parent: str | None,
    emit: Callable[[str], None] | None,
    usage_limited_until: datetime | None,
    host_capacity: HostCapacityContext,
    warned_unresolvable: set[UnresolvablePathWarningKey] | None,
    freshness_detail: str | None,
) -> tuple[_ClientDispatchResult, HostCapacityContext]:
    """Wrap :func:`_dispatch_client_lanes` with the host-capacity gate (#1444).

    Delegates to :func:`_dispatch_client_lanes` with the given *host_capacity*
    snapshot, then returns its own remaining budget decremented by this
    client's spawn count -- extracted to keep :func:`dispatch_tick`'s client
    loop within the PLR0912/PLR0915 ceilings (CLAUDE.md).
    """
    client_result = _dispatch_client_lanes(
        client,
        effective_lanes,
        queue_snapshot,
        session_statuses=session_statuses,
        running_count=running_count,
        client_ceiling=client_ceiling,
        cap=cap,
        pending_count=pending_count,
        cap_full=cap_full,
        running_by_lane=running_by_lane,
        priority_ids=priority_ids,
        config=config,
        resolved_native_daemon=resolved_native_daemon,
        parent=parent,
        emit=emit,
        warned_unresolvable=warned_unresolvable,
        usage_limited_until=usage_limited_until,
        host_capacity=host_capacity,
        freshness_detail=freshness_detail,
    )
    return client_result, host_capacity.decremented(client_result.spawned)


def _resolve_client_lane_context(
    client: ClientConfig,
    queue_snapshot: DevQueueStore,
    client_ceiling: int,
    *,
    session_statuses: Mapping[str, SessionStatus],
) -> tuple[dict[str, int], list[LaneConfig]]:
    """Build a client's per-lane running count and effective lane list for this tick.

    Returns ``(running_by_lane, effective_lanes)``. Tasks in RUNNING,
    BLOCKED_ON_USER, or AWAITING_OPERATOR_SIGNOFF count toward their lane's
    cap (ADR-0006: BLOCKED_ON_USER occupies the slot; #990 extends this to a
    signoff-parked ticket, which is likewise not eligible for re-dispatch) —
    via :func:`occupies_lane_slot`, which carves out a BLOCKED_ON_USER row
    parked ``disposition=terminal_sibling`` (#2100): that park holds no real
    work, and counting it would never let its slot free up. Reuses the
    *queue_snapshot* the caller already holds — nothing between the two
    points mutates the queue (auto-ff is git-only). For clients with no
    declared lanes, the synthesized default
    lane's ``max_parallel`` is overridden with *client_ceiling* so
    backward-compat behaviour is preserved. Extracted from
    :func:`dispatch_tick` to keep it within the PLR0912/PLR0915 ceilings
    (CLAUDE.md).
    """
    running_by_lane: dict[str, int] = {}
    for qt in queue_snapshot.tasks:
        if qt.client != client.name:
            continue
        if not occupies_lane_slot(qt, session_statuses=session_statuses):
            continue
        lane_key = qt.lane
        running_by_lane[lane_key] = running_by_lane.get(lane_key, 0) + 1

    effective_lanes = client.effective_lanes
    if not client.lanes:
        effective_lanes = [
            effective_lanes[0].model_copy(update={"max_parallel": client_ceiling})
        ]
    return running_by_lane, effective_lanes


class _PreflightGateResult(NamedTuple):
    """Resolved verdicts from :func:`_run_preflight_gates`.

    ``available`` and ``gated`` are both plain ``bool``s naming distinct
    concepts (gh-availability verdict, whether to skip this client) — named
    fields (vs. a bare positional tuple) prevent a transposition mypy can't
    catch (e.g. swapping ``gated`` and ``available``) while still unpacking
    positionally at the call site like a plain tuple, same rationale as
    :class:`_ClientTickSnapshot`.
    """

    available: bool
    ssh_key_available: bool | None
    gated: bool


def _run_preflight_gates(
    client: ClientConfig,
    queue_snapshot: DevQueueStore,
    *,
    session_statuses: Mapping[str, SessionStatus],
    available: bool | None,
    ssh_key_available: bool | None,
    pending_count: int,
    running_count: int,
    cap: int,
    emit: Callable[[str], None] | None,
    warned_ssh_key: set[str] | None,
    warned_disk_pressure: set[str] | None = None,
    ssh_key_gate_enabled: bool = True,
    disk_pressure_gate_enabled: bool = True,
    disk_pressure_min_free_gb: float = DEFAULT_DISK_PRESSURE_MIN_FREE_GB,
    disk_pressure_min_free_inodes: float = DEFAULT_DISK_PRESSURE_MIN_FREE_INODES,
    disk_pressure_min_free_inode_fraction: float = (
        DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION
    ),
) -> _PreflightGateResult:
    """Resolve + apply the three preflight gates, in precedence order.

    Combines all three independent per-client pre-claim gates (fleet-wide
    gh-availability, then SSH-agent-key (#927), then claim-time disk-pressure
    (#1887)) behind a single caller-side branch: :func:`dispatch_tick`'s
    client loop keeps one `if gated: continue` for all of them instead of one
    per gate, keeping ``dispatch_tick`` under the PLR0912/PLR0915 ceilings
    (CLAUDE.md) as each gate is added.

    Returns the resolved (memoized) verdicts to thread back into the caller's
    loop-scoped variables, and whether the client should be skipped this tick
    (its own dispatch.tick skip event has already been emitted when
    ``gated`` is True). ``ssh_key_available`` is returned unresolved
    (possibly still ``None``) when gated on the availability check first,
    since the SSH-key probe short-circuits and is never reached in that
    case.

    ``ssh_key_gate_enabled`` (GitHub #1437) is the operator escape hatch: for
    a client whose push remote engages the probe (see
    :func:`~cw.dispatch.gating.ssh_key._apply_ssh_key_gate`, GitHub #1495 -- an
    HTTP(S)/local remote skips the probe entirely and leaves
    ``ssh_key_available`` unresolved), the probe runs unconditionally (needed
    either way to compute the resolved verdict threaded back to the caller,
    and to populate the bypass event's ``probe_result``), but when the probe
    reports unavailable and this is False, the would-be skip is suppressed
    -- a bypass event is recorded instead of the skip, and the client
    proceeds (``gated=False``). Default True reproduces pre-#1437 behavior
    exactly.

    ``disk_pressure_gate_enabled`` / ``disk_pressure_min_free_gb`` (GitHub
    #1887) drive the third gate, applied via
    :func:`~cw.dispatch.gating.disk_pressure._apply_disk_pressure_gate`
    (extracted rather than inlined here to keep this function under the
    PLR0911 six-return ceiling -- see that helper's docstring).
    ``disk_pressure_min_free_inodes`` / ``disk_pressure_min_free_inode_fraction``
    (#2470) add that gate's inode dimension.
    """
    resolved_available = _resolve_availability_once(available)
    if not resolved_available:
        _emit_availability_skip(
            client,
            queue_snapshot,
            session_statuses=session_statuses,
            pending_count=pending_count,
            running_count=running_count,
            cap=cap,
        )
        return _PreflightGateResult(resolved_available, ssh_key_available, True)

    resolved_ssh_key_available, ssh_gated = _apply_ssh_key_gate(
        client,
        queue_snapshot,
        session_statuses=session_statuses,
        ssh_key_available=ssh_key_available,
        pending_count=pending_count,
        running_count=running_count,
        cap=cap,
        emit=emit,
        warned_ssh_key=warned_ssh_key,
        gate_enabled=ssh_key_gate_enabled,
    )
    if ssh_gated:
        return _PreflightGateResult(
            resolved_available, resolved_ssh_key_available, True
        )

    if _apply_disk_pressure_gate(
        client,
        queue_snapshot,
        session_statuses=session_statuses,
        pending_count=pending_count,
        running_count=running_count,
        cap=cap,
        emit=emit,
        warned_disk_pressure=warned_disk_pressure,
        min_free_gb=disk_pressure_min_free_gb,
        min_free_inodes=disk_pressure_min_free_inodes,
        min_free_inode_fraction=disk_pressure_min_free_inode_fraction,
        gate_enabled=disk_pressure_gate_enabled,
    ):
        return _PreflightGateResult(
            resolved_available, resolved_ssh_key_available, True
        )

    return _PreflightGateResult(resolved_available, resolved_ssh_key_available, False)


def dispatch_tick(
    config: OrchestratorConfig,
    *,
    use_plan: bool = False,
    parent: str | None = None,
    native_daemon: NativeDaemonClient | None = None,
    emit: Callable[[str], None] | None = None,
    warned_stale: set[tuple[str, str]] | None = None,
    warned_fetch_fail: set[FetchWarningKey] | None = None,
    warned_collision: set[frozenset[str]] | None = None,
    warned_ssh_key: set[str] | None = None,
    warned_disk_pressure: set[str] | None = None,
    warned_unresolvable: set[UnresolvablePathWarningKey] | None = None,
    usage_limited_until: Mapping[str, datetime] | None = None,
    auto_ff: bool = True,
    client_filter: str | None = None,
    warned_blocks: set[str] | None = None,
) -> DispatchTickResult:
    """Run one dispatch tick.

    For each client that has pending TicketTasks, check how many DAEMON
    sessions are currently ACTIVE or IDLE and compare against the
    per-client cap from *config*.  If below the cap, claim one pending
    task and spawn a Claude session for it.

    Args:
        config: Orchestrator config (per-client caps, tick interval).
        use_plan: If True, respect the persisted DispatchPlan ordering.
        parent: Optional parent session ID. When set, every spawned
            worker is linked to it (``parent_session_id`` +
            bidirectional ``worker_session_ids``) so ``cw orchestrate
            workers`` can list dispatched workers as first-class
            sessions.
        emit: Optional callable for operator-facing stdout lines.
            When None, all human-readable output is suppressed (quiet
            mode).  Typically ``click.echo`` in CLI context.
        warned_stale: Mutable set of ``(client, ticket_id)`` pairs that
            have already received a "main behind origin" warning during
            this dispatcher run.  Prevents repeated spam across ticks.
            Caller owns the set; mutated in-place.
        warned_fetch_fail: Mutable set of ``(client, outcome, reason)``
            fetch-failure keys (:data:`cw.worktree.FetchWarningKey`) that have
            already received a WARNING during this dispatcher run.
            Suppresses repeats of the SAME failure for a persistently
            unreachable remote; a different failure for the same client still
            warns.  Caller owns the set; mutated in-place.
        warned_collision: Mutable set of ``frozenset({ticket_id_a,
            ticket_id_b})`` pairs already warned this loop run. Prevents
            duplicate WAVE_COLLISION events for persistent in-flight
            collisions across ticks. Caller owns the set; mutated
            in-place. When None, dedup is skipped (every tick fires).
        warned_ssh_key: Mutable set used to deduplicate the SSH-key-gate
            operator error line across ticks within this dispatcher run
            (fleet-wide, keyed on a single sentinel -- see
            ``_SSH_KEY_WARN_SENTINEL``). Caller owns the set; mutated
            in-place.
        warned_disk_pressure: Mutable set of client names that have already
            received the disk-pressure-gate operator WARN line during this
            dispatcher run (#1887). Keyed per-client, not fleet-wide like
            ``warned_ssh_key``: each client's ``worktree_base`` may sit on
            its own mount. Caller owns the set; mutated in-place.
        warned_unresolvable: Mutable set of ``(kind, path, error)`` keys
            (:data:`cw.worktree.UnresolvablePathWarningKey`) that have already
            received a WARNING for an unresolvable session/worker occupancy
            record during this dispatcher run. Suppresses repeats of the SAME
            broken record; a different record -- a different path, side, or
            error -- still warns. Caller owns the set; mutated in-place.
        usage_limited_until: Per-client back-off deadlines, keyed by client
            name (#1409). A client with a future deadline is skipped with
            ``skip_reason=USAGE_LIMITED``; every other client dispatches
            normally in the same tick. Only when EVERY client is limited does
            the function return immediately. The windows are set by the caller
            (:func:`run_dispatch_loop`) when a
            :class:`~cw.exceptions.UsageLimitError` is detected.
            Single-tick (``--once``) mode does not set back-off.
        auto_ff: When True (default), attempt to fast-forward local main
            automatically before emitting TICKET_NEEDS_SYNC. Only fires
            when ``check_main_ff_safety`` returns ``"behind"``; other
            states (``"ahead"``, ``"diverged"``, ``"detached"``) still
            fall through to the stale-block path. Pass ``False`` to
            restore legacy block-only behavior.
        client_filter: When set, narrow the client loop to this single
            client name. The caller is responsible for validating that the
            name exists before calling; an unknown name silently produces
            an empty tick.
        warned_blocks: Mutable set of sentinel parse-warning dedup keys
            (#1394) forwarded to the reconcile preamble so a malformed
            ``AUTO_DEV_RESULT`` block warns once, not once per tick. Caller
            owns the set and mutates it in place; it is bounded once per tick
            by ``_reconcile_usage_limited`` (``WARNED_BLOCKS_MAX_KEYS``) and
            is intended to live for the whole dispatcher process. When None,
            warnings are not deduplicated.

    Returns:
        :class:`DispatchTickResult` with ``spawned`` count and
        ``usage_limit_detected`` flag.
    """
    resolved_native_daemon = native_daemon or get_native_daemon_client()
    try:
        any_usage_limit_detected = _reconcile_usage_limited(warned_blocks=warned_blocks)
    except SessionsLockTimeoutError as exc:
        # Another process holds .sessions.lock (#2491). Claiming and spawning
        # would each wait on the same lock, so skip the whole tick and let the
        # next one retry. A skipped tick records NO dispatch.tick event (that
        # event is written once per client at the end of the claim/spawn pass,
        # dispatch/lanes.py), so two watchdogs can notice the gap:
        # - External: `cw watchdog tick` (watchdog._check_dispatch_loop_liveness)
        #   alarms when the newest dispatch.tick is older than
        #   max(4 * tick_interval_seconds, 600s). That covers a wedged-but-alive
        #   loop and needs no pending work.
        # - In-loop: `dispatch_loop_stale` (loop._run_stale_client_watchdog_guarded
        #   -> lanes._stale_pending_clients) pages only for a client whose last
        #   tick is older than TICK_STALE_SECONDS (90s) AND left pending work
        #   behind (pending - claimed > 0) AND is not executor-blocked. It does
        #   NOT fire when the last recorded tick was idle.
        _log.warning(
            "dispatch_tick: skipping tick, sessions lock is held by another"
            " process (%s); will retry next tick",
            exc,
        )
        return DispatchTickResult(spawned=0)
    usage_limit_clients: dict[str, datetime | None] = {}
    windows = usage_limited_until or {}
    _sweep_expired_diagnostics(config)
    clients, known_client_names = _tick_clients(client_filter)
    state = load_state()
    # GitHub #3774: one {session_id: status} map per tick, shared by every
    # occupancy consumer below so running_by_lane and occupants agree.
    session_statuses = session_statuses_by_id(state.sessions)
    spawned = 0

    plan_order_by_client = _build_plan_order(use_plan=use_plan)

    # Wave file-collision detection runs before usage-limit gates so that
    # RUNNING tasks are checked even during backoff — they continue running
    # regardless of whether spawning is paused (#784).
    # Why: writes WAVE_COLLISION events to inbox.jsonl for each new collision pair.
    with dev_queue_lock():
        collision_snapshot = load_dev_queue()
    detect_wave_collisions(
        collision_snapshot.tasks,
        warned_collision=warned_collision,
        emit=emit,
    )

    # Usage-limit back-off gate: skip the clients whose own window is still
    # active (each gets a dispatch.tick event with skip_reason=USAGE_LIMITED)
    # and let the rest of the fleet dispatch normally (#1409).
    clients, all_clients_limited = _apply_usage_limit_gate(
        clients, windows, config=config, state=state
    )
    if all_clients_limited:
        return DispatchTickResult(spawned=0, usage_limit_detected=False)

    # Same-tick race fix: reconcile reverts rate-limited phantom tasks to PENDING
    # on the same tick they're detected. Without this gate the spawn loop runs
    # immediately after reconcile and re-spawns the now-PENDING task, hitting the
    # same limit again. Skip spawning this tick so the caller can set
    # usage_limited_until before the next tick fires (#804).
    if any_usage_limit_detected:
        _emit_usage_limit_skip_events(clients, config, state)
        # Transcript-derived, so it names no client: arm every known client on
        # the flat back-off (None == "no parsed reset"), EXCEPT a client whose
        # window is still open. Re-arming that client would overwrite a live
        # parsed deadline with the flat one (#2276). An empty result is falsy,
        # so the loop skips arming when every known client is already limited.
        now = datetime.now(UTC)
        return DispatchTickResult(
            spawned=0,
            usage_limit_detected=True,
            usage_limit_clients={
                name: None
                for name in known_client_names
                if not _window_is_open(windows, name, now)
            },
        )

    # Tier-1: optionally cap how many clients are eligible per tick.
    # max_parallel_clients=None preserves the original behaviour (all clients).
    dispatched_client_count = 0
    # Fleet-wide availability verdict, memoized across loop iterations (see
    # gate below). ``None`` means "not yet resolved this tick".
    available: bool | None = None
    # SSH-agent-key preflight verdict (#927), memoized the same way as
    # ``available`` -- see the SSH-key gate below.
    ssh_key_available: bool | None = None

    # Host-capacity admission budget (#1444): resolved once per tick,
    # client-filter-independent, against the fleet-wide state/queue snapshots
    # already loaded above (``collision_snapshot`` is an unfiltered
    # DevQueueStore load taken before this loop -- reused here rather than a
    # second dev-queue load). host_capacity.remaining is decremented by each
    # client's spawn count as the loop proceeds so a later-declared client
    # sees the budget already consumed by an earlier-declared one this same
    # tick (R3/R5: fleet-wide, declaration order preserved).
    host_capacity = _resolve_host_budget_snapshot(state, collision_snapshot, config)
    for client in clients.values():
        if (
            config.max_parallel_clients is not None
            and dispatched_client_count >= config.max_parallel_clients
        ):
            break

        # Numeric fields (running, cap, queue snapshot, pending) hoisted above
        # both preflight gates so a dispatch.tick skip event for any of them
        # carries all four. See _client_tick_snapshot.
        running_count, client_ceiling, queue_snapshot, pending_count = (
            _client_tick_snapshot(client, state=state, config=config)
        )
        # Keep legacy cap alias for skip-event and back-off event payloads.
        cap = client_ceiling

        # --- Preflight gates --- highest precedence, run in order:
        # (1) fleet-wide gh-availability (RFC 0011 A5): a TTL-cached `gh auth
        # status` probe, resolved at most ONCE per tick, not once per client
        # — the cached verdict is identical for every client in this loop,
        # so a per-client call would re-read the shared sidecar file N times
        # for the same answer. (2) SSH-agent-key (#927): a session spawned
        # without an unlocked SSH key cannot push, so this holds every
        # client PENDING rather than burn a slot on a guaranteed failure.
        # (3) claim-time disk-pressure (#1887): a `shutil.disk_usage` probe of
        # the client's worktree-base mount, checked before the freshness
        # gate's `git pull --ff-only` can write more data onto an already-tight
        # disk.
        # The first two are memoized (not hoisted above the loop) so they're only
        # resolved once the loop body actually runs for at least one client
        # — an empty ``clients`` dict or a fully-paused fleet
        # (``max_parallel_clients=0``, which breaks on the first iteration
        # above) never probes or pages, matching the pre-#1157 invariant
        # that these checks only fire when there's dispatch work they could
        # gate. Checked before the per-client freshness gate so that during
        # a real outage no client pays the freshness git-fetch cost for a
        # verdict that gets discarded anyway. The availability gate fails
        # open on any resolution error (same posture as _resolve_freshness);
        # the SSH-key gate fails CLOSED on any probe error (missing
        # ssh-add binary, OSError, timeout -- see check_ssh_key_available),
        # holding the fleet PENDING rather than risking a guaranteed-failing
        # spawn. Combined into one helper (see _run_preflight_gates) so this
        # loop keeps a single branch for both gates (PLR0912/PLR0915).
        #
        # Fleet-wide availability outage: hold every client PENDING (no
        # claim, no attempts consumed). Composition pin (RFC 0011 A5): on
        # this gated path NEITHER _record_client_freshness_block NOR
        # _reset_client_freshness_blocks runs — the freshness counter stays
        # frozen during an outage, it must not reset. Same posture applies
        # to the SSH-key and disk-pressure gates.
        available, ssh_key_available, gated = _run_preflight_gates(
            client,
            queue_snapshot,
            session_statuses=session_statuses,
            available=available,
            ssh_key_available=ssh_key_available,
            pending_count=pending_count,
            running_count=running_count,
            cap=cap,
            emit=emit,
            warned_ssh_key=warned_ssh_key,
            warned_disk_pressure=warned_disk_pressure,
            ssh_key_gate_enabled=config.ssh_key_gate_enabled,
            disk_pressure_gate_enabled=config.disk_pressure_gate_enabled,
            disk_pressure_min_free_gb=config.disk_pressure_min_free_gb,
            disk_pressure_min_free_inodes=config.disk_pressure_min_free_inodes,
            disk_pressure_min_free_inode_fraction=(
                config.disk_pressure_min_free_inode_fraction
            ),
        )
        if gated:
            continue

        # --- Freshness gate --- (only reached when the fleet is available)
        # Check whether the client's local default branch is behind origin
        # before claiming any ticket.  Stale repos cause sessions to exit
        # immediately with local_main_diverged_from_origin, burning a slot.
        # On any error, log and proceed so a transient network issue never
        # blocks the whole loop.  When auto_ff and safely behind, this also
        # fast-forwards local main and clears the stale flag on success.
        stale, freshness_detail = _resolve_freshness(
            client, auto_ff=auto_ff, warned_fetch_fail=warned_fetch_fail
        )

        if stale:
            _emit_stale_skip(
                client,
                queue_snapshot,
                session_statuses=session_statuses,
                pending_count=pending_count,
                running_count=running_count,
                cap=cap,
                emit=emit,
                warned_stale=warned_stale,
                freshness_detail=freshness_detail,
            )
            _record_client_freshness_block(client.name, freshness_detail, config=config)
            continue

        # Client passed the freshness gate this tick — reset its consecutive
        # freshness-block latch (RFC 0007 §W2). Short-circuits internally
        # when already 0, so a steady-state healthy client never rewrites
        # the override file. Not for a client whose fetch timed out or was
        # skipped by the tick's fetch gate (#2910): its freshness is unknown.
        _reset_freshness_latch_unless_degraded(client.name)

        # Why: incremented only past the freshness gate — a stale/skipped
        # client does not consume Tier-1 quota, so max_parallel_clients=N
        # always grants N *dispatchable* clients per tick.
        dispatched_client_count += 1
        priority_ids = plan_order_by_client.get(client.name)
        cap_full = running_count >= client_ceiling

        running_by_lane, effective_lanes = _resolve_client_lane_context(
            client,
            queue_snapshot,
            client_ceiling,
            session_statuses=session_statuses,
        )

        client_result, host_capacity = _dispatch_client_with_host_budget(
            client,
            effective_lanes,
            queue_snapshot,
            session_statuses=session_statuses,
            running_count=running_count,
            client_ceiling=client_ceiling,
            cap=cap,
            pending_count=pending_count,
            cap_full=cap_full,
            running_by_lane=running_by_lane,
            priority_ids=priority_ids,
            config=config,
            resolved_native_daemon=resolved_native_daemon,
            parent=parent,
            emit=emit,
            usage_limited_until=windows.get(client.name),
            host_capacity=host_capacity,
            warned_unresolvable=warned_unresolvable,
            freshness_detail=freshness_detail,
        )
        spawned += client_result.spawned
        if client_result.usage_limit_detected:
            usage_limit_clients[client.name] = _combine_usage_limit_reset_at(
                client.name in usage_limit_clients,
                usage_limit_clients.get(client.name),
                client_result.usage_limit_reset_at,
            )
            any_usage_limit_detected = True

    return DispatchTickResult(
        spawned=spawned,
        usage_limit_detected=any_usage_limit_detected,
        usage_limit_clients=usage_limit_clients,
    )
