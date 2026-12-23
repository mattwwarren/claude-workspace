"""Build and render the per-ticket view behind ``cw dev-queue show`` (#2691).

``build_ticket_view`` turns one dev-queue row into a ``TicketView``: the row's
own fields plus what an operator needs to act on it -- the bound session and
its daemon liveness, the resolved attempt ceiling, the last hydrated PR state,
why a PENDING row is not dispatching, the approvals recorded on the row, and
the legal next commands (``cw.dev_queue.next_commands``).
``render_ticket_view`` prints it as one ``key: value`` per line.

Read-only by construction: no dev-queue or sessions lock, no subprocess, no
event emitted. The reads are the unlocked ``load_dev_queue``/``load_state``,
the roster file, the orchestrator and client config, the concurrency-overrides
file, and one dispatch.tick read of the event inbox (the same read
``cw dev-queue status`` makes, under the inbox's own short read lock).

A top-level module, beside ``queue_rows``/``queue_peek``, because it reads
``cw.reconcile._shared``, ``cw.orchestrate`` and ``cw.dispatch``, all of which
sit above ``cw.dev_queue``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cached_property, partial
from typing import TYPE_CHECKING, NamedTuple

import yaml

from cw.config import (
    _load_concurrency_overrides,
    get_effective_client,
    load_orchestrator_config,
    load_state,
)
from cw.dev_queue import _find_ticket, load_dev_queue, session_attention_state
from cw.dev_queue.crud import resolve_client
from cw.dev_queue.gate_backoff import gate_wait_released
from cw.dev_queue.next_commands import next_commands, row_carries_human_opt_in
from cw.dev_queue.scope_drift_guard import (
    PARK_CHANGED,
    ScopeGrantNotAppliedError,
    lock_scope_park,
    scope_park_snapshot,
)
from cw.dispatch import TICK_STALE_SECONDS, resolve_hold_finalize, resolve_signoff
from cw.events import read_events
from cw.exceptions import CwError
from cw.executor import finalize_in_pipeline, pipeline_position
from cw.lane_pause import (
    breaker_tripped,
    build_lane_pause_view,
    render_lane_pause_lines,
)
from cw.large_tier_release import FRICTION_PREFIX as LARGE_TIER_FRICTION_PREFIX
from cw.large_tier_release import resolve_large_tier_release
from cw.models import DispatchSkipReason, OrchestratorEventType, QueueItemStatus
from cw.models.enums import PipelinePosition
from cw.models.ticket_view import (
    ApprovalView,
    AttestationView,
    DispatchSource,
    DispatchView,
    FixAgentView,
    LargeTierReleaseView,
    LastResultView,
    MustFixOverrideView,
    PrView,
    ScopeDecisionView,
    SessionView,
    TicketView,
)
from cw.native_daemon import get_native_daemon_client
from cw.orchestrate import client_tick_snapshots
from cw.pr_hydrate import _parse_pr_url
from cw.queue_rows import _is_fix_dispatch_held
from cw.reconcile._shared import (
    resolve_attempt_ceiling,
    resolve_session_for_task,
    session_daemon_liveness,
    ticket_id_for_session,
)
from cw.tick_snapshot import with_snapshot_ticks
from cw.ticket_view_scope import build_scope_decision

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cw.dev_queue.scope_drift_guard import ScopeParkReader, ScopeParkSnapshot
    from cw.lane_pause import LanePauseView
    from cw.models import (
        ClientConfig,
        ConcurrencyOverrides,
        CwState,
        DevQueueStore,
        OrchestratorConfig,
        OrchestratorEvent,
        Session,
        TicketTask,
    )
    from cw.orchestrate import TickSummary

# How much of a SHA (draft fingerprint, scope-drift head) the text shows.
_SHA_DISPLAY_LEN = 12
_ABSENT = "-"
_NO_APPROVAL = (
    "- (no row-side approval recorded; tracker-comment approvals are not mirrored)"
)
_SESSION_NOT_FOUND = "(session not found)"
_LANE_STAT_KEYS = ("pending", "running", "blocked", "signoff")
_ROW_SKIP_DETAILS: dict[str, str] = {
    DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value: "unproductive attempts at ceiling",
    DispatchSkipReason.LANE_CIRCUIT_PAUSED.value: "lane paused by its circuit breaker",
}


class ViewSources:
    """The reads every row of one command shares, each made at most once.

    A multi-ticket ``add``/``cancel`` builds one view per ticket; passing one
    ``ViewSources`` to every build keeps the roster, config and event-inbox
    reads to one each. Every read is lazy: a non-PENDING row never reads the
    event inbox, and a row with no bound session never reads the roster.
    """

    def __init__(self, *, config: OrchestratorConfig | None = None) -> None:
        self._clients: dict[str, ClientConfig | None] = {}
        self._config = config

    @cached_property
    def roster_ids(self) -> set[str] | None:
        """Live daemon short ids; None when the roster is unreadable."""
        return get_native_daemon_client().list_live_session_short_ids_fail_closed()

    @cached_property
    def orchestrator_config(self) -> OrchestratorConfig:
        return self._config if self._config is not None else load_orchestrator_config()

    @cached_property
    def concurrency_overrides(self) -> ConcurrencyOverrides:
        return _load_concurrency_overrides()

    @cached_property
    def dispatch_ticks(self) -> list[OrchestratorEvent]:
        # With the idle-tick snapshot (#4026), so staleness sees suppressed ticks.
        return with_snapshot_ticks(
            read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])
        )

    @cached_property
    def client_snapshots(self) -> dict[str, TickSummary]:
        return client_tick_snapshots(self.dispatch_ticks)

    def effective_client(self, name: str) -> ClientConfig | None:
        """*name*'s config with runtime lane overrides; None if unconfigured."""
        if name not in self._clients:
            try:
                self._clients[name] = get_effective_client(name)
            except CwError:
                self._clients[name] = None
        return self._clients[name]


def find_ticket_clients(store: DevQueueStore, ticket_id: str) -> list[str]:
    """Every client whose queue holds a row for *ticket_id*, sorted."""
    return sorted({t.client for t in store.tasks if t.ticket_id == ticket_id})


def other_row_count(store: DevQueueStore, ticket_id: str, client: str) -> int:
    """Rows for (*ticket_id*, *client*) beyond the one a view selects.

    A re-enqueued ticket leaves several rows for the same client; other
    clients' rows for the same ticket id do not count.
    """
    rows = sum(
        1 for t in store.tasks if t.ticket_id == ticket_id and t.client == client
    )
    return max(rows - 1, 0)


def next_row_created_at(store: DevQueueStore, task: TicketTask) -> datetime | None:
    """When the next re-enqueued row of *task*'s ticket and client was created.

    The smallest ``created_at`` strictly later than *task*'s among the rows for
    the same ticket id and client, or ``None`` when *task* is the newest. It
    bounds the events that can be *task*'s own (#3792): the selected row is not
    always the newest, so its siblings' events begin where theirs do.
    """
    later = [
        t.created_at
        for t in store.tasks
        if t.ticket_id == task.ticket_id
        and t.client == task.client
        and t.created_at > task.created_at
    ]
    return min(later, default=None)


def resolve_view_client(
    store: DevQueueStore, ticket_id: str, client_override: str | None
) -> str:
    """The client to show *ticket_id* for: the override, else the only match.

    Raises:
        CwError: no client queues *ticket_id*, or several do and no override
            picks one.
    """
    if client_override is not None:
        return client_override
    clients = find_ticket_clients(store, ticket_id)
    if not clients:
        msg = f"No dev-queue task found for ticket '{ticket_id}' in any client."
        raise CwError(msg)
    if len(clients) > 1:
        msg = (
            f"Ticket '{ticket_id}' is queued under {len(clients)} clients"
            f" ({', '.join(clients)}); pass -c <client> to pick one."
        )
        raise CwError(msg)
    return clients[0]


def resolve_human_opt_in(
    task: TicketTask, client_cfg: ClientConfig | None, config: OrchestratorConfig
) -> bool:
    """True iff the ticket, its lane, client or the global default arms a human gate.

    A finalize hold (``hold_finalize`` / lane or client ``finalize_gate`` /
    ``default_finalize_gate``) or operator signoff (``signoff`` / lane
    ``signoff`` / ``default_signoff``), resolved exactly as dispatch resolves
    them. ``next_commands`` passes it as ``operator_opt_in`` so rules 6/6a do
    not advertise the ``requeue --stage finalize`` jump past REVIEW, where
    those gates are evaluated (#2692 R5). An unconfigured client falls
    through to the global default, as in dispatch.
    """
    clients = {} if client_cfg is None else {task.client: client_cfg}
    return (
        resolve_hold_finalize(task, clients, config) is not None
        or resolve_signoff(task, clients, config) is not None
    )


class NextCommandFacts(NamedTuple):
    """The caller-resolved ``next_commands`` inputs a lossy channel needs."""

    operator_opt_in: bool
    position: PipelinePosition
    finalize_in_pipeline: bool


def next_command_facts(task: TicketTask, sources: ViewSources) -> NextCommandFacts:
    """Resolve *task*'s opt-in, pipeline position and finalize fact as ``show`` does.

    For the channels that drop ``NextCommand.purpose`` (``tasks``' NEXT cell
    and the attention stream, #2760 R7). The opt-in and the pipeline reads are
    guarded on their own: an unreadable config counts as armed for the opt-in
    (failing closed only ever removes the ``requeue --stage finalize`` jump,
    never adds one) and as ``INTERIOR`` with FINALIZE present for the position
    and finalize fact (the pre-#2760 / pre-#2765 output; ``approve`` itself
    fails on such a config). The position and the finalize fact come from one
    config read, so they fall back together.
    """
    try:
        client_cfg = sources.effective_client(task.client)
        opt_in = resolve_human_opt_in(task, client_cfg, sources.orchestrator_config)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        opt_in = True
    try:
        client_cfg = sources.effective_client(task.client)
        position = pipeline_position(task, client_cfg)
        finalize = finalize_in_pipeline(task, client_cfg)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        position, finalize = PipelinePosition.INTERIOR, True
    return NextCommandFacts(opt_in, position, finalize)


def build_ticket_view(
    ticket_id: str, client: str, *, now: datetime, sources: ViewSources
) -> TicketView:
    """Build the view of *ticket_id*'s row in *client*'s queue.

    The queue and session state are re-read on every call (a mutating verb's
    echo must see the row it just wrote); everything else comes from
    *sources*. The row is the one ``_find_ticket`` selects, without its
    duplicate-row warning: ``other_rows`` carries that count instead.

    Raises:
        CwError: no row for (*ticket_id*, *client*).
    """
    store = load_dev_queue()
    task = _find_ticket(store, ticket_id, client, warn=False)
    state = load_state()
    session = resolve_session_for_task(task, state)
    client_cfg = sources.effective_client(client)
    ceiling = resolve_attempt_ceiling(client_cfg, task, sources.orchestrator_config)
    opt_in = resolve_human_opt_in(task, client_cfg, sources.orchestrator_config)
    position = pipeline_position(task, client_cfg)
    finalize = finalize_in_pipeline(task, client_cfg)
    details = _blocker_details(session)
    return TicketView(
        ticket_id=task.ticket_id,
        client=task.client,
        status=task.status,
        stage=task.stage,
        disposition=task.disposition,
        blocked_reason=task.blocked_reason,
        blocked_on_pr=None if task.blocked_on_pr is None else task.blocked_on_pr.number,
        blocked_on_repo=None if task.blocked_on_pr is None else task.blocked_on_pr.repo,
        blocker_details=details,
        scope_decision=build_scope_decision(
            task,
            human_owner=opt_in,
            details=details,
            client_cfg=client_cfg,
            session=_scope_grant_session(task, session),
            rows=store.tasks,
        ),
        advisory_note=task.advisory_note,
        lane=task.lane,
        priority=task.priority,
        scope_hint=task.scope_hint,
        attempts=task.attempts,
        unproductive_attempts=task.unproductive_attempts,
        attempt_ceiling=ceiling,
        session=_session_view(task, session, sources),
        fix_agent=_fix_agent_view(task, state, sources),
        last_result=_last_result_view(task, session),
        pr=_pr_view(task),
        auto_merge_rearm_pr_url=task.auto_merge_rearm_pr_url,
        auto_merge_rearm_owed_at=task.auto_merge_rearm_owed_at,
        stage_base_ref=task.stage_base_ref,
        base_branch=task.base_branch,
        dispatch=_dispatch_view(task, ceiling, client_cfg, now=now, sources=sources),
        approval=_approval_view(task),
        large_tier_release=_large_tier_release_view(task, session, client_cfg),
        other_rows=other_row_count(store, ticket_id, client),
        created_at=task.created_at,
        completed_at=task.completed_at,
        next=next_commands(
            task,
            session=session,
            operator_opt_in=opt_in,
            pipeline_position=position,
            finalize_in_pipeline=finalize,
        ),
    )


def _blocker_details(session: Session | None) -> str | None:
    if session is None or session.last_result is None:
        return None
    blocker = session.last_result.get("blocker")
    if not isinstance(blocker, dict):
        return None
    details = blocker.get("details")
    return details if isinstance(details, str) and details else None


def _scope_grant_session(task: TicketTask, session: Session | None) -> Session | None:
    if session is None or ticket_id_for_session(session.name) != task.ticket_id:
        return None
    return session


@contextmanager
def lock_scope_grant_park(
    task: TicketTask, *, infer_client: bool = False
) -> Iterator[ScopeParkReader]:
    """Pin the bound ledger while the caller checks the live PR and park."""
    try:
        session = _scope_grant_session(
            task, resolve_session_for_task(task, load_state())
        )
    except (CwError, OSError, ValueError) as exc:
        raise ScopeGrantNotAppliedError(PARK_CHANGED) from exc
    with lock_scope_park(task, session=session) as path:
        yield partial(_read_locked_scope_park, task, path, infer_client=infer_client)


def _read_locked_scope_park(
    task: TicketTask, path: Path, *, infer_client: bool
) -> ScopeParkSnapshot | None:
    """Re-read local inputs after the GitHub lookup, before committing."""
    try:
        client = get_effective_client(task.client)
        config = load_orchestrator_config(create=False, strict_root=True)
        client_matches = (
            not infer_client
            or resolve_client(task.ticket_id, config, None) == task.client
        )
        session = resolve_session_for_task(task, load_state())
        human_owner = resolve_human_opt_in(
            task, client, config
        ) or row_carries_human_opt_in(task)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        return None
    if not client_matches:
        return None
    return scope_park_snapshot(
        task,
        client,
        human_owner=human_owner,
        session=_scope_grant_session(task, session),
        locked_path=path,
    )


def _fix_agent_view(
    task: TicketTask, state: CwState, sources: ViewSources
) -> FixAgentView | None:
    """The fix agent a held row is waiting on (#3963); None for any other row.

    The fix session is resolved by id from state, the way reconcile's owner
    does it. A recorded id missing from state yields a SessionView with a null
    status, the same "no longer in state" shape the bound session uses.
    """
    if not _is_fix_dispatch_held(task):
        return None
    fix_id = task.fix_dispatch_session_id
    session: SessionView | None = None
    if fix_id is not None:
        fix_session = state.find_by_name_or_id(fix_id)
        if fix_session is None:
            # Not `_session_view(task, None, ...)`: that falls back to the row's
            # review session id, which is the wrong session to name here.
            session = SessionView(
                id=fix_id,
                status=None,
                liveness_bucket=None,
                in_roster=None,
                attention_state=None,
            )
        else:
            session = _session_view(task, fix_session, sources)
    return FixAgentView(
        pending_dispatch=task.pending_fix_dispatch is not None, session=session
    )


def _fix_agent_text(fix_agent: FixAgentView | None) -> str:
    if fix_agent is None:
        return _ABSENT
    if fix_agent.session is None:
        return "dispatch pending (no fix session yet)"
    return _session_text(fix_agent.session)


def _session_view(
    task: TicketTask, session: Session | None, sources: ViewSources
) -> SessionView | None:
    if session is None:
        if task.session_id is None:
            return None
        return SessionView(
            id=task.session_id,
            status=None,
            liveness_bucket=None,
            in_roster=None,
            attention_state=None,
        )
    roster = sources.roster_ids
    in_roster = (
        None if roster is None else session_daemon_liveness(session, roster).in_roster
    )
    return SessionView(
        id=session.id,
        status=session.status.value,
        liveness_bucket=session.liveness_bucket.value,
        in_roster=in_roster,
        attention_state=session_attention_state(task, session),
    )


def _last_result_view(
    task: TicketTask, session: Session | None
) -> LastResultView | None:
    if session is None or session.last_result is None:
        return None
    status = session.last_result.get("status")
    source = session.last_result_source
    return LastResultView(
        status=status if isinstance(status, str) else None,
        source=source.value if source is not None else None,
        at=session.completed_at or task.completed_at,
    )


def _pr_view(task: TicketTask) -> PrView | None:
    if task.pr_url is None:
        return None
    parsed = _parse_pr_url(task.pr_url)
    number = parsed[1] if parsed is not None else None
    state = task.pr_state
    if state is None:
        return PrView(
            url=task.pr_url,
            number=number,
            state=None,
            mergeable=None,
            merge_state_status=None,
            ci_ok=None,
            review_decision=None,
            attention_state=None,
            is_draft=None,
            hydrated_at=None,
        )
    return PrView(
        url=task.pr_url,
        number=number,
        state=state.state,
        mergeable=state.mergeable,
        merge_state_status=state.merge_state_status,
        ci_ok=state.ci_ok,
        review_decision=state.review_decision,
        attention_state=state.attention_state,
        is_draft=state.is_draft,
        hydrated_at=state.hydrated_at,
    )


def _attestation_view(task: TicketTask) -> AttestationView | None:
    att = task.review_attestation
    if att is None:
        return None
    return AttestationView(
        head_sha=att.head_sha, engine=att.engine, reviewer_backend=att.reviewer_backend
    )


def _last_large_tier_rule(session: Session | None) -> str | None:
    """The newest ``large_tier_rule: <rule>`` in the session's friction, if any."""
    if session is None or session.last_result is None:
        return None
    friction = session.last_result.get("friction_highlights")
    if not isinstance(friction, list):
        return None
    rules = [
        entry.removeprefix(LARGE_TIER_FRICTION_PREFIX).strip()
        for entry in friction
        if isinstance(entry, str) and entry.startswith(LARGE_TIER_FRICTION_PREFIX)
    ]
    return rules[-1] if rules else None


def _large_tier_release_view(
    task: TicketTask, session: Session | None, client_cfg: ClientConfig | None
) -> LargeTierReleaseView:
    resolved = resolve_large_tier_release(client_cfg, task.lane)
    return LargeTierReleaseView(
        mode=resolved.mode,
        source=resolved.source,
        last_rule=_last_large_tier_rule(session),
    )


def _approval_view(task: TicketTask) -> ApprovalView | None:
    override = task.must_fix_override
    recorded = (
        task.plan_approved_at,
        task.plan_approved_fingerprint,
        task.scope_drift_approved_extra_files,
        task.scope_drift_approved_head,
        override,
        task.review_attestation,
    )
    if all(value is None for value in recorded):
        return None
    return ApprovalView(
        plan_approved_at=task.plan_approved_at,
        plan_approved_fingerprint=task.plan_approved_fingerprint,
        scope_drift_approved_extra_files=task.scope_drift_approved_extra_files,
        scope_drift_approved_head=task.scope_drift_approved_head,
        must_fix_override=(
            None
            if override is None
            else MustFixOverrideView(
                actor=override.actor,
                reason=override.reason,
                reviewed_sha=override.reviewed_sha,
                recorded_at=override.recorded_at,
            )
        ),
        review_attestation=_attestation_view(task),
    )


def _lane_paused(task: TicketTask, client_cfg: ClientConfig | None) -> bool | None:
    if client_cfg is None:
        return None
    lane = next((ln for ln in client_cfg.effective_lanes if ln.name == task.lane), None)
    return None if lane is None else lane.paused


def _breaker_tripped(task: TicketTask, sources: ViewSources) -> bool:
    """Either of the lane's breaker counters is at its trip point.

    Mirrors ``cw.dispatch.lane_circuit._check_lane_circuit_paused`` through the
    shared :func:`cw.lane_pause.breaker_tripped`. Its third condition, pending
    work in the lane, always holds: this row is PENDING in that lane.
    """
    override = sources.concurrency_overrides.lanes.get(f"{task.client}/{task.lane}")
    threshold = sources.orchestrator_config.lane_circuit_breaker_threshold
    return override is not None and breaker_tripped(override, threshold=threshold)


def _lane_pause_view(task: TicketTask, sources: ViewSources) -> LanePauseView:
    """The pause cause and resume hint of the row's (paused) lane (#2696)."""
    return build_lane_pause_view(
        task.client,
        task.lane,
        sources.concurrency_overrides.lanes.get(f"{task.client}/{task.lane}"),
        auto_resume_enabled=(
            sources.orchestrator_config.lane_circuit_auto_resume_minutes > 0
        ),
    )


def _row_skip_reason(
    task: TicketTask,
    ceiling: int | None,
    lane_paused: bool | None,
    *,
    now: datetime,
    sources: ViewSources,
    wait_released: bool,
) -> str | None:
    """The skip reason derivable live from the row and lane, or None.

    *wait_released* (#2717): the client turned gate-block backoff off, so the
    gate's own ``next_eligible_at`` wait no longer holds the row.
    """
    if (
        not wait_released
        and task.next_eligible_at is not None
        and task.next_eligible_at > now
    ):
        return DispatchSkipReason.SPAWN_ERROR_BACKOFF.value
    if ceiling is not None and task.unproductive_attempts >= ceiling:
        return DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value
    if lane_paused and _breaker_tripped(task, sources):
        return DispatchSkipReason.LANE_CIRCUIT_PAUSED.value
    return None


def _latest_ticket_event(
    events: list[OrchestratorEvent], task: TicketTask
) -> OrchestratorEvent | None:
    """The newest per-ticket dispatch.tick for this (client, ticket)."""
    matches = [
        e
        for e in events
        if e.payload.get("client") == task.client
        and e.payload.get("ticket_id") == task.ticket_id
    ]
    return max(matches, key=lambda e: e.created_at, default=None)


def _is_stale(at: datetime, now: datetime) -> bool:
    return (now - at).total_seconds() > TICK_STALE_SECONDS


def _dispatch_view(
    task: TicketTask,
    ceiling: int | None,
    client_cfg: ClientConfig | None,
    *,
    now: datetime,
    sources: ViewSources,
) -> DispatchView | None:
    """Why a PENDING row is not dispatching, first source that knows.

    Precedence: row-derived facts, then the latest per-ticket dispatch.tick
    event, then the client's latest client-wide tick snapshot. Event and
    snapshot answers carry their age and a stale flag; neither is live.
    """
    if task.status != QueueItemStatus.PENDING:
        return None
    lane_paused = _lane_paused(task, client_cfg)
    wait_released = gate_wait_released(
        task,
        backoff_enabled=client_cfg is None or client_cfg.gate_block_backoff_enabled,
    )
    view = DispatchView(
        skip_reason=None,
        source=DispatchSource.NONE,
        as_of=None,
        stale=False,
        backoff_until=None if wait_released else task.next_eligible_at,
        lane_paused=lane_paused,
        lane_pause=_lane_pause_view(task, sources) if lane_paused else None,
        lane_stats=None,
        lane_occupants=None,
    )
    row_reason = _row_skip_reason(
        task,
        ceiling,
        lane_paused,
        now=now,
        sources=sources,
        wait_released=wait_released,
    )
    if row_reason is not None:
        return view.model_copy(
            update={
                "skip_reason": row_reason,
                "source": DispatchSource.ROW,
                "as_of": now,
            }
        )
    event = _latest_ticket_event(sources.dispatch_ticks, task)
    if event is not None:
        return view.model_copy(
            update={
                "skip_reason": str(event.payload.get("skip_reason", "none")),
                "source": DispatchSource.EVENT,
                "as_of": event.created_at,
                "stale": _is_stale(event.created_at, now),
            }
        )
    snapshot = sources.client_snapshots.get(task.client)
    if snapshot is None:
        return view
    return view.model_copy(
        update={
            "skip_reason": snapshot.skip_reason,
            "source": DispatchSource.LAST_TICK,
            "as_of": snapshot.tick_at,
            "stale": _is_stale(snapshot.tick_at, now),
            "lane_stats": snapshot.lanes.get(task.lane),
            "lane_occupants": snapshot.lane_occupants.get(task.lane),
        }
    )


# --- text rendering ----------------------------------------------------------


def _ts(value: datetime | None) -> str:
    """ISO-8601 UTC, second precision, ``Z`` suffix; ``-`` when absent."""
    if value is None:
        return _ABSENT
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _or_absent(value: str | None) -> str:
    return value or _ABSENT


def _kv(key: str, value: str) -> str:
    """``key: value``; continuation lines of a multi-line value indent 2."""
    first, *rest = value.split("\n")
    return "\n".join([f"{key}: {first}", *(f"  {line}" for line in rest)])


def _reason_text(view: TicketView) -> str:
    if view.blocked_reason:
        return view.blocked_reason
    if view.advisory_note:
        return f"{view.advisory_note} (advisory)"
    return _ABSENT


def _details_text(view: TicketView) -> str:
    if view.blocker_details:
        return view.blocker_details
    if view.session is not None and view.session.status is None:
        return f"{_ABSENT} {_SESSION_NOT_FOUND}"
    return _ABSENT


def _session_text(session: SessionView | None) -> str:
    if session is None:
        return _ABSENT
    if session.status is None:
        return f"{session.id} {_SESSION_NOT_FOUND}"
    if session.in_roster is None:
        roster = "in_roster=unknown; roster: unreadable"
    else:
        roster = f"in_roster={'yes' if session.in_roster else 'no'}"
    return (
        f"{session.id} ({session.status}, liveness={session.liveness_bucket}, {roster})"
    )


def _last_result_text(result: LastResultView | None) -> str:
    if result is None:
        return _ABSENT
    return (
        f"{_or_absent(result.status)} (source={_or_absent(result.source)})"
        f" at {_ts(result.at)}"
    )


def _pr_text(pr: PrView | None) -> str:
    if pr is None:
        return _ABSENT
    number = f"#{pr.number}" if pr.number is not None else _ABSENT
    if pr.hydrated_at is None:
        return f"{number} {pr.url} hydrated: no"
    return (
        f"{number} {pr.url} state={_or_absent(pr.state)}"
        f" mergeable={_or_absent(pr.mergeable)} hydrated={_ts(pr.hydrated_at)}"
    )


def _lane_snapshot_text(lane: str, dispatch: DispatchView) -> str:
    parts = ["client-wide"]
    if dispatch.lane_stats is not None:
        stats = " ".join(
            f"{key}={dispatch.lane_stats.get(key, 0)}" for key in _LANE_STAT_KEYS
        )
        parts.append(f"lane {lane}: {stats}")
    if dispatch.lane_occupants:
        occupants = ", ".join(
            f"{o.get('ticket_id', _ABSENT)} ({o.get('status', _ABSENT)})"
            for o in dispatch.lane_occupants
        )
        parts.append(f"occupants: {occupants}")
    return "; ".join(parts)


def _skip_detail(lane: str, dispatch: DispatchView, now: datetime) -> str:
    if dispatch.source == DispatchSource.ROW:
        if dispatch.skip_reason == DispatchSkipReason.SPAWN_ERROR_BACKOFF.value:
            until = _ts(dispatch.backoff_until)
            return f"source={DispatchSource.ROW.value}, until {until}"
        detail = _ROW_SKIP_DETAILS.get(dispatch.skip_reason or "", "")
        return (
            f"source={DispatchSource.ROW.value}, {detail}"
            if detail
            else f"source={DispatchSource.ROW.value}"
        )
    age = int((now - dispatch.as_of).total_seconds()) if dispatch.as_of else 0
    stale = ", stale" if dispatch.stale else ""
    head = f"source={dispatch.source.value}, {age}s ago{stale}"
    if dispatch.source == DispatchSource.LAST_TICK:
        return f"{head}, {_lane_snapshot_text(lane, dispatch)}"
    return head


def _pause_continuation(dispatch: DispatchView, now: datetime) -> str:
    """The lane pause block as continuation lines; empty when not paused (#2696).

    ``_kv`` indents each continuation line by 2 more.
    """
    if dispatch.lane_pause is None:
        return ""
    lines = render_lane_pause_lines(dispatch.lane_pause, now=now)
    return "".join(f"\n{line}" for line in lines)


def _skip_reason_text(view: TicketView, now: datetime) -> str:
    dispatch = view.dispatch
    if dispatch is None:
        return _ABSENT
    paused = (
        " [lane paused]"
        if dispatch.lane_paused
        and dispatch.skip_reason != DispatchSkipReason.LANE_CIRCUIT_PAUSED.value
        else ""
    )
    if dispatch.skip_reason is None:
        head = f"{_ABSENT}{paused}"
    else:
        detail = _skip_detail(view.lane, dispatch, now)
        head = f"{dispatch.skip_reason} ({detail}){paused}"
    return head + _pause_continuation(dispatch, now)


def _approval_text(approval: ApprovalView | None) -> str:
    if approval is None:
        return _NO_APPROVAL
    parts: list[str] = []
    fingerprint = approval.plan_approved_fingerprint
    if approval.plan_approved_at is not None or fingerprint is not None:
        plan = f"plan approved {_ts(approval.plan_approved_at)}; approver: not recorded"
        if fingerprint is not None:
            plan += f"; draft={fingerprint[:_SHA_DISPLAY_LEN]}"
        parts.append(plan)
    override = approval.must_fix_override
    if override is not None:
        parts.append(
            f"must-fix override by {override.actor} at {_ts(override.recorded_at)}:"
            f" {override.reason}"
        )
    files = approval.scope_drift_approved_extra_files
    head = approval.scope_drift_approved_head
    if files is not None or head is not None:
        shown_head = head[:_SHA_DISPLAY_LEN] if head is not None else _ABSENT
        parts.append(
            f"scope-drift grant: files={','.join(files or [])} head={shown_head}"
        )
    return "; ".join(parts) if parts else _NO_APPROVAL


def _scope_decision_text(decision: ScopeDecisionView | None) -> str:
    """One line: owner, carried and new paths, and the next action (#3772).

    A park a recovery can act on also names its token and commands (#4042).
    """
    if decision is None:
        return _ABSENT
    carried = ", ".join(decision.carried_paths) or _ABSENT
    new = ", ".join(decision.new_paths) or _ABSENT
    text = (
        f"owner={decision.owner}; carried={carried}; new={new};"
        f" next={decision.next_action}"
    )
    recovery = decision.recovery
    if recovery is None:
        return text
    commands = " | ".join(a.command for a in recovery.actions) or _ABSENT
    return f"{text}; recovery_park={recovery.park_token}; recovery={commands}"


def _attestation_text(approval: ApprovalView | None) -> str:
    """``<head_sha[:12]> engine=<e|-> backend=<b>``, or ``-`` (#3040)."""
    att = approval.review_attestation if approval is not None else None
    if att is None:
        return _ABSENT
    engine = att.engine if att.engine is not None else _ABSENT
    return (
        f"{att.head_sha[:_SHA_DISPLAY_LEN]} engine={engine} "
        f"backend={att.reviewer_backend}"
    )


def _large_tier_release_text(view: LargeTierReleaseView | None) -> str:
    """``<mode> (<lane|client|default>) rule=<last rule|->`` (#4209)."""
    if view is None:
        return _ABSENT
    return f"{view.mode} ({view.source}) rule={_or_absent(view.last_rule)}"


def _blocked_on_text(view: TicketView) -> str:
    """``9`` for a same-repo hold, ``o/r#9`` for a cross-repo one (#3634)."""
    if view.blocked_on_pr is None:
        return _ABSENT
    if view.blocked_on_repo is None:
        return str(view.blocked_on_pr)
    return f"{view.blocked_on_repo}#{view.blocked_on_pr}"


def render_ticket_view(view: TicketView, *, now: datetime | None = None) -> str:
    """The view as text: one ``key: value`` per line, fixed key order.

    Every key is always printed (``-`` when absent); nothing is truncated;
    timestamps are ISO-8601 UTC. *now* (default: the current time) dates the
    ``Ns ago`` ages on ``skip_reason``.
    """
    at = now if now is not None else datetime.now(UTC)
    session = view.session
    pairs = [
        ("ticket", view.ticket_id),
        ("client", view.client),
        ("status", view.status.value),
        ("stage", view.stage.value),
        ("disposition", _or_absent(view.disposition)),
        ("reason", _reason_text(view)),
        (
            "blocked_on_pr",
            _blocked_on_text(view),
        ),
        ("details", _details_text(view)),
        ("lane", view.lane),
        ("priority", str(view.priority)),
        ("attempts", str(view.attempts)),
        ("unproductive_attempts", str(view.unproductive_attempts)),
        (
            "attempt_ceiling",
            "none" if view.attempt_ceiling is None else str(view.attempt_ceiling),
        ),
        ("session", _session_text(session)),
        ("attention", _or_absent(session.attention_state if session else None)),
        ("fix_agent", _fix_agent_text(view.fix_agent)),
        ("last_result", _last_result_text(view.last_result)),
        ("pr", _pr_text(view.pr)),
        ("auto_merge_rearm_pr", _or_absent(view.auto_merge_rearm_pr_url)),
        ("auto_merge_rearm_owed_since", _ts(view.auto_merge_rearm_owed_at)),
        ("stage_base_ref", _or_absent(view.stage_base_ref)),
        ("base_branch", _or_absent(view.base_branch)),
        ("skip_reason", _skip_reason_text(view, at)),
        ("approval", _approval_text(view.approval)),
        ("attestation", _attestation_text(view.approval)),
        ("large_tier_release", _large_tier_release_text(view.large_tier_release)),
        ("scope_decision", _scope_decision_text(view.scope_decision)),
        ("other_rows", str(view.other_rows)),
    ]
    lines = [_kv(key, value) for key, value in pairs]
    lines.append("next:" if view.next else f"next: {_ABSENT}")
    lines.extend(f"  {cmd.command}   # {cmd.purpose}" for cmd in view.next)
    return "\n".join(lines)
