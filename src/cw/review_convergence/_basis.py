"""The built-in roster's review basis: full or delta, and why (#4112, RFC 0022 R1).

Contract (R9, additive, no ``schema_version`` bump):

- ``cw review converge basis`` (read-only) prints one JSON object: ``mode``
  (``full`` | ``delta``), ``full_reason`` (a :class:`BasisFullReason` value on a
  full basis, else null), ``prior_head`` and ``prior_round`` (delta only),
  ``diff_base`` (the ledger's pinned base, omitted when None), ``next_action``
  and ``head``. A worker echoes the whole object as the ``basis`` field of a
  ``record-round`` payload.
- ``record-round`` re-derives the basis with :func:`verify_round_basis` before
  the ledger transaction and refuses a mismatch with ``ConvergenceError``
  ("basis no longer matches the convergence ledger; rerun review"), so nothing
  is recorded.
- A delta needs an echoed baseline on the prior round: the stored diff base
  comes from that round's ``basis``. A ledger whose rounds carry none derives
  ``full``/``base_changed``.
- The accessors :func:`round_read_mode` and :func:`round_prior_head` answer
  "is this round a delta, and against which head" for any round, built-in or
  engine.
- The codex lane derives its basis in-process after the read, with
  ``after_read=True`` (#4114); the CLI and :func:`verify_round_basis` keep the
  default.
- ADR-0019: :func:`derive_round_basis` runs a git subprocess (ancestry), so it
  must never be called inside ``ledger_transaction``. The module reads the
  ledger with :func:`load_ledger` outside any lock and never writes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from cw._git import is_ancestor
from cw.models.engine_round import BasisFullReason, EngineRoundBasis
from cw.models.review_engine_summary import ENGINE_HEAD_SHA_RE
from cw.review_convergence._models import ConvergenceError
from cw.review_convergence._status import next_action
from cw.review_convergence._store import load_ledger

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models.engine_round import EngineReviewMode
    from cw.review_convergence._models import ConvergenceLedger, RoundRecord
    from cw.review_convergence._status import NextAction

_STALE_CLAIM_MESSAGE = "basis no longer matches the convergence ledger; rerun review"


class LedgerRead(NamedTuple):
    """A ledger read for the basis: the ledger, or the reason it has none."""

    ledger: ConvergenceLedger | None
    failure: BasisFullReason | None


class RoundBasisReport(NamedTuple):
    """The derived basis and the ``next_action`` it was derived under."""

    basis: EngineRoundBasis
    next_action: NextAction | None


def read_ledger_for_basis(path: Path) -> LedgerRead:
    """Read the ledger at *path*, splitting absent from unreadable.

    :func:`load_ledger` already separates them (``None`` for absent, an
    exception for unreadable); this maps each onto its typed reason.
    """
    try:
        ledger = load_ledger(path)
    except (OSError, ValueError):
        return LedgerRead(None, BasisFullReason.LEDGER_UNREADABLE)
    if ledger is None:
        return LedgerRead(None, BasisFullReason.MISSING_LEDGER)
    return LedgerRead(ledger, None)


@dataclass(frozen=True)
class _Ctx:
    """What the precedence rules read, built once per derivation."""

    ledger: ConvergenceLedger
    worktree: Path
    head: str
    action: NextAction
    epoch: list[RoundRecord]
    prior: RoundRecord | None


def _full(reason: BasisFullReason, diff_base: str | None) -> EngineRoundBasis:
    return EngineRoundBasis(mode="full", full_reason=reason.value, diff_base=diff_base)


def _not_a_loop_round(ctx: _Ctx) -> BasisFullReason | None:
    return None if ctx.action == "loop_round" else BasisFullReason.NOT_A_LOOP_ROUND


def _no_prior_round(ctx: _Ctx) -> BasisFullReason | None:
    if ctx.prior is not None:
        return None
    if ctx.ledger.rounds or ctx.ledger.reset_history:
        return BasisFullReason.LEDGER_RESET
    return BasisFullReason.FIRST_ROUND


def _prior_incomplete(ctx: _Ctx) -> BasisFullReason | None:
    if ctx.prior is None or not ctx.prior.unread:
        return None
    return BasisFullReason.PRIOR_ROUND_INCOMPLETE


def _backend_changed(ctx: _Ctx) -> BasisFullReason | None:
    prior = ctx.prior
    if prior is None or prior.kind != "loop":
        return None
    if prior.backend == ctx.ledger.loop_backend:
        return None
    return BasisFullReason.BACKEND_CHANGED


def _engine_changed(ctx: _Ctx) -> BasisFullReason | None:
    if ctx.prior is None or not ctx.prior.engine:
        return None
    return BasisFullReason.ENGINE_CHANGED


def _stored_base_round(ctx: _Ctx) -> RoundRecord | None:
    """The nearest round in the epoch, newest first, that echoed a basis."""
    for record in reversed(ctx.epoch):
        if record.basis is not None:
            return record
    return None


def _base_changed(ctx: _Ctx) -> BasisFullReason | None:
    stored = _stored_base_round(ctx)
    if stored is None or stored.basis is None:
        # Fail closed: a base we cannot read back is a base we cannot vouch for.
        return BasisFullReason.BASE_CHANGED
    if stored.basis.diff_base == ctx.ledger.diff_base:
        return None
    return BasisFullReason.BASE_CHANGED


def _ancestry(ctx: _Ctx) -> BasisFullReason | None:
    prior = ctx.prior
    if prior is None:
        return None
    if not (
        re.fullmatch(ENGINE_HEAD_SHA_RE, prior.reviewed_sha)
        and re.fullmatch(ENGINE_HEAD_SHA_RE, ctx.head)
    ):
        return BasisFullReason.PRIOR_HEAD_UNVERIFIABLE
    ancestor = is_ancestor(ctx.worktree, prior.reviewed_sha, ctx.head)
    if ancestor is None:
        return BasisFullReason.PRIOR_HEAD_UNVERIFIABLE
    if not ancestor:
        return BasisFullReason.PRIOR_HEAD_NOT_ANCESTOR
    return None


def _same_head(ctx: _Ctx) -> BasisFullReason | None:
    if ctx.prior is not None and ctx.prior.reviewed_sha == ctx.head:
        return BasisFullReason.SAME_HEAD
    return None


#: Rules that ask whether a read is due and would differ from the last one.
#: A basis recorded after the read (#4114) skips them.
_BEFORE_READ_RULES = (_not_a_loop_round, _same_head)

#: The R8 precedence, first hit wins. Rules 1, 2 and 11 are not here: 1 and 2
#: come from the ledger read, and 11 is the delta build in derive_round_basis.
_RULES: tuple[Callable[[_Ctx], BasisFullReason | None], ...] = (
    _not_a_loop_round,
    _no_prior_round,
    _prior_incomplete,
    _backend_changed,
    _engine_changed,
    _base_changed,
    _ancestry,
    _same_head,
)


def _first_reason(ctx: _Ctx, *, after_read: bool) -> BasisFullReason | None:
    for rule in _RULES:
        if after_read and rule in _BEFORE_READ_RULES:
            continue
        reason = rule(ctx)
        if reason is not None:
            return reason
    return None


def derive_round_basis(
    read: LedgerRead,
    *,
    worktree: Path,
    head: str,
    default_merge_tolerated: bool = False,
    after_read: bool = False,
) -> RoundBasisReport:
    """Derive the basis for a round at *head* from the ledger read *read*.

    *default_merge_tolerated* is passed to ``next_action`` (#2861); the command
    computes it, :func:`verify_round_basis` does not, which only diverges on a
    converged ledger that ``record_round`` refuses anyway.

    *after_read* (#4114) is for a caller that records the basis of a read that
    already happened (the codex loop): the "is a loop round due" and "same
    head" rules ask about a read still to come, so they are skipped. Every
    trust rule still applies.
    """
    if read.ledger is None:
        missing = read.failure or BasisFullReason.MISSING_LEDGER
        return RoundBasisReport(_full(missing, None), None)
    ledger = read.ledger
    action = next_action(
        ledger, head_sha=head, default_merge_tolerated=default_merge_tolerated
    )
    epoch = ledger.rounds[ledger.epoch_start_round :]
    ctx = _Ctx(
        ledger=ledger,
        worktree=worktree,
        head=head,
        action=action,
        epoch=epoch,
        prior=epoch[-1] if epoch else None,
    )
    reason = _first_reason(ctx, after_read=after_read)
    prior = ctx.prior
    if reason is not None or prior is None:
        return RoundBasisReport(
            _full(reason or BasisFullReason.FIRST_ROUND, ledger.diff_base), action
        )
    basis = EngineRoundBasis(
        mode="delta",
        prior_head=prior.reviewed_sha,
        prior_round=prior.round,
        diff_base=ledger.diff_base,
    )
    return RoundBasisReport(basis, action)


def verify_round_basis(
    claimed: EngineRoundBasis | None,
    ledger: ConvergenceLedger,
    *,
    worktree: Path,
    head: str,
) -> EngineRoundBasis | None:
    """Return *claimed* when it still matches the ledger, else raise.

    ``None`` (no echo) passes through as ``None``. The check runs with no lock
    held (ADR-0019): it may run git, so the caller calls it before the ledger
    transaction and keeps only the equality re-check inside it.
    """
    if claimed is None:
        return None
    expected = derive_round_basis(
        LedgerRead(ledger, None), worktree=worktree, head=head
    ).basis
    if expected != claimed:
        raise ConvergenceError(_STALE_CLAIM_MESSAGE)
    return claimed


def round_read_mode(record: RoundRecord) -> EngineReviewMode:
    """Whether *record* was a full or a delta review (R3 precedence).

    The built-in ``basis`` wins, then the engine's ``engine_review.basis``, then
    a ``delta`` round kind (a cw-recorded resolution round with no basis).
    """
    if record.basis is not None:
        return record.basis.mode
    if record.engine_review is not None:
        return record.engine_review.basis.mode
    if record.kind == "delta":
        return "delta"
    return "full"


def round_prior_head(record: RoundRecord) -> str | None:
    """The head *record* was a delta against, or ``None`` (R3 precedence)."""
    if record.basis is not None:
        return record.basis.prior_head
    if record.engine_review is not None:
        return record.engine_review.basis.prior_head
    return None
