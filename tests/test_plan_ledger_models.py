"""Tests for cw.plan_ledger._models: statuses, transitions, disputes, caps (#4245)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cw.plan_ledger import (
    ALLOWED_TRANSITIONS,
    FindingKind,
    FindingStatus,
    LedgerFinding,
    LedgerRefusedError,
    LedgerTransitionError,
    PlanLedger,
    enforce_caps,
)
from cw.plan_ledger import _models as ledger_models

LINEAGE = "a" * 32
OTHER_LINEAGE = "b" * 32
FINGERPRINT = "f" * 64
SECTION = "c" * 64


def _record(finding_id: str = "PF-aaaaaaaa-1", **updates: object) -> LedgerFinding:
    data: dict[str, object] = {
        "id": finding_id,
        "source_key": "d" * 64,
        "station": "Plan Reviewer",
        "draft_fingerprint": FINGERPRINT,
        "raised_round": 1,
        "original_severity": "SHOULD_FIX",
        "effective_severity": "SHOULD_FIX",
        "file": ".cw/plan.md",
        "summary": "s",
        "consequence": "c",
        "suggested_fix": "f",
        "evidence": "e",
        "section_hash": SECTION,
    }
    data.update(updates)
    return LedgerFinding.model_validate(data)


def _ledger(*findings: LedgerFinding, **updates: object) -> PlanLedger:
    data: dict[str, object] = {
        "ticket_id": "ACM-1",
        "client": "acme",
        "base_branch": "main",
        "lineage_id": LINEAGE,
        "round": 1,
        "revision": 3,
        "draft_fingerprint": FINGERPRINT,
        "findings": findings or (_record(),),
    }
    data.update(updates)
    return PlanLedger.model_validate(data)


def _move(
    ledger: PlanLedger,
    from_status: str,
    to_status: str,
    *,
    finding_id: str = "PF-aaaaaaaa-1",
    evidence: str = "",
) -> PlanLedger:
    return ledger.transition(
        finding_id,
        lineage_id=LINEAGE,
        from_status=from_status,
        to_status=to_status,
        expected_revision=ledger.revision,
        evidence=evidence,
    )


def _reason_of(exc_info: pytest.ExceptionInfo[LedgerTransitionError]) -> str:
    return exc_info.value.reason


def test_enum_values() -> None:
    assert [k.value for k in FindingKind] == ["gap", "decision"]
    assert [s.value for s in FindingStatus] == ["open", "resolved", "reopened"]


def test_new_ledger_defaults() -> None:
    ledger = PlanLedger(
        ticket_id="ACM-1", client="acme", base_branch="main", lineage_id=LINEAGE
    )
    assert ledger.schema_version == ledger_models.PLAN_LEDGER_SCHEMA_VERSION == 2
    assert (ledger.revision, ledger.round, ledger.next_seq) == (0, 0, 1)
    assert ledger.draft_fingerprint is None
    assert not ledger.reviewed
    assert not ledger.completed
    assert ledger.findings == ()
    assert ledger.carried_obligations == ()
    assert ledger.reviewed_sections == ()
    assert ledger.pending_revision_ids == ()
    assert ledger.deadlocked_ids == ()
    assert ledger.deadlock_parked_at is None


def test_record_defaults() -> None:
    record = _record()
    assert record.kind is FindingKind.GAP
    assert record.status is FindingStatus.OPEN
    assert record.dispute_count == 0
    assert record.rule_id is None
    assert record.reopen_evidence is None
    assert not record.mechanical
    assert not record.record_only
    assert not record.outside_delta
    assert record.cause is None
    assert record.dispute_evidence == ()
    assert record.stuck_rounds == 0
    assert record.review_section_hash is None


def test_lineage_id_must_be_32_hex() -> None:
    with pytest.raises(ValidationError):
        _ledger(lineage_id="nothex")


def test_covers_only_when_reviewed_and_newest() -> None:
    assert _ledger(reviewed=True).covers(FINGERPRINT)
    assert not _ledger(reviewed=False).covers(FINGERPRINT)
    assert not _ledger(reviewed=True).covers("0" * 64)


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("open", "resolved"),
        ("open", "open"),
        ("resolved", "reopened"),
        ("reopened", "resolved"),
        ("reopened", "open"),
    ],
)
def test_each_allowed_transition(start: str, target: str) -> None:
    ledger = _ledger(_record(status=start))
    moved = _move(ledger, start, target, evidence="new evidence")
    assert moved.findings[0].status == target
    assert moved.findings[0].last_transition_round == ledger.round
    assert moved.revision == ledger.revision + 1
    assert ledger.findings[0].status == start
    assert ledger.revision == 3


def test_allowed_transitions_table() -> None:
    assert len(ALLOWED_TRANSITIONS) == 5


def test_reopen_stores_its_evidence() -> None:
    ledger = _ledger(_record(status="resolved"))
    moved = _move(ledger, "resolved", "reopened", evidence="still broken")
    assert moved.findings[0].reopen_evidence == "still broken"


def test_second_transition_in_a_round_is_duplicate() -> None:
    moved = _move(_ledger(), "open", "resolved")
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(moved, "resolved", "reopened", evidence="x")
    assert _reason_of(exc_info) == "duplicate"


def test_transition_allowed_again_after_the_round_advances() -> None:
    moved = _move(_ledger(), "open", "resolved")
    advanced = moved.model_copy(update={"round": moved.round + 1})
    again = _move(advanced, "resolved", "reopened", evidence="x")
    assert again.findings[0].status is FindingStatus.REOPENED


def test_absent_id_is_missing() -> None:
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(_ledger(), "open", "resolved", finding_id="PF-aaaaaaaa-9")
    assert _reason_of(exc_info) == "missing"


def test_bad_status_string_is_unknown() -> None:
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(_ledger(), "open", "closed")
    assert _reason_of(exc_info) == "unknown"


def test_wrong_lineage_is_unknown() -> None:
    ledger = _ledger()
    with pytest.raises(LedgerTransitionError) as exc_info:
        ledger.transition(
            "PF-aaaaaaaa-1",
            lineage_id=OTHER_LINEAGE,
            from_status="open",
            to_status="resolved",
            expected_revision=ledger.revision,
        )
    assert _reason_of(exc_info) == "unknown"


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("resolved", "resolved"),
        ("resolved", "open"),
        ("open", "reopened"),
        ("reopened", "reopened"),
    ],
)
def test_disallowed_pair_is_unknown(start: str, target: str) -> None:
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(_ledger(_record(status=start)), start, target, evidence="x")
    assert _reason_of(exc_info) == "unknown"


def test_reopen_with_blank_evidence_is_unknown() -> None:
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(_ledger(_record(status="resolved")), "resolved", "reopened", evidence=" ")
    assert _reason_of(exc_info) == "unknown"


def test_wrong_expected_revision_is_stale() -> None:
    ledger = _ledger()
    with pytest.raises(LedgerTransitionError) as exc_info:
        ledger.transition(
            "PF-aaaaaaaa-1",
            lineage_id=LINEAGE,
            from_status="open",
            to_status="resolved",
            expected_revision=ledger.revision - 1,
        )
    assert _reason_of(exc_info) == "stale"


def test_wrong_from_status_is_stale() -> None:
    with pytest.raises(LedgerTransitionError) as exc_info:
        _move(_ledger(), "resolved", "reopened", evidence="x")
    assert _reason_of(exc_info) == "stale"


def test_dispute_counts_and_keeps_status() -> None:
    ledger = _ledger()
    disputed = ledger.dispute(
        "PF-aaaaaaaa-1",
        lineage_id=LINEAGE,
        expected_revision=ledger.revision,
        evidence="why",
    )
    assert disputed.findings[0].dispute_count == 1
    assert disputed.findings[0].status is FindingStatus.OPEN
    assert disputed.findings[0].last_dispute_round == ledger.round
    assert disputed.revision == ledger.revision + 1
    assert ledger.findings[0].dispute_count == 0


def test_dispute_twice_in_a_round_is_duplicate() -> None:
    ledger = _ledger()
    once = ledger.dispute(
        "PF-aaaaaaaa-1",
        lineage_id=LINEAGE,
        expected_revision=ledger.revision,
        evidence="why",
    )
    with pytest.raises(LedgerTransitionError) as exc_info:
        once.dispute(
            "PF-aaaaaaaa-1",
            lineage_id=LINEAGE,
            expected_revision=once.revision,
            evidence="again",
        )
    assert _reason_of(exc_info) == "duplicate"


@pytest.mark.parametrize(
    ("finding_id", "lineage", "offset", "reason"),
    [
        ("PF-aaaaaaaa-9", LINEAGE, 0, "missing"),
        ("PF-aaaaaaaa-1", LINEAGE, 1, "stale"),
        ("PF-aaaaaaaa-1", OTHER_LINEAGE, 0, "unknown"),
    ],
)
def test_dispute_refusals(
    finding_id: str, lineage: str, offset: int, reason: str
) -> None:
    ledger = _ledger()
    with pytest.raises(LedgerTransitionError) as exc_info:
        ledger.dispute(
            finding_id,
            lineage_id=lineage,
            expected_revision=ledger.revision + offset,
            evidence="why",
        )
    assert _reason_of(exc_info) == reason


def test_carried_ids_can_be_transitioned_and_disputed() -> None:
    carried = _record("PF-bbbbbbbb-1")
    ledger = _ledger(carried_obligations=(carried,))
    moved = _move(ledger, "open", "resolved", finding_id="PF-bbbbbbbb-1")
    assert moved.carried_obligations[0].status is FindingStatus.RESOLVED
    assert moved.findings == ledger.findings
    disputed = ledger.dispute(
        "PF-bbbbbbbb-1",
        lineage_id=LINEAGE,
        expected_revision=ledger.revision,
        evidence="why",
    )
    assert disputed.carried_obligations[0].dispute_count == 1


def test_dispute_stores_each_evidence() -> None:
    ledger = _ledger()
    once = ledger.dispute(
        "PF-aaaaaaaa-1", lineage_id=LINEAGE, expected_revision=3, evidence="one"
    )
    later = once.model_copy(update={"round": 2})
    twice = later.dispute(
        "PF-aaaaaaaa-1", lineage_id=LINEAGE, expected_revision=4, evidence="two"
    )
    assert twice.findings[0].dispute_evidence == ("one", "two")
    assert twice.findings[0].dispute_count == 2


def test_dispute_with_blank_evidence_is_unknown() -> None:
    ledger = _ledger()
    with pytest.raises(LedgerTransitionError) as exc_info:
        ledger.dispute(
            "PF-aaaaaaaa-1", lineage_id=LINEAGE, expected_revision=3, evidence="  "
        )
    assert _reason_of(exc_info) == "unknown"


def test_resolving_clears_dispute_and_stuck_counters() -> None:
    record = _record(
        dispute_count=2,
        stuck_rounds=2,
        review_section_hash=SECTION,
        dispute_evidence=("kept",),
    )
    resolved = _move(_ledger(record), "open", "resolved").findings[0]
    assert (resolved.dispute_count, resolved.stuck_rounds) == (0, 0)
    assert resolved.review_section_hash is None
    assert resolved.dispute_evidence == ("kept",)


@pytest.mark.parametrize(
    "updates", [{"cause": "abcd"}, {"dispute_evidence": ("a", "abcd")}]
)
def test_cause_and_dispute_evidence_count_toward_the_evidence_cap(
    monkeypatch: pytest.MonkeyPatch, updates: dict[str, object]
) -> None:
    monkeypatch.setattr(ledger_models, "MAX_EVIDENCE_BYTES", 3)
    with pytest.raises(LedgerRefusedError):
        enforce_caps(_ledger(_record(**updates)))


def test_duplicate_finding_ids_fail_validation() -> None:
    with pytest.raises(ValidationError):
        _ledger(_record(), _record())


def test_finding_count_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_FINDINGS", 2)
    enforce_caps(_ledger(_record("PF-aaaaaaaa-1"), _record("PF-aaaaaaaa-2")))
    with pytest.raises(LedgerRefusedError):
        enforce_caps(
            _ledger(
                _record("PF-aaaaaaaa-1"),
                _record("PF-aaaaaaaa-2"),
                _record("PF-aaaaaaaa-3"),
            )
        )


def test_carried_records_count_toward_the_finding_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_FINDINGS", 1)
    with pytest.raises(LedgerRefusedError):
        enforce_caps(_ledger(carried_obligations=(_record("PF-bbbbbbbb-1"),)))


def test_evidence_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_models, "MAX_EVIDENCE_BYTES", 3)
    enforce_caps(_ledger(_record(evidence="abc")))
    with pytest.raises(LedgerRefusedError):
        enforce_caps(_ledger(_record(evidence="abcd")))


def test_reopen_evidence_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_models, "MAX_EVIDENCE_BYTES", 3)
    enforce_caps(_ledger(_record(reopen_evidence="abc")))
    with pytest.raises(LedgerRefusedError):
        enforce_caps(_ledger(_record(reopen_evidence="abcd")))


def test_carried_evidence_counts_toward_the_evidence_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ledger_models, "MAX_EVIDENCE_BYTES", 3)
    carried = _record("PF-bbbbbbbb-1", evidence="abcd")
    with pytest.raises(LedgerRefusedError):
        enforce_caps(_ledger(_record(evidence="a"), carried_obligations=(carried,)))


def test_total_bytes_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _ledger()
    size = len(ledger_models.canonical_ledger_json(ledger).encode("ascii"))
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_BYTES", size)
    enforce_caps(ledger)
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_BYTES", size - 1)
    with pytest.raises(LedgerRefusedError):
        enforce_caps(ledger)


def test_refusal_message_carries_no_finding_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ledger_models, "MAX_EVIDENCE_BYTES", 3)
    with pytest.raises(LedgerRefusedError) as exc_info:
        enforce_caps(_ledger(_record(evidence="HIDDEN-EVIDENCE")))
    assert "HIDDEN" not in str(exc_info.value)
