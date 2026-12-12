"""The converge-to-clean state machine: recording rounds and settling (#2787).

Every function here is pure: it takes a ledger, returns an updated COPY, and
reads no clock (callers pass ``now`` as an ISO-8601 UTC string). The CLI saves
the ledger only after the engine returns, so a function that raises leaves
nothing behind.

Decision priority in :func:`record_round`: clean (behind the confirm gate), then
oscillation, then an ``operator_action`` finding, then no-progress, then the
``max_cycles`` backstop, otherwise continue. ``operator_action`` outranks
no-progress because its stop is operator-releasable while no-progress is
terminal, so a mixed round reports the stop the operator can act on.

A carried evidence gap (#3823) is an ``operator_action`` stop too: a round that
leaves held memory outstanding and adds no new fix decides
``stop_operator_action`` naming the held identities, and is never clean. A mixed
round (a new fix beside the gap) decides ``continue`` so the fix is repaired
first; the gap stays on the ledger.

A ``confirm`` round recorded right after an engine pass (#3042, RFC 0017 I3;
:func:`~cw.review_convergence._confirm_route.engine_pass_precedes`) is routed
by :func:`~cw.review_convergence._confirm_route.route_engine_confirm` instead:
the unread guard first (unchanged), then settled identities resurface, then a
new MUST_FIX (or a never-deferrable SHOULD_FIX) stops it with
``stop_confirm_must_fix`` / ``confirm_must_fix``. That stop outranks
oscillation, an ``operator_action`` finding, no-progress and ``max_cycles``,
and charges no fix cycle and no ``fixed`` entry. Otherwise its SHOULD_FIX
findings settle as ``defer`` entries and the round is clean.

:func:`record_delta_round` (#2980) records the ``delta`` round ``cw review
converge delta-confirm`` runs on a converged ledger whose HEAD moved by a
default-branch merge that carries a conflict resolution. It shares
:func:`_apply_round` with :func:`record_round`, so the decision priority, the
unread guard and the stop policy are the same.

:func:`override_confirm_round` (#2834) converges a ledger whose last round is
a dirty Claude confirm round on an operator's MUST_FIX override: the overridden
identities settle as operator ``defer`` entries, the round is marked clean and
a :class:`ConfirmOverride` audits it. :func:`confirm_override_applies` is its
guard, which the dev-queue override checks before any write.

Import these names from :mod:`cw.review_convergence`, not from this private
submodule.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from cw.review_convergence._confirm_route import (
    engine_pass_precedes,
    route_engine_confirm,
)
from cw.review_convergence._findings import (
    carried_held,
    classify_findings,
    mark_reseen,
    outstanding_held,
    settled_debt_key,
)
from cw.review_convergence._identity import FindingIdentity, finding_identity
from cw.review_convergence._models import (
    DECISION_CLEAN,
    DECISION_CONFIRM_REQUIRED,
    DECISION_CONTINUE,
    DECISION_STOP_CONFIRM_ESCALATED,
    DECISION_STOP_CONFIRM_MUST_FIX,
    DECISION_STOP_CONFIRM_UNAVAILABLE,
    DECISION_STOP_MAX_CYCLES,
    DECISION_STOP_NOT_CONVERGING,
    DECISION_STOP_OPERATOR_ACTION,
    LEDGER_STATUS_AWAITING_CONFIRM,
    LEDGER_STATUS_CONVERGED,
    LEDGER_STATUS_IN_PROGRESS,
    LEDGER_STATUS_STOPPED,
    RECORDABLE_ROUND_KINDS,
    STOP_CONFIRM_MUST_FIX,
    STOP_MAX_CYCLES,
    STOP_NO_PROGRESS,
    STOP_OPERATOR_ACTION,
    STOP_OSCILLATION,
    ConfirmFailure,
    ConfirmOverride,
    ConvergenceError,
    ConvergenceLedger,
    Decision,
    FixedEntry,
    OperatorSettleReport,
    RoundRecord,
    RoundReport,
    SettledEntry,
    UnmatchedTarget,
)
from cw.review_convergence._policy import (
    consecutive_confirm_failures,
    detect_no_progress,
    detect_oscillation,
    max_cycles_exhausted,
    release_cause,
)
from cw.review_convergence._tip import finalize_ready, has_independent_confirm

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models.engine_round import EngineRoundBasis, EngineRoundRecord
    from cw.review_convergence._backend import ResolvedBackend
    from cw.review_convergence._confirm_route import ConfirmRoute
    from cw.review_convergence._findings import Classified
    from cw.review_convergence._models import (
        FrozenCounts,
        RecordableRoundKind,
        RoundFinding,
        RoundKind,
        SettleTarget,
        UnreadFindings,
    )

#: A confirm backend may park ``confirm_backend_unavailable`` (uncharged) this
#: many times in a row for one cause at one sha; the next one escalates (R26).
CONFIRM_UNAVAILABLE_CAP = 3

#: ``difflib`` similarity floor for naming the nearest recorded identity.
_NEAREST_CUTOFF = 0.6


@dataclass(frozen=True)
class _Outcome:
    """What a round decided: the decision, a stop reason and its identities."""

    decision: Decision
    reason: str | None = None
    stop_identities: list[FindingIdentity] = field(default_factory=list)


def new_ledger(
    *,
    ticket_id: str,
    fork_point: str,
    checkpoint_3a_sha: str,
    max_cycles: int,
    loop_backend: str,
    confirm: ResolvedBackend,
) -> ConvergenceLedger:
    """A fresh, empty ledger for ``(ticket_id, fork_point)``."""
    return ConvergenceLedger(
        ticket_id=ticket_id,
        fork_point=fork_point,
        max_cycles=max_cycles,
        loop_backend=loop_backend,
        confirm_backend=confirm.name,
        confirm_not_independent=confirm.not_independent,
        checkpoint_3a_sha=checkpoint_3a_sha,
    )


def _require_recordable_kind(kind: str) -> None:
    """Fail closed on a kind ``record_round`` must not record (typing bypassed)."""
    if kind not in RECORDABLE_ROUND_KINDS:
        msg = (
            f"record_round cannot record a {kind!r} round; "
            "a delta round goes through record_delta_round"
        )
        raise ConvergenceError(msg)


def _require_open_ledger(ledger: ConvergenceLedger) -> None:
    if ledger.status in {LEDGER_STATUS_STOPPED, LEDGER_STATUS_CONVERGED}:
        msg = (
            f"cannot record a round on a {ledger.status} ledger; run "
            "'converge init' to reconcile it first"
        )
        raise ConvergenceError(msg)


def _require_confirm_preconditions(
    ledger: ConvergenceLedger, backend: str, reviewed_sha: str
) -> None:
    if ledger.status != LEDGER_STATUS_AWAITING_CONFIRM:
        msg = (
            "a confirm round requires an awaiting_confirm ledger "
            f"(status is {ledger.status})"
        )
        raise ConvergenceError(msg)
    if reviewed_sha != ledger.awaiting_confirm_sha:
        msg = (
            f"confirm round sha {reviewed_sha} is not the awaiting-confirm "
            f"candidate {ledger.awaiting_confirm_sha}"
        )
        raise ConvergenceError(msg)
    if backend != ledger.confirm_backend:
        msg = (
            f"confirm round backend {backend!r} is not the ledger's confirm "
            f"backend {ledger.confirm_backend!r}"
        )
        raise ConvergenceError(msg)


def _guard_unread(unread: UnreadFindings | None) -> None:
    """Refuse to record as clean a round that lost findings or reviewers (R29)."""
    if unread is None:
        return
    if unread.rejected_must_fix or unread.discarded_run_failures:
        msg = (
            f"unread_findings: {unread.rejected_must_fix} MUST_FIX finding(s) "
            "rejected by the consolidator and "
            f"{unread.discarded_run_failures} reviewer failure(s) that discarded "
            "MUST_FIX or SHOULD_FIX findings; a round with findings nobody read "
            "is not a clean round"
        )
        raise ConvergenceError(msg)
    if unread.failed_roles:
        msg = (
            f"failed_role: {len(unread.failed_roles)} reviewer role(s) failed "
            f"outright ({', '.join(unread.failed_roles)}); a round with a role "
            "that never reviewed is not a clean round"
        )
        raise ConvergenceError(msg)
    if unread.unreviewed_shards:
        msg = (
            f"unreviewed_shard: {unread.unreviewed_shards} shard(s) of the "
            "diff were not reviewed by every role; a round that did not read "
            "the whole diff is not a clean round"
        )
        raise ConvergenceError(msg)


def _clean_decision(ledger: ConvergenceLedger, kind: RoundKind) -> Decision:
    """A clean loop round needs an independent confirm round; anything else is done."""
    needs_confirm = kind == "loop" and has_independent_confirm(ledger)
    return DECISION_CONFIRM_REQUIRED if needs_confirm else DECISION_CLEAN


def _finding_identities(findings: Sequence[RoundFinding]) -> list[FindingIdentity]:
    """The distinct identities of *findings*, in first-seen order."""
    identities: list[FindingIdentity] = []
    for finding in findings:
        identity = finding_identity(
            finding.severity,
            finding.file,
            finding.summary,
            fingerprint=finding.fingerprint,
        )
        if identity not in identities:
            identities.append(identity)
    return identities


def _operator_stop(
    classified: Classified, held: Sequence[FindingIdentity]
) -> _Outcome | None:
    """The operator-action stop of a round, or ``None`` (#3823 adds the held case).

    A contest (``new_operator``) names its findings. A held gap with no new fix
    names the carried gaps; with a new fix the fix goes first.
    """
    if classified.new_operator:
        identities = _finding_identities(classified.new_operator)
        return _Outcome(DECISION_STOP_OPERATOR_ACTION, STOP_OPERATOR_ACTION, identities)
    if held and not classified.new_fix:
        return _Outcome(DECISION_STOP_OPERATOR_ACTION, STOP_OPERATOR_ACTION, list(held))
    return None


def _decide(
    ledger: ConvergenceLedger,
    classified: Classified,
    record: RoundRecord,
    rounds: Sequence[RoundRecord],
    held: Sequence[FindingIdentity],
) -> _Outcome:
    """Decide the round. *held* is the carried evidence-gap memory (#3823).

    A held gap with no new fix stops the ledger for the operator and names the
    gap. With a new fix in the same round the fix goes first, and the held memory
    stays on the ledger until the release.
    """
    if record.clean:
        return _Outcome(_clean_decision(ledger, record.kind))
    accepted = [*classified.new_fix, *classified.new_operator]
    recurring = detect_oscillation(ledger, accepted, record.reviewed_sha)
    if recurring:
        return _Outcome(DECISION_STOP_NOT_CONVERGING, STOP_OSCILLATION, recurring)
    operator_stop = _operator_stop(classified, held)
    if operator_stop is not None:
        return operator_stop
    start = max(ledger.epoch_start_round, ledger.window_start_round)
    if detect_no_progress(rounds, window=ledger.stall_window, start=start):
        return _Outcome(DECISION_STOP_NOT_CONVERGING, STOP_NO_PROGRESS)
    if max_cycles_exhausted(ledger):
        return _Outcome(DECISION_STOP_MAX_CYCLES, STOP_MAX_CYCLES)
    return _Outcome(DECISION_CONTINUE)


def _fixed_after_continue(
    ledger: ConvergenceLedger, classified: Classified, record: RoundRecord
) -> list[FixedEntry]:
    """Fixed memory plus the identities a dispatched fix cycle is about to address."""
    known = {entry.identity for entry in ledger.fixed}
    fixed = list(ledger.fixed)
    for finding in classified.new_fix:
        identity = finding_identity(
            finding.severity,
            finding.file,
            finding.summary,
            fingerprint=finding.fingerprint,
        )
        if identity not in known:
            known.add(identity)
            fixed.append(
                FixedEntry(
                    identity=identity,
                    round=record.round,
                    reviewed_sha=record.reviewed_sha,
                )
            )
    return fixed


def _transition(
    ledger: ConvergenceLedger,
    outcome: _Outcome,
    classified: Classified,
    record: RoundRecord,
) -> dict[str, object]:
    """The ledger fields a decision changes."""
    decision = outcome.decision
    if decision == DECISION_CLEAN:
        return {
            "status": LEDGER_STATUS_CONVERGED,
            "last_clean_sha": record.reviewed_sha,
        }
    if decision == DECISION_CONFIRM_REQUIRED:
        return {
            "status": LEDGER_STATUS_AWAITING_CONFIRM,
            "awaiting_confirm_sha": record.reviewed_sha,
        }
    if decision == DECISION_CONTINUE:
        return {
            "status": LEDGER_STATUS_IN_PROGRESS,
            "fix_cycles_used": ledger.fix_cycles_used + 1,
            "fixed": _fixed_after_continue(ledger, classified, record),
        }
    return {
        "status": LEDGER_STATUS_STOPPED,
        "stop_reason": outcome.reason,
        "stop_identities": outcome.stop_identities,
    }


def record_round(
    ledger: ConvergenceLedger,
    *,
    kind: RecordableRoundKind,
    backend: str,
    reviewed_sha: str,
    findings: list[RoundFinding],
    roster: Sequence[str],
    now: str,
    unread: UnreadFindings | None = None,
    frozen: FrozenCounts | None = None,
    shard_count: int = 1,
    shards_reviewed: int = 1,
    engine: bool = False,
    engine_review: EngineRoundRecord | None = None,
    basis: EngineRoundBasis | None = None,
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record one review round and decide what happens next.

    Returns the updated ledger and a :class:`RoundReport`. Raises
    :class:`ConvergenceError`, before any state change, for: a *kind* other
    than ``loop``/``confirm`` (a ``delta`` round is recorded only by
    :func:`record_delta_round`, which checks its own preconditions); a ledger
    that is stopped or converged; a ``confirm`` round that is not at the
    ``awaiting_confirm`` ledger's sha and confirm backend; and a would-be-clean
    round (zero new accepted findings) while *unread* shows findings a
    reviewer lost (``unread_findings:``, R29) or a role that failed outright
    (``failed_role:``). A dirty round with unread findings proceeds, because the
    next full round re-reviews the diff. The guard raises rather than returning
    a decision, so no literal exists that a caller could ignore.

    A held-only round (an evidence gap carried on the ledger, no new fix) decides
    ``stop_operator_action`` naming the held gaps and is never recorded clean; a
    mixed round (a new fix beside the gap) decides ``continue`` and keeps the gap
    as held memory (#3823).

    *frozen* is stored the first time it is given (the cycle-0 baseline).

    *shard_count*/*shards_reviewed* (#2864) are stored on the round as given
    (a sharded confirm round's tally); the defaults record an unsharded one.
    A would-be-clean round with an unreviewed shard is refused
    (``unreviewed_shard:``) through *unread*, after the failed-role check.

    *engine* (#3042) is stored on the round as ``RoundRecord.engine``: true
    for a ``loop`` round the repo review engine ran. A ``confirm`` round that
    follows a clean engine round is routed by ``route_engine_confirm``: a new
    MUST_FIX (or never-deferrable SHOULD_FIX) decides
    ``stop_confirm_must_fix`` (above every other stop, no fix cycle charged),
    anything else defers its SHOULD_FIX findings and decides ``clean``.

    *basis* (#4112) is the built-in review basis a worker echoed, or one the
    codex lane derived and stored in-process (#4114); it is stored only on a
    ``loop`` round the engine did not run (see :func:`_apply_round`).
    """
    _require_recordable_kind(kind)
    _require_open_ledger(ledger)
    if kind == "confirm":
        _require_confirm_preconditions(ledger, backend, reviewed_sha)
    return _apply_round(
        ledger,
        kind=kind,
        backend=backend,
        reviewed_sha=reviewed_sha,
        findings=findings,
        roster=roster,
        now=now,
        unread=unread,
        frozen=frozen,
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
        engine=engine,
        engine_review=engine_review,
        basis=basis,
    )


def _park_outcome(route: ConfirmRoute) -> _Outcome:
    """The stop a parking engine-confirm round takes, bypassing :func:`_decide`."""
    return _Outcome(
        DECISION_STOP_CONFIRM_MUST_FIX,
        STOP_CONFIRM_MUST_FIX,
        list(route.park_identities),
    )


def _carried_engine_settlements(
    ledger: ConvergenceLedger, review: EngineRoundRecord | None
) -> list[FindingIdentity]:
    """Verify that a delta still belongs to this ledger before committing it."""
    if review is None or review.basis.mode != "delta":
        return []
    prior = ledger.rounds[-1] if len(ledger.rounds) > ledger.epoch_start_round else None
    if (
        prior is None
        or prior.round != review.basis.prior_round
        or prior.reviewed_sha != review.basis.prior_head
        or prior.engine_review is None
        or not prior.engine_review.reusable
        or (ledger.diff_base is not None and ledger.diff_base != review.diff_base)
    ):
        msg = "engine delta no longer matches the convergence ledger; rerun review"
        raise ConvergenceError(msg)
    fingerprints = set(review.unchanged_settled)
    carried = [
        entry.identity
        for entry in ledger.settled
        if entry.identity.fingerprint in fingerprints and entry.outcome == "defer"
    ]
    if len(carried) != len(fingerprints):
        msg = "engine delta settlements changed during review; rerun review"
        raise ConvergenceError(msg)
    return carried


def _incomplete(unread: UnreadFindings | None) -> bool:
    """Whether a round lost findings or coverage unread (#4112, R7).

    ``coverage_gap`` implies ``any``, so the explicit disjunction is redundant;
    it is kept so the bit reads as the R7 wording says.
    """
    return unread is not None and (unread.any or unread.coverage_gap)


def _apply_round(
    ledger: ConvergenceLedger,
    *,
    kind: RoundKind,
    backend: str,
    reviewed_sha: str,
    findings: list[RoundFinding],
    roster: Sequence[str],
    now: str,
    unread: UnreadFindings | None,
    frozen: FrozenCounts | None,
    shard_count: int,
    shards_reviewed: int,
    engine: bool = False,
    engine_review: EngineRoundRecord | None = None,
    basis: EngineRoundBasis | None = None,
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record the round on an open *ledger* and decide; preconditions already hold."""
    if kind != "loop" or not engine:
        engine_review = None
    if kind != "loop" or engine:
        basis = None
    carried_settled = _carried_engine_settlements(ledger, engine_review)
    round_number = len(ledger.rounds) + 1
    route = (
        route_engine_confirm(ledger, findings)
        if kind == "confirm" and engine_pass_precedes(ledger)
        else None
    )
    classified = (
        route.classified
        if route is not None
        else classify_findings(ledger, findings, round_number)
    )
    settled_after = [
        *mark_reseen(
            ledger.settled, [*classified.reseen, *carried_settled], round_number
        ),
        *classified.newly_settled,
    ]
    # #3823 (R4/R5): the held memory after this round. A round is clean only when
    # it adds no accepted finding and no outstanding evidence gap remains.
    held_after = carried_held(
        ledger.held, classified, {entry.identity: entry for entry in settled_after}
    )
    clean = classified.new_accepted == 0 and not held_after
    if clean:
        _guard_unread(unread)
    if engine_review is not None and unread is not None and unread.any:
        engine_review = engine_review.model_copy(update={"reusable": False})
    record = RoundRecord(
        round=round_number,
        kind=kind,
        backend=backend,
        reviewed_sha=reviewed_sha,
        new_accepted=classified.new_accepted,
        new_fix=len(classified.new_fix),
        new_operator_action=len(classified.new_operator),
        new_settled=len(classified.newly_settled),
        resurfaced_settled=classified.resurfaced,
        clean=clean,
        new_held=len(classified.held),
        roster=list(roster),
        recorded_at=now,
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
        engine=engine,
        engine_review=engine_review,
        basis=basis,
        unread=_incomplete(unread),
    )
    rounds = [*ledger.rounds, record]
    held_ids = [entry.identity for entry in held_after]
    outcome = (
        _park_outcome(route)
        if route is not None and route.parks
        else _decide(ledger, classified, record, rounds, held_ids)
    )
    if kind == "confirm" and outcome.decision == DECISION_CONTINUE:
        record = record.model_copy(
            update={"repair_identities": _finding_identities(classified.new_fix)}
        )
        rounds[-1] = record
    update: dict[str, object] = {
        "rounds": rounds,
        "settled": settled_after,
        "held": held_after,
        "awaiting_confirm_sha": None,
    }
    if ledger.frozen is None and frozen is not None:
        update["frozen"] = frozen
    update.update(_transition(ledger, outcome, classified, record))
    updated = ledger.model_copy(update=update)
    return updated, _report(updated, outcome, record)


def _require_delta_preconditions(
    ledger: ConvergenceLedger, backend: str, reviewed_sha: str
) -> None:
    if not finalize_ready(ledger):
        msg = (
            "a delta round requires a converged ledger whose confirm rule is "
            f"met (status is {ledger.status})"
        )
        raise ConvergenceError(msg)
    if reviewed_sha == ledger.last_clean_sha:
        msg = (
            f"delta round sha {reviewed_sha} is already the ledger's last clean "
            "sha; there is no move to record"
        )
        raise ConvergenceError(msg)
    if not has_independent_confirm(ledger) or backend != ledger.confirm_backend:
        msg = (
            f"delta round backend {backend!r} is not the ledger's independent "
            f"confirm backend {ledger.confirm_backend!r}"
        )
        raise ConvergenceError(msg)


def record_delta_round(
    ledger: ConvergenceLedger,
    *,
    backend: str,
    reviewed_sha: str,
    findings: list[RoundFinding],
    roster: Sequence[str],
    now: str,
    unread: UnreadFindings | None = None,
    shard_count: int = 1,
    shards_reviewed: int = 1,
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record a ``delta`` round on a converged ledger and decide (#2980).

    Raises :class:`ConvergenceError`, before any state change, unless the
    ledger is ``finalize_ready``, *reviewed_sha* is not its ``last_clean_sha``
    and *backend* is its independent ``codex``/``claude`` confirm backend.
    The round is then recorded exactly as :func:`record_round` would on the
    ledger reopened ``in_progress``: a clean round decides ``clean`` (a
    non-loop round needs no further confirm), converging the ledger with
    ``last_clean_sha`` = *reviewed_sha*; findings ``continue`` and charge a
    fix cycle; oscillation, an operator action, no progress and ``max_cycles``
    stop as usual; and a would-be-clean round with *unread* losses raises.
    """
    _require_delta_preconditions(ledger, backend, reviewed_sha)
    opened = ledger.model_copy(update={"status": LEDGER_STATUS_IN_PROGRESS})
    return _apply_round(
        opened,
        kind="delta",
        backend=backend,
        reviewed_sha=reviewed_sha,
        findings=findings,
        roster=roster,
        now=now,
        unread=unread,
        frozen=None,
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
    )


def _report(
    ledger: ConvergenceLedger, outcome: _Outcome, record: RoundRecord
) -> RoundReport:
    dispatched = outcome.decision == DECISION_CONTINUE
    return RoundReport(
        decision=outcome.decision,
        reason=outcome.reason,
        round=record.round,
        new_accepted=record.new_accepted,
        new_settled=record.new_settled,
        resurfaced_settled=record.resurfaced_settled,
        fix_cycles_used=ledger.fix_cycles_used,
        next_fix_cycle=ledger.fix_cycles_used + (0 if dispatched else 1),
        history=[r.new_accepted for r in ledger.rounds[ledger.epoch_start_round :]],
        confirm_not_independent=ledger.confirm_not_independent,
    )


def record_confirm_failure(
    ledger: ConvergenceLedger, *, cause: str, detail: str, now: str
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record a confirm-backend outage against the awaiting-confirm candidate.

    Adds no round and changes no counter or status: the ledger stays
    ``awaiting_confirm`` at the same sha. The decision is
    ``stop_confirm_unavailable`` (an uncharged park) unless the trailing run of
    this *cause* at this sha, counted before the new entry, already reached
    :data:`CONFIRM_UNAVAILABLE_CAP`, in which case it is
    ``stop_confirm_escalated`` and stays so until the run resets (R26).
    """
    candidate = ledger.awaiting_confirm_sha
    if ledger.status != LEDGER_STATUS_AWAITING_CONFIRM or candidate is None:
        msg = (
            "a confirm failure requires an awaiting_confirm ledger "
            f"(status is {ledger.status})"
        )
        raise ConvergenceError(msg)
    prior = consecutive_confirm_failures(ledger, cause=cause)
    entry = ConfirmFailure(
        at=now,
        cause=cause,
        detail=detail,
        backend=ledger.confirm_backend,
        candidate_sha=candidate,
        round=len(ledger.rounds),
    )
    updated = ledger.model_copy(
        update={"confirm_failures": [*ledger.confirm_failures, entry]}
    )
    decision: Decision = (
        DECISION_STOP_CONFIRM_ESCALATED
        if prior >= CONFIRM_UNAVAILABLE_CAP
        else DECISION_STOP_CONFIRM_UNAVAILABLE
    )
    report = RoundReport(
        decision=decision,
        reason=cause,
        round=len(updated.rounds),
        new_accepted=0,
        fix_cycles_used=updated.fix_cycles_used,
        next_fix_cycle=updated.fix_cycles_used + 1,
        history=[r.new_accepted for r in updated.rounds[updated.epoch_start_round :]],
        confirm_not_independent=updated.confirm_not_independent,
    )
    return updated, report


def _recorded_identities(
    ledger: ConvergenceLedger,
) -> dict[FindingIdentity, FindingIdentity]:
    """Every identity the ledger has seen, keyed by its structured identity."""
    seen: dict[FindingIdentity, FindingIdentity] = {}
    sources = (
        ledger.stop_identities,
        [entry.identity for entry in ledger.fixed],
        [entry.identity for entry in ledger.settled],
        [entry.identity for entry in ledger.held],
    )
    for identities in sources:
        for identity in identities:
            seen.setdefault(identity, identity)
    return seen


def _nearest(
    identity: FindingIdentity, recorded: dict[FindingIdentity, FindingIdentity]
) -> FindingIdentity | None:
    by_audit_key = {item.audit_key(): item for item in recorded}
    close = difflib.get_close_matches(
        identity.audit_key(), list(by_audit_key), n=1, cutoff=_NEAREST_CUTOFF
    )
    return by_audit_key[close[0]] if close else None


def operator_settle(
    ledger: ConvergenceLedger,
    targets: Sequence[SettleTarget],
    *,
    actor: str,
    reason: str,
    now: str,
    outcome: Literal["reject", "defer"] = "reject",
) -> tuple[ConvergenceLedger, OperatorSettleReport]:
    """Settle recurring findings an operator judges false positives (R12).

    ``outcome="defer"`` (#3039, R15) records a ``defer`` entry instead, and
    every target must carry an engine fingerprint. An engine target cannot be
    rejected: an engine finding the operator disbelieves is an
    ``operator_action`` row, and ``defer`` is the operator's way to accept one.

    A target matches when its identity appears in ``stop_identities``, ``fixed``
    or ``settled``; each match adds (or refreshes, newest wins, one entry per
    identity) an operator-origin ``reject`` :class:`SettledEntry` carrying the
    audit trail. Unmatched targets are reported with their nearest recorded
    identity and never recorded: the engine has no path that settles an
    identity the ledger has not already seen. When nothing matches, the ledger
    is returned unchanged. ``releasable`` is whether a same-tip requeue would
    now release the stop. Raises :class:`ConvergenceError` for a ledger with no
    rounds.
    """
    if not ledger.rounds:
        msg = "cannot settle findings on a ledger with no recorded rounds"
        raise ConvergenceError(msg)
    recorded = _recorded_identities(ledger)
    reviewed_sha = ledger.rounds[-1].reviewed_sha
    matched: dict[FindingIdentity, SettledEntry] = {}
    unmatched: list[UnmatchedTarget] = []
    for target in targets:
        if outcome == "defer" and target.fingerprint is None:
            msg = "operator-settle --outcome defer needs an engine fingerprint"
            raise ConvergenceError(msg)
        if outcome == "reject" and target.fingerprint is not None:
            msg = (
                "an engine finding cannot be rejected; settle it with "
                "--outcome defer, or let the engine route it as operator_action"
            )
            raise ConvergenceError(msg)
        identity = finding_identity(
            target.severity,
            target.file,
            target.summary,
            fingerprint=target.fingerprint,
        )
        if identity in recorded:
            matched[identity] = SettledEntry(
                identity=identity,
                outcome=outcome,
                rationale=reason,
                round=len(ledger.rounds),
                origin="operator",
                actor=actor,
                settled_at=now,
                reviewed_sha=reviewed_sha,
                debt_key=settled_debt_key(outcome, target.file, target.summary),
            )
        else:
            unmatched.append(
                UnmatchedTarget(target=target, nearest=_nearest(identity, recorded))
            )
    if not matched:
        report = OperatorSettleReport(
            settled=[],
            unmatched=unmatched,
            releasable=release_cause(ledger) is not None,
        )
        return ledger, report
    pending = dict(matched)
    settled = [pending.pop(entry.identity, entry) for entry in ledger.settled]
    settled.extend(pending.values())
    updated = ledger.model_copy(update={"settled": settled})
    report = OperatorSettleReport(
        settled=list(matched.values()),
        unmatched=unmatched,
        releasable=release_cause(updated) is not None,
    )
    return updated, report


#: The statuses a dirty confirm round can leave: ``record_round`` of kind
#: ``confirm`` yields ``in_progress`` (continue) or ``stopped`` (any stop).
_OVERRIDABLE_STATUSES = frozenset({LEDGER_STATUS_IN_PROGRESS, LEDGER_STATUS_STOPPED})


def confirm_override_applies(
    ledger: ConvergenceLedger,
    identities: Sequence[FindingIdentity],
    *,
    reviewed_sha: str,
    round_identities: Sequence[FindingIdentity],
) -> bool:
    """Whether an operator MUST_FIX override may converge *ledger* (#2834).

    True only when the ledger is ``in_progress`` or ``stopped`` (any stop
    reason), its last round is a dirty ``confirm`` round at *reviewed_sha*, and
    *identities* (the overridden verdict's MUST_FIX identities) is non-empty
    and is covered by *round_identities* (the MUST_FIX identities of that
    round's persisted verdict, read by the caller). The round verdict is the
    guard source because a stop records only its ``stop_identities``: a
    ``max_cycles`` confirm stop records none.
    """
    if ledger.status not in _OVERRIDABLE_STATUSES or not ledger.rounds:
        return False
    last = ledger.rounds[-1]
    if last.kind != "confirm" or last.clean or last.reviewed_sha != reviewed_sha:
        return False
    wanted = set(identities)
    return bool(wanted) and wanted <= set(round_identities)


def _merge_settled(
    existing: Sequence[SettledEntry], entries: Sequence[SettledEntry]
) -> list[SettledEntry]:
    """*existing* with *entries* merged in: one entry per identity, newest wins."""
    pending = {entry.identity: entry for entry in entries}
    merged = [pending.pop(entry.identity, entry) for entry in existing]
    merged.extend(pending.values())
    return merged


def _refuse_override_over_held(ledger: ConvergenceLedger) -> None:
    """Raise :class:`ConvergenceError` when *ledger* carries an outstanding gap (#3823).

    An evidence gap was never verified, so no operator override may converge past
    it. The message names each gap and the two routes: ``cw review converge
    operator-settle`` (the only command that clears ledger held memory; ``cw
    review settle`` writes only the dev-queue row marker) or a requeue. Held
    memory is not touched.
    """
    outstanding = outstanding_held(ledger)
    if not outstanding:
        return
    gaps = "; ".join(
        f"{entry.identity.file}: {entry.identity.summary_normalized}"
        for entry in outstanding
    )
    msg = (
        "an operator override cannot converge a ledger carrying an unverified "
        f"evidence gap ({gaps}). Settle it with `cw review converge "
        "operator-settle` for that gap, or restore the missing capability and "
        "requeue so a review runs it."
    )
    raise ConvergenceError(msg)


def override_confirm_round(
    ledger: ConvergenceLedger,
    identities: Sequence[FindingIdentity],
    *,
    reviewed_sha: str,
    round_identities: Sequence[FindingIdentity],
    actor: str,
    reason: str,
    now: str,
) -> tuple[ConvergenceLedger, ConfirmOverride]:
    """Converge *ledger* past its dirty confirm round on an operator's word (#2834).

    The operator accepts the risk of *identities* at *reviewed_sha*. Each one
    gets an operator-origin ``defer`` :class:`SettledEntry` (newest wins, one
    per identity), so a later round that re-raises it resurfaces it as settled
    instead of parking again. The last round is marked clean with its counts
    kept, the ledger converges at *reviewed_sha* with the stop fields cleared,
    and a :class:`ConfirmOverride` records what was overridden. ``fixed``,
    ``fix_cycles_used``, the releases and the epoch are unchanged. Raises
    :class:`ConvergenceError` unless :func:`confirm_override_applies`, and when
    the ledger carries an outstanding evidence gap (#3823): an unverified gap
    cannot be overridden past, so the refusal names the gap and its two routes.
    """
    if not confirm_override_applies(
        ledger, identities, reviewed_sha=reviewed_sha, round_identities=round_identities
    ):
        msg = (
            "an operator override converges only a ledger whose last round is a "
            "dirty Claude confirm round at the overridden commit that raised "
            "every overridden finding"
        )
        raise ConvergenceError(msg)
    _refuse_override_over_held(ledger)
    last = ledger.rounds[-1]
    distinct = list(dict.fromkeys(identities))
    override = ConfirmOverride(
        at=now,
        round=last.round,
        reviewed_sha=reviewed_sha,
        actor=actor,
        reason=reason,
        prior_status=ledger.status,
        prior_stop_reason=ledger.stop_reason,
        identities=distinct,
    )
    entries = [
        SettledEntry(
            identity=identity,
            outcome="defer",
            rationale=reason,
            round=last.round,
            origin="operator",
            actor=actor,
            settled_at=now,
            reviewed_sha=reviewed_sha,
        )
        for identity in distinct
    ]
    updated = ledger.model_copy(
        update={
            "settled": _merge_settled(ledger.settled, entries),
            "rounds": [*ledger.rounds[:-1], last.model_copy(update={"clean": True})],
            "status": LEDGER_STATUS_CONVERGED,
            "last_clean_sha": reviewed_sha,
            "awaiting_confirm_sha": None,
            "stop_reason": None,
            "stop_identities": [],
            "confirm_overrides": [*ledger.confirm_overrides, override],
        }
    )
    return updated, override
