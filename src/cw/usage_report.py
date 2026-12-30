"""Pure per-model, per-stage spend report over recorded session usage (#3551).

Without ``--flow``, ``cw usage-report`` reads ``Session.usage`` and
``Session.cost_breakdown``, plus ``Session.stage``, ``name`` and ``client`` for
the pipeline stage cost section (:mod:`cw.usage_attribution`, #4103) and
``Session.cw_version`` for the run groups below, from the hot ``sessions.json``
and nothing else: not the dev queue (its totals are
per-ticket accumulations that double-count against sessions), not the event
history, not the codex rollouts. With ``--flow`` (#4244) the report also
carries a flow section that :mod:`cw.usage_flow` builds from the event history
(the inbox and its dated event archives) and an optional codex rollout, which
the CLI reads. Session-store archives are never read. This module is pure: no
click, no I/O. It takes the sessions already selected for a window and returns
frozen dataclasses, plus the two renderers (text and JSON) that take only the
finished :class:`UsageReport`.

Privacy (#2842): the default report carries no client, ticket id, session name
or id, branch, lane or path. Model strings are free text that could embed a
path, so only strings matching ``_MODEL_LABEL_RE`` are shown; the rest merge
into one ``other`` row. ``include_identifiers`` is the single opt-in: it adds
the per-client and per-ticket sections and shows raw model strings, except
path-like ones (:func:`_is_path_like`), which always merge into ``other``.

Unavailable is never zero: a session whose usage is unavailable or unknown is
counted in :class:`SessionCounts` and adds nothing to any total.

Run groups (#4674): the JSON always carries ``by_cw_version`` and ``by_effort``.
They count every session in the window, a ``None`` key is unknown, and a group
with no counted session has ``None`` tokens. Effort strings come from the
transcript, so they pass the model-string allowlist whatever the opt-in.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from cw import UNKNOWN_VERSION
from cw.exceptions import CwError
from cw.models.usage import (
    USAGE_UNKNOWN_MODEL,
    SessionUsage,
    TokenTotals,
    UsageStage,
    UsageState,
)
from cw.reconcile import ticket_id_for_session
from cw.usage_attribution import (
    CACHE_READ_WEIGHT,
    CACHE_WRITE_WEIGHT,
    COST_UNIT_APPLIES_TO,
    COST_UNIT_NAME,
    OUTPUT_WEIGHT,
    UNCACHED_INPUT_WEIGHT,
    Attribution,
    StageCostRow,
    build_attribution,
)
from cw.usage_flow_render import flow_lines, flow_to_json

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from cw.models import Session
    from cw.usage_flow import FlowReport

SCHEMA_VERSION: Final = 1

#: Window length when neither ``--days`` nor ``--since`` is given.
DEFAULT_WINDOW_DAYS: Final = 7

#: Label of the merged row for model strings that fail the allowlist.
OTHER_MODEL_LABEL: Final = "other"

#: Model strings shown by default. Anything else (``/home/x/m.gguf``,
#: ``acme/model``) could embed a path or an account name, so it merges into
#: ``other`` unless identifiers are requested.
_MODEL_LABEL_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")

#: Text rendering of an unattributed ticket bucket.
_NO_TICKET_TEXT: Final = "(none)"

#: Text rendering of an unpriced model row; never ``$0.00``.
_NO_PRICE_TEXT: Final = "no price"

#: Key used for an UNAVAILABLE session that carries no reason.
_UNKNOWN_REASON: Final = "unknown"

_TOKEN_HEADERS: Final = (
    "input (incl. cached)",
    "cached",
    "cache write",
    "output",
    "reasoning",
    "total",
    "turns",
)

#: Text rendering of a figure with nothing to compute from; never ``0``.
_NOT_APPLICABLE_TEXT: Final = "n/a"

_FOOTER: Final = (
    "note: dollars are per model only; subagent spend is not included"
    " in the token tables"
)

_ATTRIBUTION_TITLE: Final = (
    "Pipeline stage cost (input-token equivalents, not dollars):"
)

#: ``{carry_sessions}`` and ``{costed_sessions}`` come from the total row.
_ATTRIBUTION_NOTES: Final = (
    "  Weights: uncached input 1x, cache write 2x, cache read 0.1x, output 5x."
    " Every cache write is weighted at the one-hour 2x because the record does"
    " not split tiers.",
    '  Only Claude transcript records are weighted. "no ratios" and "no usage"'
    " sessions are left out of cost and share figures, never counted as zero;"
    " n/a means nothing to compute from.",
    "  Cost includes subagent spend. Carry = start context x (2 + 0.1 x"
    " (turns - 1)), estimated for {carry_sessions} of {costed_sessions} costed"
    " sessions; carry share is carry over their main-session cost.",
    "  Carry share is an upper-leaning estimate that can exceed 100% for a short"
    " session that starts on a warm cache. It is not clamped.",
    "  sessions/ticket counts every session with a ticket id, whatever its usage"
    " state; fix-agent and other unticketed sessions are left out.",
)

_ATTRIBUTION_HEADERS: Final = (
    "stage",
    "sessions",
    "costed",
    "no ratios",
    "no usage",
    "cost",
    "cost share",
    "carry share",
    "subagent share",
    "subagents/session",
    "tickets",
    "sessions/ticket",
)


class CostState(StrEnum):
    """How completely a model row's sessions carry a dollar figure."""

    PRICED = "priced"
    PARTIAL = "partial"
    UNPRICED = "unpriced"


@dataclass(frozen=True)
class UsageWindow:
    """Half-open ``[start, end)`` window, both bounds UTC."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class SessionCounts:
    """How the in-window sessions partition on their recorded usage."""

    in_window: int
    recorded: int
    partial: int
    unavailable: int
    no_usage: int
    counted: int
    unavailable_by_reason: Mapping[str, int]
    partial_unavailable_turns: int


@dataclass(frozen=True)
class ModelRow:
    """Tokens and dollars for one model label."""

    model: str
    sessions: int
    totals: TokenTotals
    priced_sessions: int
    cost_usd: float | None

    @property
    def cost_state(self) -> CostState:
        if self.priced_sessions == self.sessions:
            return CostState.PRICED
        if self.priced_sessions == 0:
            return CostState.UNPRICED
        return CostState.PARTIAL


@dataclass(frozen=True)
class StageRow:
    """Tokens for one usage stage. Dollars are per model only."""

    stage: UsageStage
    sessions: int
    totals: TokenTotals


@dataclass(frozen=True)
class GroupRow:
    """Tokens for one client or one ticket (identifiers only)."""

    key: str | None
    sessions: int
    totals: TokenTotals


@dataclass(frozen=True)
class RunGroupRow:
    """Every session sharing one cw version or effort key; ``None`` is unknown.

    ``totals`` covers the ``counted_sessions`` only, and is ``None`` without any.
    """

    key: str | None
    sessions: int
    counted_sessions: int
    totals: TokenTotals | None


@dataclass(frozen=True)
class UsageReport:
    """The finished report both renderers consume."""

    window: UsageWindow
    counts: SessionCounts
    grand: TokenTotals | None
    models: tuple[ModelRow, ...]
    stages: tuple[StageRow, ...]
    clients: tuple[GroupRow, ...] | None
    tickets: tuple[GroupRow, ...] | None
    archived_files_not_shown: int
    identifiers_included: bool
    attribution: Attribution
    cw_versions: tuple[RunGroupRow, ...]
    efforts: tuple[RunGroupRow, ...]
    #: The ``--flow`` section (#4244); ``None`` without the flag.
    flow: FlowReport | None = None


def _to_utc(value: datetime) -> datetime:
    """UTC form of *value*; a naive value is read as UTC, not local time."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def resolve_window(
    *,
    now: datetime,
    days: int | None,
    since: datetime | None,
    until: datetime | None,
) -> UsageWindow:
    """Resolve the flags to a UTC window; ``until`` defaults to *now*.

    Without *since* the window is the last *days* (default
    :data:`DEFAULT_WINDOW_DAYS`) ending at ``until``. Raises :class:`CwError`
    when the window would be empty or inverted.
    """
    end = _to_utc(until if until is not None else now)
    if since is not None:
        start = _to_utc(since)
    else:
        start = end - timedelta(days=DEFAULT_WINDOW_DAYS if days is None else days)
    if end <= start:
        msg = (
            f"--until ({end.isoformat()}) must be after the window start"
            f" ({start.isoformat()})."
        )
        raise CwError(msg)
    return UsageWindow(start=start, end=end)


def window_anchor(session: Session) -> datetime:
    """The instant a session is placed in a window: ``completed_at or started_at``."""
    return _to_utc(session.completed_at or session.started_at)


def select_sessions(sessions: Iterable[Session], window: UsageWindow) -> list[Session]:
    """Sessions whose anchor falls in ``[window.start, window.end)``."""
    return [s for s in sessions if window.start <= window_anchor(s) < window.end]


def select_dispatched_sessions(
    sessions: Iterable[Session], window: UsageWindow
) -> list[Session]:
    """The dispatched set: ticketed sessions started in ``[start, end)``.

    A session is in it when its name carries a ticket id
    (``<client>/auto-dev/<ticket>``) and its ``started_at`` falls in the window,
    whenever it completed. Interactive and ``fix-<ticket>`` sessions carry no
    ticket id. The caller filters by client first.
    """
    return [
        s
        for s in sessions
        if ticket_id_for_session(s.name) is not None
        and window.start <= _to_utc(s.started_at) < window.end
    ]


def sum_token_totals(items: Iterable[TokenTotals]) -> TokenTotals:
    """Field-wise sum; subsets (cached, reasoning) stay subsets."""
    inp = cached = write = out = reasoning = turns = 0
    for item in items:
        inp += item.input_tokens
        cached += item.cached_input_tokens
        write += item.cache_write_input_tokens
        out += item.output_tokens
        reasoning += item.reasoning_tokens
        turns += item.turns
    return TokenTotals(
        input_tokens=inp,
        cached_input_tokens=cached,
        cache_write_input_tokens=write,
        output_tokens=out,
        reasoning_tokens=reasoning,
        turns=turns,
    )


def _is_path_like(raw: str) -> bool:
    """True when a model string could embed a filesystem path.

    A string containing ``/`` or ``\\``, or starting with ``~`` or ``.``, is
    path-like. Path-like strings never show, even with identifiers requested.
    """
    return "/" in raw or "\\" in raw or raw.startswith(("~", "."))


def model_label(raw: str, *, include_identifiers: bool) -> str:
    """The label shown for a model string, with unsafe strings redacted.

    A string matching ``_MODEL_LABEL_RE`` shows as itself. Any other string
    merges into ``other``, unless ``include_identifiers`` is set and the string
    is not path-like (:func:`_is_path_like`): then the raw string shows.
    """
    if _MODEL_LABEL_RE.fullmatch(raw):
        return raw
    if include_identifiers and not _is_path_like(raw):
        return raw
    return OTHER_MODEL_LABEL


def _total(totals: TokenTotals) -> int:
    return totals.input_tokens + totals.output_tokens


def _counted(sessions: Iterable[Session]) -> list[SessionUsage]:
    """Usage records that contributed tokens (non-empty ``by_model``)."""
    return [s.usage for s in sessions if s.usage is not None and s.usage.by_model]


def _count_sessions(sessions: Sequence[Session]) -> SessionCounts:
    states: dict[UsageState | None, int] = defaultdict(int)
    reasons: dict[str, int] = defaultdict(int)
    partial_turns = 0
    for session in sessions:
        usage = session.usage
        states[usage.state if usage is not None else None] += 1
        if usage is None:
            continue
        if usage.state is UsageState.PARTIAL:
            partial_turns += usage.unavailable_turns
        elif usage.state is UsageState.UNAVAILABLE:
            reason = usage.unavailable_reason
            reasons[reason.value if reason is not None else _UNKNOWN_REASON] += 1
    return SessionCounts(
        in_window=len(sessions),
        recorded=states[UsageState.RECORDED],
        partial=states[UsageState.PARTIAL],
        unavailable=states[UsageState.UNAVAILABLE],
        no_usage=states[None],
        counted=len(_counted(sessions)),
        unavailable_by_reason=dict(sorted(reasons.items())),
        partial_unavailable_turns=partial_turns,
    )


@dataclass
class _ModelAcc:
    totals: list[TokenTotals]
    sessions: int = 0
    priced_sessions: int = 0
    cost: float = 0.0


def _session_model_groups(
    usage: SessionUsage, *, include_identifiers: bool
) -> dict[str, list[str]]:
    """Raw model strings of one session grouped under their shown label."""
    groups: dict[str, list[str]] = defaultdict(list)
    for raw in usage.by_model:
        groups[model_label(raw, include_identifiers=include_identifiers)].append(raw)
    return groups


def _fold_models(
    sessions: Sequence[Session], *, include_identifiers: bool
) -> tuple[ModelRow, ...]:
    accs: dict[str, _ModelAcc] = {}
    for session in sessions:
        usage = session.usage
        if usage is None:
            continue
        costs = session.cost_breakdown or {}
        groups = _session_model_groups(usage, include_identifiers=include_identifiers)
        for label, raws in groups.items():
            acc = accs.setdefault(label, _ModelAcc(totals=[]))
            acc.sessions += 1
            acc.totals.extend(usage.by_model[raw] for raw in raws)
            if all(raw != USAGE_UNKNOWN_MODEL and raw in costs for raw in raws):
                acc.priced_sessions += 1
                acc.cost += sum(costs[raw] for raw in raws)
    rows = [
        ModelRow(
            model=label,
            sessions=acc.sessions,
            totals=sum_token_totals(acc.totals),
            priced_sessions=acc.priced_sessions,
            cost_usd=acc.cost if acc.priced_sessions else None,
        )
        for label, acc in accs.items()
    ]
    rows.sort(key=lambda r: (-_total(r.totals), r.model))
    return tuple(rows)


def _fold_stages(sessions: Sequence[Session]) -> tuple[StageRow, ...]:
    parts: dict[UsageStage, list[TokenTotals]] = defaultdict(list)
    for usage in _counted(sessions):
        for stage, totals in usage.by_stage.items():
            parts[stage].append(totals)
    return tuple(
        StageRow(
            stage=stage,
            sessions=len(parts[stage]),
            totals=sum_token_totals(parts[stage]),
        )
        for stage in UsageStage
        if stage in parts
    )


def _fold_groups(
    sessions: Sequence[Session], key_of: Callable[[Session], str | None]
) -> tuple[GroupRow, ...]:
    parts: dict[str | None, list[TokenTotals]] = defaultdict(list)
    for session in sessions:
        if session.usage is None or not session.usage.by_model:
            continue
        parts[key_of(session)].append(sum_token_totals(session.usage.by_model.values()))
    rows = [
        GroupRow(key=key, sessions=len(items), totals=sum_token_totals(items))
        for key, items in parts.items()
    ]
    rows.sort(key=lambda r: (-_total(r.totals), r.key is None, r.key or ""))
    return tuple(rows)


def _ticket_of(session: Session) -> str | None:
    return ticket_id_for_session(session.name)


def _client_of(session: Session) -> str | None:
    return session.client


def _cw_version_of(session: Session) -> str | None:
    """The spawning cw version; the source-tree sentinel is unknown too."""
    return None if session.cw_version == UNKNOWN_VERSION else session.cw_version


def _effort_of(session: Session) -> str | None:
    """The session's effort levels as one ``+``-joined key, unsafe ones redacted."""
    if session.usage is None or not session.usage.effort_levels:
        return None
    labels = {
        model_label(level, include_identifiers=False)
        for level in session.usage.effort_levels
    }
    return "+".join(sorted(labels))


def _fold_run_groups(
    sessions: Sequence[Session], key_of: Callable[[Session], str | None]
) -> tuple[RunGroupRow, ...]:
    """Group every session, unlike :func:`_fold_groups`, which skips uncounted ones.

    Rows with tokens come first by descending total, then the uncounted ones.
    """
    groups: dict[str | None, list[Session]] = defaultdict(list)
    for session in sessions:
        groups[key_of(session)].append(session)
    rows: list[RunGroupRow] = []
    for key, members in groups.items():
        counted = _counted(members)
        totals = (
            sum_token_totals(t for usage in counted for t in usage.by_model.values())
            if counted
            else None
        )
        rows.append(
            RunGroupRow(
                key=key,
                sessions=len(members),
                counted_sessions=len(counted),
                totals=totals,
            )
        )
    rows.sort(
        key=lambda r: (
            r.totals is None,
            -_total(r.totals) if r.totals is not None else 0,
            r.key is None,
            r.key or "",
        )
    )
    return tuple(rows)


def build_usage_report(
    sessions: Iterable[Session],
    window: UsageWindow,
    *,
    include_identifiers: bool = False,
    archived_files_not_shown: int = 0,
    flow: FlowReport | None = None,
) -> UsageReport:
    """Fold the already-selected *sessions* into a :class:`UsageReport`.

    The caller selects sessions with :func:`select_sessions`; *window* only
    labels the report. The grand total is the sum of ``by_model`` over every
    session with a non-empty ``by_model``, so it equals
    ``SessionUsage.total_tokens`` summed whatever the model labels are.
    """
    selected = list(sessions)
    counted = _counted(selected)
    grand = (
        sum_token_totals(t for usage in counted for t in usage.by_model.values())
        if counted
        else None
    )
    return UsageReport(
        window=window,
        counts=_count_sessions(selected),
        grand=grand,
        models=_fold_models(selected, include_identifiers=include_identifiers),
        stages=_fold_stages(selected),
        clients=_fold_groups(selected, _client_of) if include_identifiers else None,
        tickets=_fold_groups(selected, _ticket_of) if include_identifiers else None,
        archived_files_not_shown=archived_files_not_shown,
        identifiers_included=include_identifiers,
        attribution=build_attribution(selected),
        cw_versions=_fold_run_groups(selected, _cw_version_of),
        efforts=_fold_run_groups(selected, _effort_of),
        flow=flow,
    )


def _token_cells(totals: TokenTotals) -> list[str]:
    return [
        f"{value:,}"
        for value in (
            totals.input_tokens,
            totals.cached_input_tokens,
            totals.cache_write_input_tokens,
            totals.output_tokens,
            totals.reasoning_tokens,
            _total(totals),
            totals.turns,
        )
    ]


def _cost_cell(row: ModelRow) -> str:
    if row.cost_usd is None:
        return _NO_PRICE_TEXT
    cost = f"${row.cost_usd:,.2f}"
    if row.cost_state is CostState.PARTIAL:
        return f"{cost} (priced {row.priced_sessions} of {row.sessions} sessions)"
    return cost


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """Aligned columns: first column left, the rest right, no markdown."""
    widths = [
        max([len(headers[i]), *(len(r[i]) for r in rows)]) for i in range(len(headers))
    ]

    def render(cells: Sequence[str]) -> str:
        head = f"{cells[0]:<{widths[0]}}"
        rest = "  ".join(
            f"{c:>{w}}" for c, w in zip(cells[1:], widths[1:], strict=True)
        )
        return f"  {head}  {rest}".rstrip()

    return [render(headers), *(render(r) for r in rows)]


def _count_lines(report: UsageReport) -> list[str]:
    counts = report.counts
    lines = [
        f"sessions in window: {counts.in_window}",
        f"  with recorded tokens: {counts.counted}"
        f" (recorded {counts.recorded}, partial {counts.partial})",
    ]
    if counts.partial:
        lines.append(
            f"  partial: {counts.partial} sessions (tokens counted;"
            f" {counts.partial_unavailable_turns} turns reported no usage)"
        )
    if counts.unavailable:
        reasons = ", ".join(
            f"{reason}: {n}" for reason, n in counts.unavailable_by_reason.items()
        )
        lines.append(
            f"  unavailable: {counts.unavailable} sessions ({reasons};"
            " not counted as zero)"
        )
    if counts.no_usage:
        lines.append(
            f"  no usage recorded: {counts.no_usage} sessions (unknown, not zero)"
        )
    return lines


def _model_lines(report: UsageReport) -> list[str]:
    rows = [
        [row.model, f"{row.sessions:,}", *_token_cells(row.totals), _cost_cell(row)]
        for row in report.models
    ]
    table = _table(["model", "sessions", *_TOKEN_HEADERS, "cost"], rows)
    return ["", "By model (sessions per row are distinct, not additive):", *table]


def _stage_lines(report: UsageReport) -> list[str]:
    rows = [
        [row.stage.value, f"{row.sessions:,}", *_token_cells(row.totals)]
        for row in report.stages
    ]
    table = _table(["stage", "sessions", *_TOKEN_HEADERS], rows)
    return ["", "By stage (tokens only):", *table]


def _group_lines(title: str, rows: Sequence[GroupRow]) -> list[str]:
    cells = [
        [
            row.key if row.key is not None else _NO_TICKET_TEXT,
            f"{row.sessions:,}",
            *_token_cells(row.totals),
        ]
        for row in rows
    ]
    return [
        "",
        f"By {title} (tokens only):",
        *_table([title, "sessions", *_TOKEN_HEADERS], cells),
    ]


def _figure(value: float | None, spec: str) -> str:
    """One attribution cell; ``None`` is ``n/a``, never zero."""
    return _NOT_APPLICABLE_TEXT if value is None else format(value, spec)


def _attribution_cells(row: StageCostRow) -> list[str]:
    return [
        row.stage,
        f"{row.sessions:,}",
        f"{row.costed_sessions:,}",
        f"{row.unweighted_sessions:,}",
        f"{row.no_usage_sessions:,}",
        _figure(row.cost_units, ",.0f"),
        _figure(row.cost_share, ".1%"),
        _figure(row.carry_share, ".1%"),
        _figure(row.subagent_share, ".1%"),
        _figure(row.subagents_per_session, ".1f"),
        f"{row.tickets:,}",
        _figure(row.sessions_per_ticket, ".1f"),
    ]


def _attribution_lines(report: UsageReport) -> list[str]:
    """Pipeline stage cost: title, notes, then one row per stage and ``all``."""
    attribution = report.attribution
    total = attribution.total
    notes = [
        note.format(
            carry_sessions=total.carry_sessions,
            costed_sessions=total.costed_sessions,
        )
        for note in _ATTRIBUTION_NOTES
    ]
    rows = [_attribution_cells(r) for r in (*attribution.stages, total)]
    return ["", _ATTRIBUTION_TITLE, *notes, *_table(_ATTRIBUTION_HEADERS, rows)]


def format_report(report: UsageReport) -> str:
    """Render the report as plain aligned text (no markdown tables).

    The flow section, when present, ends the text on every path.
    """
    lines = _report_lines(report)
    if report.flow is not None:
        lines.extend(flow_lines(report.flow))
    return "\n".join(lines)


def _report_lines(report: UsageReport) -> list[str]:
    window = report.window
    lines = [
        "usage report:"
        f" {window.start.isoformat(timespec='minutes')} to"
        f" {window.end.isoformat(timespec='minutes')} (UTC, end exclusive)"
    ]
    if report.counts.in_window == 0:
        lines.append("no sessions in window")
        return lines
    lines.extend(_count_lines(report))
    if report.grand is None:
        lines.append("no recorded usage in window")
        lines.extend(_attribution_lines(report))
        return lines
    lines.extend(_model_lines(report))
    if report.stages:
        lines.extend(_stage_lines(report))
    if report.clients is not None:
        lines.extend(_group_lines("client", report.clients))
    if report.tickets is not None:
        lines.extend(_group_lines("ticket", report.tickets))
    lines.extend(_attribution_lines(report))
    lines.extend(["", _FOOTER])
    return lines


def _token_fields(totals: TokenTotals) -> dict[str, object]:
    return {
        "input_tokens": totals.input_tokens,
        "cached_input_tokens": totals.cached_input_tokens,
        "cache_write_input_tokens": totals.cache_write_input_tokens,
        "output_tokens": totals.output_tokens,
        "reasoning_tokens": totals.reasoning_tokens,
        "total_tokens": _total(totals),
        "turns": totals.turns,
    }


def _model_json(row: ModelRow) -> dict[str, object]:
    return {
        "model": row.model,
        "sessions": row.sessions,
        **_token_fields(row.totals),
        "cost_usd": row.cost_usd,
        "cost_state": row.cost_state.value,
        "priced_sessions": row.priced_sessions,
    }


def _group_json(name: str, row: GroupRow) -> dict[str, object]:
    return {name: row.key, "sessions": row.sessions, **_token_fields(row.totals)}


def _run_group_json(name: str, row: RunGroupRow) -> dict[str, object]:
    tokens = (
        _token_fields(row.totals)
        if row.totals is not None
        else dict.fromkeys(_token_fields(TokenTotals()))
    )
    return {
        name: row.key,
        "sessions": row.sessions,
        "counted_sessions": row.counted_sessions,
        **tokens,
    }


def _attribution_row_json(row: StageCostRow) -> dict[str, object]:
    return {
        "stage": row.stage,
        "sessions": row.sessions,
        "costed_sessions": row.costed_sessions,
        "unweighted_sessions": row.unweighted_sessions,
        "no_usage_sessions": row.no_usage_sessions,
        "cost_units": row.cost_units,
        "main_cost_units": row.main_cost_units,
        "subagent_cost_units": row.subagent_cost_units,
        "cost_share": row.cost_share,
        "carry_cost_units": row.carry_cost_units,
        "carry_sessions": row.carry_sessions,
        "carry_share": row.carry_share,
        "subagent_share": row.subagent_share,
        "subagent_transcripts": row.subagent_transcripts,
        "subagents_per_session": row.subagents_per_session,
        "tickets": row.tickets,
        "ticket_sessions": row.ticket_sessions,
        "sessions_per_ticket": row.sessions_per_ticket,
    }


def _attribution_json(attribution: Attribution) -> dict[str, object]:
    return {
        "cost_unit": {
            "name": COST_UNIT_NAME,
            "uncached_input": UNCACHED_INPUT_WEIGHT,
            "cache_write": CACHE_WRITE_WEIGHT,
            "cache_read": CACHE_READ_WEIGHT,
            "output": OUTPUT_WEIGHT,
            "applies_to": COST_UNIT_APPLIES_TO,
        },
        "by_pipeline_stage": [_attribution_row_json(r) for r in attribution.stages],
        "total": _attribution_row_json(attribution.total),
    }


def report_to_json(report: UsageReport) -> dict[str, object]:
    """Serialise the report with a stable, versioned key set (every key, always)."""
    counts = report.counts
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "window": {
            "start": report.window.start.isoformat(),
            "end": report.window.end.isoformat(),
        },
        "sessions": {
            "in_window": counts.in_window,
            "recorded": counts.recorded,
            "partial": counts.partial,
            "unavailable": counts.unavailable,
            "no_usage": counts.no_usage,
            "counted": counts.counted,
            "unavailable_by_reason": dict(counts.unavailable_by_reason),
            "partial_unavailable_turns": counts.partial_unavailable_turns,
        },
        "totals": _token_fields(report.grand) if report.grand is not None else None,
        "includes_subagents": False,
        "identifiers_included": report.identifiers_included,
        "by_model": [_model_json(row) for row in report.models],
        "by_stage": [
            {
                "stage": row.stage.value,
                "sessions": row.sessions,
                **_token_fields(row.totals),
            }
            for row in report.stages
        ],
        "by_cw_version": [
            _run_group_json("cw_version", row) for row in report.cw_versions
        ],
        "by_effort": [_run_group_json("effort", row) for row in report.efforts],
        "archived_files_not_shown": report.archived_files_not_shown,
        "attribution": _attribution_json(report.attribution),
    }
    if report.clients is not None:
        payload["by_client"] = [_group_json("client", r) for r in report.clients]
    if report.tickets is not None:
        payload["by_ticket"] = [_group_json("ticket", r) for r in report.tickets]
    if report.flow is not None:
        payload["flow"] = flow_to_json(report.flow)
    return payload
