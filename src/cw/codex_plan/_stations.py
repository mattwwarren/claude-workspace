"""The two plan review stations and sign-off marker stamping (#3060 R1).

After the PLAN turn and gate set B, cw runs the Plan Reviewer and then the
Plan Soundness Reviewer as per-role, read-only ``codex exec`` turns through the
review roster's own machinery (:func:`cw.codex_review.run_codex_roles`, called
with no wall-clock budget, so no timeout, ADR-0014). Each station's
instructions are the repo's agent spec for its role, resolved repo-first and
then from the operator's global agents directory, exactly as review roles are.

A station verdict is **clean** when it is exactly one document with
``status == "ok"``, no ``MUST_FIX`` finding and no rejected item; ``degraded``
is not clean, with one exception: the Plan Soundness station may degrade on a
confirmed-missing optional repository document (#4250,
:mod:`cw.codex_plan._soundness_waiver`), and that waiver is recorded as a
friction token. cw stamps each sign-off marker only from its station's clean
verdict; the model is never asked to stamp one. On a completing exit the
stations are binding (a non-clean verdict blocks, and the soundness station
does not run after a blocking Plan Reviewer); on a park exit they are
advisory, and their findings ride in the park comment.

From #4254 the Plan Reviewer is ledgered: the caller passes the ledger's
context (inserted before the output instructions) and a reviewer gate, which
records the review and returns the ledger's verdict in place of the severity
block. A structural block still wins over a ledger verdict, a ledger
``codex_error`` wins over both, and any gate block stops the loop.
"""

from __future__ import annotations

import dataclasses
import functools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
    PLAN_UNSOUND_BLOCKER_REASON,
)
from cw.codex_plan._plan_assess import assess_document
from cw.codex_plan._plan_record import (
    persist_plan_reviewer_document,
    spec_record,
    station_friction,
)
from cw.codex_plan._plan_rules import render_rule_list
from cw.codex_plan._plan_schema import (
    PLAN_REVIEWER_OUTPUT_SCHEMA,
    PlanStationDocument,
    parse_plan_reviewer_output,
)
from cw.codex_plan._soundness_schema import (
    PLAN_SOUNDNESS_OUTPUT_SCHEMA,
    parse_plan_soundness_output,
)
from cw.codex_plan._soundness_waiver import waivable_documents
from cw.codex_review import (
    CODEX_ERROR,
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
    PLAN_REVIEWER_ROLE,
    PLAN_SOUNDNESS_REVIEWER_ROLE,
    PLAN_STATION_AGENT_FILES,
    _load_agent_spec_fallback_gate,
    _resolve_agent_spec,
    run_codex_roles,
)
from cw.codex_runner import relabeled
from cw.dev_queue.lifecycle import (
    _PLAN_SOUNDNESS_MARKER,
    _PLAN_SOUNDNESS_MARKER_VERSION,
    _PLAN_SPEC_MARKER,
    _PLAN_SPEC_MARKER_VERSION,
)
from cw.models.usage import UsageStage
from cw.plan_ledger import FindingStatusReport
from cw.read_only_guard import READ_ONLY_ROLE_WROTE

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date
    from pathlib import Path

    from cw.codex_plan._plan_assess import PlanFindingAssessment
    from cw.codex_plan._plan_record import SpecRecord
    from cw.codex_runner import CodexRunner
    from cw.read_only_guard import TurnOwner
    from cw.review_findings import (
        Finding,
        RejectedFinding,
        ReviewerFindingsDocument,
        ReviewerRunFailure,
    )

# The role names and their agent specs have one source in the shared mapping
# module. Station order is declared here (#3484): soundness runs only after a
# clean Plan Reviewer.
PLAN_REVIEWER: Final = PLAN_REVIEWER_ROLE
PLAN_SOUNDNESS_REVIEWER: Final = PLAN_SOUNDNESS_REVIEWER_ROLE
PLAN_STATIONS: Final[tuple[str, ...]] = (PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER)

#: The blocked reason a non-clean station verdict parks with.
STATION_BLOCK_REASONS: Final[dict[str, str]] = {
    PLAN_REVIEWER: PLAN_UNREVIEWABLE_BLOCKER_REASON,
    PLAN_SOUNDNESS_REVIEWER: PLAN_UNSOUND_BLOCKER_REASON,
}

#: The retry-eligible station failures: a provider capacity blip, and the codex
#: account's usage limit (#4171). Each blocks under its own reason.
_RETRYABLE_FAILURES: Final = frozenset({CODEX_MODEL_CAPACITY, CODEX_USAGE_LIMIT})

_MUST_FIX: Final = "MUST_FIX"

#: The fixed output instruction every station prompt ends with; the Plan
#: Reviewer's prompt extends it (:data:`PLAN_REVIEWER_OUTPUT_INSTRUCTIONS`).
STATION_OUTPUT_INSTRUCTIONS: Final = (
    "## Output\n\n"
    "You review the plan above; you do not edit it and you write no files. "
    "Return one JSON document matching the output schema: reviewer_role (your "
    "role name), status (ok, degraded or failed), detail (what you checked; "
    "required when there are no findings, and the reason when degraded or "
    "failed) and findings. Each finding has severity (MUST_FIX, SHOULD_FIX, "
    "DEBT, NIT or PRINCIPLE), file (the plan path .cw/plan.md, or the source "
    "path the finding is about), line_start and line_end (null when not "
    "anchored to a line), summary, consequence, suggested_fix, evidence and "
    "confidence (HIGH, MEDIUM or LOW). Use MUST_FIX only for a finding that "
    "must block the plan. Report an uncodified risk as SHOULD_FIX with a "
    "[RISK] prefix on its summary.\n"
)

#: The ledger part of the Plan Reviewer's output instruction (#4254).
PLAN_LEDGER_OUTPUT_INSTRUCTIONS: Final = (
    "Also return statuses: a list of {id, status, cause}, with exactly one "
    'entry for every id listed under "Open findings", and [] when none is '
    "listed. status is open or resolved, with cause null. For an id listed "
    'under "Resolved findings" that a change has broken again, add an entry '
    "with status reopened and a cause naming that change; add no other entry "
    "for a resolved id. Mark a decision resolved only when the plan applies a "
    'choice recorded under "Operator Resolutions" or no longer needs one. Do '
    "not report a listed open id again as a finding. Each finding also has "
    "cause: null when its text is "
    'in a section listed under "Changed Sections" or there is no such list; '
    "otherwise say how a change broke that unchanged text, or null when no "
    "change did. cause never changes severity: report severity as you judge "
    "it.\n"
)

#: The Plan Reviewer's output instruction: the shared one, its own finding
#: fields, then the closed rule list (#4246).
PLAN_REVIEWER_OUTPUT_INSTRUCTIONS: Final = (
    f"{STATION_OUTPUT_INSTRUCTIONS}\n"
    'Each finding also has check ("1" to "5"), category (Citation, Format-Only '
    "or Other), rule_id (one id from the closed list below, or null), "
    "rule_evidence and kind (gap, or decision when resolving it needs a choice "
    "the developer has not made). A MUST_FIX names the rule it applies, from "
    "the same check it declares. For a rule about content present in the plan, "
    "rule_evidence quotes the plan verbatim; for a missing section or entry, "
    "it states what is absent.\n\n"
    f"{render_rule_list()}"
    "\n\n" + PLAN_LEDGER_OUTPUT_INSTRUCTIONS
)

#: The Plan Soundness station's output instruction: the shared one, then its
#: typed verdict and degraded causes (#4250). The causes are typed by cw, so
#: the prompt never asks the model to decide that a reason passes.
PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS: Final = (
    f"{STATION_OUTPUT_INSTRUCTIONS}\n"
    "Also return verdict (MUST_FIX if any MUST_FIX finding, else RISK if any "
    "[RISK] finding, else NO_ISSUES) and degraded_causes: [] unless status is "
    "degraded, then one entry for every reason. Use kind missing_document, with "
    "document set to the repository-relative path, only when that file does not "
    "exist. A file that exists but cannot be read or lacks a section, and every "
    "other reason, is kind other.\n"
)


@dataclass(frozen=True)
class StationBlock:
    """Why a binding station refused the plan.

    ``restates_findings`` marks *details* that only restate finding lines the
    station's findings already carry (the MUST_FIX block), so an advisory run
    does not list them twice (#3527). Only a MUST_FIX block carries the
    station's *role* and its verbatim *must_fix* lines (#3464): the revision
    cycle and the blocking-findings comment act on nothing else.

    A ledger verdict (#4254) also carries *asked_ids*, the ledger ids the
    revision is asked to fix, and *decision_section*, the open decisions
    (never in *must_fix*, so the reviser is never asked to fix one).
    """

    reason: str
    details: str
    retry_eligible: bool
    restates_findings: bool = False
    role: str | None = None
    must_fix: tuple[str, ...] = ()
    asked_ids: tuple[str, ...] = ()
    decision_section: str = ""


@dataclass(frozen=True)
class StationsOutcome:
    """The stations' result: a block, or clean, plus every finding line seen.

    *assessments* (the Plan Reviewer's finding classifications) and
    *spec_records* (one per station launched) are record-only (#4246): they
    reach ``friction_highlights`` through :meth:`friction` and never change
    the block or the finding lines.

    *reviewer_findings* are the Plan Reviewer's typed findings (never the
    Soundness station's), and *plan_reviewed* is True only when the Plan
    Reviewer returned exactly one document of its own role with status
    ``ok`` and no rejected item. Both feed the findings ledger (#4245).
    """

    block: StationBlock | None
    findings: tuple[str, ...] = field(default=())
    assessments: tuple[PlanFindingAssessment, ...] = ()
    spec_records: tuple[SpecRecord, ...] = ()
    reviewer_findings: tuple[Finding, ...] = ()
    plan_reviewed: bool = False
    #: The optional documents a Soundness station waived (#4250); a gate
    #: outcome, carried into ``friction_highlights`` by :meth:`friction`.
    waived_documents: tuple[str, ...] = ()
    #: The Plan Reviewer's ledger statuses and, one per reviewer finding,
    #: its cause (#4254).
    statuses: tuple[FindingStatusReport, ...] = ()
    causes: tuple[str | None, ...] = ()

    @property
    def clean(self) -> bool:
        """True when every station that ran was clean."""
        return self.block is None

    def friction(self) -> list[str]:
        """The friction tokens: spec hashes, downgrades, then waivers."""
        return station_friction(
            self.spec_records, self.assessments, self.waived_documents
        )

    def carrying(self, prior: StationsOutcome) -> StationsOutcome:
        """This outcome with *prior*'s records first; everything else its own."""
        return dataclasses.replace(
            self,
            assessments=(*prior.assessments, *self.assessments),
            spec_records=(*prior.spec_records, *self.spec_records),
            waived_documents=(*prior.waived_documents, *self.waived_documents),
        )


if TYPE_CHECKING:
    #: The Plan Reviewer's ledger hook (#4254): records the reviewer-only
    #: outcome and returns the ledger's verdict, or ``None``.
    ReviewerGate = Callable[[StationsOutcome], StationBlock | None]


def build_station_prompt(
    role: str, spec: str, plan_text: str, *, context: str = ""
) -> str:
    """The station's prompt: its agent spec, the plan, then the output rules.

    *context* (the findings ledger, #4254) goes between the plan and the
    output rules, for the Plan Reviewer only.
    """
    spec_section = spec.strip() or "(no agent specification was found)"
    is_reviewer = role == PLAN_REVIEWER
    instructions = (
        PLAN_REVIEWER_OUTPUT_INSTRUCTIONS
        if is_reviewer
        else PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS
    )
    ledger = f"{context.rstrip()}\n\n" if is_reviewer and context.strip() else ""
    return (
        f"You are the {role}, reviewing an implementation plan before any code "
        "is written. This is one turn. Do not write; cw verifies and refuses any "
        "change.\n\n"
        f"## Agent Specification\n\n{spec_section}\n\n"
        f"## Plan Under Review\n\n{plan_text.rstrip()}\n\n"
        f"{ledger}{instructions}"
    )


def _format_finding(role: str, finding: Finding) -> str:
    return (
        f"- {role} [{finding.severity}] {finding.summary} — "
        f"{finding.consequence} (fix: {finding.suggested_fix})"
    )


def _failure_block(failure: ReviewerRunFailure) -> StationBlock:
    if failure.reason == READ_ONLY_ROLE_WROTE:
        # The guard's own details (role, HEAD change, paths), never retryable,
        # and returned by the station loop even on an advisory run (#4249).
        return StationBlock(READ_ONLY_ROLE_WROTE, failure.detail, retry_eligible=False)
    detail = f" ({failure.detail})" if failure.detail else ""
    details = f"{failure.role} station failed: {failure.reason}{detail}"
    if failure.reason in _RETRYABLE_FAILURES:
        return StationBlock(failure.reason, details, retry_eligible=True)
    return StationBlock(CODEX_ERROR, details, retry_eligible=False)


@dataclass(frozen=True)
class _ReviewerRecord:
    """What the Plan Reviewer's one document gives the findings ledger."""

    findings: tuple[Finding, ...] = ()
    reviewed: bool = False
    statuses: tuple[FindingStatusReport, ...] = ()
    causes: tuple[str | None, ...] = ()


def _ledger_values(
    document: ReviewerFindingsDocument,
) -> tuple[tuple[FindingStatusReport, ...], tuple[str | None, ...]]:
    """The document's statuses and per-finding causes (#4254)."""
    if not isinstance(document, PlanStationDocument):
        return (), ()
    statuses = tuple(
        FindingStatusReport(entry.id, entry.status, entry.cause)
        for entry in document.statuses
    )
    causes = tuple(
        finding.cause if isinstance(finding.cause, str) else None
        for finding in document.plan_findings
    )
    return statuses, causes


def _reviewer_record(
    documents: list[ReviewerFindingsDocument],
    failures: list[ReviewerRunFailure],
    rejected: list[RejectedFinding],
) -> _ReviewerRecord:
    """The Plan Reviewer's typed findings and whether it reviewed the plan.

    Empty on a failure, a document count other than one, or a document of
    another role; otherwise its findings, statuses and causes, reviewed only
    when its status is ``ok`` and no item was rejected.
    """
    if failures or len(documents) != 1:
        return _ReviewerRecord()
    document = documents[0]
    if document.reviewer_role != PLAN_REVIEWER:
        return _ReviewerRecord()
    statuses, causes = _ledger_values(document)
    return _ReviewerRecord(
        tuple(document.findings),
        document.status == "ok" and not rejected,
        statuses,
        causes,
    )


def _classify(
    role: str,
    documents: list[ReviewerFindingsDocument],
    failures: list[ReviewerRunFailure],
    rejected: list[RejectedFinding],
    *,
    waived: bool,
    severity_gate: bool = True,
) -> tuple[StationBlock | None, list[str]]:
    """One station's verdict: a block (or ``None`` when clean) and its findings.

    *waived* (#4250) lets a ``degraded`` document pass: it was already checked
    by :func:`~cw.codex_plan._soundness_waiver.waivable_documents`, which
    admits only a document with no findings and no rejected item.
    *severity_gate* False (a ledgered Plan Reviewer, #4254) skips only the
    MUST_FIX block: the ledger's verdict replaces it.
    """
    if failures or len(documents) != 1:
        if failures:
            block = _failure_block(failures[0])
        else:
            details = f"{role} station returned {len(documents)} documents"
            block = StationBlock(CODEX_ERROR, details, retry_eligible=False)
        return block, []
    document = documents[0]
    reason = STATION_BLOCK_REASONS[role]
    if document.reviewer_role != role:
        details = f"{role} station returned reviewer_role {document.reviewer_role!r}"
        return StationBlock(reason, details, retry_eligible=False), []
    lines = [_format_finding(role, finding) for finding in document.findings]
    if document.status != "ok" and not waived:
        details = f"{role} returned status {document.status}: {document.detail}"
        return StationBlock(reason, details, retry_eligible=False), lines
    if rejected:
        details = f"{role} returned {len(rejected)} finding(s) that failed validation"
        return StationBlock(reason, details, retry_eligible=False), lines
    blocking = [
        _format_finding(role, finding)
        for finding in document.findings
        if finding.severity == _MUST_FIX
    ]
    if blocking and severity_gate:
        details = f"{role} MUST_FIX findings:\n" + "\n".join(blocking)
        block = StationBlock(
            reason,
            details,
            retry_eligible=False,
            restates_findings=True,
            role=role,
            must_fix=tuple(blocking),
        )
        return block, lines
    return None, lines


@dataclass
class _Tally:
    """What the station loop has accumulated so far."""

    findings: list[str] = field(default_factory=list)
    assessments: list[PlanFindingAssessment] = field(default_factory=list)
    records: list[SpecRecord] = field(default_factory=list)
    reviewer: _ReviewerRecord = field(default_factory=_ReviewerRecord)
    waived_documents: list[str] = field(default_factory=list)

    def outcome(self, block: StationBlock | None) -> StationsOutcome:
        return StationsOutcome(
            block,
            tuple(self.findings),
            tuple(self.assessments),
            tuple(self.records),
            reviewer_findings=self.reviewer.findings,
            plan_reviewed=self.reviewer.reviewed,
            waived_documents=tuple(self.waived_documents),
            statuses=self.reviewer.statuses,
            causes=self.reviewer.causes,
        )


def _gated(
    tally: _Tally, block: StationBlock | None, gate: ReviewerGate
) -> tuple[StationBlock | None, bool]:
    """The reviewer's block after the ledger gate, and whether the loop stops.

    The gate sees the reviewer-only outcome. Its block applies when there is
    no structural block or it is a ``codex_error``; any gate block stops the
    loop, so an advisory run never loses an untrusted-ledger block.
    """
    verdict = gate(tally.outcome(block))
    if verdict is None:
        return block, False
    if block is None or verdict.reason == CODEX_ERROR:
        return verdict, True
    return block, True


def _run_station(
    role: str,
    *,
    runner: CodexRunner,
    worktree: Path,
    plan_text: str,
    model: str | None,
    reasoning_effort: str | None,
    session_id: str,
    owner: TurnOwner,
    fallback: bool,
    context: str,
    tally: _Tally,
) -> tuple[
    list[ReviewerFindingsDocument], list[ReviewerRunFailure], list[RejectedFinding]
]:
    """Launch one station; record its spec and assessments on *tally*."""
    resolution = _resolve_agent_spec(
        worktree,
        role,
        global_fallback_enabled=fallback,
        agent_files=PLAN_STATION_AGENT_FILES,
    )
    # Recorded before the launch, so a station that fails still has one.
    record = spec_record(role, resolution.text, resolution.status.source)
    tally.records.append(record)
    is_reviewer = role == PLAN_REVIEWER
    documents, failures, _metrics, rejected = run_codex_roles(
        runner=relabeled(runner, UsageStage.PLAN_STATION),
        worktree=worktree,
        roles=[role],
        prompts_by_role={
            role: build_station_prompt(
                role, resolution.text, plan_text, context=context
            )
        },
        model=model,
        reasoning_effort=reasoning_effort,
        wall_clock_budget_seconds=None,
        session_id=session_id,
        # Each station's own schema and parser: the Plan Reviewer's (#4246)
        # and the Soundness station's typed verdict (#4250). One role per
        # call, so neither reaches the other station. Only the Plan
        # Reviewer persists (its classification sidecar).
        output_schema=(
            PLAN_REVIEWER_OUTPUT_SCHEMA if is_reviewer else PLAN_SOUNDNESS_OUTPUT_SCHEMA
        ),
        parser=(
            parse_plan_reviewer_output if is_reviewer else parse_plan_soundness_output
        ),
        persist=(
            functools.partial(
                persist_plan_reviewer_document, plan_text=plan_text, spec=record
            )
            if is_reviewer
            else None
        ),
        owner=owner,
    )
    for document in documents:
        tally.assessments.extend(assess_document(document, plan_text))
    return documents, failures, rejected


def run_plan_stations(
    *,
    runner: CodexRunner,
    worktree: Path,
    plan_text: str,
    model: str | None,
    reasoning_effort: str | None,
    session_id: str,
    binding: bool,
    owner: TurnOwner,
    reviewer_context: str = "",
    reviewer_gate: ReviewerGate | None = None,
) -> StationsOutcome:
    """Run both stations over *plan_text*; never mark a plan reviewed otherwise.

    *binding* (a completing exit): the first non-clean station returns its
    block and later stations do not run. Advisory (a park exit): every station
    runs and only its findings are kept; the outcome blocks only on a station
    the read-only guard refused (*owner*, #4249), which stops the loop on
    either kind of run. *reviewer_context* and *reviewer_gate* ledger the
    Plan Reviewer (#4254); a gate block stops the loop on either kind of run.
    """
    fallback = _load_agent_spec_fallback_gate(worktree)
    tally = _Tally()
    for role in PLAN_STATIONS:
        is_reviewer = role == PLAN_REVIEWER
        documents, failures, rejected = _run_station(
            role,
            runner=runner,
            worktree=worktree,
            plan_text=plan_text,
            model=model,
            reasoning_effort=reasoning_effort,
            session_id=session_id,
            owner=owner,
            fallback=fallback,
            context=reviewer_context,
            tally=tally,
        )
        if is_reviewer:
            tally.reviewer = _reviewer_record(documents, failures, rejected)
        waived = (
            ()
            if is_reviewer
            else waivable_documents(worktree, documents, failures, rejected)
        )
        tally.waived_documents.extend(waived)
        gate = reviewer_gate if is_reviewer else None
        block, lines = _classify(
            role,
            documents,
            failures,
            rejected,
            waived=bool(waived),
            severity_gate=gate is None,
        )
        tally.findings.extend(lines)
        stop = False
        if gate is not None:
            block, stop = _gated(tally, block, gate)
        if block is not None and (
            stop or binding or block.reason == READ_ONLY_ROLE_WROTE
        ):
            return tally.outcome(block)
        if block is not None and not binding and not block.restates_findings:
            tally.findings.append(f"- {block.details}")
    return tally.outcome(None)


def stamp_markers(plan_text: str, *, today: date) -> str:
    """Prepend both sign-off markers, each on its own line, to *plan_text*."""
    stamp = today.isoformat()
    return (
        f"{_PLAN_SPEC_MARKER}: {stamp} {_PLAN_SPEC_MARKER_VERSION} -->\n"
        f"{_PLAN_SOUNDNESS_MARKER}: {stamp} "
        f"{_PLAN_SOUNDNESS_MARKER_VERSION} -->\n\n"
        f"{plan_text.lstrip()}"
    )
