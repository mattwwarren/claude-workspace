"""Describe observed review reads without making or changing basis decisions."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cw.models.engine_round import BasisFullReason
from cw.models.review_history import ReadCounts
from cw.review_convergence import round_read_mode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cw.models.review_history import RoundView
    from cw.review_convergence import ConvergenceLedger, RoundRecord


def _base_reason(current: str | None, previous: str | None) -> str:
    if not previous:
        return "missing_prior_basis"
    if not current or current == previous:
        return "base_change_unverified"
    return "base_changed"


def _cause(record: RoundRecord, prior_base: str | None) -> str:
    if record.kind == "confirm":
        return "independent_confirmation"
    if round_read_mode(record) == "delta":
        return "merge_resolution" if record.kind == "delta" else "delta"
    basis = record.basis
    if basis is None and record.engine_review:
        basis = record.engine_review.basis
    if basis is None:
        return "initial_read" if record.round == 1 else "basis_unavailable"
    reason = basis.full_reason
    if reason == BasisFullReason.FIRST_ROUND:
        return "initial_read"
    if reason == BasisFullReason.BASE_CHANGED and record.basis:
        return _base_reason(record.basis.diff_base, prior_base)
    # Legacy and engine records permit arbitrary strings. Never promote those
    # strings to aggregate labels.
    return reason if reason and reason in BasisFullReason else "other"


def explain_reads(
    ledger: ConvergenceLedger, rounds: list[RoundView]
) -> dict[str, ReadCounts]:
    """Track the nearest built-in basis in each epoch, as the resolver does."""
    boundaries = {r.round for r in ledger.releases if r.cause == "new_commits"}
    boundaries.add(ledger.epoch_start_round)
    prior_base = None
    seen: set[str] = set()
    totals: dict[str, ReadCounts] = {}
    for index, (record, view) in enumerate(zip(ledger.rounds, rounds, strict=True)):
        if index in boundaries:
            prior_base = None
        cause = _cause(record, prior_base)
        view.read_mode = round_read_mode(record)
        view.read_cause = cause
        counts = totals.setdefault(cause, ReadCounts())
        counts.full_reads += int(view.read_mode == "full")
        counts.repeated_roles += len(seen.intersection(record.roster))
        seen.update(record.roster)
        if record.basis:
            prior_base = record.basis.diff_base
    return totals


def protocol_retries(sentinel: Mapping[str, object] | None) -> int | None:
    """Count explicit re-prompts, never infer a retry from a failure."""
    lines = sentinel.get("friction_highlights") if sentinel else None
    if not isinstance(lines, list):
        return None
    pattern = r"reviewer_reprompted: .+ \((?:frame_missing|protocol_retry)\)"
    return sum(
        isinstance(line, str) and bool(re.fullmatch(pattern, line)) for line in lines
    )
