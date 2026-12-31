"""Tests for cw.plan_ledger._review: the review round state machine (#4254)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cw.plan_ledger import (
    DecisionPark,
    FindingKind,
    FindingStatus,
    FindingStatusReport,
    LedgerFinding,
    PlanLedger,
    PlanSection,
    apply_statuses,
    approval_pending,
    blocking_gaps,
    changed_sections,
    deadlocked,
    duplicated_reopenings,
    ignored_statuses,
    in_delta,
    open_decisions,
    open_ids,
    park_items,
    plan_sections,
    record_section,
    release_deadlock,
    reopenable_ids,
    section_for,
    settle_round,
    status_errors,
)
from cw.plan_ledger import _review as ledger_review
from cw.plan_ledger._review import STUCK_ROUND_LIMIT
from tests.test_plan_ledger_models import _ledger, _record

PLAN_FILE = ".cw/plan.md"
PLAN = (
    "# Plan\n"  # 1
    "\n"  # 2
    "## Summary\n"  # 3
    "\n"  # 4
    "Add the widget.\n"  # 5
    "\n"  # 6
    "## Files Modified\n"  # 7
    "\n"  # 8
    "- src/cw/widget.py\n"  # 9
)
EDITED = PLAN.replace("Add the widget.", "Add the gadget.")
OPEN_1 = "PF-aaaaaaaa-1"
OPEN_2 = "PF-aaaaaaaa-2"
DONE = "PF-aaaaaaaa-3"
CARRIED = "PF-bbbbbbbb-1"
CARRIED_DONE = "PF-bbbbbbbb-2"


def _anchored(finding_id: str, line: int = 5, **updates: object) -> LedgerFinding:
    section = section_for(PLAN, file=PLAN_FILE, line=line)
    data: dict[str, object] = {
        "line_start": line,
        "section_heading": section.heading,
        "section_hash": section.sha256,
        "original_severity": "MUST_FIX",
        "effective_severity": updates.get("original_severity", "MUST_FIX"),
    }
    data.update(updates)
    return _record(finding_id, **data)


def _status(
    finding_id: str, status: str, cause: str | None = None
) -> FindingStatusReport:
    return FindingStatusReport(finding_id, status, cause)


def _full() -> PlanLedger:
    """Two open, one resolved, one open carried, one resolved carried."""
    return _ledger(
        _anchored(OPEN_1),
        _anchored(OPEN_2),
        _anchored(DONE, status="resolved"),
        carried_obligations=(
            _record(CARRIED),
            _record(CARRIED_DONE, status="resolved"),
        ),
        reviewed_sections=plan_sections(PLAN),
        round=2,
    )


def _valid() -> tuple[FindingStatusReport, ...]:
    return (
        _status(OPEN_1, "open"),
        _status(OPEN_2, "resolved"),
        _status(CARRIED, "open"),
    )


# --- status validation -------------------------------------------------------


def test_the_exact_status_set_passes() -> None:
    assert status_errors(_full(), _valid()) == ()


def test_sets() -> None:
    ledger = _full()
    assert open_ids(ledger) == (OPEN_1, OPEN_2, CARRIED)
    assert reopenable_ids(ledger) == (DONE,)


@pytest.mark.parametrize(
    ("reports", "fragment"),
    [
        ((_status(OPEN_1, "open"), _status(CARRIED, "open")), f"{OPEN_2}: no status"),
        (
            (*_valid(), _status(OPEN_1, "open")),
            f"{OPEN_1}: status given 2 times",
        ),
        ((*_valid(), _status("PF-zzzzzzzz-9", "open")), "1 status(es) name ids"),
        (
            (_status(OPEN_1, "bogus"), *_valid()[1:]),
            f"{OPEN_1}: an open id needs open or resolved",
        ),
        (
            (_status(OPEN_1, "reopened", "x"), *_valid()[1:]),
            f"{OPEN_1}: an open id needs open or resolved",
        ),
        ((*_valid(), _status(DONE, "open")), f"{DONE}: a resolved id takes"),
        (
            (*_valid(), _status(CARRIED_DONE, "reopened", "x")),
            f"{CARRIED_DONE}: a resolved id takes",
        ),
        ((_status(OPEN_1, "open"), _status(OPEN_2, "open")), f"{CARRIED}: no status"),
    ],
)
def test_invalid_statuses_are_reported(
    reports: tuple[FindingStatusReport, ...], fragment: str
) -> None:
    errors = status_errors(_full(), reports)
    assert any(fragment in error for error in errors), errors


def test_unlisted_ids_are_counted_not_echoed() -> None:
    errors = status_errors(_full(), (*_valid(), _status("SECRET-ID", "open")))
    assert not any("SECRET-ID" in error for error in errors)


def test_a_single_resolved_on_a_resolved_id_is_ignored_not_an_error() -> None:
    reports = (*_valid(), _status(DONE, "resolved"), _status(CARRIED_DONE, "resolved"))
    assert status_errors(_full(), reports) == ()
    assert ignored_statuses(_full(), reports) == (DONE, CARRIED_DONE)


def test_resolved_and_reopened_on_one_id_is_a_duplicate() -> None:
    reports = (
        *_valid(),
        _status(DONE, "resolved"),
        _status(DONE, "reopened", "broke"),
        _status(OPEN_1, "resolved"),
    )
    errors = status_errors(_full(), reports)
    assert f"{DONE}: status given 2 times" in errors
    assert f"{OPEN_1}: status given 2 times" in errors
    assert ignored_statuses(_full(), reports) == ()
    assert duplicated_reopenings(_full(), reports) == (reports[4],)


# --- applying statuses ---------------------------------------------------------


def test_ids_close_separately() -> None:
    applied = apply_statuses(_full(), _valid(), plan_text=PLAN)
    status = {r.id: r.status for r in (*applied.findings, *applied.carried_obligations)}
    assert status[OPEN_1] is FindingStatus.OPEN
    assert status[OPEN_2] is FindingStatus.RESOLVED
    assert status[CARRIED] is FindingStatus.OPEN


def _reopened(plan_text: str, cause: str | None) -> LedgerFinding:
    reports = (*_valid(), _status(DONE, "reopened", cause))
    applied = apply_statuses(_full(), reports, plan_text=plan_text)
    return next(r for r in applied.findings if r.id == DONE)


def test_a_causally_justified_reopening_gates() -> None:
    record = _reopened(PLAN, "the edit to Files Modified broke it")
    assert record.status is FindingStatus.REOPENED
    assert record.reopen_evidence == "the edit to Files Modified broke it"
    assert not record.outside_delta
    assert record.effective_severity == "MUST_FIX"


def test_a_reopening_in_a_changed_section_gates() -> None:
    record = _reopened(EDITED, None)
    assert record.reopen_evidence == "reopened: section changed"
    assert not record.outside_delta


def test_a_reopening_without_cause_is_should_fix_and_does_not_gate() -> None:
    record = _reopened(PLAN, None)
    assert record.status is FindingStatus.REOPENED
    assert record.outside_delta
    assert record.effective_severity == "SHOULD_FIX"
    assert record.reopen_evidence == "reopened without a cited cause"
    reports = (*_valid(), _status(DONE, "reopened"))
    assert record not in blocking_gaps(apply_statuses(_full(), reports, plan_text=PLAN))


def test_a_justified_reopening_restores_a_delta_downgrade() -> None:
    ledger = _ledger(
        _anchored(
            DONE, status="resolved", outside_delta=True, effective_severity="SHOULD_FIX"
        ),
        reviewed_sections=plan_sections(PLAN),
    )
    applied = apply_statuses(
        ledger, (_status(DONE, "reopened", "why"),), plan_text=PLAN
    )
    (record,) = applied.findings
    assert record.effective_severity == "MUST_FIX"
    assert record in blocking_gaps(applied)


# --- the delta basis -------------------------------------------------------------


SUMMARY = section_for(PLAN, file=PLAN_FILE, line=5)
CHANGED = section_for(EDITED, file=PLAN_FILE, line=5)
BASELINE = plan_sections(PLAN)
PREAMBLE = plan_sections(PLAN)[0]


@pytest.mark.parametrize(
    ("baseline", "section", "cause", "mechanical", "expected"),
    [
        ((), SUMMARY, None, False, True),  # first pass
        ((), None, None, False, True),  # first pass, unanchored
        (BASELINE, CHANGED, None, False, True),  # changed section
        (BASELINE, PlanSection(None, "0" * 64), None, False, True),  # changed preamble
        (BASELINE, PREAMBLE, None, False, False),  # unchanged preamble
        (BASELINE, SUMMARY, None, False, False),  # unchanged, no cause
        (BASELINE, SUMMARY, "  ", False, False),  # blank cause
        (BASELINE, SUMMARY, "an edit broke it", False, True),  # with cause
        (BASELINE, None, None, False, False),  # unanchored or source file
        (BASELINE, None, "why", False, True),  # unanchored with cause
        (BASELINE, SUMMARY, None, True, True),  # citation on unchanged text
        (BASELINE, None, None, True, True),  # citation unanchored
    ],
)
def test_in_delta(
    baseline: tuple[PlanSection, ...],
    section: PlanSection | None,
    cause: str | None,
    mechanical: bool,
    expected: bool,
) -> None:
    assert in_delta(baseline, section, cause, mechanical=mechanical) is expected


def test_a_moved_heading_is_not_changed() -> None:
    ledger = _ledger(reviewed_sections=BASELINE)
    moved = (
        "# Plan\n\n## Files Modified\n\n- src/cw/widget.py\n\n"
        "## Summary\n\nAdd the widget.\n"
    )
    assert changed_sections(ledger, moved) == ((), ())


def test_a_deleted_heading_is_listed_as_deleted() -> None:
    ledger = _ledger(reviewed_sections=BASELINE)
    dropped = PLAN.replace("## Files Modified\n\n- src/cw/widget.py\n", "")
    renamed = EDITED.replace("# Plan", "# Plan v2")
    assert changed_sections(ledger, dropped) == ((), ("## Files Modified",))
    assert changed_sections(ledger, renamed) == (("(preamble)", "## Summary"), ())
    assert changed_sections(_ledger(), EDITED) == ((), ())


def test_a_finding_under_a_deleted_heading_restarts_its_stuck_count() -> None:
    record = _anchored(OPEN_1, stuck_rounds=1, review_section_hash=SUMMARY.sha256)
    ledger = _ledger(record, pending_revision_ids=(OPEN_1,))
    dropped = PLAN.replace("## Summary\n\nAdd the widget.\n\n", "")
    (settled,) = settle_round(ledger, dropped).findings
    assert settled.stuck_rounds == 1
    assert settled.review_section_hash != SUMMARY.sha256


# --- record_section ------------------------------------------------------------


def test_repeated_headings_match_by_hash_first() -> None:
    plan = "## Notes\n\nfirst\n\n## Notes\n\nsecond\n"
    second = section_for(plan, file=PLAN_FILE, line=7)
    record = _record(
        OPEN_1, line_start=7, section_heading="## Notes", section_hash=second.sha256
    )
    assert record_section(record, plan) == second
    gone = plan.replace("second", "third")
    assert record_section(record, gone) == plan_sections(gone)[0]


def test_a_preamble_record_follows_the_preamble() -> None:
    record = _anchored(OPEN_1, line=1, stuck_rounds=1)
    record = record.model_copy(update={"review_section_hash": PREAMBLE.sha256})
    assert record.section_heading is None
    assert record_section(record, EDITED) == PREAMBLE
    ledger = _ledger(record, pending_revision_ids=(OPEN_1,))
    (settled,) = settle_round(ledger, EDITED).findings
    assert settled.stuck_rounds == STUCK_ROUND_LIMIT


def test_unanchored_and_deleted_heading_records_have_no_section() -> None:
    assert record_section(_record(OPEN_1), PLAN) is None
    assert (
        record_section(_record(OPEN_1, file="src/cw/x.py", line_start=3), PLAN) is None
    )
    gone = _record(OPEN_1, line_start=5, section_heading="## Gone")
    assert record_section(gone, PLAN) is None


# --- gating ----------------------------------------------------------------------


@pytest.mark.parametrize("active", [False, True])
def test_gating_severity_follows_the_rule_bar(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    record = _anchored(OPEN_1, effective_severity="SHOULD_FIX")
    assert ledger_review.gating_severity(record) == (
        "SHOULD_FIX" if active else "MUST_FIX"
    )


@pytest.mark.parametrize("active", [False, True])
def test_a_rule_downgrade_gates_only_while_the_bar_is_off(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    record = _anchored(OPEN_1, effective_severity="SHOULD_FIX")
    ledger = _ledger(record)
    assert blocking_gaps(ledger) == (() if active else (record,))
    assert approval_pending(ledger) is (not active)


@pytest.mark.parametrize("active", [False, True])
def test_a_mapped_must_fix_gates_in_both_states(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    record = _anchored(OPEN_1, rule_id="C2.1")
    assert blocking_gaps(_ledger(record)) == (record,)


@pytest.mark.parametrize("active", [False, True])
def test_a_delta_downgrade_does_not_gate(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    record = _anchored(OPEN_1, effective_severity="SHOULD_FIX", outside_delta=True)
    assert blocking_gaps(_ledger(record)) == ()


def test_decisions_and_carried_gaps_are_not_blocking_gaps() -> None:
    decision = _anchored(OPEN_1, kind=FindingKind.DECISION)
    carried = _anchored(CARRIED)
    carried_decision = _record(CARRIED_DONE, kind=FindingKind.DECISION)
    ledger = _ledger(decision, carried_obligations=(carried, carried_decision))
    assert blocking_gaps(ledger) == ()
    assert open_decisions(ledger) == (decision, carried_decision)


def test_record_only_records_are_in_no_set() -> None:
    legacy = _anchored(OPEN_1, record_only=True)
    legacy_decision = _anchored(OPEN_2, record_only=True, kind=FindingKind.DECISION)
    legacy_done = _anchored(DONE, record_only=True, status="resolved")
    ledger = _ledger(legacy, legacy_decision, legacy_done)
    assert open_ids(ledger) == ()
    assert reopenable_ids(ledger) == ()
    assert blocking_gaps(ledger) == ()
    assert open_decisions(ledger) == ()
    assert ignored_statuses(ledger, (_status(DONE, "resolved"),)) == ()
    assert status_errors(ledger, ()) == ()


def test_approval_pending() -> None:
    gap = _anchored(OPEN_1)
    should = _anchored(OPEN_1, original_severity="SHOULD_FIX")
    decision = _anchored(OPEN_1, kind=FindingKind.DECISION, original_severity="NIT")
    assert approval_pending(_ledger(gap))
    assert approval_pending(_ledger(decision))
    assert not approval_pending(_ledger(should))
    assert not approval_pending(_ledger(gap, completed=True))


# --- deadlock --------------------------------------------------------------------


def _review(ledger: PlanLedger, plan_text: str, *, revised: bool = True) -> PlanLedger:
    pending = (OPEN_1,) if revised else ()
    return settle_round(
        ledger.model_copy(update={"pending_revision_ids": pending}), plan_text
    )


def test_two_post_revision_reviews_of_an_unchanged_section_deadlock() -> None:
    once = _review(_ledger(_anchored(OPEN_1)), PLAN)
    assert once.findings[0].stuck_rounds == 1
    assert deadlocked(once) == ()
    assert once.pending_revision_ids == ()
    assert once.reviewed_sections == plan_sections(PLAN)
    twice = _review(once, PLAN)
    assert deadlocked(twice) == twice.findings


def test_a_section_change_resets_the_stuck_count() -> None:
    once = _review(_ledger(_anchored(OPEN_1)), PLAN)
    changed = _review(once, EDITED)
    assert changed.findings[0].stuck_rounds == 1
    unrevised = _review(once, EDITED, revised=False)
    assert unrevised.findings[0].stuck_rounds == 0
    assert unrevised.findings[0].review_section_hash is None


def test_a_non_post_revision_review_does_not_count() -> None:
    once = _review(_ledger(_anchored(OPEN_1)), PLAN)
    unrevised = _review(once, PLAN, revised=False)
    assert unrevised.findings[0].stuck_rounds == 1
    assert deadlocked(unrevised) == ()


def test_a_dispute_held_twice_deadlocks() -> None:
    assert deadlocked(_ledger(_anchored(OPEN_1, dispute_count=1))) == ()
    held = _anchored(OPEN_1, dispute_count=2)
    assert deadlocked(_ledger(held)) == (held,)


@pytest.mark.parametrize("active", [False, True])
def test_a_downgraded_gap_deadlocks_only_while_the_bar_is_off(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    held = _anchored(OPEN_1, effective_severity="SHOULD_FIX", dispute_count=2)
    assert deadlocked(_ledger(held)) == (() if active else (held,))


def test_a_should_fix_never_deadlocks() -> None:
    should = _anchored(
        OPEN_1, original_severity="SHOULD_FIX", dispute_count=5, stuck_rounds=5
    )
    assert deadlocked(_ledger(should)) == ()


PARKED = datetime(2026, 12, 1, tzinfo=UTC)


def _parked() -> PlanLedger:
    stuck = _anchored(
        OPEN_1,
        stuck_rounds=2,
        dispute_count=2,
        dispute_evidence=("a", "b"),
        review_section_hash=SUMMARY.sha256,
    )
    return _ledger(stuck, deadlocked_ids=(OPEN_1,), deadlock_parked_at=PARKED)


def test_a_newer_resolution_releases_the_deadlock() -> None:
    released = release_deadlock(_parked(), [PARKED + timedelta(seconds=1)])
    (record,) = released.findings
    assert (record.stuck_rounds, record.dispute_count) == (0, 0)
    assert record.review_section_hash is None
    assert record.dispute_evidence == ("a", "b")
    assert released.deadlocked_ids == ()
    assert released.deadlock_parked_at is None


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(seconds=-1)])
def test_an_older_or_equal_resolution_does_nothing(offset: timedelta) -> None:
    parked = _parked()
    assert release_deadlock(parked, [PARKED + offset]) is parked
    assert release_deadlock(_ledger(), [PARKED]) == _ledger()


@pytest.mark.parametrize(
    ("finding_ids", "missing", "answered"),
    [
        ((CARRIED, OPEN_1), (), False),
        ((DONE, OPEN_2), (), False),
        ((DONE, CARRIED_DONE), (), True),
        (("PF-cccccccc-1", OPEN_1), ("PF-cccccccc-1",), False),
    ],
    ids=["ledger-order-ignored", "partly-answered", "answered", "missing"],
)
def test_park_items_keep_the_parks_own_numbering(
    finding_ids: tuple[str, ...], missing: tuple[str, ...], answered: bool
) -> None:
    decisions = {"kind": "decision"}
    ledger = _ledger(
        _anchored(OPEN_1, **decisions),
        _anchored(OPEN_2, **decisions),
        _anchored(DONE, status="resolved", **decisions),
        carried_obligations=(
            _record(CARRIED, **decisions),
            _record(CARRIED_DONE, status="resolved", **decisions),
        ),
    )
    park = DecisionPark(
        ordinal=1, parked_at=datetime(2026, 11, 1, tzinfo=UTC), finding_ids=finding_ids
    )
    items = park_items(ledger, park)
    assert [record.id for record in items.records] == [
        i for i in finding_ids if i not in missing
    ]
    assert items.missing == missing
    assert items.answered is answered
