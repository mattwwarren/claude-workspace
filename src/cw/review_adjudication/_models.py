"""The adjudication data model and the outcome vocabulary (#1805).

:class:`Adjudication` is one coordinating-session decision, consumed by
:mod:`~cw.review_adjudication._match` and
:mod:`~cw.review_adjudication._deferred_md`.

Split out of the single ``review_adjudication.py`` module (#2011); import these
names from :mod:`cw.review_adjudication`, not from this private submodule.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, Field, model_validator

from cw.review_findings import Disposition, Severity

AdjudicationOutcome = Literal["fix", "reject", "defer", "operator_action"]

DEFERRED_OUTCOME: Final = "defer"

# The four genuine, recorded post-adjudication decisions. Every other
# disposition an accepted finding can end at is an absence of decision.
_OUTCOME_DISPOSITIONS: dict[AdjudicationOutcome, Disposition] = {
    "fix": "fixed",
    "reject": "rejected",
    DEFERRED_OUTCOME: "deferred",
    "operator_action": "operator_actionable",
}

_MUST_FIX = "MUST_FIX"

#: The one outcome scoped to a single severity (#1817, Decision C2).
_OPERATOR_ACTION: AdjudicationOutcome = "operator_action"


class Adjudication(BaseModel):
    """One coordinating-session decision about one accepted finding.

    ``severity``/``file``/``line_start``/``line_end`` are the identity fields
    matched against :attr:`AcceptedFinding.finding` (see
    :func:`_location_key`). ``reviewers`` is deliberately NOT among them: it is
    the post-dedup merged role list, so it carries no disambiguating power
    beyond what the location key already has.

    ``evidence`` is a same-location tiebreak, not part of the identity key —
    the fragility this ticket exists to fix is precisely verbatim
    evidence-string and off-by-one line mismatches (#1792, #1738, #1715,
    #1743), so requiring an exact evidence match to identify a finding
    reproduces the bug. It still disambiguates the rare case of two distinct
    findings at one location.

    ``summary`` is render-only: :func:`render_deferred_findings_md` fills the
    documented ``"<summary>"`` slot from it, so rendering needs no second
    lookup against the verdict.

    ``outcome="operator_action"`` (#1817) is the OPERATOR ACTIONABLE bucket:
    the session accepts the finding but its remedy is outside this diff, so it
    is posted to the tracker as an operator checklist item rather than fixed,
    rejected, or deferred to PR-body time. It is scoped to ``MUST_FIX``
    severity at the model (Decision C2) — a SHOULD_FIX finding with no diff
    anchor routes through ordinary DEFER — so the enforcement survives a
    prose-only edit of ``auto-dev-review.md``'s bucket rules. Its ``rationale``
    is REQUIRED by the same ``outcome != "fix"`` gate every other non-fix
    outcome goes through, and must name the concrete action the operator needs
    to take rather than restate the finding.

    ``round``/``recorded_at`` (#1840) are the audit context the CLI stamps onto
    the entries one ``cw review adjudicate --deferred-findings-out`` call newly
    applies, so an outcome flip across rounds reads as history rather than as a
    contradiction. Their defaults (``None``/``""``) both mean "not yet stamped
    by the CLI", which covers two cases identically: a brand-new entry that has
    not been through the write path yet, and any entry parsed back out of a
    pre-#1840-shaped artifact. Nothing distinguishes the two, because there is
    nothing to distinguish — a legacy entry is never subsequently stamped.
    Neither field is part of any identity, matching, or dedup key.

    ``ticket`` (#3041, RFC 0017 D-7) is the review-debt ticket filed for a
    ``defer`` entry: an issue URL, a ``#<n>`` reference or a Linear URL,
    written back by review-debt filing as the artifact's optional ``ticket:``
    line. ``""`` means unticketed. Like ``round``, it is never part of any
    identity, matching, or dedup key.

    ``fingerprint`` and ``rule_id`` (#3039, #3108) are an engine finding's
    identity and rule. They ride the artifact's optional ``fingerprint:`` and
    ``rule_id:`` lines so the review-debt key survives a re-read. A deferral's
    ``fingerprint`` joins its merge identity; ``rule_id`` is derived data and
    does not.
    """

    severity: Severity
    file: str
    line_start: int | None = None
    line_end: int | None = None
    evidence: str = ""
    summary: str = ""
    outcome: AdjudicationOutcome
    rationale: str = ""
    round: int | None = None
    recorded_at: str = ""
    ticket: str = ""
    # #3039 (RFC 0017 I1): an engine row names the engine finding it decides by
    # fingerprint, and ``non_deferrable`` marks a coverage/acceptance finding the
    # engine route refuses to defer. Both default to the builtin shape and are
    # dropped from dumps. The OPERATOR ACTIONABLE validators below skip an entry
    # with a fingerprint: an anchored or SHOULD_FIX engine finding may park as a
    # false-positive operator_action (RFC 0017 D-5). ``rule_id`` (#3108) is the
    # matched engine finding's rule, filled by ``matched_adjudications`` and
    # carried to the deferred-findings artifact and the review-debt ticket.
    fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)
    rule_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    non_deferrable: bool = Field(default=False, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def _check_rationale_recorded(self) -> Adjudication:
        # "Record the rationale" is the adjudication instruction's own rule for
        # REJECT/DEFER (auto-dev-review.md Checkpoint 3a) — a blank one is a
        # contract violation, not a silently-accepted value. A FIX needs none:
        # the fix itself is the record.
        if self.outcome != "fix" and not self.rationale.strip():
            msg = (
                f"an adjudication with outcome={self.outcome!r} must record a "
                "non-empty rationale"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_operator_action_is_must_fix(self) -> Adjudication:
        # #1817 Decision C2: OPERATOR ACTIONABLE is a MUST_FIX-only route.
        # Enforced here rather than only in auto-dev-review.md's bucket prose
        # so a SHOULD_FIX can never silently regain the route through an
        # instruction-file edit — the same reason the rationale gate above is
        # a model validator rather than a documented convention.
        if (
            self.outcome == _OPERATOR_ACTION
            and self.severity != _MUST_FIX
            and self.fingerprint is None
        ):
            msg = (
                f"an adjudication with outcome={_OPERATOR_ACTION!r} must have "
                f"severity={_MUST_FIX!r} (got {self.severity!r}) — a non-"
                "MUST_FIX finding whose remedy is outside the diff routes "
                "through ordinary DEFER"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_operator_action_has_no_diff_anchor(self) -> Adjudication:
        # Mirrors the Finding invariant for a no_diff_anchor finding (kept by
        # Finding._normalize_no_diff_anchor_location): an operator_action
        # entry is copied straight off a no_diff_anchor Finding, which is
        # itself model-pinned to file="N/A" with no line anchor. Enforcing the
        # same shape here means a coordinating-session typo on this entry's
        # file/line fields fails fast instead of silently missing the
        # location-key match against its Finding (#1817 review, 2026-08-11).
        no_line_anchor = self.line_start is None and self.line_end is None
        if (
            self.outcome == _OPERATOR_ACTION
            and self.fingerprint is None
            and (self.file != "N/A" or not no_line_anchor)
        ):
            msg = (
                f"an adjudication with outcome={_OPERATOR_ACTION!r} must have "
                f'file="N/A" and no line anchor (got file={self.file!r}, '
                f"line_start={self.line_start}, line_end={self.line_end})"
            )
            raise ValueError(msg)
        return self
