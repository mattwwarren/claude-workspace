"""Tests for cw.plan_ledger._record: recording, lineages, crash safety (#4245)."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from cw.exceptions import CwError
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    FindingKind,
    FindingStatus,
    FindingStatusReport,
    LedgerError,
    LedgerFinding,
    LedgerRefusedError,
    LedgerTransitionError,
    LedgerUntrustedError,
    ParkDirective,
    PlanLedger,
    ReviewedFinding,
    SettledLine,
    blocking_gaps,
    commit_ledger,
    complete_lineage,
    current_ledger,
    ledger_path,
    plan_sections,
    read_ledger,
    record_decision_park,
    record_revision,
    record_station_review,
    reset_revisions,
    section_for,
    write_ledger,
)
from cw.plan_ledger import _models as ledger_models
from cw.plan_ledger import _record as ledger_record
from cw.plan_ledger import _review as ledger_review
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import (
    FINDING_EVIDENCE_TEXT,
    PLAN_A,
    STATION,
)
from tests._shared.plan_ledger_builders import (
    make_reviewed_finding as _finding,
)
from tests._shared.review_builders import _make_finding
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig

PLAN_B = PLAN_A.replace("Add the widget.", "Add the gadget.")
PLAN_C = PLAN_A.replace("Add the widget.", "Add the sprocket.")
FINDING_SUMMARY_TEXT = "SUMMARY-TEXT-NOT-FOR-LOGS"


def _record(
    client: ClientConfig,
    plan: str = PLAN_A,
    *findings: ReviewedFinding,
    reviewed: bool = True,
    binding: bool = False,
    statuses: tuple[FindingStatusReport, ...] = (),
    settled_lines: tuple[SettledLine, ...] | None = None,
) -> PlanLedger:
    return record_station_review(
        client,
        ACME_TICKET,
        station=STATION,
        plan_text=plan,
        draft_fingerprint=compute_plan_draft_fingerprint(plan),
        findings=findings,
        reviewed=reviewed,
        binding=binding,
        statuses=statuses,
        settled_lines=settled_lines,
    )


def _reset(*records: LedgerFinding) -> tuple[LedgerFinding, ...]:
    """*records* as a new lineage carries them: markers and counters reset."""
    return tuple(
        record.model_copy(
            update={
                "last_transition_round": None,
                "last_dispute_round": None,
                "stuck_rounds": 0,
                "dispute_count": 0,
                "review_section_hash": None,
                "advisory_raised_at": None,
            }
        )
        for record in records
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


@pytest.mark.parametrize("active", [False, True])
def test_a_mapped_restatement_of_a_downgraded_gap_gates_when_the_bar_is_on(
    monkeypatch: pytest.MonkeyPatch, client: ClientConfig, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    downgraded = ReviewedFinding(
        finding=_make_finding(severity="MUST_FIX"), effective_severity="SHOULD_FIX"
    )
    restated = ReviewedFinding(finding=_make_finding(severity="MUST_FIX"))
    _record(client, PLAN_A, downgraded)
    ledger = _record(client, PLAN_A, restated)
    if active:
        assert len(ledger.findings) == 2
        assert blocking_gaps(ledger) == (ledger.findings[1],)
    else:
        assert len(ledger.findings) == 1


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


def test_an_unreadable_ledger_is_untrusted_invalid(client: ClientConfig) -> None:
    _record(client, PLAN_A)
    digest = queue_row().plan_ledger_digest
    assert digest is not None
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.unlink()
    path.mkdir()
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
    assert fresh.carried_obligations == _reset(*done.findings[:4])
    assert done.findings[1].last_transition_round == 2
    assert fresh.carried_obligations[1].status is FindingStatus.REOPENED
    assert _ids(fresh.findings) == [f"PF-{fresh.lineage_id[:8]}-1"]
    assert not ledger_path(ACME, ACME_TICKET, old_digest).exists()


def test_carried_records_survive_a_second_completion(client: ClientConfig) -> None:
    done = _seed_completed_lineage(client)
    second = _record(client, PLAN_C, _finding("new"))
    complete_lineage(client, ACME_TICKET)
    third = _record(client, PLAN_A)
    assert third.carried_obligations == _reset(*done.findings[:4], *second.findings)


def _decision_finding(summary: str) -> ReviewedFinding:
    return replace(_finding(summary), kind=FindingKind.DECISION)


def test_an_advisory_review_dates_each_new_decision(client: ClientConfig) -> None:
    before = datetime.now(UTC)
    _record(client, PLAN_A, _finding("gap"), _decision_finding("advisory?"))
    _record(client, PLAN_A, _decision_finding("binding?"), binding=True)
    dates = {r.summary: r.advisory_raised_at for r in _stored().findings}
    raised = dates.pop("advisory?")
    assert raised is not None
    assert before <= raised <= datetime.now(UTC)
    assert dates == {"gap": None, "binding?": None}


def test_a_carried_decision_loses_its_advisory_date(client: ClientConfig) -> None:
    (raised,) = _record(client, PLAN_A, _decision_finding("which?")).findings
    assert raised.advisory_raised_at is not None
    complete_lineage(client, ACME_TICKET)
    (carried,) = _record(client, PLAN_B).carried_obligations
    assert carried.id == raised.id
    assert carried.advisory_raised_at is None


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


def _status(
    finding_id: str, status: str, cause: str | None = None
) -> FindingStatusReport:
    return FindingStatusReport(finding_id, status, cause)


def _resolve_row(at: datetime) -> None:
    row = queue_row()
    resolution = OperatorResolution(text="go", recorded_at=at, actor="op", round=1)
    seed_queue([row.model_copy(update={"operator_resolutions": [resolution]})])


def _gap(summary: str = "gap") -> ReviewedFinding:
    return _finding(summary, "MUST_FIX")


def _deadlocked_by_disputes(client: ClientConfig) -> str:
    """A MUST_FIX gap whose dispute was held twice; returns its id."""
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    for evidence in ("not a gap", "still not a gap"):
        record_revision(
            client, ACME_TICKET, asked_ids=[gap.id], disputes={gap.id: evidence}
        )
        _record(client, PLAN_A, binding=True, statuses=(_status(gap.id, "open"),))
    return gap.id


def test_a_binding_review_of_the_same_draft_advances_the_round(
    client: ClientConfig,
) -> None:
    assert _record(client, PLAN_A, binding=True).round == 1
    assert _record(client, PLAN_A, binding=True).round == 2
    assert _record(client, PLAN_A).round == 2


def test_an_advisory_review_applies_no_status_and_counts_nothing(
    client: ClientConfig,
) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    advisory = _record(client, PLAN_A, statuses=(_status(gap.id, "resolved"),))
    (record,) = advisory.findings
    assert record.status is FindingStatus.OPEN
    assert record.stuck_rounds == 0
    assert advisory.round == 1
    assert advisory.pending_revision_ids == (gap.id,)


def test_record_revision_stores_pending_ids_and_dispute_evidence(
    client: ClientConfig,
) -> None:
    ledger = _record(client, PLAN_A, _gap("a"), _gap("b"), binding=True)
    first, second = _ids(ledger.findings)
    revised = record_revision(
        client, ACME_TICKET, asked_ids=[first, second], disputes={first: "why"}
    )
    assert revised.pending_revision_ids == (first, second)
    assert revised.findings[0].dispute_evidence == ("why",)
    assert revised.findings[0].dispute_count == 1
    assert revised.findings[1].dispute_count == 0
    assert _stored() == revised


def test_the_same_dispute_across_stored_rounds_deadlocks(client: ClientConfig) -> None:
    finding_id = _deadlocked_by_disputes(client)
    stored = _stored()
    assert stored.deadlocked_ids == (finding_id,)
    assert stored.deadlock_parked_at is not None
    assert stored.findings[0].dispute_count == 2


def test_a_deadlock_is_stamped_and_released_by_a_newer_resolution(
    client: ClientConfig,
) -> None:
    finding_id = _deadlocked_by_disputes(client)
    parked = _stored().deadlock_parked_at
    assert parked is not None
    _resolve_row(parked - timedelta(seconds=1))
    assert _record(client, PLAN_A).deadlocked_ids == (finding_id,)
    _resolve_row(parked + timedelta(seconds=1))
    released = _record(client, PLAN_A)
    assert released.deadlocked_ids == ()
    assert released.deadlock_parked_at is None
    (record,) = released.findings
    assert (record.dispute_count, record.stuck_rounds) == (0, 0)
    assert record.dispute_evidence == ("not a gap", "still not a gap")


def test_a_resolved_finding_clears_the_stamped_deadlock(client: ClientConfig) -> None:
    finding_id = _deadlocked_by_disputes(client)
    cleared = _record(
        client, PLAN_A, binding=True, statuses=(_status(finding_id, "resolved"),)
    )
    assert cleared.deadlocked_ids == ()
    assert cleared.deadlock_parked_at is None


def test_a_restated_resolved_finding_is_recorded_again(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    again = _record(
        client, PLAN_A, _gap(), binding=True, statuses=(_status(gap.id, "resolved"),)
    )
    assert len(again.findings) == 2
    assert again.findings[1].status is FindingStatus.OPEN
    assert again.findings[1].source_key == gap.source_key


def test_a_new_lineage_drops_resolved_carried_history(client: ClientConfig) -> None:
    (should,) = _record(client, PLAN_A, _finding("later")).findings
    complete_lineage(client, ACME_TICKET)
    second = _record(
        client, PLAN_B, binding=True, statuses=(_status(should.id, "resolved"),)
    )
    assert second.carried_obligations[0].status is FindingStatus.RESOLVED
    complete_lineage(client, ACME_TICKET)
    third = _record(client, PLAN_C)
    assert third.carried_obligations == ()


def test_a_carried_record_is_transitionable_in_a_new_lineage(
    client: ClientConfig,
) -> None:
    (should,) = _record(client, PLAN_A, _finding("later")).findings
    record_revision(client, ACME_TICKET, asked_ids=[], disputes={should.id: "why"})
    _move(_stored(), should.id, "open", "open")
    marked = _stored().findings[0]
    assert (marked.last_transition_round, marked.last_dispute_round) == (1, 1)
    complete_lineage(client, ACME_TICKET)
    seen = current_ledger(client, ACME_TICKET)
    (carried,) = seen.carried_obligations
    assert carried == _reset(marked)[0]
    assert carried.dispute_evidence == ("why",)
    _record(client, PLAN_B, binding=True, statuses=(_status(should.id, "open"),))
    record_revision(client, ACME_TICKET, asked_ids=[], disputes={should.id: "again"})
    complete_lineage(client, ACME_TICKET)
    third = _record(
        client, PLAN_C, binding=True, statuses=(_status(should.id, "resolved"),)
    )
    assert third.carried_obligations[0].status is FindingStatus.RESOLVED


def test_a_duplicated_reopening_is_still_recorded(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    resolved = _record(
        client, PLAN_A, binding=True, statuses=(_status(gap.id, "resolved"),)
    )
    after = _record(
        client,
        PLAN_A,
        binding=True,
        reviewed=False,
        statuses=(
            _status(gap.id, "resolved"),
            _status(gap.id, "reopened", "broke again"),
        ),
    )
    assert after.findings[0].status is FindingStatus.REOPENED
    assert after.findings[0].reopen_evidence == "broke again"
    assert after.reviewed_sections == resolved.reviewed_sections


def test_reviewed_sections_change_only_on_a_valid_binding_review(
    client: ClientConfig,
) -> None:
    assert _record(client, PLAN_A).reviewed_sections == ()
    assert _record(client, PLAN_A, binding=True, reviewed=False).reviewed_sections == ()
    baseline = _record(client, PLAN_A, binding=True).reviewed_sections
    assert baseline == plan_sections(PLAN_A)
    assert _record(client, PLAN_B).reviewed_sections == baseline
    assert _record(client, PLAN_B, binding=True).reviewed_sections == plan_sections(
        PLAN_B
    )


def test_a_same_draft_repeat_is_dropped_only_when_it_adds_nothing(
    client: ClientConfig,
) -> None:
    first = _record(client, PLAN_A, _finding("x"))
    assert len(_record(client, PLAN_A, _finding("x")).findings) == 1
    worse = _record(client, PLAN_A, _gap("x"))
    assert [r.original_severity for r in worse.findings] == ["SHOULD_FIX", "MUST_FIX"]
    decision = ReviewedFinding(
        finding=_make_finding(
            summary="x", severity="MUST_FIX", file=".cw/plan.md", line_start=3
        ),
        kind=FindingKind.DECISION,
    )
    assert len(_record(client, PLAN_A, decision).findings) == 3
    assert first.findings[0] == worse.findings[0]
    complete_lineage(client, ACME_TICKET)
    upward = _record(client, PLAN_B, _finding("y"), _gap("y"))
    assert len(upward.findings) == 2
    complete_lineage(client, ACME_TICKET)
    downward = _record(client, PLAN_C, _gap("z"), _finding("z"))
    assert len(downward.findings) == 1


def test_a_restatement_after_a_revision_gets_a_second_id(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    again = _record(
        client, PLAN_B, _gap(), binding=True, statuses=(_status(gap.id, "open"),)
    )
    first, second = again.findings
    assert first.id != second.id
    assert blocking_gaps(again) == (first, second)
    resolved = _record(
        client,
        PLAN_B,
        binding=True,
        statuses=(_status(first.id, "resolved"), _status(second.id, "open")),
    )
    assert blocking_gaps(resolved) == (resolved.findings[1],)


def test_a_worse_restatement_after_a_revision_gates_under_a_second_id(
    client: ClientConfig,
) -> None:
    (should,) = _record(client, PLAN_A, _finding("x"), binding=True).findings
    again = _record(
        client, PLAN_B, _gap("x"), binding=True, statuses=(_status(should.id, "open"),)
    )
    old, new = again.findings
    assert old.original_severity == "SHOULD_FIX"
    assert blocking_gaps(again) == (new,)


def test_a_restated_record_only_finding_is_recorded_again(
    client: ClientConfig,
) -> None:
    first = _record(client, PLAN_A, _gap())
    legacy = first.model_copy(
        update={
            "findings": tuple(
                r.model_copy(update={"record_only": True}) for r in first.findings
            )
        }
    )
    digest = write_ledger(legacy)
    seed_queue([queue_row().model_copy(update={"plan_ledger_digest": digest})])
    again = _record(client, PLAN_A, _gap())
    assert len(again.findings) == 2
    assert blocking_gaps(again) == (again.findings[1],)


# --- the Claude lane's revision count and folded park (RFC 0024 P8) -----------


def _decision(summary: str = "pick one") -> ReviewedFinding:
    return ReviewedFinding(
        finding=_make_finding(severity="MUST_FIX", summary=summary),
        kind=FindingKind.DECISION,
    )


def _count_commits(monkeypatch: pytest.MonkeyPatch) -> list[PlanLedger]:
    commits: list[PlanLedger] = []
    real = ledger_record.commit_ledger

    def spy(ledger: PlanLedger, *, expected_digest: str | None) -> str:
        commits.append(ledger)
        return real(ledger, expected_digest=expected_digest)

    monkeypatch.setattr(ledger_record, "commit_ledger", spy)
    return commits


def _record_with(
    client: ClientConfig,
    hook: Callable[[PlanLedger], ParkDirective | None] | None,
    *findings: ReviewedFinding,
    binding: bool = True,
) -> PlanLedger:
    return record_station_review(
        client,
        ACME_TICKET,
        station=STATION,
        plan_text=PLAN_A,
        draft_fingerprint=compute_plan_draft_fingerprint(PLAN_A),
        findings=findings,
        reviewed=True,
        binding=binding,
        park_when=hook,
    )


def test_record_revision_counts_unless_told_not_to(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    counted = record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    assert counted.revisions_used == 1
    uncounted = record_revision(
        client, ACME_TICKET, asked_ids=[gap.id], disputes={}, count_revision=False
    )
    assert uncounted.revisions_used == 1
    assert uncounted.revision == counted.revision + 1
    assert _stored().revisions_used == 1


def test_reset_revisions_zeroes_the_count(client: ClientConfig) -> None:
    assert reset_revisions(client, ACME_TICKET) is None
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    reset = reset_revisions(client, ACME_TICKET)
    assert reset is not None
    assert reset.revisions_used == 0
    assert _stored() == reset


def test_a_reset_directive_lands_in_the_review_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    seen: list[int] = []

    def hook(ledger: PlanLedger) -> ParkDirective:
        seen.append(ledger.revisions_used)
        return ParkDirective()

    before = _stored()
    commits = _count_commits(monkeypatch)
    stored = _record_with(client, hook)
    assert seen == [1]
    assert len(commits) == 1
    assert stored.revisions_used == 0
    assert stored.decision_park is None
    assert stored.revision == before.revision + 1
    assert _stored() == stored


def test_a_park_directive_stores_the_park_in_the_same_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = _record(client, PLAN_A, _decision("a"), _decision("b"), binding=True)
    ids = tuple(record.id for record in seed.findings)
    commits = _count_commits(monkeypatch)
    first = _record_with(client, lambda _l: ParkDirective(decision_ids=ids))
    assert len(commits) == 1
    assert first.decision_park is not None
    assert first.decision_park.ordinal == 1
    assert first.decision_park.finding_ids == ids
    assert first.revision == seed.revision + 1
    second = _record_with(client, lambda _l: ParkDirective(decision_ids=ids[:1]))
    assert second.decision_park is not None
    assert second.decision_park.ordinal == 2
    assert second.decision_park.finding_ids == ids[:1]
    assert len(commits) == 2


def test_no_directive_and_advisory_records_leave_the_count(
    client: ClientConfig,
) -> None:
    (gap,) = _record(client, PLAN_A, _gap(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    assert _record_with(client, lambda _l: None).revisions_used == 1
    calls: list[PlanLedger] = []

    def hook(ledger: PlanLedger) -> ParkDirective:
        calls.append(ledger)
        return ParkDirective()

    advisory = _record_with(client, hook, binding=False)
    assert calls == []
    assert advisory.revisions_used == 1


# --- settled-line stamps (#4395) ------------------------------------------------

_STAMPS = (SettledLine(entry="A1: ADOPTED", source="row:1"),)


def test_passed_settled_lines_are_stored(client: ClientConfig) -> None:
    stored = _record(client, PLAN_A, binding=True, settled_lines=_STAMPS)
    assert stored.settled_lines == _STAMPS
    assert _stored().settled_lines == _STAMPS


def test_a_record_without_settled_lines_keeps_the_stored_stamps(
    client: ClientConfig,
) -> None:
    _record(client, PLAN_A, binding=True, settled_lines=_STAMPS)
    assert _record(client, PLAN_B, binding=True).settled_lines == _STAMPS
    assert _stored().settled_lines == _STAMPS


def test_an_advisory_record_that_only_stamps_commits(client: ClientConfig) -> None:
    first = _record(client, PLAN_A, binding=True)
    stamped = _record(client, PLAN_A, settled_lines=_STAMPS)
    assert stamped.revision == first.revision + 1
    assert _stored().settled_lines == _STAMPS


def test_a_codex_decision_park_drops_the_stamps(client: ClientConfig) -> None:
    (gap,) = _record(
        client, PLAN_A, _gap(), binding=True, settled_lines=_STAMPS
    ).findings
    parked = record_decision_park(client, ACME_TICKET, ordinal=1, finding_ids=[gap.id])
    assert parked.settled_lines is None
    assert _stored().settled_lines is None
