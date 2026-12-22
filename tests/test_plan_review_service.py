"""Tests for cw.plan_review._service: the Claude-native ledger service (RFC 0024 P8).

Every test runs against the real ledger store and a seeded ``acme``/``ACM-1``
row. Reviewer messages are built here as ``PlanReviewerDocument`` JSON (the
shape ``tests/_tool_fakes.station_findings_doc`` writes for the codex lane).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from cw.exceptions import CwError
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import LeadingBlock, render_leading_block, settled_line
from cw.plan_ledger import (
    FindingKind,
    FindingStatus,
    LedgerError,
    PlanLedger,
    current_ledger,
    open_obligations,
    read_ledger,
    record_revision,
)
from cw.plan_ledger import _record as ledger_record
from cw.plan_ledger import _review as ledger_review
from cw.plan_review import (
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_DISPUTE_IGNORED_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
    Disposition,
    NextAction,
    PlanDispute,
    RevisionDisputes,
    SoundnessFinding,
    SoundnessInput,
    VerdictReason,
    decision_park_heading,
    next_action,
    parse_item_id,
)
from cw.plan_review import _service as service
from cw.plan_review._instructions import PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS
from cw.plan_review._quotes import QuoteVerdicts, UnmatchedQuote
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import PLAN_A
from tests._ticket_view_helpers import ACME_TICKET, make_task, queue_row, seed_queue

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig
    from cw.plan_review import LedgerVerdict

PLAN_B = PLAN_A.replace("Add the widget.", "Add the gadget.")
PLAN_C = PLAN_A.replace("Add the widget.", "Add the sprocket.")
PLAN_D = PLAN_A.replace("Add the widget.", "Add the flange.")
PLAN_E = PLAN_A.replace("Add the widget.", "Add the gear.")
_ROLE = "Plan Reviewer"


@pytest.fixture
def client(tmp_path: Path) -> ClientConfig:
    seed_queue([make_task()])
    return client_config(tmp_path)


def _finding(summary: str = "gap one", **fields: object) -> dict[str, object]:
    data: dict[str, object] = {
        "severity": "MUST_FIX",
        "file": ".cw/plan.md",
        "line_start": None,
        "line_end": None,
        "summary": summary,
        "consequence": "the plan would mislead the implementer",
        "suggested_fix": "revise the plan section",
        "evidence": "the plan text",
        "confidence": "HIGH",
    }
    data.update(fields)
    return data


def _binding_gap() -> dict[str, object]:
    return _finding(
        "Missing widget tests",
        check="2",
        rule_id="C2.1",
        rule_evidence="Files Modified lists src/cw/widget.py but no test file.",
        suggested_fix="List tests/test_widget.py in Files Modified.",
    )


def _decision(summary: str = "Which store holds the widget?") -> dict[str, object]:
    return _finding(summary, kind="decision")


def _message(
    *findings: dict[str, object],
    statuses: dict[str, str] | None = None,
    **fields: object,
) -> str:
    doc: dict[str, object] = {
        "reviewer_role": _ROLE,
        "status": "ok",
        "detail": "checked the plan against the ticket",
        "findings": list(findings),
        "statuses": [
            {"id": finding_id, "status": status, "cause": None}
            for finding_id, status in (statuses or {}).items()
        ],
    }
    doc.update(fields)
    return json.dumps(doc)


def _record(
    client: ClientConfig, message: str, plan: str = PLAN_A, **kwargs: Any
) -> LedgerVerdict:
    return service.record_review(
        client,
        ACME_TICKET,
        plan_text=plan,
        message=message,
        source=service.SOURCE_FILE,
        **kwargs,
    )


def _stored() -> PlanLedger:
    stored = read_ledger(queue_row())
    assert stored is not None
    return stored


def _open_ids(kind: FindingKind | None = None) -> dict[str, str]:
    return {
        record.id: "open"
        for record in _stored().findings
        if record.status is not FindingStatus.RESOLVED
        and (kind is None or record.kind is kind)
    }


def _commits(monkeypatch: pytest.MonkeyPatch) -> list[PlanLedger]:
    commits: list[PlanLedger] = []
    real = ledger_record.commit_ledger

    def spy(ledger: PlanLedger, *, expected_digest: str | None) -> str:
        commits.append(ledger)
        return real(ledger, expected_digest=expected_digest)

    monkeypatch.setattr(ledger_record, "commit_ledger", spy)
    return commits


def _revise_to(client: ClientConfig, plans: list[str]) -> LedgerVerdict:
    """Revise once per plan in *plans*, keeping every finding open each time."""
    verdict = _record(client, _message(_binding_gap()))
    for plan in plans:
        assert verdict.action is Disposition.REVISE
        service.revise_round(client, ACME_TICKET, None)
        verdict = _record(client, _message(statuses=_open_ids()), plan)
    return verdict


# --- record: binding, advisory, assessment ------------------------------------


def test_a_binding_gap_asks_for_a_revision(client: ClientConfig) -> None:
    verdict = _record(client, _message(_binding_gap()))
    stored = _stored()
    (record,) = stored.findings
    assert verdict.action is Disposition.REVISE
    assert verdict.reason is VerdictReason.OPEN_GAPS
    assert verdict.ids == verdict.asked_ids == [record.id]
    assert verdict.comment.startswith(f"### {_ROLE} — MUST_FIX\n\n- {_ROLE} [MUST_FIX]")
    assert verdict.revisions_used == 0
    assert verdict.round == stored.round == 1
    assert record.original_severity == "MUST_FIX"
    assert record.effective_severity == "MUST_FIX"
    assert record.rule_id == "C2.1"
    assert not any(
        t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX) for t in verdict.friction
    )
    assert stored.reviewed


@pytest.mark.parametrize("active", [False, True])
def test_a_rule_downgrade_asks_for_a_revision_only_while_the_bar_is_off(
    monkeypatch: pytest.MonkeyPatch, client: ClientConfig, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    verdict = _record(client, _message(_finding()))
    (record,) = _stored().findings
    if active:
        assert verdict.action is Disposition.PROCEED
        assert verdict.reason is VerdictReason.CLEAN
        assert verdict.marker
        assert verdict.ids == []
        assert service.close_round(client, ACME_TICKET).completed
    else:
        assert verdict.action is Disposition.REVISE
        assert verdict.reason is VerdictReason.OPEN_GAPS
    assert any(
        t.startswith("plan rule downgrade: ")
        and t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
        for t in verdict.friction
    )
    assert record.effective_severity == "SHOULD_FIX"
    assert record in open_obligations(_stored())


def test_an_advisory_record_never_gates(client: ClientConfig) -> None:
    verdict = _record(client, _message(_binding_gap()), advisory=True)
    assert verdict.action is Disposition.PROCEED
    assert verdict.reason is VerdictReason.ADVISORY
    assert len(verdict.open_findings) == 1
    assert verdict.comment == ""
    assert verdict.ids == verdict.asked_ids == []


def test_missing_null_and_unknown_plan_fields_are_normalized(
    client: ClientConfig,
) -> None:
    message = _message(
        _finding("nulls", check=None, category=None, rule_id=None, kind=None),
        _finding("unknowns", check=9, category=["x"], rule_id={}, kind="other"),
        _finding("missing"),
    )
    verdict = _record(client, message)
    assert verdict.action is Disposition.PROCEED
    assert {record.effective_severity for record in _stored().findings} == {
        "SHOULD_FIX"
    }
    assert {record.kind for record in _stored().findings} == {FindingKind.GAP}


def test_a_clean_review_proceeds_and_close_completes(client: ClientConfig) -> None:
    verdict = _record(client, _message())
    assert verdict.action is Disposition.PROCEED
    assert verdict.reason is VerdictReason.CLEAN
    assert verdict.marker is not None
    assert verdict.marker.startswith("<!-- plan-spec-reviewed: ")
    receipt = service.close_round(client, ACME_TICKET)
    assert receipt.completed
    assert _stored().completed


def test_an_already_resolved_status_is_an_ignored_token(client: ClientConfig) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    service.revise_round(client, ACME_TICKET, None)
    _record(client, _message(statuses={finding_id: "resolved"}), PLAN_B)
    verdict = _record(client, _message(statuses={finding_id: "resolved"}), PLAN_C)
    assert verdict.friction == [
        f"{PLAN_STATUS_IGNORED_PREFIX}{_ROLE} {finding_id} reason=already_resolved"
    ]


# --- revise ---------------------------------------------------------------------


def test_revise_counts_and_records_the_asked_gaps(client: ClientConfig) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    receipt = service.revise_round(client, ACME_TICKET, None)
    assert receipt.asked_ids == [finding_id]
    assert receipt.disputed_ids == []
    assert receipt.revisions_used == 1
    stored = _stored()
    assert stored.revisions_used == 1
    assert stored.pending_revision_ids == (finding_id,)


def test_a_codex_revision_leaves_the_count_and_advances_the_revision(
    client: ClientConfig,
) -> None:
    _record(client, _message(_binding_gap()))
    before = _stored()
    asked = list(_open_ids())
    for _ in range(3):
        record_revision(
            client, ACME_TICKET, asked_ids=asked, disputes={}, count_revision=False
        )
    after = _stored()
    assert after.revisions_used == 0
    assert after.revision == before.revision + 3
    # A lineage codex left at its own cap starts the claude lane with a revise.
    assert next_action(after, after.revisions_used) is NextAction.REVISE
    assert service.revise_round(client, ACME_TICKET, None).revisions_used == 1


def test_revise_keeps_the_first_dispute_and_drops_the_rest(
    client: ClientConfig,
) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    disputes = RevisionDisputes(
        disputes=[
            PlanDispute(id="PF-unlisted-9", evidence="x"),
            PlanDispute(id=finding_id, evidence="  "),
            PlanDispute(id=finding_id, evidence="first"),
            PlanDispute(id=finding_id, evidence="second"),
        ]
    )
    receipt = service.revise_round(client, ACME_TICKET, disputes)
    assert receipt.disputed_ids == [finding_id]
    assert receipt.friction == [
        f"{PLAN_DISPUTE_IGNORED_PREFIX}{_ROLE} reason=unlisted",
        f"{PLAN_DISPUTE_IGNORED_PREFIX}{_ROLE} reason=blank",
        f"{PLAN_DISPUTE_IGNORED_PREFIX}{_ROLE} reason=duplicate",
    ]
    (record,) = _stored().findings
    assert record.dispute_evidence == ("first",)


@pytest.mark.parametrize(
    "payload",
    [
        {"disputes": [{"id": "a", "evidence": "b"}], "extra": 1},
        {"disputes": [{"id": "a"}]},
        {"disputes": [{"id": "a", "evidence": 3}]},
    ],
)
def test_revision_disputes_are_strict(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        RevisionDisputes.model_validate_json(json.dumps(payload))


def test_a_dispute_held_twice_deadlocks(client: ClientConfig) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    for evidence, plan in (("one", PLAN_B), ("two", PLAN_C)):
        held = RevisionDisputes(
            disputes=[PlanDispute(id=finding_id, evidence=evidence)]
        )
        service.revise_round(client, ACME_TICKET, held)
        verdict = _record(client, _message(statuses={finding_id: "open"}), plan)
    assert verdict.action is Disposition.PLAN_REVIEW_DEADLOCK
    assert verdict.ids == [finding_id]
    assert f"cw dev-queue resolve {ACME_TICKET} -c acme --file" in verdict.details
    assert "  Rule: dispute held 2 times\n" in verdict.comment


@pytest.mark.parametrize("setup", ["clean", "park", "cap", "none"])
def test_revise_refuses_unless_the_next_action_is_revise(
    client: ClientConfig, setup: str
) -> None:
    if setup == "clean":
        _record(client, _message())
    elif setup == "park":
        _record(client, _message(_decision()))
    elif setup == "cap":
        # A fourth revise with no review between: the budget is spent.
        _revise_to(client, [PLAN_B, PLAN_C])
        service.revise_round(client, ACME_TICKET, None)
    before = read_ledger(queue_row())
    with pytest.raises(LedgerError, match="plan-ledger revise refused"):
        service.revise_round(client, ACME_TICKET, None)
    assert read_ledger(queue_row()) == before


# --- ending records reset the count in the review's own commit ------------------


def test_unconverged_reports_the_pre_reset_count_in_one_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, _message(_binding_gap()))
    for plan in (PLAN_B, PLAN_C):
        service.revise_round(client, ACME_TICKET, None)
        _record(client, _message(statuses=_open_ids()), plan)
    service.revise_round(client, ACME_TICKET, None)
    commits = _commits(monkeypatch)
    verdict = _record(client, _message(statuses=_open_ids()), PLAN_D)
    assert verdict.action is Disposition.PLAN_REVIEW_UNCONVERGED
    assert verdict.revisions_used == 3
    assert verdict.asked_ids == []
    assert verdict.details.startswith(
        f"plan review unresolved after 3 revisions:\n- {_ROLE} [MUST_FIX] "
    )
    assert len(commits) == 1
    assert _stored().revisions_used == 0


def test_a_deadlock_reports_the_pre_reset_count_in_one_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    service.revise_round(
        client,
        ACME_TICKET,
        RevisionDisputes(disputes=[PlanDispute(id=finding_id, evidence="one")]),
    )
    _record(client, _message(statuses={finding_id: "open"}), PLAN_B)
    service.revise_round(
        client,
        ACME_TICKET,
        RevisionDisputes(disputes=[PlanDispute(id=finding_id, evidence="two")]),
    )
    commits = _commits(monkeypatch)
    verdict = _record(client, _message(statuses={finding_id: "open"}), PLAN_C)
    assert verdict.action is Disposition.PLAN_REVIEW_DEADLOCK
    assert verdict.revisions_used == 2
    assert len(commits) == 1
    assert _stored().revisions_used == 0


def test_a_non_ending_record_keeps_the_count(client: ClientConfig) -> None:
    _record(client, _message(_binding_gap()))
    service.revise_round(client, ACME_TICKET, None)
    verdict = _record(client, _message(statuses=_open_ids()), PLAN_B)
    assert verdict.action is Disposition.REVISE
    assert verdict.revisions_used == _stored().revisions_used == 1


def test_invalid_statuses_reset_in_the_review_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, _message(_binding_gap()))
    service.revise_round(client, ACME_TICKET, None)
    commits = _commits(monkeypatch)
    verdict = _record(client, _message(statuses={"PF-nope-1": "open"}), PLAN_B)
    assert verdict.action is Disposition.PLAN_UNREVIEWABLE
    assert verdict.reason is VerdictReason.INVALID_STATUSES
    assert verdict.details.startswith(f"{_ROLE} returned invalid statuses: ")
    assert verdict.revisions_used == 1
    assert len(commits) == 1
    assert _stored().revisions_used == 0


@pytest.mark.parametrize("wrap", ["```json\n{}\n```", "Here it is:\n{}", "{}\nDone."])
@pytest.mark.parametrize(
    "source", [service.SOURCE_SUBAGENT_RECORD, service.SOURCE_FILE]
)
def test_wrapped_reviewer_output_fails_closed(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch, wrap: str, source: str
) -> None:
    _record(client, _message(_binding_gap()))
    service.revise_round(client, ACME_TICKET, None)
    commits = _commits(monkeypatch)
    before = _stored()
    message = wrap.replace("{}", _message(statuses=_open_ids()))
    verdict = service.record_review(
        client, ACME_TICKET, plan_text=PLAN_B, message=message, source=source
    )
    assert verdict.action is Disposition.PLAN_UNREVIEWABLE
    assert verdict.reason is VerdictReason.REVIEWER_OUTPUT_UNPARSEABLE
    (token,) = verdict.friction
    assert token.startswith(PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX)
    assert f"source={source}" in token
    assert "--reviewer-output" in token
    assert verdict.revisions_used == 1
    # The count reset is its own commit; the review records nothing.
    (reset,) = commits
    assert reset.findings == before.findings
    assert reset.revisions_used == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "failed"},
        {"status": "degraded"},
        {"reviewer_role": "Plan Soundness Reviewer"},
        {"reviewer_role": "plan-reviewer"},
    ],
)
def test_a_reviewer_that_is_not_ok_is_unreviewable(
    client: ClientConfig, fields: dict[str, object]
) -> None:
    verdict = _record(client, json.dumps(json.loads(_message()) | fields))
    assert verdict.action is Disposition.PLAN_UNREVIEWABLE
    assert verdict.reason is VerdictReason.REVIEWER_NOT_OK
    assert current_ledger(client, ACME_TICKET).findings == ()


def test_an_unusable_advisory_review_never_blocks_or_resets(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(client, _message(_binding_gap()))
    service.revise_round(client, ACME_TICKET, None)
    commits = _commits(monkeypatch)
    verdict = _record(client, "not json", advisory=True)
    assert verdict.action is Disposition.PROCEED
    assert verdict.reason is VerdictReason.ADVISORY
    assert verdict.revisions_used == 0
    assert any(t.startswith(service.ADVISORY_UNUSABLE_PREFIX) for t in verdict.friction)
    assert commits == []
    assert _stored().revisions_used == 1


def test_an_advisory_only_record_cannot_be_closed(client: ClientConfig) -> None:
    _record(client, _message(), advisory=True)
    assert not _stored().reviewed
    with pytest.raises(LedgerError, match="reviewed"):
        service.close_round(client, ACME_TICKET)
    assert not _stored().completed


def test_an_advisory_write_failure_is_a_friction_token(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> PlanLedger:
        msg = "store refused"
        raise LedgerError(msg)

    monkeypatch.setattr(service, "record_station_review", refuse)
    verdict = _record(client, _message(_binding_gap()), advisory=True)
    assert verdict.friction == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}LedgerError"]
    with pytest.raises(LedgerError, match="store refused"):
        _record(client, _message(_binding_gap()))


# --- Plan Soundness -------------------------------------------------------------


def _unsound() -> SoundnessInput:
    finding = SoundnessFinding(summary="s", consequence="c", suggested_fix="f")
    return SoundnessInput(verdict="MUST_FIX", findings=[finding])


def test_soundness_must_fix_resets_and_reports_the_count(
    client: ClientConfig,
) -> None:
    _record(client, _message(_binding_gap()))
    service.revise_round(client, ACME_TICKET, None)
    verdict = service.record_soundness(client, ACME_TICKET, _unsound())
    assert verdict.action is Disposition.PLAN_UNSOUND
    assert verdict.revisions_used == 1
    assert verdict.comment == (
        "### Plan Soundness Reviewer — MUST_FIX\n\n"
        "- Plan Soundness Reviewer [MUST_FIX] s — c (fix: f)\n"
    )
    assert _stored().revisions_used == 0


def test_a_soundness_must_fix_needs_a_finding() -> None:
    with pytest.raises(ValueError, match="needs at least one finding"):
        SoundnessInput(verdict="MUST_FIX", findings=[])


def test_soundness_without_a_ledger_resets_nothing(client: ClientConfig) -> None:
    verdict = service.record_soundness(client, ACME_TICKET, _unsound())
    assert verdict.round == verdict.revisions_used == 0
    assert read_ledger(queue_row()) is None
    clean = service.record_soundness(
        client, ACME_TICKET, SoundnessInput(verdict="NO_ISSUES", findings=[])
    )
    assert clean.action is Disposition.PROCEED
    assert clean.marker is not None
    assert clean.marker.startswith("<!-- plan-soundness-reviewed: ")


# --- decision park --------------------------------------------------------------


@pytest.mark.parametrize("with_gap", [False, True])
def test_a_decision_park_is_stored_in_the_review_commit(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch, with_gap: bool
) -> None:
    seeded = datetime.now(UTC)
    findings = [_decision("first?"), _decision("second?")]
    if with_gap:
        findings.append(_binding_gap())
    commits = _commits(monkeypatch)
    verdict = _record(client, _message(*findings))
    stored = _stored()
    park = stored.decision_park
    assert park is not None
    assert len(commits) == 1
    assert commits[0].decision_park == park
    decisions = [r.id for r in stored.findings if r.kind is FindingKind.DECISION]
    assert park.ordinal == 1
    assert list(park.finding_ids) == decisions
    assert park.parked_at.tzinfo is not None
    assert park.parked_at >= seeded
    assert verdict.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
    assert verdict.park_ordinal == 1
    assert verdict.park_heading == decision_park_heading(park.ordinal)
    assert verdict.ids == decisions
    assert len(verdict.decision_items) == len(park.finding_ids)
    for number, item_id in enumerate(verdict.decision_item_ids, start=1):
        assert parse_item_id(item_id) == (park.ordinal, "A", number)
    dumped = json.dumps([item.model_dump() for item in verdict.decision_items])
    assert not any(finding_id in dumped for finding_id in decisions)
    assert len(verdict.open_findings) == (1 if with_gap else 0)


def _resolved() -> dict[str, str]:
    return dict.fromkeys(_open_ids(), "resolved")


def _seed_resolutions(*rounds: tuple[int, datetime]) -> None:
    """Replace the row's resolutions with one per ``(round, recorded_at)`` pair."""
    resolutions = [
        OperatorResolution(text="pick ADOPTED", recorded_at=at, actor="op", round=n)
        for n, at in rounds
    ]
    seed_queue([queue_row().model_copy(update={"operator_resolutions": resolutions})])


def _answer(plan: str, item_id: str, *, after: timedelta) -> str:
    """Record a row resolution *after* the park and settle *item_id* in *plan*."""
    park = _stored().decision_park
    assert park is not None
    _seed_resolutions((1, park.parked_at + after))
    block = render_leading_block(LeadingBlock(scan_round=1))
    return block + settled_line(item_id, "ADOPTED") + plan


def _draft(*entries: str, plan: str = PLAN_A) -> str:
    """*plan* under a leading block carrying *entries* as settled lines."""
    return render_leading_block(LeadingBlock(scan_round=1, settled=entries)) + plan


def _park_comment(ordinal: int) -> str:
    return f"## Decisions\n\n{decision_park_heading(ordinal)}\n"


def _unattributed(verdict: LedgerVerdict) -> list[str]:
    prefix = PLAN_DECISION_UNATTRIBUTED_PREFIX
    return [token for token in verdict.friction if token.startswith(prefix)]


def test_a_scan_settlement_does_not_answer_a_later_decision_park(
    client: ClientConfig,
) -> None:
    """``A1: ADOPTED`` from a scan park predates the decision park it collides with."""
    _seed_resolutions((1, datetime.now(UTC) - timedelta(hours=1)))
    draft = _draft("A1: ADOPTED")
    _record(client, _message(_decision("first?")), draft)
    park = _stored().decision_park
    assert park is not None
    _seed_resolutions(
        (1, datetime.now(UTC) - timedelta(hours=1)),
        (2, park.parked_at + timedelta(minutes=1)),
    )
    verdict = _record(
        client, _message(statuses=_resolved()), draft, park_comment=_park_comment(1)
    )
    (decision_id,) = park.finding_ids
    assert _unattributed(verdict) == [
        f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{_ROLE} {decision_id}"
        " reason=no_attributable_answer"
    ]
    first = next(r for r in _stored().findings if r.summary == "first?")
    assert first.status is FindingStatus.OPEN
    assert verdict.park_ordinal == 2
    assert verdict.decision_item_ids == ["R2.A1"]


@pytest.mark.parametrize("answer", ["A1: ADOPTED", "A1: ALT-a"])
def test_the_same_id_settled_after_the_park_answers_it(
    client: ClientConfig, answer: str
) -> None:
    _seed_resolutions((1, datetime.now(UTC) - timedelta(hours=1)))
    _record(client, _message(_decision("first?")), _draft("A1: ADOPTED"))
    park = _stored().decision_park
    assert park is not None
    _seed_resolutions(
        (1, datetime.now(UTC) - timedelta(hours=1)),
        (2, park.parked_at + timedelta(minutes=1)),
    )
    verdict = _record(
        client,
        _message(statuses=_resolved()),
        _draft("A1: ADOPTED", answer),
        park_comment=_park_comment(1),
    )
    assert _unattributed(verdict) == []
    first = next(r for r in _stored().findings if r.summary == "first?")
    assert first.status is FindingStatus.RESOLVED
    assert verdict.action is Disposition.PROCEED


def test_settled_lines_of_different_ages_keep_their_own_dates(
    client: ClientConfig,
) -> None:
    _seed_resolutions((1, datetime.now(UTC) - timedelta(hours=1)))
    _record(
        client,
        _message(_decision("first?"), _decision("second?")),
        _draft("A1: ADOPTED"),
    )
    park = _stored().decision_park
    assert park is not None
    _seed_resolutions(
        (1, datetime.now(UTC) - timedelta(hours=1)),
        (2, park.parked_at + timedelta(minutes=1)),
    )
    _record(
        client,
        _message(statuses=_resolved()),
        _draft("A1: ADOPTED", "A2: ADOPTED"),
        park_comment=_park_comment(1),
    )
    status = {r.summary: r.status for r in _stored().findings}
    assert status == {"first?": FindingStatus.OPEN, "second?": FindingStatus.RESOLVED}
    stamps = _stored().settled_lines
    assert stamps is not None
    assert [line.source for line in stamps] == ["row:1", "row:2"]


def test_a_park_with_unobserved_lines_fails_closed(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    stored = _stored()
    ledger_record.commit_ledger(
        stored.model_copy(
            update={"settled_lines": None, "revision": stored.revision + 1}
        ),
        expected_digest=queue_row().plan_ledger_digest,
    )
    plan = _answer(PLAN_B, "A1", after=timedelta(minutes=1))
    verdict = _record(
        client, _message(statuses=_resolved()), plan, park_comment=_park_comment(1)
    )
    first = next(r for r in _stored().findings if r.summary == "first?")
    assert first.status is FindingStatus.OPEN
    assert len(_unattributed(verdict)) == 1
    stamps = _stored().settled_lines
    assert stamps is not None
    assert [line.source for line in stamps] == [None]


def test_an_advisory_record_stamps_a_new_line(client: ClientConfig) -> None:
    _seed_resolutions((1, datetime.now(UTC)))
    _record(client, _message())
    assert _stored().settled_lines == ()
    _record(client, _message(), _draft("A1: ADOPTED"), advisory=True)
    stamps = _stored().settled_lines
    assert stamps is not None
    assert [(line.entry, line.source) for line in stamps] == [("A1: ADOPTED", "row:1")]


def test_a_stamped_line_counts_only_while_in_the_draft(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    _answer(PLAN_A, "A1", after=timedelta(minutes=1))
    _record(client, _message(), _draft("A1: ADOPTED"), advisory=True)
    stamps = _stored().settled_lines
    assert stamps is not None
    assert [line.source for line in stamps] == ["row:1"]
    verdict = _record(
        client, _message(statuses=_resolved()), _draft(), park_comment=_park_comment(1)
    )
    assert len(_unattributed(verdict)) == 1
    assert _stored().settled_lines == stamps


def test_a_line_without_a_row_resolution_is_never_a_claim(
    client: ClientConfig,
) -> None:
    _record(client, _message(_decision("first?")), _draft("A1: ADOPTED"))
    stamps = _stored().settled_lines
    assert stamps is not None
    assert [line.source for line in stamps] == [None]


def test_an_attributed_answer_resolves_and_a_new_park_counts_up(
    client: ClientConfig,
) -> None:
    _record(client, _message(_decision("first?")))
    plan = _answer(PLAN_B, "A1", after=timedelta(minutes=1))
    heading = decision_park_heading(1)
    verdict = _record(
        client,
        _message(_decision("second?"), statuses=_resolved()),
        plan,
        park_comment=f"## Decisions\n\n{heading}\n\nA1 ...",
    )
    first = next(r for r in _stored().findings if r.summary == "first?")
    assert first.status is FindingStatus.RESOLVED
    assert verdict.park_ordinal == 2
    assert verdict.park_heading == "### Decision park 2"
    assert verdict.decision_item_ids == ["R2.A1"]
    assert not [
        t for t in verdict.friction if t.startswith(PLAN_DECISION_UNATTRIBUTED_PREFIX)
    ]


def test_a_second_park_is_answerable_by_the_next_round(client: ClientConfig) -> None:
    """An earlier park, then a decisions park: its printed ids read back."""
    _record(client, _message(_decision("first?")))
    parked = _record(
        client,
        _message(_decision("second?"), statuses=_resolved()),
        _answer(PLAN_B, "A1", after=timedelta(minutes=1)),
        park_comment=f"## Decisions\n\n{decision_park_heading(1)}\n\nA1 ...",
    )
    assert parked.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
    assert parked.park_ordinal == 2
    assert parked.decision_item_ids == ["R2.A1"]
    answered = _record(
        client,
        _message(statuses=_resolved()),
        _answer(PLAN_C, "R2.A1", after=timedelta(minutes=2)),
        park_comment=f"## Decisions\n\n{decision_park_heading(2)}\n\nR2.A1 ...",
    )
    second = next(r for r in _stored().findings if r.summary == "second?")
    assert second.status is FindingStatus.RESOLVED
    assert answered.action is Disposition.PROCEED


@pytest.mark.parametrize("case", ["old", "other_ordinal", "no_comment", "no_heading"])
def test_an_unattributable_answer_stays_open(client: ClientConfig, case: str) -> None:
    _record(client, _message(_decision("first?")))
    after = timedelta(minutes=-1) if case == "old" else timedelta(minutes=1)
    item_id = "R2.A1" if case == "other_ordinal" else "A1"
    plan = _answer(PLAN_B, item_id, after=after)
    comment = {
        "no_comment": None,
        "no_heading": "## Decisions\n\nA1 ...",
    }.get(case, f"## Decisions\n\n{decision_park_heading(1)}\n")
    statuses = _resolved()
    verdict = _record(client, _message(statuses=statuses), plan, park_comment=comment)
    (finding_id,) = statuses
    assert verdict.friction == [
        f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{_ROLE} {finding_id}"
        " reason=no_attributable_answer"
    ]
    assert verdict.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION


def test_a_non_park_verdict_keeps_the_stored_park(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?"), _binding_gap()))
    park = _stored().decision_park
    assert park is not None
    (decision_id,) = park.finding_ids
    statuses = {**_open_ids(), decision_id: "resolved"}
    plan = _answer(PLAN_B, "A1", after=timedelta(minutes=1))
    verdict = _record(
        client,
        _message(statuses=statuses),
        plan,
        park_comment=decision_park_heading(1),
    )
    assert verdict.action is Disposition.REVISE
    assert verdict.park_ordinal is None
    assert verdict.decision_items == []
    assert verdict.decision_item_ids == []
    assert _stored().decision_park == park


# --- close ----------------------------------------------------------------------


@pytest.mark.parametrize("setup", ["none", "revise", "park", "deadlock", "unconverged"])
def test_close_refuses_without_a_clean_binding_verdict(
    client: ClientConfig, setup: str
) -> None:
    if setup == "revise":
        _record(client, _message(_binding_gap()))
    elif setup == "park":
        _record(client, _message(_decision()))
    elif setup == "deadlock":
        _revise_to(client, [PLAN_B, PLAN_B])
    elif setup == "unconverged":
        _revise_to(client, [PLAN_B, PLAN_C, PLAN_D])
    with pytest.raises(LedgerError, match="plan-ledger close refused"):
        service.close_round(client, ACME_TICKET)
    assert not current_ledger(client, ACME_TICKET).completed


# --- context, reviewer output, no row ---------------------------------------------


def test_context_carries_the_ledger_the_verdicts_and_the_instructions(
    client: ClientConfig,
) -> None:
    _record(client, _message(_binding_gap()))
    (finding_id,) = _open_ids()
    unmatched = UnmatchedQuote(quote="q", fragment="f", line=3, trigger="says")
    text = service.context_text(
        client,
        ACME_TICKET,
        PLAN_B,
        QuoteVerdicts(quotes_checked=1, unmatched=[unmatched]),
    )
    assert finding_id in text
    assert '"fragment": "f"' in text
    assert text.endswith(PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS)
    none = service.context_text(
        client, ACME_TICKET, PLAN_B, QuoteVerdicts(quotes_checked=1, unmatched=[])
    )
    assert service.VERDICTS_NONE in none
    assert service.VERDICTS_UNAVAILABLE in service.context_text(
        client, ACME_TICKET, PLAN_B, None
    )


def _resolve_stored(finding_id: str) -> None:
    """Resolve *finding_id* on the stored ledger, outside any review."""
    stored = _stored()
    resolved = stored.transition(
        finding_id,
        lineage_id=stored.lineage_id,
        from_status="open",
        to_status="resolved",
        expected_revision=stored.revision,
    )
    ledger_record.commit_ledger(
        resolved, expected_digest=queue_row().plan_ledger_digest
    )


def test_context_lists_the_open_decision_park_item_ids(client: ClientConfig) -> None:
    _record(client, _message(_binding_gap()))
    assert "## Decision Park" not in service.context_text(
        client, ACME_TICKET, PLAN_B, None
    )
    _record(
        client,
        _message(_decision("first?"), _decision("second?"), statuses=_open_ids()),
    )
    text = service.context_text(client, ACME_TICKET, PLAN_B, None)
    assert "## Decision Park" in text
    assert f"{decision_park_heading(1)}\n" in text
    assert "- A1: first?\n- A2: second?" in text
    assert service.DECISION_PARK_NOT_FINDING_IDS in text
    park = _stored().decision_park
    assert park is not None
    first_id, second_id = park.finding_ids
    _resolve_stored(first_id)
    text = service.context_text(client, ACME_TICKET, PLAN_B, None)
    assert "- A1: first?" not in text
    assert "- A2: second?" in text
    _resolve_stored(second_id)
    assert "## Decision Park" not in service.context_text(
        client, ACME_TICKET, PLAN_B, None
    )


def test_context_carries_the_row_resolutions(client: ClientConfig) -> None:
    resolution = OperatorResolution(
        text="use the store", recorded_at=datetime.now(UTC), actor="op", round=1
    )
    seed_queue([queue_row().model_copy(update={"operator_resolutions": [resolution]})])
    _record(client, _message(_binding_gap()))
    text = service.context_text(client, ACME_TICKET, PLAN_B, None)
    assert "- Round 1: use the store" in text


def test_the_role_context_names_is_the_one_record_accepts(
    client: ClientConfig,
) -> None:
    text = service.context_text(client, ACME_TICKET, PLAN_A, None)
    match = re.search(r'reviewer_role to exactly "([^"]+)"', text)
    assert match is not None
    verdict = _record(client, _message(reviewer_role=match.group(1)))
    assert verdict.action is Disposition.PROCEED


def test_the_subagent_record_wins_over_the_file() -> None:
    record = service.resolve_reviewer_output("record", "file")
    assert record == ("record", service.SOURCE_SUBAGENT_RECORD)
    assert service.resolve_reviewer_output(None, "file") == (
        "file",
        service.SOURCE_FILE,
    )
    with pytest.raises(CwError, match="--reviewer-output"):
        service.resolve_reviewer_output(None, None)


def test_no_row_raises(tmp_path: Path) -> None:
    seed_queue([])
    client = client_config(tmp_path)
    with pytest.raises(LedgerError, match="no readable queue row"):
        service.context_text(client, ACME_TICKET, PLAN_A, None)
    with pytest.raises(LedgerError, match="no readable queue row"):
        _record(client, _message())
