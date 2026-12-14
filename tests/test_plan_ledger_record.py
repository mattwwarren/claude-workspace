"""Tests for cw.plan_ledger._record: recording, lineages, crash safety (#4245)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from cw.exceptions import CwError
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerRefusedError,
    LedgerTransitionError,
    LedgerUntrustedError,
    PlanLedger,
    ReviewedFinding,
    commit_ledger,
    complete_lineage,
    ledger_path,
    read_ledger,
    record_station_review,
    section_for,
)
from cw.plan_ledger import _models as ledger_models
from cw.plan_ledger import _record as ledger_record
from tests._review_history_helpers import client_config
from tests._shared.review_builders import _make_finding
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig

STATION = "Plan Reviewer"
PLAN_A = "## Summary\n\nAdd the widget.\n\n## Files Modified\n\n- src/cw/widget.py\n"
PLAN_B = PLAN_A.replace("Add the widget.", "Add the gadget.")
PLAN_C = PLAN_A.replace("Add the widget.", "Add the sprocket.")
FINDING_SUMMARY_TEXT = "SUMMARY-TEXT-NOT-FOR-LOGS"
FINDING_EVIDENCE_TEXT = "EVIDENCE-TEXT-NOT-FOR-LOGS"


def _finding(summary: str, severity: str = "SHOULD_FIX") -> ReviewedFinding:
    return ReviewedFinding(
        finding=_make_finding(
            summary=summary,
            severity=severity,
            file=".cw/plan.md",
            line_start=3,
            line_end=3,
            evidence=FINDING_EVIDENCE_TEXT,
        )
    )


def _record(
    client: ClientConfig,
    plan: str = PLAN_A,
    *findings: ReviewedFinding,
    reviewed: bool = True,
) -> PlanLedger:
    return record_station_review(
        client,
        ACME_TICKET,
        station=STATION,
        plan_text=plan,
        draft_fingerprint=compute_plan_draft_fingerprint(plan),
        findings=findings,
        reviewed=reviewed,
    )


def _stored() -> PlanLedger:
    ledger = read_ledger(queue_row())
    assert ledger is not None
    return ledger


def _ids(records: tuple[LedgerFinding, ...]) -> list[str]:
    return [record.id for record in records]


def _move(
    ledger: PlanLedger, finding_id: str, start: str, target: str, evidence: str = ""
) -> PlanLedger:
    moved = ledger.transition(
        finding_id,
        lineage_id=ledger.lineage_id,
        from_status=start,
        to_status=target,
        expected_revision=ledger.revision,
        evidence=evidence,
    )
    commit_ledger(moved, expected_digest=queue_row().plan_ledger_digest)
    return moved


def _fail_save(*_args: object, **_kwargs: object) -> None:
    msg = "disk full"
    raise OSError(msg)


@pytest.fixture
def client(tmp_path: Path) -> ClientConfig:
    seed_queue([make_task()])
    return client_config(tmp_path)


def test_cold_start_records_ids_base_and_digest(client: ClientConfig) -> None:
    ledger = _record(client, PLAN_A, _finding("one"), _finding("two"))
    prefix = ledger.lineage_id[:8]
    assert _ids(ledger.findings) == [f"PF-{prefix}-1", f"PF-{prefix}-2"]
    assert ledger.base_branch == client.default_branch
    assert ledger.next_seq == 3
    digest = queue_row().plan_ledger_digest
    assert digest is not None
    assert ledger_path(ACME, ACME_TICKET, digest).is_file()
    assert _stored() == ledger


def test_row_base_branch_wins(client: ClientConfig) -> None:
    seed_queue([make_task(base_branch="epic/widgets")])
    assert _record(client).base_branch == "epic/widgets"


def test_every_field_is_populated_with_defaults(client: ClientConfig) -> None:
    (record,) = _record(client, PLAN_A, _finding("one")).findings
    section = section_for(PLAN_A, file=".cw/plan.md", line=3)
    assert record.kind is FindingKind.GAP
    assert record.rule_id is None
    assert record.rule_list_version is None
    assert record.original_severity == record.effective_severity == "SHOULD_FIX"
    assert record.status is FindingStatus.OPEN
    assert record.dispute_count == 0
    assert record.station == STATION
    assert record.draft_fingerprint == compute_plan_draft_fingerprint(PLAN_A)
    assert record.raised_round == 1
    assert record.section_hash == section.sha256
    assert record.section_heading == "## Summary"
    assert (record.line_start, record.line_end) == (3, 3)


def test_supplied_p2_values_are_stored(client: ClientConfig) -> None:
    supplied = ReviewedFinding(
        finding=_make_finding(severity="MUST_FIX"),
        kind=FindingKind.DECISION,
        effective_severity="SHOULD_FIX",
        rule_id="1.2",
        rule_list_version=1,
    )
    (record,) = _record(client, PLAN_A, supplied).findings
    assert record.kind is FindingKind.DECISION
    assert record.original_severity == "MUST_FIX"
    assert record.effective_severity == "SHOULD_FIX"
    assert (record.rule_id, record.rule_list_version) == ("1.2", 1)


def test_reingest_of_the_same_draft_changes_nothing(client: ClientConfig) -> None:
    first = _record(client, PLAN_A, _finding("one"))
    digest = queue_row().plan_ledger_digest
    again = _record(client, PLAN_A, _finding("one"))
    assert again == first
    assert queue_row().plan_ledger_digest == digest


def test_identical_findings_in_one_call_are_stored_once(client: ClientConfig) -> None:
    ledger = _record(client, PLAN_A, _finding("one"), _finding("one"))
    assert len(ledger.findings) == 1


def test_a_changed_draft_is_a_new_round(client: ClientConfig) -> None:
    first = _record(client, PLAN_A, _finding("one"))
    old_digest = queue_row().plan_ledger_digest
    assert old_digest is not None
    second = _record(client, PLAN_B, _finding("one"))
    prefix = first.lineage_id[:8]
    assert second.lineage_id == first.lineage_id
    assert second.round == 2
    assert _ids(second.findings) == [f"PF-{prefix}-1", f"PF-{prefix}-2"]
    assert second.findings[0] == first.findings[0]
    assert second.findings[1].raised_round == 2
    assert not ledger_path(ACME, ACME_TICKET, old_digest).exists()


def test_a_clean_round_records_the_draft(client: ClientConfig) -> None:
    ledger = _record(client, PLAN_A)
    assert ledger.findings == ()
    assert ledger.covers(compute_plan_draft_fingerprint(PLAN_A))


def test_a_not_reviewed_round_keeps_findings_and_does_not_cover(
    client: ClientConfig,
) -> None:
    _record(client, PLAN_A, _finding("one"))
    ledger = _record(client, PLAN_B, _finding("two"), reviewed=False)
    assert len(ledger.findings) == 2
    assert not ledger.covers(compute_plan_draft_fingerprint(PLAN_B))


def test_an_unreviewed_rerun_of_a_reviewed_draft_stays_covered(
    client: ClientConfig,
) -> None:
    _record(client, PLAN_A)
    digest = queue_row().plan_ledger_digest
    ledger = _record(client, PLAN_A, reviewed=False)
    assert ledger.covers(compute_plan_draft_fingerprint(PLAN_A))
    assert queue_row().plan_ledger_digest == digest


def test_a_stale_approval_is_not_covered(client: ClientConfig) -> None:
    approved = compute_plan_draft_fingerprint(PLAN_A)
    seed_queue([make_task(plan_approved_fingerprint=approved)])
    _record(client, PLAN_A)
    row = queue_row()
    assert row.plan_approved_fingerprint is not None
    assert _stored().covers(row.plan_approved_fingerprint)
    _record(client, PLAN_B)
    row = queue_row()
    assert row.plan_approved_fingerprint is not None
    assert not _stored().covers(row.plan_approved_fingerprint)


def test_crash_and_resume_warm(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _record(client, PLAN_A, _finding("one"))
    digest_a = queue_row().plan_ledger_digest
    with monkeypatch.context() as patched:
        patched.setattr(ledger_record, "save_dev_queue", _fail_save)
        with pytest.raises(OSError, match="disk full"):
            _record(client, PLAN_B, _finding("two"))
    assert queue_row().plan_ledger_digest == digest_a
    assert _stored() == first
    resumed = _record(client, PLAN_B, _finding("two"))
    prefix = first.lineage_id[:8]
    assert _ids(resumed.findings) == [f"PF-{prefix}-1", f"PF-{prefix}-2"]


def test_crash_and_resume_cold(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(ledger_record, "save_dev_queue", _fail_save)
        with pytest.raises(OSError, match="disk full"):
            _record(client, PLAN_A, _finding("one"))
    assert queue_row().plan_ledger_digest is None
    ledger = _record(client, PLAN_A, _finding("one"))
    assert len(ledger.findings) == 1


def test_commit_with_a_wrong_expected_digest_is_stale(client: ClientConfig) -> None:
    ledger = _record(client, PLAN_A, _finding("one"))
    digest = queue_row().plan_ledger_digest
    moved = ledger.model_copy(update={"revision": ledger.revision + 1})
    with pytest.raises(LedgerTransitionError) as exc_info:
        commit_ledger(moved, expected_digest="0" * 64)
    assert exc_info.value.reason == "stale"
    assert queue_row().plan_ledger_digest == digest


def test_a_failed_superseded_delete_warns_and_records(
    client: ClientConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _record(client, PLAN_A)
    monkeypatch.setattr(ledger_record, "delete_ledger", _fail_save)
    with caplog.at_level(logging.WARNING, logger="cw.plan_ledger"):
        ledger = _record(client, PLAN_B)
    assert "superseded plan ledger not deleted" in caplog.text
    assert "error=OSError" in caplog.text
    assert _stored() == ledger


def test_a_tampered_ledger_is_untrusted(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding("one"))
    digest = queue_row().plan_ledger_digest
    assert digest is not None
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.write_text("{}", encoding="ascii")
    with pytest.raises(LedgerUntrustedError) as exc_info:
        _record(client, PLAN_B, _finding("two"))
    assert exc_info.value.reason == "mismatch"
    assert queue_row().plan_ledger_digest == digest
    assert path.read_text(encoding="ascii") == "{}"


def test_an_unreadable_ledger_is_untrusted_invalid(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, PLAN_A)

    def _denied(_task: object) -> None:
        msg = "permission denied"
        raise PermissionError(msg)

    monkeypatch.setattr(ledger_record, "read_ledger", _denied)
    with pytest.raises(LedgerUntrustedError) as exc_info:
        _record(client, PLAN_B)
    assert exc_info.value.reason == "invalid"


def test_no_row_is_a_ledger_error(tmp_path: Path) -> None:
    seed_queue([])
    with pytest.raises(LedgerError):
        _record(client_config(tmp_path))
    with pytest.raises(LedgerError):
        complete_lineage(client_config(tmp_path), ACME_TICKET)


def test_complete_lineage(client: ClientConfig) -> None:
    assert complete_lineage(client, ACME_TICKET) is None
    first = _record(client, PLAN_A, _finding("one", "MUST_FIX"))
    done = complete_lineage(client, ACME_TICKET)
    assert done is not None
    assert done.completed
    assert _stored().findings == first.findings
    digest = queue_row().plan_ledger_digest
    assert complete_lineage(client, ACME_TICKET) == done
    assert queue_row().plan_ledger_digest == digest
    fresh = _record(client, PLAN_B, _finding("two"))
    assert fresh.lineage_id != first.lineage_id
    assert _ids(fresh.findings) == [f"PF-{fresh.lineage_id[:8]}-1"]
    assert not fresh.completed


def _seed_completed_lineage(client: ClientConfig) -> PlanLedger:
    """A completed lineage holding the seven obligation shapes, ids -1 to -7."""
    downgraded = ReviewedFinding(
        finding=_make_finding(summary="downgraded", severity="MUST_FIX"),
        effective_severity="SHOULD_FIX",
    )
    decision = ReviewedFinding(
        finding=_make_finding(summary="decision", severity="NIT"),
        kind=FindingKind.DECISION,
    )
    ledger = _record(
        client,
        PLAN_A,
        _finding("open"),
        _finding("reopened"),
        downgraded,
        decision,
        _finding("resolved"),
        _finding("must", "MUST_FIX"),
        _finding("debt", "DEBT"),
    )
    prefix = f"PF-{ledger.lineage_id[:8]}"
    ledger = _move(ledger, f"{prefix}-2", "open", "resolved")
    ledger = _move(ledger, f"{prefix}-5", "open", "resolved")
    ledger = _record(client, PLAN_B)
    ledger = _move(ledger, f"{prefix}-2", "resolved", "reopened", "still wrong")
    done = complete_lineage(client, ACME_TICKET)
    assert done is not None
    return done


def test_carried_obligations(client: ClientConfig) -> None:
    done = _seed_completed_lineage(client)
    old_digest = queue_row().plan_ledger_digest
    assert old_digest is not None
    fresh = _record(client, PLAN_C, _finding("new"))
    assert fresh.lineage_id != done.lineage_id
    assert fresh.carried_obligations == done.findings[:4]
    assert fresh.carried_obligations[1].status is FindingStatus.REOPENED
    assert _ids(fresh.findings) == [f"PF-{fresh.lineage_id[:8]}-1"]
    assert not ledger_path(ACME, ACME_TICKET, old_digest).exists()


def test_carried_records_survive_a_second_completion(client: ClientConfig) -> None:
    done = _seed_completed_lineage(client)
    second = _record(client, PLAN_C, _finding("new"))
    complete_lineage(client, ACME_TICKET)
    third = _record(client, PLAN_A)
    assert third.carried_obligations == (*done.findings[:4], *second.findings)


def test_a_carried_source_key_is_recorded_again(client: ClientConfig) -> None:
    first = _record(client, PLAN_A, _finding("one"))
    complete_lineage(client, ACME_TICKET)
    fresh = _record(client, PLAN_A, _finding("one"))
    assert fresh.carried_obligations == first.findings
    assert fresh.findings[0].source_key == first.findings[0].source_key
    assert fresh.findings[0].id != first.findings[0].id


def test_a_crash_seeding_a_new_lineage_carries_once(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, PLAN_A, _finding("one"))
    done = complete_lineage(client, ACME_TICKET)
    assert done is not None
    digest = queue_row().plan_ledger_digest
    with monkeypatch.context() as patched:
        patched.setattr(ledger_record, "save_dev_queue", _fail_save)
        with pytest.raises(OSError, match="disk full"):
            _record(client, PLAN_B)
    assert queue_row().plan_ledger_digest == digest
    assert _stored() == done
    fresh = _record(client, PLAN_B)
    assert fresh.carried_obligations == done.findings


def test_a_warm_ledger_over_a_cap_is_refused_untruncated(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _record(client, PLAN_A, _finding("one"))
    digest = queue_row().plan_ledger_digest
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_FINDINGS", 1)
    with pytest.raises(LedgerRefusedError):
        _record(client, PLAN_B, _finding("two"))
    assert queue_row().plan_ledger_digest == digest
    assert _stored() == first


def test_a_changed_base_branch_keeps_the_lineage_and_warns(
    client: ClientConfig, caplog: pytest.LogCaptureFixture
) -> None:
    first = _record(client, PLAN_A)
    moved = client.model_copy(update={"default_branch": "develop"})
    with caplog.at_level(logging.WARNING, logger="cw.plan_ledger"):
        second = _record(moved, PLAN_B)
    assert second.lineage_id == first.lineage_id
    assert second.base_branch == "main"
    assert "base branch changed" in caplog.text


def test_logs_carry_no_finding_text(
    client: ClientConfig, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="cw.plan_ledger"):
        _record(client, PLAN_A, _finding(FINDING_SUMMARY_TEXT))
        complete_lineage(client, ACME_TICKET)
    assert "plan ledger committed" in caplog.text
    assert FINDING_SUMMARY_TEXT not in caplog.text
    assert FINDING_EVIDENCE_TEXT not in caplog.text


def test_ledger_errors_are_cw_errors() -> None:
    assert issubclass(LedgerError, CwError)
