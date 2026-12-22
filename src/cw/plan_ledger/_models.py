"""Models, caps, transitions and failure vocabulary for the plan findings ledger.

Pure: no cw I/O. A :class:`PlanLedger` is immutable; :meth:`PlanLedger.transition`
and :meth:`PlanLedger.dispute` return an updated copy and persist nothing
(``cw.plan_ledger._record.commit_ledger`` does that). A ledger's optional
:class:`DecisionPark` (#4256) is additive: the schema version stays 2.

Every error message carries ids and counts only, never finding text.
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from cw.exceptions import CwError
from cw.plan_ledger._sections import PlanSection
from cw.review_findings import Finding, Severity

PLAN_LEDGER_SCHEMA_VERSION: Final = 2
MAX_LEDGER_FINDINGS = 500
MAX_EVIDENCE_BYTES = 32 * 1024
MAX_LEDGER_BYTES = 4 * 1024 * 1024

#: The effective severity that makes a finding an implementation obligation
#: and a carried one: the single definition ``_record`` and ``_obligations`` read.
OBLIGATION_SEVERITY: Final[Severity] = "SHOULD_FIX"

_LINEAGE_PATTERN: Final = r"^[0-9a-f]{32}$"


class FindingKind(StrEnum):
    """What resolving a finding needs: a fix (gap) or a choice (decision)."""

    GAP = "gap"
    DECISION = "decision"


class FindingStatus(StrEnum):
    """A ledgered finding's status (R10)."""

    OPEN = "open"
    RESOLVED = "resolved"
    REOPENED = "reopened"


#: The only status moves :meth:`PlanLedger.transition` accepts, as (from, to).
ALLOWED_TRANSITIONS: Final[frozenset[tuple[FindingStatus, FindingStatus]]] = frozenset(
    {
        (FindingStatus.OPEN, FindingStatus.RESOLVED),
        (FindingStatus.OPEN, FindingStatus.OPEN),
        (FindingStatus.RESOLVED, FindingStatus.REOPENED),
        (FindingStatus.REOPENED, FindingStatus.RESOLVED),
        (FindingStatus.REOPENED, FindingStatus.OPEN),
    }
)

LedgerUntrustedReason = Literal["missing", "mismatch", "invalid", "too_new"]
LedgerTransitionReason = Literal["duplicate", "missing", "unknown", "stale"]


class LedgerError(CwError):
    """Base for every plan-ledger failure."""


class LedgerRefusedError(LedgerError):
    """A write refused before anything is stored (a cap or an unsafe path)."""


class LedgerUntrustedError(LedgerError):
    """A stored ledger failed a read check; ``reason`` names which one."""

    reason: LedgerUntrustedReason

    def __init__(self, message: str, *, reason: LedgerUntrustedReason) -> None:
        super().__init__(message)
        self.reason = reason


class LedgerTransitionError(LedgerError):
    """A transition, dispute or compare-and-set refused; ``reason`` says why."""

    reason: LedgerTransitionReason

    def __init__(self, message: str, *, reason: LedgerTransitionReason) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ReviewedFinding:
    """One station finding plus the values P2 may supply (R8).

    ``effective_severity`` ``None`` means the finding's own severity.
    """

    finding: Finding
    kind: FindingKind = FindingKind.GAP
    effective_severity: Severity | None = None
    rule_id: str | None = None
    rule_list_version: int | None = None
    cause: str | None = None
    mechanical: bool = False


class LedgerFinding(BaseModel):
    """One ledgered finding: its source, its section and its status."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    source_key: str
    station: str
    draft_fingerprint: str
    raised_round: int
    kind: FindingKind = FindingKind.GAP
    original_severity: Severity
    effective_severity: Severity
    rule_id: str | None = None
    rule_list_version: int | None = None
    file: str
    line_start: int | None = None
    line_end: int | None = None
    summary: str
    consequence: str
    suggested_fix: str
    evidence: str
    section_heading: str | None = None
    section_hash: str
    status: FindingStatus = FindingStatus.OPEN
    dispute_count: int = Field(default=0, ge=0)
    reopen_evidence: str | None = None
    last_transition_round: int | None = None
    last_dispute_round: int | None = None
    cause: str | None = None
    mechanical: bool = False
    record_only: bool = False
    outside_delta: bool = False
    dispute_evidence: tuple[str, ...] = ()
    stuck_rounds: int = Field(default=0, ge=0)
    review_section_hash: str | None = None
    #: When an advisory review first recorded this decision (#4506).
    #: Optional and additive: the schema version stays 2.
    advisory_raised_at: AwareDatetime | None = None


def _status(value: str) -> FindingStatus:
    try:
        return FindingStatus(value)
    except ValueError:
        msg = "status is not a recognised finding status"
        raise LedgerTransitionError(msg, reason="unknown") from None


def _check_pair(
    finding_id: str, source: FindingStatus, target: FindingStatus, evidence: str
) -> None:
    if (source, target) not in ALLOWED_TRANSITIONS:
        msg = f"finding {finding_id}: {source} -> {target} is not an allowed transition"
        raise LedgerTransitionError(msg, reason="unknown")
    if target is FindingStatus.REOPENED and not evidence.strip():
        msg = f"finding {finding_id}: a reopen needs evidence"
        raise LedgerTransitionError(msg, reason="unknown")


class DecisionPark(BaseModel):
    """The newest decision park of a lineage (#4256).

    Item number ``n`` of the park comment is ``finding_ids[n - 1]``: the
    numbering is positional, so the map is the id order itself. ``ordinal``
    is the park's ordinal in this lineage (the stored ordinal plus one on the
    Claude lane; the park comment count on the codex lane), and an answer
    counts only from a source newer than ``parked_at``. ``session_id`` is
    the Claude-lane session that parked (#4506); ``None`` means no row
    resolution can be bound to this park.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int = Field(ge=1)
    parked_at: AwareDatetime
    finding_ids: tuple[str, ...] = Field(min_length=1)
    session_id: str | None = None


class SettledLine(BaseModel):
    """One ``plan-stage-settled`` draft entry as cw first saw it (#4395).

    ``entry`` is the line's ``<item id>: <token>`` value. ``source`` is
    ``row:<round>`` of the newest row resolution when the line was first
    seen, or ``None`` when it had none or could not be placed; it is never
    re-stamped, so a line's date is the one it had at first sight.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    entry: str
    source: str | None


class ParkDirective(BaseModel):
    """A binding review's dispatch-ending verdict, folded into its commit.

    This verdict ends the dispatch: reset ``revisions_used``; when
    ``decision_ids`` is non-empty, also store a decision park of those ids.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_ids: tuple[str, ...] = ()


class PlanLedger(BaseModel):
    """One ticket's ledger: a lineage of Plan Reviewer findings across rounds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = PLAN_LEDGER_SCHEMA_VERSION
    ticket_id: str
    client: str
    base_branch: str
    lineage_id: str = Field(pattern=_LINEAGE_PATTERN)
    revision: int = 0
    round: int = 0
    draft_fingerprint: str | None = None
    reviewed: bool = False
    completed: bool = False
    next_seq: int = Field(default=1, ge=1)
    findings: tuple[LedgerFinding, ...] = ()
    carried_obligations: tuple[LedgerFinding, ...] = ()
    reviewed_sections: tuple[PlanSection, ...] = ()
    pending_revision_ids: tuple[str, ...] = ()
    deadlocked_ids: tuple[str, ...] = ()
    deadlock_parked_at: AwareDatetime | None = None
    #: Optional and additive (#4256): the schema version stays 2.
    decision_park: DecisionPark | None = None
    #: The Claude-native lane's revisions spent on this lineage (RFC 0024 P8).
    #: Optional and additive: the schema version stays 2.
    revisions_used: int = Field(default=0, ge=0)
    #: The draft's settled lines, each stamped at first sight (#4395); ``None``
    #: means no Claude-lane review has read the draft since the last codex
    #: park. Optional and additive: the schema version stays 2.
    settled_lines: tuple[SettledLine, ...] | None = None

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [f.id for f in (*self.findings, *self.carried_obligations)]
        if len(ids) != len(set(ids)):
            msg = "ledger finding ids are not unique"
            raise ValueError(msg)
        return self

    def covers(self, fingerprint: str) -> bool:
        """True when the newest recorded draft is *fingerprint* and was reviewed."""
        return self.reviewed and self.draft_fingerprint == fingerprint

    def _check_lineage(self, lineage_id: str) -> None:
        if lineage_id != self.lineage_id:
            msg = "lineage_id does not match this ledger"
            raise LedgerTransitionError(msg, reason="unknown")

    def _check_revision(self, expected_revision: int) -> None:
        if expected_revision != self.revision:
            msg = f"ledger revision is {self.revision}, expected {expected_revision}"
            raise LedgerTransitionError(msg, reason="stale")

    def _locate(
        self, finding_id: str
    ) -> tuple[Literal["findings", "carried_obligations"], int]:
        """Where *finding_id* is: its tuple and index (carried records too)."""
        fields: tuple[Literal["findings", "carried_obligations"], ...] = (
            "findings",
            "carried_obligations",
        )
        for field in fields:
            for index, finding in enumerate(getattr(self, field)):
                if finding.id == finding_id:
                    return field, index
        msg = f"finding {finding_id} is not in this ledger"
        raise LedgerTransitionError(msg, reason="missing")

    def _record_at(
        self, field: Literal["findings", "carried_obligations"], index: int
    ) -> LedgerFinding:
        records: tuple[LedgerFinding, ...] = getattr(self, field)
        return records[index]

    def _with_finding(
        self,
        field: Literal["findings", "carried_obligations"],
        index: int,
        finding: LedgerFinding,
    ) -> Self:
        records: tuple[LedgerFinding, ...] = getattr(self, field)
        updated = (*records[:index], finding, *records[index + 1 :])
        return self.model_copy(update={field: updated, "revision": self.revision + 1})

    def transition(
        self,
        finding_id: str,
        *,
        lineage_id: str,
        from_status: str,
        to_status: str,
        expected_revision: int,
        evidence: str = "",
    ) -> Self:
        """A copy with *finding_id* moved *from_status* -> *to_status*.

        Refuses (:class:`LedgerTransitionError`) in this order: another
        lineage or an unrecognised status (``unknown``), an absent id
        (``missing``), a second transition this round (``duplicate``), a
        revision or current status that differs (``stale``), then a pair not
        in :data:`ALLOWED_TRANSITIONS` or a reopen without evidence
        (``unknown``).
        """
        self._check_lineage(lineage_id)
        source, target = _status(from_status), _status(to_status)
        field, index = self._locate(finding_id)
        finding = self._record_at(field, index)
        if finding.last_transition_round == self.round:
            msg = f"finding {finding_id} already moved in round {self.round}"
            raise LedgerTransitionError(msg, reason="duplicate")
        self._check_revision(expected_revision)
        if finding.status is not source:
            msg = f"finding {finding_id} is {finding.status}, not {source}"
            raise LedgerTransitionError(msg, reason="stale")
        _check_pair(finding_id, source, target, evidence)
        update: dict[str, Any] = {
            "status": target,
            "last_transition_round": self.round,
        }
        if target is FindingStatus.REOPENED:
            update["reopen_evidence"] = evidence
        if target is FindingStatus.RESOLVED:
            update.update(dispute_count=0, stuck_rounds=0, review_section_hash=None)
        return self._with_finding(field, index, finding.model_copy(update=update))

    def dispute(
        self, finding_id: str, *, lineage_id: str, expected_revision: int, evidence: str
    ) -> Self:
        """A copy with *finding_id*'s dispute recorded; status kept.

        Appends *evidence* to ``dispute_evidence`` and increments
        ``dispute_count``. Refuses another lineage or blank evidence
        (``unknown``), an absent id (``missing``), a second dispute this round
        (``duplicate``) or a stale revision.
        """
        self._check_lineage(lineage_id)
        if not evidence.strip():
            msg = f"finding {finding_id}: a dispute needs evidence"
            raise LedgerTransitionError(msg, reason="unknown")
        field, index = self._locate(finding_id)
        finding = self._record_at(field, index)
        if finding.last_dispute_round == self.round:
            msg = f"finding {finding_id} already disputed in round {self.round}"
            raise LedgerTransitionError(msg, reason="duplicate")
        self._check_revision(expected_revision)
        disputed = finding.model_copy(
            update={
                "dispute_count": finding.dispute_count + 1,
                "dispute_evidence": (*finding.dispute_evidence, evidence),
                "last_dispute_round": self.round,
            }
        )
        return self._with_finding(field, index, disputed)


def canonical_ledger_json(ledger: PlanLedger) -> str:
    """The exact bytes the store writes and the digest covers."""
    payload: dict[str, Any] = ledger.model_dump(mode="json")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _evidence_over_cap(record: LedgerFinding) -> bool:
    texts = [
        record.evidence,
        record.reopen_evidence or "",
        record.cause or "",
        *record.dispute_evidence,
    ]
    return any(len(text.encode("utf-8")) > MAX_EVIDENCE_BYTES for text in texts)


def enforce_caps(ledger: PlanLedger) -> None:
    """Refuse, never truncate, a ledger over a count or size cap."""
    records = (*ledger.findings, *ledger.carried_obligations)
    if len(records) > MAX_LEDGER_FINDINGS:
        msg = (
            f"plan ledger has {len(records)} findings, over {MAX_LEDGER_FINDINGS};"
            " refused, not truncated"
        )
        raise LedgerRefusedError(msg)
    for record in records:
        if _evidence_over_cap(record):
            msg = (
                f"finding {record.id} evidence exceeds {MAX_EVIDENCE_BYTES} bytes;"
                " refused, not truncated"
            )
            raise LedgerRefusedError(msg)
    if len(canonical_ledger_json(ledger).encode("ascii")) > MAX_LEDGER_BYTES:
        msg = f"plan ledger exceeds {MAX_LEDGER_BYTES} bytes; refused, not truncated"
        raise LedgerRefusedError(msg)
