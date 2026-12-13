"""Text and JSON renderers for the ``--flow`` section (#4244).

Split from :mod:`cw.usage_flow` the way ``review_history_render`` is split
from its fold. ``None`` renders as ``unknown`` in text and ``null`` in JSON,
never as zero. A figure that is a lower bound (``incomplete_sessions`` or, for
call counts and per-stage tokens, ``unsplit_sessions`` above 0) stays a plain
number in JSON and prints with ``>=`` in text. Every JSON key is always
present, whatever the content.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cw.models.usage import UsageStage
from cw.orchestrator_rollout import UNKNOWN_ORCHESTRATOR
from cw.usage_flow import FLOW_SCHEMA_VERSION, NOT_RECORDED_KEYS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cw.orchestrator_rollout import OrchestratorSummary
    from cw.usage_flow import (
        FlowReport,
        FlowTokens,
        FlowTotals,
        Stages,
        TicketFlow,
        UnattributedFlow,
    )

_UNKNOWN: Final = "unknown"
_LOWER: Final = ">="

_TITLE: Final = (
    "Flow (one row per ticket, T01, T02, ... in first-dispatch order;"
    " unknown is never zero, >= marks a lower bound):"
)
_COUNT_HEADERS: Final = (
    "ticket",
    "dispatches",
    "in flight",
    "completed",
    "station calls",
    "review calls",
    "revisions (proxy)",
    "requeues (proxy)",
    "resolutions (proxy)",
    "operator constraints",
    "plan constraints",
    "regressions",
    "accepted plan",
)
_TOKEN_HEADERS: Final = ("ticket", "uncached input", "output", "cached reads")


# --- text ---------------------------------------------------------------------


def _cell(value: int | None, *, lower: bool = False) -> str:
    if value is None:
        return _UNKNOWN
    return f"{_LOWER if lower else ''}{value:,}"


def _flag(value: bool | None) -> str:
    if value is None:
        return _UNKNOWN
    return "yes" if value else "no"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """Aligned columns: first column left, the rest right, no markdown."""
    widths = [max([len(h), *(len(r[i]) for r in rows)]) for i, h in enumerate(headers)]

    def render(cells: Sequence[str]) -> str:
        head = f"{cells[0]:<{widths[0]}}"
        rest = "  ".join(
            f"{c:>{w}}" for c, w in zip(cells[1:], widths[1:], strict=True)
        )
        return f"  {head}  {rest}".rstrip()

    return [render(headers), *(render(r) for r in rows)]


def _count_cells(label: str, row: TicketFlow | FlowTotals, accepted: str) -> list[str]:
    calls_lower = row.incomplete_sessions > 0 or row.unsplit_sessions > 0
    return [
        label,
        f"{row.dispatches:,}",
        f"{row.in_flight:,}",
        f"{row.completed_sessions:,}",
        _cell(row.station_calls, lower=calls_lower),
        _cell(row.review_role_calls, lower=calls_lower),
        _cell(row.plan_revisions_proxy, lower=calls_lower),
        _cell(row.automated_requeues_proxy),
        _cell(row.recorded_resolutions_proxy),
        _cell(row.operator_constraints),
        _cell(row.plan_stage_constraints),
        _cell(row.regressions),
        accepted,
    ]


def _token_cells(label: str, tokens: FlowTokens | None, *, lower: bool) -> list[str]:
    if tokens is None:
        return [label, _UNKNOWN, _UNKNOWN, _UNKNOWN]
    return [
        label,
        _cell(tokens.uncached_input_tokens, lower=lower),
        _cell(tokens.output_tokens, lower=lower),
        _cell(tokens.cached_input_tokens, lower=lower),
    ]


def _tokens_text(tokens: FlowTokens | None, *, lower: bool) -> str:
    if tokens is None:
        return _UNKNOWN
    _, uncached, output, cached = _token_cells("", tokens, lower=lower)
    return f"uncached {uncached}, output {output}, cached {cached}"


def _map_text(values: Mapping[str, int] | None) -> str:
    if values is None:
        return _UNKNOWN
    return ", ".join(f"{k}: {v:,}" for k, v in values.items()) or "none"


def _stage_lines(totals: FlowTotals) -> list[str]:
    rows = [
        _token_cells(
            stage.value,
            totals.stages[stage],
            lower=totals.incomplete_sessions > 0
            or (totals.unsplit_sessions > 0 and stage is not UsageStage.SESSION),
        )
        for stage in UsageStage
    ]
    return [
        "",
        "Tokens by usage stage (fleet):",
        *_table(("stage", *_TOKEN_HEADERS[1:]), rows),
    ]


def _outcome_lines(report: FlowReport) -> list[str]:
    totals = report.totals
    must_fix_lower = (
        totals.terminal_must_fix is not None and totals.terminal_must_fix_unparsed > 0
    )
    return [
        "",
        f"plan outcomes (plan sessions): {_map_text(totals.plan_outcomes)}",
        f"terminal MUST_FIX: {_cell(totals.terminal_must_fix, lower=must_fix_lower)}"
        f" (blocks with no parsable line: {totals.terminal_must_fix_unparsed:,})",
        f"requeue reasons (proxy): {_map_text(totals.requeue_reasons)}",
        f"accepted plans: {_cell(totals.accepted_plans)}",
    ]


def _per_plan_lines(report: FlowReport) -> list[str]:
    totals, per = report.totals, report.per_accepted_plan
    incomplete = totals.incomplete_sessions > 0
    planning_lower = incomplete or totals.unsplit_sessions > 0
    return [
        "Per accepted plan (pooled spend over accepted plans):",
        f"  planning: {_tokens_text(per.planning, lower=planning_lower)}",
        f"  all stages: {_tokens_text(per.all_stages, lower=incomplete)}",
    ]


def _orchestrator_lines(
    summary: OrchestratorSummary | None, totals: FlowTotals
) -> list[str]:
    known = summary or UNKNOWN_ORCHESTRATOR
    return [
        "Orchestrator (codex rollout, fleet only):",
        f"  question replies: {_cell(known.question_replies)}",
        f"  typed messages: {_cell(known.typed_messages)}"
        f" (kickoff excluded: {_cell(known.kickoff_messages_excluded)})",
        f"  questions asked: {_cell(known.questions_asked)}",
        f"  unique human replies: {_cell(totals.unique_human_replies)}",
        f"  tokens: {_tokens_text(known.tokens, lower=False)}",
    ]


def flow_lines(report: FlowReport) -> list[str]:
    """The flow section as plain text lines, starting with a blank line."""
    totals = report.totals
    missing = _cell(report.sessions_missing)
    counts = [
        *(_count_cells(t.ticket, t, _flag(t.accepted_plan)) for t in report.tickets),
        _count_cells("total", totals, _cell(totals.accepted_plans)),
    ]
    tokens = [
        *(
            _token_cells(t.ticket, t.tokens, lower=t.incomplete_sessions > 0)
            for t in report.tickets
        ),
        _token_cells(
            "unattributed",
            report.unattributed.tokens,
            lower=report.unattributed.incomplete_sessions > 0,
        ),
        _token_cells("total", totals.tokens, lower=totals.incomplete_sessions > 0),
    ]
    return [
        "",
        _TITLE,
        f"  events covered: {_flag(report.events_covered)};"
        f" spawned sessions with no record: {missing}",
        *_table(_COUNT_HEADERS, counts),
        "",
        "Tokens per ticket:",
        *_table(_TOKEN_HEADERS, tokens),
        *_stage_lines(totals),
        *_outcome_lines(report),
        *_per_plan_lines(report),
        *_orchestrator_lines(report.orchestrator, totals),
        f"not recorded (unknown, never zero): {', '.join(NOT_RECORDED_KEYS)}",
    ]


# --- JSON ---------------------------------------------------------------------


def _tokens_json(tokens: FlowTokens | None) -> dict[str, int] | None:
    if tokens is None:
        return None
    return {
        "uncached_input_tokens": tokens.uncached_input_tokens,
        "output_tokens": tokens.output_tokens,
        "cached_input_tokens": tokens.cached_input_tokens,
    }


def _stages_json(stages: Stages) -> dict[str, object]:
    return {stage.value: _tokens_json(stages[stage]) for stage in UsageStage}


def _usage_json(row: TicketFlow | FlowTotals | UnattributedFlow) -> dict[str, object]:
    return {
        "completed_sessions": row.completed_sessions,
        "incomplete_sessions": row.incomplete_sessions,
        "unsplit_sessions": row.unsplit_sessions,
    }


def _shared_json(row: TicketFlow | FlowTotals) -> dict[str, object]:
    """The keys a ticket row and the totals share, in schema order."""
    return {
        "dispatches": row.dispatches,
        "in_flight": row.in_flight,
        **_usage_json(row),
        "station_calls": row.station_calls,
        "review_role_calls": row.review_role_calls,
        "plan_revisions_proxy": row.plan_revisions_proxy,
        "automated_requeues_proxy": row.automated_requeues_proxy,
        "requeue_reasons": row.requeue_reasons,
        "recorded_resolutions_proxy": row.recorded_resolutions_proxy,
        "operator_constraints": row.operator_constraints,
        "plan_stage_constraints": row.plan_stage_constraints,
        "unique_human_replies": row.unique_human_replies,
        "regressions": row.regressions,
    }


def _tail_json(row: TicketFlow | FlowTotals) -> dict[str, object]:
    return {
        "plan_outcomes": dict(row.plan_outcomes),
        "terminal_must_fix": row.terminal_must_fix,
        "terminal_must_fix_unparsed": row.terminal_must_fix_unparsed,
        "stages": _stages_json(row.stages),
        "tokens": _tokens_json(row.tokens),
    }


def _ticket_json(row: TicketFlow) -> dict[str, object]:
    return {
        "ticket": row.ticket,
        **_shared_json(row),
        "accepted_plan": row.accepted_plan,
        **_tail_json(row),
    }


def _totals_json(totals: FlowTotals) -> dict[str, object]:
    return {
        "tickets": totals.tickets,
        **_shared_json(totals),
        **_tail_json(totals),
        "accepted_plans": totals.accepted_plans,
    }


def _orchestrator_json(summary: OrchestratorSummary | None) -> dict[str, object]:
    summary = summary or UNKNOWN_ORCHESTRATOR
    return {
        "question_replies": summary.question_replies,
        "typed_messages": summary.typed_messages,
        "kickoff_messages_excluded": summary.kickoff_messages_excluded,
        "questions_asked": summary.questions_asked,
        "tokens": _tokens_json(summary.tokens),
    }


def flow_to_json(report: FlowReport) -> dict[str, object]:
    """The ``flow`` object: exactly the Output schema, every key always present."""
    unattributed = report.unattributed
    return {
        "schema_version": FLOW_SCHEMA_VERSION,
        "window": {
            "start": report.window_start.isoformat(),
            "end": report.window_end.isoformat(),
        },
        "events_covered": report.events_covered,
        "sessions_missing": report.sessions_missing,
        "tickets": [_ticket_json(row) for row in report.tickets],
        "totals": _totals_json(report.totals),
        "unattributed": {
            **_usage_json(unattributed),
            "stages": _stages_json(unattributed.stages),
            "tokens": _tokens_json(unattributed.tokens),
        },
        "per_accepted_plan": {
            "planning": _tokens_json(report.per_accepted_plan.planning),
            "all_stages": _tokens_json(report.per_accepted_plan.all_stages),
        },
        "orchestrator": _orchestrator_json(report.orchestrator),
        "not_recorded": dict.fromkeys(NOT_RECORDED_KEYS),
    }
