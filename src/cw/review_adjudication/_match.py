"""Adjudication → accepted-finding matching and stamping (#1805).

The core seam #1805 exists for: :func:`apply_adjudication` maps a structured
:class:`~cw.review_adjudication._models.Adjudication` list onto a verdict's
accepted findings, stamps their dispositions, and recomputes the gate-feeding
fields from the stamped result. :func:`matched_adjudications` exposes the
matching half alone, for callers that must render only the entries this seam
would actually apply.

Split out of the single ``review_adjudication.py`` module (#2011); import these
names from :mod:`cw.review_adjudication`, not from this private submodule.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.review_adjudication._models import _MUST_FIX, _OUTCOME_DISPOSITIONS
from cw.review_engine.route import EngineRouteError, EngineRouteRefusal, engine_route
from cw.review_findings import derive_review_counts, held_disposition, held_kind

if TYPE_CHECKING:
    from cw.review_adjudication._models import Adjudication
    from cw.review_findings import AcceptedFinding, Finding, ReviewVerdict
    from cw.review_findings._decided import HeldKind

_log = logging.getLogger(__name__)

#: Warning text per hold kind when an adjudication outcome is overridden (#2984,
#: #3793). The decision-contest text is unchanged, so its log assertions hold.
_OVERRIDE_LOG: dict[HeldKind, str] = {
    "decision_contest": (
        "auto-dev: finding %s:%s contests a decided constraint; its"
        " adjudication outcome %s is overridden to %s"
    ),
    "evidence_gap": (
        "auto-dev: finding %s:%s rests on an evidence gap; its adjudication"
        " outcome %s is overridden to %s"
    ),
}

#: ``disposition_detail`` for a finding no adjudication entry covered.
NO_ENTRY_DETAIL = "no adjudication entry recorded for this finding"


def _location_key(
    severity: str, file: str, line_start: int | None, line_end: int | None
) -> tuple[str, str, int, int]:
    """The coarse 4-field identity key shared by findings and adjudications.

    Deliberately the ``_dedup_key`` prefix minus ``evidence`` (which is a
    tiebreak here, not identity). ``None`` endpoints map to ``-1``, same as
    :func:`cw.review_findings._dedup_key`.
    """
    return (
        severity,
        file,
        line_start if line_start is not None else -1,
        line_end if line_end is not None else -1,
    )


def _entry_key(entry: Adjudication) -> tuple[str, str, int, int]:
    return _location_key(entry.severity, entry.file, entry.line_start, entry.line_end)


def _finding_key(finding: Finding) -> tuple[str, str, int, int]:
    return _location_key(
        finding.severity, finding.file, finding.line_start, finding.line_end
    )


def _candidates_for_entry(
    entry: Adjudication, accepted: list[AcceptedFinding]
) -> list[int]:
    """Indices into *accepted* whose finding shares *entry*'s location key.

    An entry carrying a fingerprint (#3039, an engine row) matches by that
    fingerprint alone, so two engine findings at one N/A location are decided
    independently.

    Matching runs from the entry's side, not the finding's: the collision that
    actually needs handling is "two accepted findings share one entry's
    location", and only an entry-first pass can see that both could equally
    claim the entry.
    """
    if entry.fingerprint is not None:
        return [
            i
            for i, af in enumerate(accepted)
            if af.finding.fingerprint == entry.fingerprint
        ]
    key = _entry_key(entry)
    return [i for i, af in enumerate(accepted) if _finding_key(af.finding) == key]


def _resolve_entry(
    entry: Adjudication, accepted: list[AcceptedFinding], candidates: list[int]
) -> int | None:
    """Pick the single accepted finding *entry* decides, or ``None``.

    Zero candidates → nothing to decide. One → unambiguous. Two or more → the
    ``evidence`` tiebreak, which must narrow to exactly one; if it narrows to
    zero (the entry quotes neither) or leaves several (identical evidence),
    the entry is genuinely ambiguous and is left unconsumed rather than
    guessed at — guessing is what stamps the wrong finding.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    tied = [i for i in candidates if accepted[i].finding.evidence == entry.evidence]
    return tied[0] if len(tied) == 1 else None


def _match_adjudications(
    accepted: list[AcceptedFinding], adjudications: list[Adjudication]
) -> tuple[dict[int, Adjudication], list[Adjudication]]:
    """Map accepted-finding indices to the entries that decide them.

    Returns ``(matched, unconsumed)``. Entries are walked in payload order and
    an index already claimed by an earlier entry is never re-claimed
    (first-entry-wins), so a duplicate-entry payload degrades to "the later
    entry matched nothing" rather than raising or silently re-stamping.

    A second ``reject`` of an already rejected finding is one decision
    recorded by two sources (``cw review check-voided`` from the row, ``cw
    review converge suppress`` from the ledger, #4654), so it is neither
    matched again nor unconsumed.
    """
    matched: dict[int, Adjudication] = {}
    unconsumed: list[Adjudication] = []
    for entry in adjudications:
        index = _resolve_entry(entry, accepted, _candidates_for_entry(entry, accepted))
        claimed = matched.get(index) if index is not None else None
        if claimed is not None and claimed.outcome == entry.outcome == "reject":
            continue
        if index is None or claimed is not None:
            unconsumed.append(entry)
            continue
        matched[index] = entry
    return matched, unconsumed


def matched_adjudications(
    accepted: list[AcceptedFinding], adjudications: list[Adjudication]
) -> list[Adjudication]:
    """The subset of *adjudications* that :func:`apply_adjudication` applies.

    Callers rendering ``.cw/deferred-findings.md`` (or any other artifact
    derived from the adjudication payload) must filter through this first —
    passing the raw, unfiltered *adjudications* list to
    :func:`render_deferred_findings_md` would let an entry that matched no
    accepted finding (stale anchor, an ambiguous same-location collision, a
    shadowed duplicate — the exact cases counted in
    ``ReviewVerdict.unmatched_adjudication_count``) still appear in the
    rendered markdown as if it had been applied, even though the verdict
    itself never recorded that decision. That reintroduces this ticket's own
    "two records disagree" failure one layer down, inside the fix meant to
    remove it.

    An entry whose outcome a decided-constraint contest overrides (#2984) is
    excluded too, by the same principle: the verdict did not record that
    decision, so no stale ``defer`` or ``reject`` record may claim it did.

    An engine entry (one with a ``fingerprint``) comes back with the matched
    finding's ``rule_id`` filled in (#3108), so the filed review-debt ticket
    can name the rule.
    """
    matched, _ = _match_adjudications(accepted, adjudications)
    return [
        _with_finding_rule_id(entry, accepted[index].finding)
        for index, entry in matched.items()
        if not _overridden_by_contest(accepted[index].finding, entry)
    ]


def _with_finding_rule_id(entry: Adjudication, finding: Finding) -> Adjudication:
    """*entry* carrying the matched engine *finding*'s ``rule_id`` (#3108).

    Only an engine row (one with a ``fingerprint``) that has no ``rule_id`` of
    its own is filled; the rule is derived from the finding, never from the
    session's payload. :func:`apply_adjudication` does not use the result.
    """
    if entry.fingerprint is None or entry.rule_id is not None:
        return entry
    if finding.rule_id is None:
        return entry
    return entry.model_copy(update={"rule_id": finding.rule_id})


def _overridden_by_contest(finding: Finding, entry: Adjudication) -> bool:
    """Whether *finding*'s hold marker overrides *entry*'s outcome (#2984, #3793)."""
    forced = held_disposition(finding)
    return forced is not None and forced[0] != _OUTCOME_DISPOSITIONS[entry.outcome]


def _stamp(accepted: AcceptedFinding, entry: Adjudication | None) -> AcceptedFinding:
    """Return *accepted* carrying *entry*'s decision (or the no-decision state).

    A finding carrying a hold marker (a ``contests_decision`` contest, #2984,
    or an ``evidence_gap``, #3793) is stamped from the hold instead, whatever
    *entry*'s outcome: a MUST_FIX is held for the operator
    (``operator_actionable``), a SHOULD_FIX becomes a deferred note. A marked
    finding with no entry still stays ``dropped`` (blocking).
    """
    if entry is None:
        return accepted.model_copy(
            update={
                "disposition": "dropped",
                "disposition_detail": NO_ENTRY_DETAIL,
                "adjudicated_fix": False,
            }
        )
    forced = held_disposition(accepted.finding)
    if forced is not None:
        kind = held_kind(accepted.finding)
        if kind is not None and _overridden_by_contest(accepted.finding, entry):
            _log.warning(
                _OVERRIDE_LOG[kind],
                accepted.finding.file,
                accepted.finding.line_start,
                entry.outcome,
                forced[0],
            )
        return accepted.model_copy(
            update={
                "disposition": forced[0],
                "disposition_detail": entry.rationale or forced[1],
                "adjudicated_fix": False,
            }
        )
    return accepted.model_copy(
        update={
            "disposition": _OUTCOME_DISPOSITIONS[entry.outcome],
            "disposition_detail": entry.rationale,
            "adjudicated_fix": entry.outcome == "fix",
        }
    )


def has_engine_reject(
    accepted: list[AcceptedFinding], adjudications: list[Adjudication]
) -> bool:
    """Whether a ``reject`` entry decides an engine finding (#4654).

    ``cw review adjudicate`` reads the dev-queue row only then.
    """
    matched, _ = _match_adjudications(accepted, adjudications)
    return any(
        entry.outcome == "reject" and accepted[index].finding.source == "engine"
        for index, entry in matched.items()
    )


def _engine_refusals(
    accepted: list[AcceptedFinding],
    matched: dict[int, Adjudication],
    operator_defers: frozenset[str],
    row_backed_rejects: frozenset[int],
) -> list[EngineRouteRefusal]:
    """Refusals for every matched engine row :func:`engine_route` rejects."""
    refusals: list[EngineRouteRefusal] = []
    for index, entry in matched.items():
        finding = accepted[index].finding
        if finding.source != "engine":
            continue
        routed = engine_route(
            finding, entry, operator_defers, row_backed=index in row_backed_rejects
        )
        if isinstance(routed, EngineRouteRefusal):
            refusals.append(routed)
    return refusals


def apply_adjudication(
    verdict: ReviewVerdict,
    adjudications: list[Adjudication],
    *,
    operator_defers: frozenset[str] = frozenset(),
    row_backed_rejects: frozenset[int] = frozenset(),
) -> ReviewVerdict:
    """Stamp *verdict*'s accepted findings from *adjudications* and recompute.

    Recomputing is not optional garnish: a MUST_FIX the session REJECTed still
    reads ``blocking=True`` if only ``disposition`` is stamped, which is the
    same class of lie this ticket exists to remove. The rule, derived from
    ``consolidate_verdict``'s own generic rule rather than copied from
    ``_survivors_only_verdict`` (see the package docstring for why the Codex
    path's inverted ``"deferred"`` semantics do not transfer):

    - ``"fixed"``/``"rejected"``/``"deferred"``/``"operator_actionable"`` are
      all genuine recorded decisions post-adjudication — all four stop
      blocking. ``"operator_actionable"`` (#1817) stopping ``blocking`` here is
      deliberate and does not make the finding invisible: Stage 3 still exits
      ``blocked`` for it via a separate prose-level gate keyed on the
      ``ADJUDICATIONS`` entry (``blocker.reason: "review_operator_actionable"``,
      ``auto-dev-review.md`` Step 3c), exactly the way ``plan_deviation``
      already exits independently of ``ReviewVerdict.blocking``.
    - ``"dropped"`` — nobody decided — is the ONLY disposition that still
      counts toward ``must_fix``/``blocking``, erring toward gate failure over
      silent pass-through.

    ``review.deferred`` is recomputed; ``must_fix_initial``, ``should_fix``,
    ``fix_cycles_used``, ``agents_run`` and ``had_real_commit`` are preserved
    verbatim. Those are the frozen cycle-0 baseline (``auto-dev-review.md``
    Checkpoint 3a step 4 freezes them, and
    ``cw.codex_fix_loop.park._finalize_review`` keeps the same split) —
    recomputing them from a disposition-stamped list would silently corrupt
    them.

    ``row_backed_rejects`` (#4654) are the indices into ``verdict.accepted``
    whose ``reject`` the caller proved against the dev-queue row's
    dispositions. Only those engine findings may be rejected; every other
    engine reject is refused.

    Never raises on a per-item mismatch (only pydantic's own ``ValidationError``
    on structurally malformed input can): an unmatched entry is logged and
    counted in ``unmatched_adjudication_count`` instead.
    """
    matched, unconsumed = _match_adjudications(verdict.accepted, adjudications)
    refusals = _engine_refusals(
        verdict.accepted, matched, operator_defers, row_backed_rejects
    )
    if refusals:
        raise EngineRouteError(refusals)
    stamped = [_stamp(af, matched.get(i)) for i, af in enumerate(verdict.accepted)]

    for entry in unconsumed:
        # Mirrors review_findings' silently-dropped-content logging convention
        # (see the stripped-escalation warning there): a mechanical alteration
        # nobody asked for is always announced.
        _log.warning(
            "auto-dev: adjudication entry did not match any accepted finding "
            "(severity=%s, file=%s, line=%s-%s, outcome=%s)",
            entry.severity,
            entry.file,
            entry.line_start,
            entry.line_end,
            entry.outcome,
        )

    must_fix = [
        af.finding
        for af in stamped
        if af.finding.severity == _MUST_FIX and af.disposition == "dropped"
    ]
    # Borrow derive_review_counts's own deferred-counting rule instead of
    # duplicating its (severity, disposition) filter here — only `.deferred`
    # is used; must_fix_initial/should_fix/agents_run from that call are
    # discarded, since those three stay pinned at the frozen cycle-0 baseline
    # (see the docstring above), never recomputed from `stamped`.
    deferred = derive_review_counts(stamped).deferred
    return verdict.model_copy(
        update={
            "accepted": stamped,
            "must_fix": must_fix,
            "blocking": bool(must_fix),
            "review": verdict.review.model_copy(update={"deferred": deferred}),
            "unmatched_adjudication_count": len(unconsumed),
        }
    )
