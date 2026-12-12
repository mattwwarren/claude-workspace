"""The attested full/delta round counts of a converged ledger (#4115, RFC 0022 R4).

:func:`attested_rounds` turns the convergence ledger the clean-exit write
already read into the attestation's ``rounds`` claim:

- The counts are over the current epoch, ``ledger.rounds[epoch_start_round:]``,
  the same slice the review basis derivation reads. Every round counts
  whatever its kind, so ``full + delta`` is the epoch's round count.
- Each round's read mode comes only from
  :func:`~cw.review_convergence.round_read_mode`, the sole reader of a round's
  kind: the echoed basis, then the engine basis, then a ``delta`` round kind.
  The mode is as recorded; a round whose basis echo was skipped reads full.
- ``confirm`` is the read mode of the latest ``confirm`` or ``delta`` round,
  or ``none`` when the epoch has neither.

Pure: no git, no file I/O and no lock, so it is safe under ``sessions_lock``
(ADR-0019).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cw.models.review_attestation import AttestationRounds, AttestedConfirmMode
from cw.review_convergence import round_read_mode

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.review_convergence import ConvergenceLedger, RoundRecord

_CONFIRM_KINDS: Final = frozenset({"confirm", "delta"})


def attested_rounds(ledger: ConvergenceLedger) -> AttestationRounds:
    """The full and delta counts and the confirm read of *ledger*'s current epoch."""
    epoch = ledger.rounds[ledger.epoch_start_round :]
    modes = [round_read_mode(record) for record in epoch]
    return AttestationRounds(
        full=modes.count("full"),
        delta=modes.count("delta"),
        confirm=_confirm_mode(epoch),
    )


def _confirm_mode(epoch: Sequence[RoundRecord]) -> AttestedConfirmMode:
    """The read mode of the latest confirm-kind round, or ``none``."""
    for record in reversed(epoch):
        if record.kind in _CONFIRM_KINDS:
            return AttestedConfirmMode(round_read_mode(record))
    return AttestedConfirmMode.NONE
