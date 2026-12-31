"""Read a saved flow baseline and compare like-for-like figures."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    ValidationError,
    model_validator,
)
from pydantic_core import from_json

from cw.exceptions import CwError
from cw.usage_flow import FlowTokens, lower_bounds

if TYPE_CHECKING:
    from pathlib import Path

    from cw.usage_flow import FlowReport

_UNOPENABLE = "a file that cannot be opened"
_NOT_JSON = "content that is not valid JSON"
_NOT_OBJECT = "JSON that is not an object"


class _Fields(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Window(_Fields):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start >= self.end:
            msg = "empty or reversed baseline window"
            raise ValueError(msg)
        return self


class _Totals(_Fields):
    accepted_plans: NonNegativeInt | None
    regressions: NonNegativeInt | None
    incomplete_sessions: NonNegativeInt
    unsplit_sessions: NonNegativeInt


class _Tokens(_Fields):
    uncached_input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cached_input_tokens: NonNegativeInt

    def tokens(self) -> FlowTokens:
        return FlowTokens(
            self.uncached_input_tokens, self.output_tokens, self.cached_input_tokens
        )


class _Spend(_Fields):
    planning: _Tokens | None
    all_stages: _Tokens | None


class _Flow(_Fields):
    schema_version: Annotated[int, Field(ge=1, le=2)]
    window: _Window
    totals: _Totals
    per_accepted_plan: _Spend


class _SavedReport(_Fields):
    """A saved ``--flow --json`` report; only its ``flow`` object is read."""

    flow: _Flow


def _rejected(found: str) -> CwError:
    """What was found and what is accepted, never the path or file contents."""
    msg = (
        f"cannot read flow baseline: found {found}; expected the file written by"
        " `cw usage-report --flow --json`, or its flow object alone, at flow"
        " schema_version 1 or 2"
    )
    return CwError(msg)


def _read_flow(path: Path) -> _Flow:
    """The flow object of a saved report, or the file's own top-level object.

    Models validate the raw bytes: strict mode accepts ISO timestamps in JSON
    mode only, not from a parsed dict or behind a ``mode="before"`` validator.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        raise _rejected(_UNOPENABLE) from None
    try:
        document: object = from_json(raw)
    except ValueError:
        raise _rejected(_NOT_JSON) from None
    if not isinstance(document, dict):
        raise _rejected(_NOT_OBJECT)
    nested = "flow" in document
    try:
        flow = (
            _SavedReport.model_validate_json(raw).flow
            if nested
            else _Flow.model_validate_json(raw)
        )
    except ValidationError:
        found = (
            "an object whose flow key is not a valid flow object"
            if nested
            else "an object with no flow key that is not a flow object either"
        )
        raise _rejected(found) from None
    return flow


@dataclass(frozen=True)
class FlowBaseline:
    """Only the fields needed for the comparison."""

    schema_version: int
    window_start: str
    window_end: str
    accepted_plans: int | None
    regressions: int | None
    incomplete_sessions: int
    unsplit_sessions: int
    planning: FlowTokens | None
    all_stages: FlowTokens | None


def load_baseline(path: Path) -> FlowBaseline:
    """Read a saved report or flow object, keeping paths and inputs private."""
    obj = _read_flow(path)
    totals = obj.totals
    spend = obj.per_accepted_plan
    return FlowBaseline(
        obj.schema_version,
        obj.window.start.isoformat(),
        obj.window.end.isoformat(),
        totals.accepted_plans,
        totals.regressions,
        totals.incomplete_sessions,
        totals.unsplit_sessions,
        spend.planning.tokens() if spend.planning else None,
        spend.all_stages.tokens() if spend.all_stages else None,
    )


@dataclass(frozen=True)
class TokenSide:
    """One per-plan value with its own coverage flag."""

    tokens: FlowTokens
    lower_bound: bool


@dataclass(frozen=True)
class TokenFigure:
    """A delta requires both sides to be known and complete."""

    baseline: TokenSide | None
    current: TokenSide | None
    delta: FlowTokens | None


@dataclass(frozen=True)
class CountFigure:
    """A count and its change from baseline."""

    baseline: int | None
    current: int | None
    delta: int | None


@dataclass(frozen=True)
class FlowComparison:
    """Pooled per-plan spend and fleet counts."""

    baseline_schema_version: int
    baseline_window_start: str
    baseline_window_end: str
    planning: TokenFigure
    all_stages: TokenFigure
    accepted_plans: CountFigure
    regressions: CountFigure


def _count(before: int | None, now: int | None) -> CountFigure:
    return CountFigure(
        before, now, None if now is None or before is None else now - before
    )


def _figure(
    before: FlowTokens | None,
    now: FlowTokens | None,
    *,
    base_lower: bool,
    current_lower: bool,
) -> TokenFigure:
    delta = None
    if before and now and not base_lower and not current_lower:
        delta = FlowTokens(
            now.uncached_input_tokens - before.uncached_input_tokens,
            now.output_tokens - before.output_tokens,
            now.cached_input_tokens - before.cached_input_tokens,
        )
    return TokenFigure(
        TokenSide(before, base_lower) if before else None,
        TokenSide(now, current_lower) if now else None,
        delta,
    )


def compare_to_baseline(report: FlowReport, baseline: FlowBaseline) -> FlowComparison:
    """Current minus baseline, suppressing deltas on lower bounds."""
    totals = report.totals
    bp, ba = lower_bounds(baseline.incomplete_sessions, baseline.unsplit_sessions)
    cp, ca = lower_bounds(totals.incomplete_sessions, totals.unsplit_sessions)
    return FlowComparison(
        baseline.schema_version,
        baseline.window_start,
        baseline.window_end,
        _figure(
            baseline.planning,
            report.per_accepted_plan.planning,
            base_lower=bp,
            current_lower=cp,
        ),
        _figure(
            baseline.all_stages,
            report.per_accepted_plan.all_stages,
            base_lower=ba,
            current_lower=ca,
        ),
        _count(baseline.accepted_plans, totals.accepted_plans),
        _count(baseline.regressions, totals.regressions),
    )
