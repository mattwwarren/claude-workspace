"""The review basis of a codex loop round, derived at record time (#4114).

RFC 0022 R3. The codex fix loop's re-review already reads a delta
(``previous_reviewed_sha`` becomes ``delta_from_sha``), but the ledger round
recorded no ``basis``, so :func:`cw.review_convergence.round_read_mode` called
every such round full. :func:`derive_codex_round_basis` closes that gap. It is
recording only: it changes nothing a pass reads.

It runs at the two places a codex built-in loop round is recorded
(:meth:`cw.codex_loop_rounds.LoopRoundRecorder._compute_round` and
:func:`cw.codex_clean_confirm._record_loop_round`). Rules for a caller:

- Pass the ledger after ``_pinned``, so the stored ``diff_base`` is the live one.
- Never call it inside ``ledger_transaction``: the ancestry check runs git
  (ADR-0019).
- The basis is recorded as derived and not re-verified: nothing in the codex
  lane compares a stored basis, and a replay derives from the same pre-round
  ledger.

On this lane ``full`` with a trust reason (``base_changed``,
``prior_head_not_ancestor``, ``loop_baseline_mismatch``, ...) means "not a
trusted delta", even though the pass itself read a delta.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.models.engine_round import BasisFullReason, EngineRoundBasis
from cw.review_convergence import LedgerRead, derive_round_basis

if TYPE_CHECKING:
    from pathlib import Path

    from cw.review_convergence import ConvergenceLedger
    from cw.review_findings import ReviewVerdict


def derive_codex_round_basis(
    ledger: ConvergenceLedger, verdict: ReviewVerdict, *, worktree: Path
) -> EngineRoundBasis:
    """The basis for the codex loop round *verdict* is about to be recorded as.

    The pass's own baseline (``verdict.previous_reviewed_sha``) must be the
    ledger's prior head, else the pass did not read what the ledger would call
    a delta. Cycle 0 carries no baseline: ``first_round`` over an empty epoch,
    ``loop_reentry`` over a non-empty one (a re-entry after a dirty confirm).
    Everything else is :func:`~cw.review_convergence.derive_round_basis`, with
    its "due" and "same head" rules skipped (the read already happened), so a
    fix cycle that made no commit is still a delta.
    """
    epoch = ledger.rounds[ledger.epoch_start_round :]
    prior = epoch[-1] if epoch else None
    baseline = verdict.previous_reviewed_sha
    if baseline is None:
        reason = (
            BasisFullReason.FIRST_ROUND
            if prior is None
            else BasisFullReason.LOOP_REENTRY
        )
    elif prior is None or prior.reviewed_sha != baseline:
        reason = BasisFullReason.LOOP_BASELINE_MISMATCH
    else:
        return derive_round_basis(
            LedgerRead(ledger, None),
            worktree=worktree,
            head=verdict.reviewed_sha,
            after_read=True,
        ).basis
    return EngineRoundBasis(
        mode="full", full_reason=reason.value, diff_base=ledger.diff_base
    )
