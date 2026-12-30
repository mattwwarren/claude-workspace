"""Pure per-pipeline-stage cost fold for ``cw usage-report`` (#4103).

RFC 0022 M3. Folds the sessions :func:`cw.usage_report.build_usage_report`
already selected into one row per pipeline stage (``Session.stage``, not
``SessionUsage.by_stage``) plus a ``total`` row. No click, no I/O: the report
stays the single reader of recorded usage.

Cost is in input-token equivalents, not dollars, and only Claude transcript
records are weighted (``UsageStage.SESSION`` in ``by_stage``, which only
``cw.claude_usage`` writes). A codex-shaped record has tokens but no ratios
here, and is counted as unweighted; a session with no usage is counted as
no-usage. Neither is ever summed as zero: a unit sum with no covering session
is ``None``.

Carry estimates what a session's start context costs over its turns:
written once at the cache-write weight, then read back every later turn.
The recorded start context includes first-turn cache reads, so carry share
leans high and can exceed 1.0. It is not clamped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from cw.models import Stage
from cw.models.usage import SessionUsage, TokenTotals, UsageStage
from cw.reconcile import ticket_id_for_session

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from cw.models import Session

#: Weight of one uncached input token (the unit itself).
UNCACHED_INPUT_WEIGHT: Final = 1.0
#: Every cache write is weighted at the one-hour tier; the record does not
#: split the 5-minute and one-hour tiers.
CACHE_WRITE_WEIGHT: Final = 2.0
CACHE_READ_WEIGHT: Final = 0.1
OUTPUT_WEIGHT: Final = 5.0

COST_UNIT_NAME: Final = "input_token_equivalent"
COST_UNIT_APPLIES_TO: Final = "claude_transcript_records"

#: Row key for sessions without a pipeline stage (fix agents and other
#: task-less spawns), as in ``cw doctor``'s start-context check.
UNKNOWN_STAGE: Final = "unknown"
#: Row key of the ``total`` row.
TOTAL_STAGE: Final = "all"


def is_claude_record(usage: SessionUsage | None) -> bool:
    """True for a Claude transcript record that counted tokens."""
    return (
        usage is not None
        and bool(usage.by_model)
        and UsageStage.SESSION in usage.by_stage
    )


def cost_units(totals: TokenTotals) -> float:
    """Input-token equivalents of *totals* (Claude: cached and writes are in input).

    Reasoning is a subset of output and adds nothing.
    """
    cached = totals.cached_input_tokens
    write = totals.cache_write_input_tokens
    uncached = totals.input_tokens - cached - write
    return (
        uncached * UNCACHED_INPUT_WEIGHT
        + write * CACHE_WRITE_WEIGHT
        + cached * CACHE_READ_WEIGHT
        + totals.output_tokens * OUTPUT_WEIGHT
    )


def carry_units(start_context_tokens: int, turns: int) -> float:
    """Carry cost: the start context written once, then read on each later turn."""
    return start_context_tokens * (CACHE_WRITE_WEIGHT + CACHE_READ_WEIGHT * (turns - 1))


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    """``numerator / denominator``; ``None`` for a null or zero denominator."""
    if numerator is None or not denominator:
        return None
    return numerator / denominator


@dataclass(frozen=True)
class StageCostRow:
    """Cost, carry, subagent and ticket figures for one pipeline stage.

    Unit sums are ``None`` when no session covers them (see the module
    docstring); counts are always integers.
    """

    stage: str
    sessions: int
    costed_sessions: int
    unweighted_sessions: int
    no_usage_sessions: int
    main_cost_units: float | None
    subagent_cost_units: float | None
    carry_sessions: int
    carry_cost_units: float | None
    #: Main-session units of the carry sessions only: the carry share
    #: denominator. Not serialised.
    carry_main_cost_units: float | None
    subagent_transcripts: int
    tickets: int
    ticket_sessions: int
    cost_share: float | None

    @property
    def cost_units(self) -> float | None:
        if self.main_cost_units is None or self.subagent_cost_units is None:
            return None
        return self.main_cost_units + self.subagent_cost_units

    @property
    def carry_share(self) -> float | None:
        return _ratio(self.carry_cost_units, self.carry_main_cost_units)

    @property
    def subagent_share(self) -> float | None:
        return _ratio(self.subagent_cost_units, self.cost_units)

    @property
    def subagents_per_session(self) -> float | None:
        return _ratio(self.subagent_transcripts, self.costed_sessions)

    @property
    def sessions_per_ticket(self) -> float | None:
        return _ratio(self.ticket_sessions, self.tickets)


@dataclass(frozen=True)
class Attribution:
    """Stage rows in ``Stage`` order then ``unknown``, and the ``total`` row."""

    stages: tuple[StageCostRow, ...]
    total: StageCostRow


@dataclass
class _StageAcc:
    sessions: int = 0
    costed: int = 0
    unweighted: int = 0
    no_usage: int = 0
    main: float = 0.0
    subagent: float = 0.0
    carry_sessions: int = 0
    carry: float = 0.0
    carry_main: float = 0.0
    transcripts: int = 0
    ticket_sessions: int = 0
    tickets: set[tuple[str, str]] = field(default_factory=set)

    def add(self, session: Session) -> None:
        self.sessions += 1
        ticket = ticket_id_for_session(session.name)
        if ticket is not None:
            self.ticket_sessions += 1
            self.tickets.add((session.client, ticket))
        usage = session.usage
        if usage is None or not usage.by_model:
            self.no_usage += 1
        elif not is_claude_record(usage):
            self.unweighted += 1
        else:
            self._add_costed(usage)

    def _add_costed(self, usage: SessionUsage) -> None:
        self.costed += 1
        main = sum(cost_units(t) for t in usage.by_model.values())
        self.main += main
        self.subagent += sum(cost_units(t) for t in usage.subagents.values())
        self.transcripts += usage.subagent_transcripts
        start = usage.start_context_tokens
        if start is not None:
            turns = sum(t.turns for t in usage.by_model.values())
            self.carry_sessions += 1
            self.carry += carry_units(start, turns)
            self.carry_main += main

    def row(self, stage: str, total_units: float | None) -> StageCostRow:
        costed = self.costed > 0
        carried = self.carry_sessions > 0
        units = self.main + self.subagent if costed else None
        return StageCostRow(
            stage=stage,
            sessions=self.sessions,
            costed_sessions=self.costed,
            unweighted_sessions=self.unweighted,
            no_usage_sessions=self.no_usage,
            main_cost_units=self.main if costed else None,
            subagent_cost_units=self.subagent if costed else None,
            carry_sessions=self.carry_sessions,
            carry_cost_units=self.carry if carried else None,
            carry_main_cost_units=self.carry_main if carried else None,
            subagent_transcripts=self.transcripts,
            tickets=len(self.tickets),
            ticket_sessions=self.ticket_sessions,
            cost_share=_ratio(units, total_units),
        )


def _stage_key(session: Session) -> str:
    return session.stage.value if session.stage is not None else UNKNOWN_STAGE


def _stage_order() -> Iterable[str]:
    yield from (stage.value for stage in Stage)
    yield UNKNOWN_STAGE


def build_attribution(sessions: Sequence[Session]) -> Attribution:
    """Fold the selected *sessions* into per-stage rows and a ``total`` row.

    Each session is added to its stage and to the total directly, so the
    total's tickets are distinct across stages rather than a sum of rows.
    """
    total = _StageAcc()
    by_stage: dict[str, _StageAcc] = {}
    for session in sessions:
        by_stage.setdefault(_stage_key(session), _StageAcc()).add(session)
        total.add(session)
    total_row = total.row(TOTAL_STAGE, None)
    total_units = total_row.cost_units
    rows = tuple(
        by_stage[key].row(key, total_units) for key in _stage_order() if key in by_stage
    )
    return Attribution(
        stages=rows,
        total=total.row(TOTAL_STAGE, total_units),
    )
