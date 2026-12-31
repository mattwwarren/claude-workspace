"""Ledger state of the codex lane's clean-mode gate (#2791, split out in #4702).

The gate (:mod:`cw.codex_clean_confirm`) and the per-cycle loop recorder
(:mod:`cw.codex_loop_rounds`) both load, reconcile and pin the convergence
ledger through these helpers, so the two cannot drift. The gate also records the
final clean codex loop round here. Nothing in this module runs a confirm.

Leaf module: it names ``codex_clean_confirm._Gate`` for typing only.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.codex_engine_defers import engine_defer_findings, record_codex_engine_defers
from cw.codex_review_debt import file_codex_deferrals
from cw.codex_round_basis import derive_codex_round_basis
from cw.exceptions import CwError
from cw.models import CODEX_BACKEND, resolve_base_branch
from cw.review_convergence import (
    LEDGER_RELATIVE_PATH,
    frozen_counts_from_verdict,
    load_ledger,
    reconcile_for_init,
    record_round,
    resolve_confirm_backend,
    resolve_diff_base,
    save_ledger,
    shard_tally_from_verdict,
    unread_from_verdict,
    verdict_ran_engine,
)

if TYPE_CHECKING:
    from cw.codex_clean_confirm import _Gate
    from cw.models import ClientConfig
    from cw.review_convergence import ConvergenceLedger, ResolvedBackend, RoundReport
    from cw.review_findings import ReviewVerdict

_log = logging.getLogger(__name__)

#: Rationale stamped on a codex fix-loop round's SHOULD_FIX findings (#2816):
#: SHOULD_FIX never gates on this lane, so the ledger settles it as defer.
LOOP_DEFER_RATIONALE = (
    "SHOULD_FIX from the codex loop review; non-gating on the codex lane"
)

#: Friction-token prefix, defined once for the producer here and the consumer in
#: :mod:`cw.codex_loop_rounds`.
LEDGER_RESET_FRICTION_PREFIX = "convergence_ledger_reset:"


def _now() -> str:
    """ISO-8601 UTC, the format ``cw review converge`` stamps."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fork_point(gate: _Gate) -> str:
    """``git merge-base origin/<default> HEAD``, the prose's derivation.

    On this lane the live merge-base is both the ledger's identity key and its
    diff base (#2800), so the pin :func:`_pinned` records equals it.
    """
    return resolve_diff_base(gate.worktree, resolve_base_branch(gate.client, gate.task))


def _pinned(gate: _Gate, ledger: ConvergenceLedger) -> ConvergenceLedger:
    """*ledger* with ``diff_base`` set to the live merge-base, persisted (#2800).

    Unchanged (and not written) when the pin already matches. Otherwise the
    pinned copy is saved with one atomic ``save_ledger`` before it is used, so
    a legacy ledger loaded straight off disk is back-filled on disk, not only
    in memory. Called only on paths that already write the ledger; a converged
    or stopped ledger returns before it, so a terminal ledger is never
    rewritten.
    """
    fork_point = _fork_point(gate)
    if ledger.diff_base == fork_point:
        gate.ledger = ledger
        return ledger
    pinned = ledger.model_copy(update={"diff_base": fork_point})
    save_ledger(gate.ledger_path, pinned)
    gate.ledger = pinned
    return pinned


def _resolved_confirm(client: ClientConfig) -> ResolvedBackend:
    return resolve_confirm_backend(client.review.confirm_backend, CODEX_BACKEND)


def _confirm_choice_differs(
    ledger: ConvergenceLedger, resolved: ResolvedBackend
) -> bool:
    """The client's current confirm choice is not the one stamped on *ledger*."""
    return (
        ledger.confirm_backend != resolved.name
        or ledger.confirm_not_independent != resolved.not_independent
    )


def _load_reconciled_ledger(gate: _Gate, head: str) -> ConvergenceLedger:
    """The existing ledger reconciled exactly as ``converge init`` would."""
    existing = load_ledger(gate.ledger_path)
    fork_point = _fork_point(gate)
    client = gate.client
    max_cycles = client.review.effective_max_cycles
    resolved = _resolved_confirm(client)
    reconciled = reconcile_for_init(
        existing,
        worktree=gate.worktree,
        ticket_id=gate.task.ticket_id,
        fork_point=fork_point,
        head_sha=head,
        max_cycles=max_cycles,
        loop_backend=CODEX_BACKEND,
        confirm=resolved,
        now=_now(),
    )
    if reconciled.reset_reason is not None:
        _log.info(
            "clean-mode ledger reset ticket=%s client=%s reason=%s",
            gate.task.ticket_id,
            client.name,
            reconciled.reset_reason,
        )
        gate.tokens.append(f"{LEDGER_RESET_FRICTION_PREFIX} {reconciled.reset_reason}")
    ledger = reconciled.ledger
    # Judge the ledger as found: reconcile restamps loop_backend to codex (#4231),
    # which would hide a ledger no codex round ever touched. A reset ledger is
    # fresh, so only a kept one can be foreign.
    if (
        reconciled.reset_reason is None
        and existing is not None
        and not existing.ran_loop_backend(CODEX_BACKEND)
    ):
        msg = (
            f"foreign convergence ledger: {LEDGER_RELATIVE_PATH} was written by "
            f"loop backend {existing.loop_backend!r}, not {CODEX_BACKEND!r}; move "
            "it aside, then requeue the ticket at the review stage "
            f"(cw dev-queue requeue {gate.task.ticket_id} -c {client.name} "
            "--stage review)"
        )
        raise CwError(msg)
    gate.ledger = ledger
    gate.confirm_refreshed = existing is not None and _confirm_choice_differs(
        existing, resolved
    )
    return ledger


def _record_loop_round(
    gate: _Gate, ledger: ConvergenceLedger, verdict: ReviewVerdict
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record the clean codex loop round and save it before the confirm runs.

    Saving here is what makes the requeue-resume real: a crash or an outage
    during the confirm leaves ``awaiting_confirm`` on disk. A sharded cycle 0
    (#2867) keeps its shard tally.
    """
    shard_count, shards_reviewed = shard_tally_from_verdict(verdict)
    # #3636: an engine-only pass whose gating findings are all deferrable SHOULD_FIX
    # settles them on the ledger (and the row, below). Any other pass stays [].
    findings = engine_defer_findings(verdict, LOOP_DEFER_RATIONALE)
    prior = ledger
    ledger, report = record_round(
        ledger,
        kind="loop",
        backend=CODEX_BACKEND,
        reviewed_sha=verdict.reviewed_sha,
        findings=findings,
        roster=[record.reviewer_role for record in verdict.agents_run],
        now=_now(),
        unread=unread_from_verdict(verdict),
        frozen=frozen_counts_from_verdict(verdict),
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
        engine=verdict_ran_engine(verdict),
        engine_review=verdict.engine_review,
        basis=derive_codex_round_basis(ledger, verdict, worktree=gate.worktree),
    )
    if findings:
        # File before the row and the ledger commit (#3137): a re-run dedupes by
        # key. ``prior`` is the PRE-record ledger, as file_codex_deferrals expects.
        file_codex_deferrals(
            task=gate.task,
            client=gate.client,
            worktree=gate.worktree,
            sid=gate.sid,
            findings=findings,
            ledger=prior,
            round_number=report.round,
            now=_now(),
        )
        record_codex_engine_defers(
            task=gate.task,
            client=gate.client,
            head=verdict.reviewed_sha,
            findings=findings,
            engine=True,
        )
    save_ledger(gate.ledger_path, ledger)
    gate.ledger = ledger
    return ledger, report
