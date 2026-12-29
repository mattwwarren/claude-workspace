"""Typed model group for the executor-neutral finding contract (#1237).

Every type alias, model-only constant, and Pydantic/TypedDict class the
:mod:`cw.review_findings` package exposes lives here — the schema layer, with
no validation, dedup, or consolidation logic of its own. The sibling
submodules import from this one; nothing here imports from them, which is what
keeps the package's dependency direction acyclic.

Split out of the single ``review_findings.py`` module (#1818); import these
names from :mod:`cw.review_findings`, not from this private submodule.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from cw.auto_dev_result import Review
from cw.models.engine_round import EngineRoundRecord
from cw.review_findings._shard_record import ShardRecord

# #2210/#2232: the two model group members NOT declared here.
# RefusedDisposition and StaleDisposition are owned by cw.review_markers,
# beside the marker vocabulary whose refusals and staleness they record. Round
# 4 moved the first there out of cw.review_finding_dispositions: this package
# is the EXECUTOR-NEUTRAL finding contract, so a dependency on one executor's
# ledger implementation inverted the direction the split exists to keep.
# cw.review_markers imports nothing from ``cw`` at all, so this is a leaf
# edge that can never close a cycle.
from cw.review_markers import RefusedDisposition, StaleDisposition

# "DEBT" (#1837) is the non-blocking severity for a real problem the reviewer
# found on code this diff did not cause: it is tracked in the verdict's debt
# ledger for later filing rather than handed to the fix loop. Like
# NIT/PRINCIPLE it is excluded from every gate-feeding aggregate by the
# existing `severity in {MUST_FIX, SHOULD_FIX}` filters, with no extra code.
Severity = Literal["MUST_FIX", "SHOULD_FIX", "DEBT", "NIT", "PRINCIPLE"]
# "dropped" (#1805) is the terminal state for an accepted finding that nobody
# actually decided the fate of: no matching adjudication entry, or a "fixed"
# claim the fix-cycle diff does not substantiate. It is stamped exclusively by
# ``cw.review_adjudication`` — ``consolidate_verdict`` never produces it.
#
# "operator_actionable" (#1817) is a genuine recorded decision like the first
# three: the session accepted the finding but its remedy lies outside this
# diff (a follow-up ticket that was never filed, an absent artifact), so the
# fix loop structurally cannot act on it and it is posted to the tracker as an
# operator checklist item instead. Also stamped exclusively by
# ``cw.review_adjudication``.
#
# "unresolved" (#2352) is stamped exclusively by
# ``cw.codex_fix_loop.convergence._survivors_only_verdict`` for a MUST_FIX
# finding still open when the fix loop exits on cycle-cap or budget
# exhaustion. It is deliberately distinct from "deferred" — which means
# non-blocking, an operator/adjudication-issued decision — because the
# renderer must never display a still-blocking survivor as suppressed. Before
# #2352 both cases shared the "deferred" literal, so a still-blocking survivor
# rendered identically to a genuinely-deferred, non-blocking finding.
Disposition = Literal[
    "fixed", "rejected", "deferred", "dropped", "operator_actionable", "unresolved"
]
ReviewerHealthStatus = Literal["ok", "degraded", "failed"]
Confidence = Literal["HIGH", "MEDIUM", "LOW"]
# The filesystem-capability mode reviewers actually ran under (#1709); see
# ReviewVerdict.capability_mode.
CapabilityMode = Literal["capable", "degraded"]
# Where a reviewer role's agent specification was actually resolved from
# (#1773): the repo-local ``.claude/agents/`` copy, the operator's global
# ``~/.claude/agents/`` fallback, or nowhere at all. See AgentSpecStatus.
AgentSpecSource = Literal["repo", "global", "none"]
# Where a DebtRecord stands with the issue tracker (#1837). "NEEDS_FILING" is
# the only value this ticket ever produces; the other two exist for the
# follow-up that actually files the tickets (#1838).
TrackingDisposition = Literal["FILED", "ALREADY_TRACKED", "NEEDS_FILING"]
# The fingerprint-normalizer version stamped on every DebtRecord (#1837).
# Defined here, next to the model that owns the field, rather than in
# cw.review_debt (which imports it) -- a single source of truth so a future
# version bump can't update one site and silently miss the other.
FINGERPRINT_VERSION: Literal["FINGERPRINT_V1"] = "FINGERPRINT_V1"
# The seven reasons a finding can be rejected outright (used by
# :attr:`RejectedFinding.reason` and :func:`_classify_finding`'s return type).
# Split from the escalation-strip reason (R6): a stripped escalation is a
# survived finding whose escalation evidence failed the diff check, not a
# rejected finding, so the two never share a Literal.
#
# "unanchored" is special (#1632): _classify_finding returns it as a plain
# discriminator like every other value here, but validate_reviewer_document
# routes it to `accepted` rather than constructing a RejectedFinding — in
# normal operation no RejectedFinding.reason is ever "unanchored". It exists
# in this Literal only so the discriminator type is honest about every value
# _classify_finding can return.
#
# "line_reference_out_of_range" (#2007) splits the narrower half off
# "invalid_line_reference": the cited line is past the end of the real file, so
# no content-based re-anchoring could ever repair it. It is only ever produced
# when a caller opted into the worktree fallback — without one there is nothing
# to measure the file's length against, and the generic reason still applies.
#
# "line_anchor_degraded" (#2081) is the second "unanchored"-shaped value: like
# it, _classify_finding returns it as a plain discriminator and
# validate_reviewer_document routes the finding to `accepted` (with its line
# anchor dropped and `Finding.anchor_degraded` stamped) rather than
# constructing a RejectedFinding — no RejectedFinding.reason is ever this value
# in normal operation. It is produced only under the worktree opt-in, for a
# citation whose line resolves against neither the diff nor any content
# rescue but DOES exist in the file on disk: the stale-base shape, where the
# reviewer's line number drifted while its text did not.
#
# "evidence_not_in_diff" (#2099) is the third "unanchored"-shaped value, and
# for the same reason as the other two: a reviewer's evidence quote failing to
# match its declared window is overwhelmingly a citation defect (a formatter
# hook rewrote the file after the quote was authored; a hunk moved under a
# re-capture), not a fabricated claim — and rejecting it discarded correct
# findings, twice a live production bug on one ticket. validate_reviewer_document
# routes it to `accepted` with `Finding.anchor_degraded` stamped and
# `Finding.anchor_degraded_reason` naming this value, keeping the LINE anchor
# (unlike "line_anchor_degraded", the endpoints did resolve here). The
# discarded-information asymmetry is the argument: a quote genuinely absent
# from the diff costs an adjudicator one REJECT bucket entry, while a
# mechanically-dropped MUST_FIX costs a shipped defect.
#
# "schema_invalid" (#2029) is the only value produced BEFORE _classify_finding
# ever runs. The other seven describe a well-formed Finding whose diff anchor
# or evidence failed a mechanical check; this one describes a findings[] item
# that could not become a Finding at all (a missing required field, a severity
# outside the Literal, an item that is not even a dict). It is stamped at parse
# time by parse_reviewer_document so one unparseable item costs one finding
# rather than the whole reviewer's document — see that function for why the
# rescue has to happen before top-level model construction.
RejectedFindingReason = Literal[
    "invalid_severity",
    "missing_evidence",
    "evidence_not_in_diff",
    "unknown_file",
    "invalid_line_reference",
    "line_reference_out_of_range",
    "unanchored",
    "line_anchor_degraded",
    "schema_invalid",
]
# The sole reason an escalation is stripped, kept as its own single-value
# Literal so :attr:`StrippedEscalation.reason` cannot accidentally carry a
# core rejection reason.
EscalationStripReason = Literal["escalation_evidence_not_in_diff"]

_ESCALATION_STRIP_REASON: EscalationStripReason = "escalation_evidence_not_in_diff"

# Schema version for the ReviewVerdict artifact (#1108/R6), following the
# AutoDevResult.schema_version convention (auto_dev_result.py). Bump when the
# verdict's on-disk shape changes in a way a reader must branch on.
_REVIEW_VERDICT_SCHEMA_VERSION: Literal[1] = 1


def _is_blank(s: str) -> bool:
    """Return True iff *s* is empty or whitespace-only.

    Mirrors ``cw.auto_dev_result._is_blank`` intentionally rather than importing
    that module-private helper — the two contracts stay decoupled.
    """
    return not s.strip()


# The fixed ``Finding.file`` literal for a ``no_diff_anchor`` finding (#1817).
_NO_DIFF_ANCHOR_FILE = "N/A"


def _format_cited_location(
    file: str, line_start: int | None, line_end: int | None
) -> str:
    """Render a reviewer-cited ``file[:start[-end]]`` location (#2180).

    Describes what the reviewer wrote, so it is deliberately unvalidated: a
    lone ``line_end`` renders as ``file:end`` and an inverted range renders as
    cited. ``-end`` is appended only when it differs from ``line_start``.
    """
    if line_start is None:
        return file if line_end is None else f"{file}:{line_end}"
    if line_end is None or line_end == line_start:
        return f"{file}:{line_start}"
    return f"{file}:{line_start}-{line_end}"


class EscalationMetadata(BaseModel):
    """A structured cross-reviewer escalation (review.md ESCALATIONS block).

    ``target_reviewer`` maps to the prose ``to:`` field; ``evidence_quote`` to
    ``evidence:``. The narrative ``reason:`` field is deliberately not carried
    here — it is already covered by :attr:`Finding.summary`/`consequence`.
    """

    target_reviewer: str
    evidence_quote: str

    @field_validator("target_reviewer", "evidence_quote")
    @classmethod
    def _reject_blank(cls, v: str) -> str:
        if _is_blank(v):
            msg = f"escalation field must be non-empty, non-whitespace (got {v!r})"
            raise ValueError(msg)
        return v


class Finding(BaseModel):
    """A single code-review finding, executor-neutral.

    ``line_start``/``line_end`` are ``None`` for a file-level finding (no line
    anchor); when both are set, ``line_end >= line_start`` is enforced.

    ``no_diff_anchor`` (#1817) marks the finding whose remedy lies outside the
    diff entirely — an acceptance criterion demanding a follow-up ticket that
    was never filed, a required artifact that does not exist anywhere. This is
    NOT #1632's ``"unanchored"`` case (a real path on disk that this diff
    simply does not touch): there is no file to point at at all, so no
    tree-existence check could ever resolve it. Reviewers previously expressed
    it by inventing a fake ``file`` value, which :func:`_classify_finding` then
    mechanically rejected as ``"unknown_file"`` — the silent-drop this marker
    exists to close. When it is set, ``file`` MUST be the fixed literal
    ``"N/A"``: :attr:`file` stays required and non-blank so the field remains
    queryable, and a per-reviewer freeform value would defeat that. A concrete
    ``file``/line anchor supplied alongside the marker anyway is not rejected
    (#2180): the validator folds it into :attr:`suggested_fix` as a ``Fix
    location`` prefix and resets the model to ``"N/A"`` with null lines, so
    consumers keyed on that invariant need no change. Reviewers should still
    emit ``"N/A"``/null and name any known fix location in ``suggested_fix``.

    ``anchor_degraded`` (#2081) is stamped by ``validate_reviewer_document``,
    never by a reviewer: it marks a finding whose cited line resolved against
    neither the diff nor any content-based rescue, but which names a real line
    of a real changed file — the stale-base shape, where a line number drifts
    while the finding's text stays right. Such a finding used to be rejected
    outright as ``invalid_line_reference``; it is now degraded to file-level
    (both endpoints ``None``) and routed to adjudication with this flag set,
    so the adjudicator weighs it on its text and never mistakes it for a
    finding the reviewer *filed* at file level. ``SkipJsonSchema`` keeps it out
    of the reviewer-facing schema (the codex strict schema included): it is
    validation output, not reviewer input, and any value a reviewer does send
    is reset before classification.

    ``anchor_degraded_reason`` (#2099) is the free-text "why" paired with that
    flag, mirroring how :attr:`AcceptedFinding.disposition_detail` pairs with
    ``disposition`` and :attr:`RejectedFinding.detail` with ``reason``. It
    carries the :data:`RejectedFindingReason` value that routed the finding to
    adjudication, which is what lets a consumer tell the two routings apart:
    ``"line_anchor_degraded"`` means the cited LINE resolved against nothing
    (and the endpoints were dropped), ``"evidence_not_in_diff"`` means the line
    resolved but the evidence QUOTE did not match its window — the
    formatter-hook shape, where a hook rewrote the file after the reviewer
    quoted it (so the endpoints are kept: they are the one part of the citation
    that did verify). Blank whenever ``anchor_degraded`` is ``False``, stamped
    and reset by the same code path, and hidden from the reviewer-facing schema
    under the same ``SkipJsonSchema`` rule.
    """

    severity: Severity
    file: str
    line_start: int | None = None
    line_end: int | None = None
    summary: str
    consequence: str
    suggested_fix: str
    evidence: str
    confidence: Confidence
    escalation: EscalationMetadata | None = None
    no_diff_anchor: bool = False
    anchor_degraded: SkipJsonSchema[bool] = False
    anchor_degraded_reason: SkipJsonSchema[str] = ""
    # #1837: the two fields a reviewer uses to argue a finding on code the
    # latest fix cycle did NOT touch still belongs in this fix loop.
    # ``transitive_impact_evidence`` is a verbatim quote from the delta
    # demonstrating the causal link; ``release_critical_exception`` is the
    # rationale for invoking the release-critical carve-out (the string itself
    # IS the required justification — non-blank means "invoked"). Both blank
    # by default, so a reviewer that has never heard of them degrades to the
    # pre-#1837 shape: the finding is treated as treadmill and downgraded to
    # tracked debt rather than blocking the loop.
    transitive_impact_evidence: str = ""
    release_critical_exception: str = ""
    # #2210: the reviewer's typed escape hatch from the cross-round
    # adjudication ledger. Non-blank means "I am KNOWINGLY re-raising a
    # finding an operator settled", and the string itself is the argument --
    # what changed since the recorded date, quoting the changed code. Blank on
    # every other finding, so a reviewer that has never heard of the field
    # degrades to the pre-#2210 shape: a bare re-raise, suppressed by the
    # ledger backstop.
    #
    # Honoured by that backstop on EVERY codex pass and on both matching
    # tiers, but guaranteed to keep a finding blocking only on the codex
    # single-pass lane (and fix-loop cycle 0). On in-loop cycles 1+,
    # `_admit_new_must_fix` does not read this field, so a contested finding
    # on code the latest fix cycle did not touch is diverted to the debt
    # ledger and the contest text is dropped (follow-up F6/F4).
    #
    # Unverified and gameable by construction: nothing checks that the quoted
    # code actually changed. It can only fail TOWARD blocking, and SHA-anchored
    # verification is follow-up F2. See ADR-0016.
    contests_adjudication: str = ""
    # #2984: non-blank means "a recorded decided constraint is itself unsafe";
    # the text quotes the decision and the concrete harm. `_decided` holds a
    # MUST_FIX one for the operator and defers a SHOULD_FIX one, never fixed.
    contests_decision: str = ""
    # #3793: non-blank means "this finding exists because a check I needed could
    # not be run or observed"; the text names the check. `_decided` holds a
    # MUST_FIX one for the operator and defers a SHOULD_FIX one, never fixed,
    # and nothing is dropped. A finding visible in the diff stays blank.
    evidence_gap: str = Field(
        default="",
        description=(
            "Default empty. Set only when this finding exists because a check you"
            " needed could not be run or observed in this review (name the"
            " command/tool and why it could not run: not installed, sandbox/network/"
            " credential denied, runner capability missing). Never set it for a"
            " defect you can see in the diff, or reproduced. Held for the operator;"
            " nothing is dropped; findings you reproduced are unaffected."
        ),
    )
    # #3039 (RFC 0017 I1): an engine finding carries its stable identity and
    # rule; ``source`` tells a repo engine finding from a built-in reviewer one.
    # All three default to the builtin shape and are dropped from dumps, so a
    # builtin finding dumps byte-identical and the reviewer schema is unchanged.
    fingerprint: SkipJsonSchema[str | None] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    rule_id: SkipJsonSchema[str | None] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source: SkipJsonSchema[Literal["builtin", "engine"]] = Field(
        default="builtin", exclude_if=lambda value: value == "builtin"
    )

    @field_validator(
        "transitive_impact_evidence",
        "release_critical_exception",
        "contests_adjudication",
        "contests_decision",
        "evidence_gap",
        mode="before",
    )
    @classmethod
    def _null_admission_rationale_to_default(cls, v: str | None) -> str:
        # Why: an OpenAI strict-mode schema (#1364) wraps every previously-
        # optional field as nullable rather than omittable, so codex may send
        # an explicit `null` for a field it left at its default. #1837 added
        # both fields without the matching normalizer — the same gap #1817
        # opened with `no_diff_anchor` — so every codex finding carrying
        # `null` here was rejected as schema_invalid before adjudication
        # (#2070). Blank and null mean the same thing: the exception was not
        # invoked.
        return "" if v is None else v

    @field_validator("no_diff_anchor", mode="before")
    @classmethod
    def _null_no_diff_anchor_to_default(cls, v: bool | None) -> bool:
        # Why: an OpenAI strict-mode schema (#1364) wraps every previously-
        # optional field as nullable rather than omittable, so codex may send
        # an explicit `null` for a field it left at its default. Normalize
        # before pydantic's type coercion instead of widening
        # `no_diff_anchor`'s Python-level type to `bool | None`. Mirrors the
        # existing `_null_detail_to_default` / `_null_findings_to_default`
        # on ReviewerFindingsDocument — #1817 added the field without the
        # matching normalizer, so every codex-produced finding with
        # `no_diff_anchor: null` failed model_validate as a schema_mismatch.
        return False if v is None else v

    @field_validator("file", "summary", "consequence", "suggested_fix", "evidence")
    @classmethod
    def _reject_blank(cls, v: str) -> str:
        if _is_blank(v):
            msg = f"finding string field must be non-empty, non-whitespace (got {v!r})"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _normalize_no_diff_anchor_location(self) -> Finding:
        # Why (#2180): a reviewer that sets `no_diff_anchor` AND names a real
        # file/line used to be rejected as `schema_invalid`, and a rejected
        # MUST_FIX force-parks the pass (#1714) -- a `review_blocked` park for
        # a finding the reviewer stated correctly. Nothing resubmits a rejected
        # finding, so a sharper error message could not have removed the park.
        # Normalize instead: fold the cited location into `suggested_fix` (the
        # operator-facing surface) and restore the invariant every consumer
        # keys on -- `file == "N/A"` with null lines. This must run BEFORE
        # `_check_line_range`, so a lone/inverted range is dropped rather than
        # rejected. Idempotent: a second pass sees "N/A"/null and no-ops, so
        # the prefix lands once however many times validation re-runs.
        if not self.no_diff_anchor:
            return self
        has_lines = self.line_start is not None or self.line_end is not None
        if self.file != _NO_DIFF_ANCHOR_FILE:
            location = _format_cited_location(self.file, self.line_start, self.line_end)
            self.suggested_fix = (
                f"Fix location (reviewer-cited, outside the diff): {location}. "
                f"{self.suggested_fix}"
            )
            self.file = _NO_DIFF_ANCHOR_FILE
        # "N/A" names nothing, so lines beside it name nothing either.
        if has_lines:
            self.line_start = None
            self.line_end = None
        return self

    @model_validator(mode="after")
    def _check_line_range(self) -> Finding:
        if (
            self.line_start is not None
            and self.line_end is not None
            and self.line_end < self.line_start
        ):
            msg = (
                f"line_end ({self.line_end}) must be >= line_start ({self.line_start})"
            )
            raise ValueError(msg)
        return self


class ReviewerFindingsDocument(BaseModel):
    """One reviewer's output: a health status plus its findings.

    A ``failed`` reviewer produced no usable findings, so a non-empty
    ``findings`` list under ``status="failed"`` is a contradiction and rejected.
    A ``degraded`` or ``failed`` reviewer must also state its reason in
    ``detail`` — a blank reason on either status is a contract violation
    (#1806), not a silently-accepted value.
    """

    reviewer_role: str
    status: ReviewerHealthStatus
    detail: str = ""
    findings: list[Finding] = Field(default_factory=list)
    engine_review: SkipJsonSchema[EngineRoundRecord | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @field_validator("detail", mode="before")
    @classmethod
    def _null_detail_to_default(cls, v: str | None) -> str:
        # Why: an OpenAI strict-mode schema (#1364) wraps every previously-
        # optional field as nullable rather than omittable, so codex may send
        # an explicit `null` for a field it left at its default. Normalize
        # before pydantic's type coercion instead of widening `detail`'s
        # Python-level type to `str | None`.
        return "" if v is None else v

    @field_validator("findings", mode="before")
    @classmethod
    def _null_findings_to_default(cls, v: list[Any] | None) -> list[Any]:
        return [] if v is None else v

    @model_validator(mode="after")
    def _check_failed_has_no_findings(self) -> ReviewerFindingsDocument:
        if self.status == "failed" and self.findings:
            msg = "a reviewer with status='failed' must not carry findings"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_ok_empty_findings_has_justification(self) -> ReviewerFindingsDocument:
        if self.status == "ok" and not self.findings and _is_blank(self.detail):
            msg = (
                "a reviewer with status='ok' and no findings must state what "
                "it checked in `detail` (or use status='degraded' if a "
                "required check could not be performed)"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_degraded_or_failed_has_reason(self) -> ReviewerFindingsDocument:
        if self.status in ("degraded", "failed") and _is_blank(self.detail):
            msg = (
                f"a reviewer with status={self.status!r} must state its "
                "reason in `detail` — an empty or missing reason on a "
                "degraded or failed verdict is a contract violation, not a "
                "silently-accepted value (#1806)"
            )
            raise ValueError(msg)
        return self


class RejectedFinding(BaseModel):
    """A finding that failed validation, with its raw payload preserved."""

    raw: dict[str, Any]
    reviewer_role: str
    reason: RejectedFindingReason
    detail: str = ""


class AcceptedFinding(BaseModel):
    """A validated finding, merged across the reviewers that reported it.

    ``disposition`` defaults to ``"fixed"``: this library performs no fix loop,
    so a survivor of validation/dedup carries the optimistic terminal
    disposition. Downstream consumers (a fix-loop adapter) overwrite it, and
    :func:`derive_review_counts` treats ``"deferred"`` specially.

    ``"dropped"`` (#1805) and ``"operator_actionable"`` (#1817) are never
    stamped here — only :mod:`cw.review_adjudication` produces them, the first
    for a finding no adjudication decision covered (or a ``"fixed"`` claim the
    fix-cycle diff does not substantiate), the second for an accepted MUST_FIX
    whose remedy lies outside this diff. :func:`consolidate_verdict`'s own
    contract is unchanged: optimistic default in, adapter overwrites it later.

    ``"unresolved"`` (#2352) is likewise never stamped here — only
    :func:`cw.codex_fix_loop.convergence._survivors_only_verdict` produces it,
    for a fix-loop cap-exit survivor.

    ``disposition_detail`` is the free-text "why" paired with the closed
    ``disposition`` enum, mirroring :attr:`RejectedFinding.detail`'s pairing
    with its own ``reason`` Literal. Blank for the default disposition; the
    adjudication rationale (reject/defer) or the downgrade explanation
    (dropped) otherwise.

    ``in_plan_scope`` (#2101) is a mechanical tag, not a gate: whether this
    finding's ``file`` falls inside the plan's declared scope. ``None`` means
    either "no plan was supplied to :func:`consolidate_verdict`" (the default
    — every pre-#2101 call site stays byte-identical) or "this finding has no
    diff anchor at all" (``file == "N/A"`` / ``no_diff_anchor``), for which
    plan-file-set membership is a category error. ``True``/``False`` otherwise,
    computed by :func:`consolidate_verdict` as "``file`` appears in the plan's
    ``## Files Modified`` manifest OR in the diff's own changed-file set" — a
    file the diff genuinely touches is in scope even when the plan's manifest
    omits it (an incomplete manifest must never manufacture a false exclusion).
    Never used to reject, drop, or otherwise filter a finding here — see
    :func:`consolidate_verdict`'s docstring for why: a mechanical file-set
    membership check is exactly the kind of automated filter that would
    resurrect the #1632 silent-drop the ``"unanchored"`` routing exists to
    prevent. It is adjudication input only; the coordinating session
    (``.claude/commands/auto-dev-review.md`` Checkpoint 3a (4d)) decides what
    to do with it.
    """

    finding: Finding
    reviewers: list[str]
    disposition: Disposition = "fixed"
    disposition_detail: str = ""
    # ``fixed`` is also the optimistic consolidation default.  Only the
    # adjudication boundary may set this flag for an explicit FIX decision.
    adjudicated_fix: bool = Field(default=False, exclude_if=lambda value: not value)
    in_plan_scope: bool | None = None


class ReviewerRunMetrics(TypedDict, total=False):
    """Transient kwargs bag of one reviewer run's executor telemetry (#1710).

    NOT a persisted structure and NOT a field on any model: a ``TypedDict``
    erases to a plain ``dict`` at runtime, and the only thing this shape is
    ever used for is ``ReviewerRunRecord(**metrics)``. The persisted home for
    every value here is :class:`ReviewerRunRecord`'s own fields — there is
    deliberately no parallel metrics structure hanging off
    :class:`ReviewVerdict` (R3, #1710).

    ``total=False`` so a producer may omit any key; every corresponding
    ``ReviewerRunRecord`` field is defaulted, so a partial bag splats cleanly.
    """

    thread_id: str | None
    effective_model: str | None
    duration_seconds: float | None
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    terminal_event: str | None
    tool_call_counts: dict[str, int]
    had_command_evidence: bool
    unexpected_tool_attempts: list[str]


class ReviewerRunRecord(BaseModel):
    """Terminal-health record for one reviewer agent that ran (or failed).

    ``detail`` mirrors :attr:`ReviewerFindingsDocument.detail` (#1775) --
    it is copied verbatim from the source document by :func:`consolidate_verdict`
    so a degraded reviewer's stated reason survives synthesis into the
    persisted verdict instead of being silently dropped.

    Everything below ``finding_count`` is executor audit telemetry (#1710),
    populated from the codex ``--json`` event stream where one is available and
    from the ``claude -p`` envelope's usage block on the Claude confirm lane
    (#3063); left at its default everywhere else (a role whose stream was
    malformed, a run that never emitted one). It is purely observational: no
    health, blocking, or gate decision reads any of it.
    """

    reviewer_role: str
    status: ReviewerHealthStatus
    detail: str = ""
    finding_count: int
    # Executor-native run identifier (codex ``thread.started.thread_id``).
    thread_id: str | None = None
    # Always None for codex (no codex-cli event carries a model field); the
    # Claude confirm lane fills it from the envelope's sole modelUsage key.
    effective_model: str | None = None
    duration_seconds: float | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    # Type of the last recognized stream event; anything other than
    # "turn.completed"/"turn.failed" means the stream was cut off or absent.
    terminal_event: str | None = None
    tool_call_counts: dict[str, int] = Field(default_factory=dict)
    had_command_evidence: bool = False
    unexpected_tool_attempts: list[str] = Field(default_factory=list)


class AgentSpecStatus(BaseModel):
    """How one reviewer role's agent specification resolved (#1773).

    ``empty`` is the single "this role ran unspecified" signal: it is True
    whenever the finally-selected text was blank, whatever ``source`` says.
    ``empty_repo_file`` is an independent fact about the repo-tracked copy —
    True when ``.claude/agents/<role>.md`` existed but was blank, including
    the case where the global fallback then recovered a usable spec
    (``source="global", empty=False, empty_repo_file=True``).
    """

    role: str
    source: AgentSpecSource
    empty: bool
    empty_repo_file: bool = False


#: Characters of the config commit sha the verdict note shows (#3038).
_REVIEW_CONFIG_SHORT_SHA = 7


class ReviewConfigStatus(BaseModel):
    """Where one review pass read its repository configuration from (#3038).

    Project rubrics, reviewer policy, sensitive-file manifests, reviewer
    specs and fallback, quality gates and Ruff lint settings (#3069) are
    read from the default branch, never
    the reviewed branch's working tree. ``ref``/``commit`` name what was read
    (both ``None`` when neither ``origin/<default>`` nor ``<default>``
    resolved, so every file was treated as absent). ``present`` lists the
    configuration paths that exist at that commit and ``modified`` the paths
    the reviewed branch changed relative to it. Recorded for audit; it never
    gates a verdict.
    """

    default_branch: str
    ref: str | None = None
    commit: str | None = None
    present: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)

    @property
    def resolved(self) -> bool:
        """Whether a default-branch commit was resolved to read from."""
        return self.commit is not None

    @property
    def short_commit(self) -> str:
        """The leading characters of ``commit`` (empty when unresolved)."""
        return (self.commit or "")[:_REVIEW_CONFIG_SHORT_SHA]


class ReviewerRunFailure(BaseModel):
    """A reviewer that failed to produce a document at all.

    ``reason`` is an open string (not a closed Literal) — failure modes are
    executor-specific and evolve independently of this contract. It is
    deliberately not projected onto :class:`ReviewerRunRecord`.

    ``discarded_finding_count``/``discarded_finding_severities`` (#2029) are a
    best-effort tally of what the unusable payload was CLAIMING to report, for
    the residual case ``parse_reviewer_document``'s per-finding rescue cannot
    save: a document that failed structurally, so no ``RejectedFinding`` exists
    for its items. Additive and default-0/empty, purely recorded here — the
    same convention as ``ReviewVerdict.rejected_count`` — so every existing
    ``role=..., reason=...`` construction site (timeout, budget_exhausted,
    unparseable_response) is unaffected. Severities are read off the raw
    payload, so an unusable one is bucketed as ``"unknown"`` rather than
    dropped; see ``_document._best_effort_discarded_tally``.
    """

    role: str
    reason: str
    discarded_finding_count: int = 0
    discarded_finding_severities: dict[str, int] = Field(default_factory=dict)
    # #2864: free-text context for the failure, e.g. the sizes a prompt-size
    # rejection reported, and the ``shard i/n`` of a sharded round. Additive
    # and default-empty like the tally above.
    detail: str = ""
    # #4397: a read-only guard refusal whose write was verifiably restored.
    # In-process only: never serialized.
    restored: bool = Field(default=False, exclude=True)


class StrippedEscalation(BaseModel):
    """Record of an escalation dropped because its evidence quote was not in
    the diff — the finding itself survives, only its escalation is nulled.

    ``reviewer_role`` + ``finding_index`` together identify the source finding:
    ``finding_index`` (0-based within that reviewer's ``findings`` list) is only
    stable within one document, and :attr:`ReviewVerdict.stripped_escalations`
    aggregates across every reviewer's document.
    """

    reviewer_role: str
    finding_index: int
    target_reviewer: str
    reason: EscalationStripReason = _ESCALATION_STRIP_REASON


class DebtRecord(BaseModel):
    """One tracked debt item carried on a verdict (#1837).

    Produced by :mod:`cw.review_debt` from an accepted DEBT-severity finding,
    or from a MUST_FIX the fix loop's admission gate refused (a treadmill
    finding on code the latest fix cycle never touched). Either way the
    finding is recorded rather than acted on, so the loop can converge without
    the problem going unremembered.

    ``fingerprint`` is the ``(file, normalized_summary)`` pair
    :func:`cw.review_debt.fingerprint_v1` produces, stored alongside the
    ``fingerprint_version`` that generated it so a later normalizer revision
    can tell which records it can still compare against.

    ``rule_id`` and ``symbol`` are always blank today — :class:`Finding` has no
    source field for either — and exist so a future producer that does know
    them has a typed home instead of a schema change.
    """

    fingerprint: tuple[str, str]
    fingerprint_version: Literal["FINGERPRINT_V1"] = FINGERPRINT_VERSION
    rule_id: str = ""
    file: str
    symbol: str = ""
    evidence: str
    summary: str
    suggested_follow_up: str
    discovery_sha: str
    tracking_disposition: TrackingDisposition = "NEEDS_FILING"
    reviewer_role: str = ""


class ReviewVerdict(BaseModel):
    """Consolidated review outcome across all reviewers (#1108 artifact).

    ``blocking``/``must_fix``/``reviewed_sha`` are the exact 3 keys #1108
    requires; the rest is the executor-neutral superset.

    Legacy ``capability_mode``/``capability_reason`` preserve the filesystem
    mode the reviewers actually ran under (#1709) — ``"capable"`` or
    ``"degraded"``, with the classified reason on the degraded branch. Both stay
    ``None`` for new reviews, which no longer probe access before
    running the roles. Purely recorded: nothing in
    ``consolidate_verdict`` or the health derivation reads them.

    ``is_terminal_snapshot`` (#1763) means "this snapshot represents the
    terminal disposition of its review pass, not one superseded by a later
    fix-loop cycle over the same session". :func:`consolidate_verdict` never
    sets it False — a freshly consolidated verdict IS its pass's outcome.
    Only a caller persisting a known-non-final intermediate artifact (the
    codex fix loop's per-cycle ``cycleN-review-verdict.json`` snapshots) stamps
    it False, then re-stamps exactly one file True once the loop's true exit
    disposition is known. It exists so an operator reading a snapshot off disk
    can tell whether its ``rejected_must_fix`` is the one backing the reported
    ``Blocker.details`` (#1729).

    ``rejected_count``/``rejected_count_by_severity`` (#2000) are the
    all-severity tally of ``rejected`` — a SUPERSET of ``rejected_must_fix``,
    never a replacement for it. Below MUST_FIX, a mechanically-rejected
    finding used to leave no trace anywhere: #1714 gave the MUST_FIX case a
    signal and a force-block, but a SHOULD_FIX/DEBT/NIT/PRINCIPLE rejection
    was deleted silently, so a review that had thrown findings away rendered
    and reported byte-identically to one that genuinely found nothing. These
    two counters are what make that difference visible. Purely recorded here,
    same convention as ``unmatched_adjudication_count`` below: nothing in this
    module reads them back, and (round-1 operator resolution) they
    deliberately do NOT feed ``Health.recommendation`` — counting and
    rendering satisfy "impossible to ship silently" without folding a matcher
    miss into a gate that today means "coverage degraded".

    ``downgraded_disposition_count`` (#2000) is the sibling counter for the
    OTHER deletion path, written solely by
    :func:`cw.review_adjudication.verify_fixed_dispositions`: the number of
    ``"fixed"`` dispositions that call downgraded to ``"dropped"`` because the
    fix-cycle diff never touched the cited location. Distinct from
    ``rejected_count`` on purpose — a downgrade is a disposition change on an
    already-ACCEPTED finding, not a validation-time rejection that never
    entered ``accepted``. Computed fresh from each call's own downgrades, so
    it describes that pass rather than accumulating across passes.

    ``run_failures_with_should_fix_discards`` (#2029) is the residual half of
    the same "a finding nobody read is not a clean review" rule
    ``rejected_must_fix`` enforces per-finding. When a reviewer's document
    fails STRUCTURALLY — no per-finding rescue is possible, so no
    :class:`RejectedFinding` exists to select from — the run failure's own
    :attr:`ReviewerRunFailure.discarded_finding_severities` tally is consulted
    instead, and the failure lands here if it was claiming at least one
    MUST_FIX **or SHOULD_FIX** finding. The threshold is deliberately one step
    stricter than the per-finding gate's MUST_FIX-only rule: there, the
    finding's own text survives in ``rejected`` for an operator to read, so a
    SHOULD_FIX can safely be informational; here the text is gone entirely and
    only a count remains, and a lost SHOULD_FIX with nothing left to inspect is
    not something a pass should proceed past. NIT/DEBT/PRINCIPLE-only discards
    stay non-gating, consistent with #2000's "below MUST_FIX is informational".

    ``refused_dispositions`` (#2210 round 2) is the cross-round ledger's own
    "a finding nobody read is not a clean review" channel: one record per
    disposition entry the reader refused to apply because it could not say who
    settled the finding, when, against what code, and why. Purely recorded
    here — the refusal's *effect* is that the finding keeps blocking, which
    the findings sections already show; this list is what makes the attempt
    visible rather than silent.

    ``stale_dispositions`` (#2232) is the same channel for the other way a
    record stops applying: the code at the finding's location changed between
    the sha the record was settled against and the sha this pass reviewed, so
    the suppression was NOT applied and the finding kept blocking. Recorded,
    never a gate, for the identical reason ``refused_dispositions`` is — and
    the ledger entry itself is left intact, because ADR-0016 rejects silent
    expiry: an operator re-settles it against the current code, or does not.

    ``unmatched_adjudication_count`` (#1805) is written solely by
    :func:`cw.review_adjudication.apply_adjudication`: the number of
    adjudication entries that matched no accepted finding (stale anchor,
    ambiguous same-location collision, shadowed duplicate). Like
    ``capability_mode``, it is purely recorded here — nothing in this module
    reads it back; the approval gate surfaces it so a silently-degraded
    adjudication is visible rather than invisible.

    ``unmatched_voided_count`` (#2319) is written solely by ``cw review
    check-voided``: the number of distinct ``new_voided_entries`` of one
    invocation that matched no accepted finding. Prior voids carried in
    ``comment_bodies`` are never counted — a prior void that matches nothing
    is normal, its code having been fixed or rewritten. The count is
    recomputed on each call rather than carried from the input verdict, and
    like ``unmatched_adjudication_count`` it is purely recorded here.
    """

    schema_version: Literal[1] = _REVIEW_VERDICT_SCHEMA_VERSION
    blocking: bool
    must_fix: list[Finding]
    reviewed_sha: str
    engine_review: EngineRoundRecord | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    accepted: list[AcceptedFinding] = Field(default_factory=list)
    rejected: list[RejectedFinding] = Field(default_factory=list)
    agents_run: list[ReviewerRunRecord] = Field(default_factory=list)
    review: Review
    stripped_escalations: list[StrippedEscalation] = Field(default_factory=list)
    # #1714: the subset of ``rejected`` whose raw payload claimed MUST_FIX
    # severity. Deliberately independent of ``blocking``/``must_fix``, which
    # are computed from ACCEPTED findings only -- see
    # :func:`_select_rejected_must_fix` for why this is a second signal rather
    # than a widening of the first.
    rejected_must_fix: list[RejectedFinding] = Field(default_factory=list)
    # #2029: the subset of this pass's ``ReviewerRunFailure`` list whose
    # payload was claiming at least one MUST_FIX or SHOULD_FIX finding when it
    # failed structurally -- see the class docstring for the threshold.
    run_failures_with_should_fix_discards: list[ReviewerRunFailure] = Field(
        default_factory=list
    )
    # #2000: the all-severity tally of ``rejected`` -- see the class docstring.
    # Additive and default-0/empty (the `unmatched_adjudication_count`
    # precedent), stamped once in `consolidate_verdict` alongside
    # `rejected_must_fix` from the same `all_rejected` list.
    rejected_count: int = 0
    rejected_count_by_severity: dict[str, int] = Field(default_factory=dict)
    # #2000: verify-fixes disposition downgrades, stamped exclusively by
    # `cw.review_adjudication.verify_fixed_dispositions` -- a different
    # deletion path from the two fields above, so a different counter.
    downgraded_disposition_count: int = 0
    capability_mode: CapabilityMode | None = None
    capability_reason: str | None = None
    # #1773: one record per selected reviewer role describing where its agent
    # specification resolved from. Default-empty (not Optional) like
    # ``agents_run``: "no records" is the honest shape for a verdict built by a
    # path that never resolved specs, and the renderer treats it as "say
    # nothing" rather than "everything was fine".
    agent_spec_status: list[AgentSpecStatus] = Field(default_factory=list)
    # #3038: where the pass read its repository review configuration from, and
    # which of those files the branch edited. ``None`` means "this path never
    # resolved configuration"; additive and never gating.
    review_config: ReviewConfigStatus | None = None
    # #1763: see the class docstring — True unless a fix-loop caller explicitly
    # marks this persisted snapshot as a superseded intermediate cycle.
    is_terminal_snapshot: bool = True
    # #1805: adjudication entries that matched no accepted finding. Additive
    # and default-0 (the `rejected_must_fix`/`stripped_escalations` precedent):
    # `consolidate_verdict` never touches it, only `apply_adjudication` does.
    unmatched_adjudication_count: int = 0
    # #2319: distinct `new_voided_entries` that matched no accepted finding.
    # Additive and default-0 (the `unmatched_adjudication_count` precedent):
    # written solely by `cw review check-voided` via `model_copy`, never by
    # `apply_voided_suppression`, which the codex backend also calls.
    unmatched_voided_count: int = 0
    # #1837: the head this pass's diff was taken FROM, set only on a fix-loop
    # re-review (cycle N reviews `previous_reviewed_sha..reviewed_sha`, not
    # the whole PR). `None` means the pass reviewed the full branch diff.
    # Purely recorded, same convention as `capability_mode` above.
    previous_reviewed_sha: str | None = None
    # #1837: findings recorded rather than acted on — accepted DEBT-severity
    # findings plus MUST_FIX findings the fix loop's admission gate refused.
    # Deduplicated by fingerprint before it is stamped, so the renderer needs
    # no already-seen bookkeeping of its own.
    debt: list[DebtRecord] = Field(default_factory=list)
    # #2210 round 2: disposition-ledger records the reader refused to apply
    # for want of provenance, stamped exclusively by
    # `cw.review_finding_dispositions.suppress_adjudicated_findings`. Additive
    # and default-empty (the `rejected_must_fix`/`debt` precedent), and like
    # `rejected_count` it is a REPORTING channel, not a gate: a refusal makes
    # a finding keep blocking, which is already the visible consequence — this
    # field is what stops the attempt itself from being invisible.
    refused_dispositions: list[RefusedDisposition] = Field(default_factory=list)
    # #2232: disposition-ledger records the reader DID key onto a finding but
    # declined to apply, because the file changed between the record's
    # `reviewed_sha` and this pass's. Stamped exclusively by
    # `cw.review_finding_dispositions.suppress_adjudicated_findings`, on the
    # same additive/default-empty/reporting-only terms as
    # `refused_dispositions` above. Surfacing, not expiry: the entry stays in
    # the durable ledger, so re-settling is an operator's decision to make.
    stale_dispositions: list[StaleDisposition] = Field(default_factory=list)
    # #2864: one record per shard of a sharded round; empty means unsharded.
    shards: list[ShardRecord] = Field(default_factory=list)


class ReviewVerdictEnvelope(BaseModel):
    """A :class:`ReviewVerdict` wrapped with its owning ticket (#2223/#1108).

    The JSON-native counterpart to ``REVIEW_VERDICT_OWNER_STAMP_FORMAT``'s
    prose stamp on the rendered ``.claude/review-verdict.md`` (#2279/#2205):
    JSON has no comment syntax, so provenance rides as a sibling field on this
    wrapper instead of a leading comment line. No separate ``reviewed_sha``
    field is needed — it is already required on :attr:`verdict` itself.
    """

    ticket_id: str
    verdict: ReviewVerdict


# Worktree-relative home of a rendered :class:`ReviewVerdictEnvelope`, written
# by ``cw.codex_background`` and read by ``cw dev-queue approve
# --override-must-fix`` (#2205). Defined beside the envelope rather than in
# codex_background so cw.dev_queue can import it without a cycle.
REVIEW_VERDICT_JSON_RELATIVE_PATH = Path(".claude") / "review-verdict.json"


class CapturedDiff(BaseModel):
    """A captured diff: full text plus per-file line-level detail.

    ``text`` is the full unified diff (context, removed, and added lines) used
    for verbatim escalation-quote matching. ``files`` maps each changed file
    path to the list of changed (added) line numbers used for line-reference
    validation. ``file_diffs`` maps each file to its raw per-file hunk text
    (``+``/``-``/context lines intact), used for prompt inlining AND as the
    file-level evidence-validation fallback (``_evidence_in_claimed_lines``)
    for findings with no line anchor. ``file_line_text`` maps each file to a
    ``{line_number: content}`` map for exactly the added lines (same line-number
    domain as ``files[file]``) — the substrate for true line-position evidence
    validation of finding evidence.

    ``file_window_text`` (#1738) is a second ``{line_number: content}`` map per
    file, alongside ``file_line_text`` rather than replacing it: it ALSO
    includes unchanged context-line content at its real new-file line number
    (only a removed line, which has no new-file position, is excluded). It
    exists solely as the widened substrate for ``_evidence_in_claimed_lines``'s
    windowed branch (via ``_resolve_hunk_window``/``_nearest_hunk_line``) — it
    must never feed ``_line_reference_valid``/``_nearest_added_line`` (the
    anchor-*validity* gate) or ``files``, both of which stay added-line-only
    on purpose.
    """

    text: str
    files: dict[str, list[int]] = Field(default_factory=dict)
    file_diffs: dict[str, str] = Field(default_factory=dict)
    file_line_text: dict[str, dict[int, str]] = Field(default_factory=dict)
    file_window_text: dict[str, dict[int, str]] = Field(default_factory=dict)
