"""Per-ticket flow counts for ``cw usage-report --flow`` (#4244, RFC 0024 M0).

A pure fold: no I/O, no click, and no import of :mod:`cw.usage_report` (which
imports this module). The CLI reads the inputs and passes them in:

- ``completed``: the usage set, the window's selected sessions with a
  ``completed_at``. Usage, outcomes and accepted plans come from it.
- ``dispatched``: the dispatched set, ticketed sessions started in the window.
  A dispatched session that has not completed by the window end is in flight
  and adds no usage or outcome.
- ``history``: in-window events, the oldest parsed event and every spawn id.
  Event figures are ``None`` unless the history reaches back to the window
  start and every dispatched session has a ``session.spawned`` event.
- ``orchestrator``: the rollout summary, fleet-wide only.

Unknown is never zero: a figure with no record is ``None``. A figure summed
over a session whose usage is missing or not ``recorded`` is a lower bound
(``incomplete_sessions``). Claude-lane sessions record one ``session`` stage
with no per-turn-kind split (``unsplit_sessions``), so the call counts and the
other stages are lower bounds when one contributes.

Privacy: rows are labelled ``T01``, ``T02``, ... in first-dispatch order. No
client, ticket id, session, path, actor, message or finding text is kept; only
counts, token totals and registered reason or status names.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, get_args

from cw.auto_dev_result import (
    FREEFORM_BLOCKER_REASON_PREFIX,
    Status,
    is_known_blocker_reason,
)
from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
)
from cw.codex_review import CODEX_ERROR
from cw.models import OrchestratorEventType, Stage
from cw.models.usage import UsageStage, UsageState
from cw.reconcile import ticket_id_for_session
from cw.usage_flow_stage_local import StageLocalAcc, StageLocalCounts, sum_counts

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from cw.event_archive_retention import EventHistory
    from cw.models import OrchestratorEvent, Session
    from cw.models.usage import SessionUsage, TokenTotals
    from cw.orchestrator_rollout import OrchestratorSummary
    from cw.usage_flow_baseline import FlowComparison

FLOW_SCHEMA_VERSION: Final = 2

NOT_RECORDED_KEYS: Final = ("human_replies_per_ticket",)

#: Bucket for a reason or status outside the allowlist.
OTHER_KEY: Final = "other"
#: Key of a plan session with no ``last_result``.
UNKNOWN_OUTCOME_KEY: Final = "unknown"

#: The line ``cw.plan_review._view`` renders per terminal Plan Reviewer
#: MUST_FIX (``f"- {role} [{severity}] ..."``): the codex lane writes it into
#: ``blocker.details``, the Claude lane from ``LedgerVerdict.details``.
MUST_FIX_LINE_PREFIX: Final = "- Plan Reviewer [MUST_FIX] "
#: The sub-header ``cw.plan_review._view`` puts over a block's open
#: decision lines (``- Plan Reviewer (decision) [...] ...``). Since open decisions
#: park (#4256), only a deadlock block carries them. Decision lines never start
#: with ``MUST_FIX_LINE_PREFIX``, so they are not counted as gaps.
OPEN_DECISIONS_DETAILS_HEADER: Final = "Plan Reviewer open decisions:"
#: The plan-review block reasons whose details list the terminal findings.
_REVIEW_BLOCK_REASONS: Final = frozenset(
    {
        PLAN_UNREVIEWABLE_BLOCKER_REASON,
        PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
        PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    }
)

_REASON_RE: Final = re.compile(r"^[a-z][a-z0-9_]*$")
_STATUSES: Final = frozenset(get_args(Status))
_PLAN_CONSTRAINT_KINDS: Final = frozenset(
    {"adopted_assumption", "non_goal", "plan_decision"}
)
_COUNTED_EVENTS: Final = frozenset(
    {
        OrchestratorEventType.PLAN_LEDGER_RECORDED,
        OrchestratorEventType.TICKET_REQUEUED,
        OrchestratorEventType.OPERATOR_RESOLUTION_RECORDED,
        OrchestratorEventType.OPERATOR_CONSTRAINT_RECORDED,
        OrchestratorEventType.TASK_STAGE_CHANGED,
    }
)


@dataclass(frozen=True)
class FlowTokens:
    """Token figures of the flow report; ``uncached = input - cached``."""

    uncached_input_tokens: int
    output_tokens: int
    cached_input_tokens: int


#: One entry per ``UsageStage``; ``None`` when no session in scope has it.
Stages = dict[UsageStage, FlowTokens | None]


@dataclass(frozen=True)
class UnattributedFlow:
    """Usage-set sessions with no ticket id (fix agents, interactive)."""

    completed_sessions: int
    incomplete_sessions: int
    unsplit_sessions: int
    stages: Stages
    tokens: FlowTokens | None


@dataclass(frozen=True)
class TicketFlow:
    """One ticket's row; field meanings are in the baseline's Output schema."""

    ticket: str
    dispatches: int
    in_flight: int
    completed_sessions: int
    incomplete_sessions: int
    unsplit_sessions: int
    station_calls: int | None
    review_role_calls: int | None
    plan_revisions_proxy: int | None
    automated_requeues_proxy: int | None
    requeue_reasons: dict[str, int] | None
    recorded_resolutions_proxy: int | None
    operator_constraints: int | None
    plan_stage_constraints: int | None
    regressions: int | None
    accepted_plan: bool | None
    plan_outcomes: dict[str, int]
    terminal_must_fix: int | None
    terminal_must_fix_unparsed: int
    stages: Stages
    tokens: FlowTokens | None
    stage_local: StageLocalCounts
    #: Always ``None``: no record attributes a human reply to a ticket.
    unique_human_replies: None = None


@dataclass(frozen=True)
class FlowTotals:
    """Fleet sums over the rows (and ``unattributed`` for usage figures)."""

    tickets: int
    dispatches: int
    in_flight: int
    completed_sessions: int
    incomplete_sessions: int
    unsplit_sessions: int
    station_calls: int | None
    review_role_calls: int | None
    plan_revisions_proxy: int | None
    automated_requeues_proxy: int | None
    requeue_reasons: dict[str, int] | None
    recorded_resolutions_proxy: int | None
    operator_constraints: int | None
    plan_stage_constraints: int | None
    unique_human_replies: int | None
    regressions: int | None
    plan_outcomes: dict[str, int]
    terminal_must_fix: int | None
    terminal_must_fix_unparsed: int
    stages: Stages
    stage_local: StageLocalCounts
    tokens: FlowTokens | None
    accepted_plans: int | None


@dataclass(frozen=True)
class PerAcceptedPlan:
    """Pooled spend divided by the accepted-plan count, rounded per field."""

    planning: FlowTokens | None
    all_stages: FlowTokens | None


@dataclass(frozen=True)
class FlowReport:
    """The finished flow section both renderers consume."""

    window_start: datetime
    window_end: datetime
    events_covered: bool
    sessions_missing: int | None
    tickets: tuple[TicketFlow, ...]
    totals: FlowTotals
    unattributed: UnattributedFlow
    per_accepted_plan: PerAcceptedPlan
    #: ``None`` when no rollout was given: every orchestrator figure is unknown.
    orchestrator: OrchestratorSummary | None
    comparison: FlowComparison | None = None


# --- arithmetic ---------------------------------------------------------------


def _flow_tokens(totals: TokenTotals) -> FlowTokens:
    return FlowTokens(
        uncached_input_tokens=totals.input_tokens - totals.cached_input_tokens,
        output_tokens=totals.output_tokens,
        cached_input_tokens=totals.cached_input_tokens,
    )


def sum_tokens(items: Iterable[FlowTokens | None]) -> FlowTokens | None:
    """Field-wise sum of the non-``None`` items; ``None`` when there are none."""
    present = [t for t in items if t is not None]
    if not present:
        return None
    return FlowTokens(
        uncached_input_tokens=sum(t.uncached_input_tokens for t in present),
        output_tokens=sum(t.output_tokens for t in present),
        cached_input_tokens=sum(t.cached_input_tokens for t in present),
    )


def _add_tokens(acc: FlowTokens | None, totals: TokenTotals) -> FlowTokens:
    item = _flow_tokens(totals)
    if acc is None:
        return item
    return FlowTokens(
        uncached_input_tokens=acc.uncached_input_tokens + item.uncached_input_tokens,
        output_tokens=acc.output_tokens + item.output_tokens,
        cached_input_tokens=acc.cached_input_tokens + item.cached_input_tokens,
    )


def _sum_optional(values: Iterable[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _sum_maps(maps: Iterable[Mapping[str, int] | None]) -> dict[str, int] | None:
    present = [m for m in maps if m is not None]
    if not present:
        return None
    total: Counter[str] = Counter()
    for item in present:
        total.update(item)
    return dict(sorted(total.items()))


def _divide(tokens: FlowTokens | None, count: int) -> FlowTokens | None:
    if tokens is None:
        return None
    return FlowTokens(
        uncached_input_tokens=round(tokens.uncached_input_tokens / count),
        output_tokens=round(tokens.output_tokens / count),
        cached_input_tokens=round(tokens.cached_input_tokens / count),
    )


def _stages(parts: Mapping[UsageStage, FlowTokens]) -> Stages:
    return {stage: parts.get(stage) for stage in UsageStage}


def _stage_total(stages: Mapping[UsageStage, FlowTokens | None]) -> FlowTokens | None:
    return sum_tokens(stages.values())


# --- per-key accumulation -------------------------------------------------------


@dataclass
class _UsageAcc:
    """Usage figures of one ticket (or of the unattributed sessions)."""

    completed: int = 0
    incomplete: int = 0
    unsplit: int = 0
    station: int | None = None
    review: int | None = None
    revisions: int | None = None
    stages: dict[UsageStage, FlowTokens] = field(default_factory=dict)

    def add(self, usage: SessionUsage | None) -> None:
        self.completed += 1
        if usage is None or usage.state is not UsageState.RECORDED:
            self.incomplete += 1
        if usage is None:
            return
        by_stage = usage.by_stage
        if UsageStage.SESSION in by_stage:
            self.unsplit += 1
        for stage, totals in by_stage.items():
            self.stages[stage] = _add_tokens(self.stages.get(stage), totals)
        if (station := by_stage.get(UsageStage.PLAN_STATION)) is not None:
            self.station = (self.station or 0) + station.turns
        if (review := by_stage.get(UsageStage.REVIEW_ROLE)) is not None:
            self.review = (self.review or 0) + review.turns
        if (plan := by_stage.get(UsageStage.PLAN)) is not None:
            self.revisions = (self.revisions or 0) + max(plan.turns - 1, 0)


@dataclass
class _TicketAcc:
    first_start: datetime | None = None
    first_event: datetime | None = None
    stage_local: StageLocalAcc = field(default_factory=StageLocalAcc)
    dispatches: int = 0
    in_flight: int = 0
    usage: _UsageAcc = field(default_factory=_UsageAcc)
    outcomes: Counter[str] = field(default_factory=Counter)
    must_fix: int = 0
    must_fix_unparsed: int = 0
    sentinel_accepted: bool = False
    requeue_reasons: Counter[str] = field(default_factory=Counter)
    resolutions: set[str] = field(default_factory=set)
    operator_constraints: set[str] = field(default_factory=set)
    plan_constraints: set[str] = field(default_factory=set)
    regressions: int = 0
    stage_accepted: bool = False

    def started(self, at: datetime) -> None:
        at = _utc(at)
        if self.first_start is None or at < self.first_start:
            self.first_start = at

    def seen(self, at: datetime) -> None:
        at = _utc(at)
        if self.first_event is None or at < self.first_event:
            self.first_event = at


def _allowed_reason(reason: object) -> str:
    """A registered blocker reason (or ``codex_error``) as itself, else ``other``."""
    if not isinstance(reason, str):
        return OTHER_KEY
    if reason == CODEX_ERROR:
        return reason
    if reason.startswith(FREEFORM_BLOCKER_REASON_PREFIX):
        return OTHER_KEY
    return reason if is_known_blocker_reason(reason) else OTHER_KEY


def _add_outcome(acc: _TicketAcc, result: Mapping[str, object] | None) -> None:
    """Fold one plan session's ``last_result`` (an untyped dict) into *acc*."""
    if result is None:
        acc.outcomes[UNKNOWN_OUTCOME_KEY] += 1
        return
    status = result.get("status")
    if status == "stage_complete":
        acc.sentinel_accepted = True
    if status != "blocked":
        known = isinstance(status, str) and status in _STATUSES
        acc.outcomes[status if isinstance(status, str) and known else OTHER_KEY] += 1
        return
    blocker = result.get("blocker")
    reason = blocker.get("reason") if isinstance(blocker, dict) else None
    acc.outcomes[_allowed_reason(reason)] += 1
    if reason not in _REVIEW_BLOCK_REASONS or not isinstance(blocker, dict):
        return
    details = blocker.get("details")
    lines = details.splitlines() if isinstance(details, str) else []
    found = sum(1 for line in lines if line.startswith(MUST_FIX_LINE_PREFIX))
    acc.must_fix += found
    acc.must_fix_unparsed += found == 0 and OPEN_DECISIONS_DETAILS_HEADER not in lines


def _reason_key(reason: object) -> str:
    return reason if isinstance(reason, str) and _REASON_RE.match(reason) else OTHER_KEY


def _add_event(acc: _TicketAcc, event: OrchestratorEvent) -> None:
    payload = event.payload
    acc.seen(event.created_at)
    digest = payload.get("text_sha256")
    if event.type is OrchestratorEventType.PLAN_LEDGER_RECORDED:
        acc.stage_local.add_ledger_event(payload)
    elif event.type is OrchestratorEventType.TICKET_REQUEUED:
        acc.requeue_reasons[_reason_key(payload.get("reason"))] += 1
    elif event.type is OrchestratorEventType.OPERATOR_RESOLUTION_RECORDED:
        if isinstance(digest, str):
            acc.resolutions.add(digest)
    elif event.type is OrchestratorEventType.OPERATOR_CONSTRAINT_RECORDED:
        if isinstance(digest, str) and payload.get("kind") == "operator":
            acc.operator_constraints.add(digest)
        elif isinstance(digest, str) and payload.get("kind") in _PLAN_CONSTRAINT_KINDS:
            acc.plan_constraints.add(digest)
    elif payload.get("direction") == "regress":
        acc.regressions += 1
    elif payload.get("old_stage") == Stage.PLAN.value and (
        payload.get("direction") == "advance"
    ):
        acc.stage_accepted = True


# --- the fold ---------------------------------------------------------------------


@dataclass
class _Fold:
    window_end: datetime
    rows: dict[tuple[str, str], _TicketAcc] = field(default_factory=dict)
    unattributed: _UsageAcc = field(default_factory=_UsageAcc)

    def row(self, client: str, ticket: str) -> _TicketAcc:
        return self.rows.setdefault((client, ticket), _TicketAcc())

    def dispatched(self, session: Session) -> None:
        ticket = ticket_id_for_session(session.name)
        if ticket is None:
            return
        acc = self.row(session.client, ticket)
        acc.dispatches += 1
        acc.started(session.started_at)
        done = session.completed_at
        acc.in_flight += done is None or _utc(done) >= self.window_end

    def completed(self, session: Session) -> None:
        ticket = ticket_id_for_session(session.name)
        if ticket is None:
            self.unattributed.add(session.usage)
            return
        acc = self.row(session.client, ticket)
        acc.started(session.started_at)
        acc.usage.add(session.usage)
        if session.stage is Stage.PLAN:
            _add_outcome(acc, session.last_result)
        elif session.stage is Stage.IMPL:
            acc.stage_local.add_impl_session(session)

    def event(self, event: OrchestratorEvent) -> None:
        client, ticket = event.payload.get("client"), event.payload.get("ticket_id")
        counted = event.type in _COUNTED_EVENTS
        if counted and isinstance(client, str) and isinstance(ticket, str):
            _add_event(self.row(client, ticket), event)


_LAST: Final = datetime.max.replace(tzinfo=UTC)


def _utc(value: datetime) -> datetime:
    """UTC form of *value*; a naive value is read as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _order_key(
    item: tuple[tuple[str, str], _TicketAcc],
) -> tuple[int, datetime, str, str]:
    """Rows with a session by first start; event-only rows last, by first event."""
    (client, ticket), acc = item
    if acc.first_start is not None:
        return (0, acc.first_start, client, ticket)
    return (1, acc.first_event or _LAST, client, ticket)


def _ticket(label: str, acc: _TicketAcc, covered: bool) -> TicketFlow:
    usage = acc.usage
    stages = _stages(usage.stages)

    def ev(value: int) -> int | None:
        return value if covered else None

    return TicketFlow(
        ticket=label,
        stage_local=acc.stage_local.counts(
            covered=covered, deadlocks=acc.outcomes[PLAN_REVIEW_DEADLOCK_BLOCKER_REASON]
        ),
        dispatches=acc.dispatches,
        in_flight=acc.in_flight,
        completed_sessions=usage.completed,
        incomplete_sessions=usage.incomplete,
        unsplit_sessions=usage.unsplit,
        station_calls=usage.station,
        review_role_calls=usage.review,
        plan_revisions_proxy=usage.revisions,
        automated_requeues_proxy=ev(sum(acc.requeue_reasons.values())),
        requeue_reasons=dict(sorted(acc.requeue_reasons.items())) if covered else None,
        recorded_resolutions_proxy=ev(len(acc.resolutions)),
        operator_constraints=ev(len(acc.operator_constraints)),
        plan_stage_constraints=ev(len(acc.plan_constraints)),
        regressions=ev(acc.regressions),
        accepted_plan=(acc.sentinel_accepted or acc.stage_accepted)
        if covered
        else None,
        plan_outcomes=dict(sorted(acc.outcomes.items())),
        terminal_must_fix=acc.must_fix or None,
        terminal_must_fix_unparsed=acc.must_fix_unparsed,
        stages=stages,
        tokens=_stage_total(stages),
    )


def _unattributed(acc: _UsageAcc) -> UnattributedFlow:
    stages = _stages(acc.stages)
    return UnattributedFlow(
        completed_sessions=acc.completed,
        incomplete_sessions=acc.incomplete,
        unsplit_sessions=acc.unsplit,
        stages=stages,
        tokens=_stage_total(stages),
    )


def _human_replies(orchestrator: OrchestratorSummary | None) -> int | None:
    if orchestrator is None:
        return None
    replies, typed = orchestrator.question_replies, orchestrator.typed_messages
    return None if replies is None or typed is None else replies + typed


def _totals(
    rows: Sequence[TicketFlow],
    unattributed: UnattributedFlow,
    orchestrator: OrchestratorSummary | None,
    covered: bool,
) -> FlowTotals:
    stage_rows = [*(r.stages for r in rows), unattributed.stages]
    stages: Stages = {
        stage: sum_tokens(s[stage] for s in stage_rows) for stage in UsageStage
    }
    return FlowTotals(
        tickets=len(rows),
        dispatches=sum(r.dispatches for r in rows),
        in_flight=sum(r.in_flight for r in rows),
        completed_sessions=sum(r.completed_sessions for r in rows)
        + unattributed.completed_sessions,
        incomplete_sessions=sum(r.incomplete_sessions for r in rows)
        + unattributed.incomplete_sessions,
        unsplit_sessions=sum(r.unsplit_sessions for r in rows)
        + unattributed.unsplit_sessions,
        station_calls=_sum_optional(r.station_calls for r in rows),
        review_role_calls=_sum_optional(r.review_role_calls for r in rows),
        plan_revisions_proxy=_sum_optional(r.plan_revisions_proxy for r in rows),
        automated_requeues_proxy=_sum_optional(
            r.automated_requeues_proxy for r in rows
        ),
        requeue_reasons=_sum_maps(r.requeue_reasons for r in rows),
        recorded_resolutions_proxy=_sum_optional(
            r.recorded_resolutions_proxy for r in rows
        ),
        operator_constraints=_sum_optional(r.operator_constraints for r in rows),
        plan_stage_constraints=_sum_optional(r.plan_stage_constraints for r in rows),
        unique_human_replies=_human_replies(orchestrator),
        regressions=_sum_optional(r.regressions for r in rows),
        plan_outcomes=_sum_maps(r.plan_outcomes for r in rows) or {},
        terminal_must_fix=_sum_optional(r.terminal_must_fix for r in rows),
        terminal_must_fix_unparsed=sum(r.terminal_must_fix_unparsed for r in rows),
        stages=stages,
        tokens=_stage_total(stages),
        stage_local=sum_counts(r.stage_local for r in rows),
        accepted_plans=sum(1 for r in rows if r.accepted_plan) if covered else None,
    )


def _per_accepted_plan(totals: FlowTotals) -> PerAcceptedPlan:
    count = totals.accepted_plans
    if not count:
        return PerAcceptedPlan(planning=None, all_stages=None)
    planning = sum_tokens(
        [totals.stages[UsageStage.PLAN], totals.stages[UsageStage.PLAN_STATION]]
    )
    return PerAcceptedPlan(
        planning=_divide(planning, count), all_stages=_divide(totals.tokens, count)
    )


def _is_covered(
    history: EventHistory, dispatched: Sequence[Session], window_start: datetime
) -> bool:
    if history.oldest is None or history.oldest > window_start:
        return False
    return all(s.id in history.spawned_session_ids for s in dispatched)


def _sessions_missing(history: EventHistory, known: frozenset[str]) -> int:
    missing = {
        sid
        for e in history.events
        if e.type is OrchestratorEventType.SESSION_SPAWNED
        if isinstance(sid := e.payload.get("session_id"), str) and sid not in known
    }
    return len(missing)


def build_flow_report(
    *,
    completed: Sequence[Session],
    dispatched: Sequence[Session],
    known_session_ids: frozenset[str],
    history: EventHistory,
    window_start: datetime,
    window_end: datetime,
    orchestrator: OrchestratorSummary | None,
) -> FlowReport:
    """Fold sessions, events and the rollout summary into a :class:`FlowReport`.

    *known_session_ids* holds every session id in the loaded state, so a
    session that started before the window is not counted in
    ``sessions_missing``.
    """
    covered = _is_covered(history, dispatched, _utc(window_start))
    fold = _Fold(window_end=_utc(window_end))
    for session in dispatched:
        fold.dispatched(session)
    for session in completed:
        fold.completed(session)
    if covered:
        for event in history.events:
            fold.event(event)
    ordered = sorted(fold.rows.items(), key=_order_key)
    rows = tuple(
        _ticket(f"T{index:02d}", acc, covered)
        for index, (_, acc) in enumerate(ordered, start=1)
    )
    unattributed = _unattributed(fold.unattributed)
    totals = _totals(rows, unattributed, orchestrator, covered)
    return FlowReport(
        window_start=window_start,
        window_end=window_end,
        events_covered=covered,
        sessions_missing=_sessions_missing(history, known_session_ids)
        if covered
        else None,
        tickets=rows,
        totals=totals,
        unattributed=unattributed,
        per_accepted_plan=_per_accepted_plan(totals),
        orchestrator=orchestrator,
    )


def lower_bounds(incomplete_sessions: int, unsplit_sessions: int) -> tuple[bool, bool]:
    """Whether planning and all-stage spend, respectively, are lower bounds."""
    return incomplete_sessions > 0 or unsplit_sessions > 0, incomplete_sessions > 0
