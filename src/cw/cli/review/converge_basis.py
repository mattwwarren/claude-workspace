"""``cw review converge basis`` -- the built-in round's review basis (#4112).

Read-only. Prints the basis the next ``loop`` round should record: ``full``
with a ``full_reason``, or ``delta`` against ``prior_head``/``prior_round``,
plus ``diff_base`` (omitted when the ledger pins none), ``next_action`` and
``head``. A worker echoes the whole object back as the ``basis`` field of its
``record-round`` payload, and ``record-round`` re-derives it and refuses a
mismatch (RFC 0022 R1). The ledger is read with
:func:`~cw.review_convergence.read_ledger_for_basis` outside any
``ledger_transaction``; nothing here writes, takes a lock or emits an event.

Exit 0 on every readable outcome (a missing or unreadable ledger is a reason
in the JSON, not an error). The only non-zero exit is an unreadable HEAD.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from cw.cli._base import handle_errors
from cw.cli.review.converge import (
    converge,
    emit_json,
    git_stdout,
    ledger_option,
    merge_tolerance,
    worktree_option,
)
from cw.review_convergence import (
    converged_across_tolerated_merge,
    derive_round_basis,
    read_ledger_for_basis,
)

if TYPE_CHECKING:
    from pathlib import Path


@converge.command(name="basis")
@click.option(
    "--head",
    default=None,
    help="Commit to treat as HEAD (default: `git rev-parse HEAD` of the worktree).",
)
@worktree_option
@ledger_option
@handle_errors
def converge_basis(head: str | None, worktree: Path, ledger_rel: Path) -> None:
    """Print the review basis the next built-in loop round should record (#4112).

    Output keys: mode (full|delta), full_reason (a BasisFullReason on a full
    basis, else null), prior_head and prior_round (delta only), diff_base (when
    the ledger pins one), next_action (null when the ledger is missing or
    unreadable) and head. Echo the whole object as the record-round payload's
    `basis`; a delta needs the prior round to have echoed its basis too.
    """
    read = read_ledger_for_basis(worktree / ledger_rel)
    resolved = head or git_stdout(["rev-parse", "HEAD"], worktree)
    tolerated = read.ledger is not None and converged_across_tolerated_merge(
        read.ledger,
        worktree=worktree,
        head_sha=resolved,
        tolerance=merge_tolerance(worktree),
    )
    report = derive_round_basis(
        read, worktree=worktree, head=resolved, default_merge_tolerated=tolerated
    )
    emit_json(
        {
            **report.basis.model_dump(mode="json"),
            "next_action": report.next_action,
            "head": resolved,
        }
    )
