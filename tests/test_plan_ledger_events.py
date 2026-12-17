"""Tests for cw.plan_ledger._events: the ``plan.ledger_recorded`` event (#4259)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from cw import codex_review_signals
from cw.events import read_events
from cw.exceptions import CwError
from cw.models import OrchestratorEventType
from cw.models.orchestrator_config.operator_forward import _DEFAULT_OPERATOR_EVENT_TYPES
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    FindingKind,
    LedgerTransitionError,
    ParkDirective,
    PlanLedger,
    ReviewedFinding,
    complete_lineage,
    read_ledger,
    record_decision_park,
    record_revision,
    record_station_review,
    reset_revisions,
)
from cw.plan_ledger import _record as ledger_record
from cw.plan_ledger import _review as ledger_review
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import (
    FINDING_EVIDENCE_TEXT,
    PLAN_A,
    STATION,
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
    from cw.review_findings import Severity

PLAN_B = PLAN_A.replace("Add the widget.", "Add the gadget.")
SUMMARY_TEXT = "SUMMARY-TEXT-NOT-FOR-EVENTS"


@pytest.fixture
def client(tmp_path: Path) -> ClientConfig:
    seed_queue([make_task()])
    return client_config(tmp_path)


def _record(
    client: ClientConfig,
    plan: str = PLAN_A,
    *findings: ReviewedFinding,
    binding: bool = False,
    park_when: Callable[[PlanLedger], ParkDirective | None] | None = None,
) -> PlanLedger:
    """One Plan Reviewer record through the real writer.

    A local helper: ``tests/_shared/plan_ledger_builders.record_plan_round``
    takes no ``binding`` or ``park_when``, and that file is outside #4259.
    """
    return record_station_review(
        client,
        ACME_TICKET,
        station=STATION,
        plan_text=plan,
        draft_fingerprint=compute_plan_draft_fingerprint(plan),
        findings=findings,
        reviewed=True,
        binding=binding,
        park_when=park_when,
    )


def _finding(
    severity: Severity = "MUST_FIX",
    *,
    summary: str = SUMMARY_TEXT,
    kind: FindingKind = FindingKind.GAP,
    rule_id: str | None = None,
    effective: Severity | None = None,
) -> ReviewedFinding:
    return ReviewedFinding(
        finding=_make_finding(
            summary=summary,
            severity=severity,
            file=".cw/plan.md",
            line_start=3,
            line_end=3,
            evidence=FINDING_EVIDENCE_TEXT,
        ),
        kind=kind,
        rule_id=rule_id,
        effective_severity=effective,
    )


def _events() -> list[dict[str, object]]:
    return [
        dict(e.payload)
        for e in read_events(event_types=[OrchestratorEventType.PLAN_LEDGER_RECORDED])
    ]


def _must_fix(payload: dict[str, object]) -> list[dict[str, object]]:
    entries = payload["must_fix"]
    assert isinstance(entries, list)
    return entries


def test_a_binding_review_emits_one_event_with_new_must_fix(
    client: ClientConfig,
) -> None:
    _record(
        client,
        PLAN_A,
        _finding(summary="one", rule_id="C1.4"),
        _finding(summary="two", kind=FindingKind.DECISION),
        _finding("SHOULD_FIX", summary="three"),
        binding=True,
    )

    (payload,) = _events()

    assert payload == {
        "ticket_id": ACME_TICKET,
        "client": ACME,
        "action": "review",
        "binding": True,
        "rule_bar_active": False,
        "decision_park": False,
        "must_fix": [
            {
                "rule_id": "C1.4",
                "kind": "gap",
                "effective_severity": "MUST_FIX",
                "outside_delta": False,
            },
            {
                "rule_id": None,
                "kind": "decision",
                "effective_severity": "MUST_FIX",
                "outside_delta": False,
            },
        ],
    }


def test_the_payload_holds_no_finding_text(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding(), binding=True)

    text = repr(_events())

    assert SUMMARY_TEXT not in text
    assert FINDING_EVIDENCE_TEXT not in text
    assert ".cw/plan.md" not in text


def test_an_advisory_review_is_not_binding(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding())

    (payload,) = _events()

    assert payload["binding"] is False
    assert payload["action"] == "review"


def test_an_unchanged_advisory_re_record_emits_nothing(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding())
    _record(client, PLAN_A, _finding())

    assert len(_events()) == 1


def test_carried_records_are_not_new(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding(), binding=True)
    _record(client, PLAN_B, binding=True)

    first, second = _events()

    assert len(_must_fix(first)) == 1
    assert _must_fix(second) == []


def test_effective_severity_is_carried(client: ClientConfig) -> None:
    _record(client, PLAN_A, _finding(rule_id="C2.1", effective="SHOULD_FIX"))

    (payload,) = _events()

    assert payload["must_fix"] == [
        {
            "rule_id": "C2.1",
            "kind": "gap",
            "effective_severity": "SHOULD_FIX",
            "outside_delta": False,
        }
    ]


def test_outside_delta_is_carried(client: ClientConfig) -> None:
    _record(client, PLAN_A, binding=True)
    _record(client, PLAN_A, _finding(summary="late"), binding=True)

    _, second = _events()

    assert second["must_fix"] == [
        {
            "rule_id": None,
            "kind": "gap",
            "effective_severity": "SHOULD_FIX",
            "outside_delta": True,
        }
    ]


@pytest.mark.parametrize("active", [True, False])
def test_rule_bar_active_follows_the_module_flag(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch, *, active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)

    _record(client, PLAN_A, _finding(), binding=True)

    assert _events()[0]["rule_bar_active"] is active


@pytest.mark.parametrize(
    ("rule_id", "expected"),
    [
        ("C1.4", "C1.4"),
        ("C12.34", "C12.34"),
        ("junk", "other"),
        ("C1.4 and more", "other"),
        ("C123.1", "other"),
        (None, None),
    ],
)
def test_rule_ids_are_kept_only_when_well_formed(
    client: ClientConfig, rule_id: str | None, expected: str | None
) -> None:
    _record(client, PLAN_A, _finding(rule_id=rule_id))

    (payload,) = _events()
    (entry,) = _must_fix(payload)

    assert entry["rule_id"] == expected


def test_a_park_directive_with_decisions_sets_decision_park(
    client: ClientConfig,
) -> None:
    seed = _record(client, PLAN_A, _finding(kind=FindingKind.DECISION), binding=True)
    ids = tuple(record.id for record in seed.findings)

    _record(
        client,
        PLAN_A,
        binding=True,
        park_when=lambda _l: ParkDirective(decision_ids=ids),
    )

    first, second = _events()
    assert first["decision_park"] is False
    assert second["decision_park"] is True


def test_a_park_directive_without_decisions_is_not_a_decision_park(
    client: ClientConfig,
) -> None:
    _record(client, PLAN_A, _finding(), binding=True)

    _record(client, PLAN_A, binding=True, park_when=lambda _l: ParkDirective())

    assert [e["decision_park"] for e in _events()] == [False, False]


def test_record_revision_emits_a_revision(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _finding(), binding=True).findings

    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})

    assert _events()[-1] == {
        "ticket_id": ACME_TICKET,
        "client": ACME,
        "action": "revision",
    }


def test_record_decision_park_emits_a_decision_park(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _finding(), binding=True).findings

    record_decision_park(client, ACME_TICKET, ordinal=1, finding_ids=[gap.id])

    assert _events()[-1] == {
        "ticket_id": ACME_TICKET,
        "client": ACME,
        "action": "decision_park",
        "decision_park": True,
    }


def _stale_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    real = ledger_record.commit_ledger

    def stale(ledger: PlanLedger, *, expected_digest: str | None) -> str:
        del expected_digest
        return real(ledger, expected_digest="0" * 64)

    monkeypatch.setattr(ledger_record, "commit_ledger", stale)


def _write(client: ClientConfig, action: str, finding_id: str) -> None:
    if action == "review":
        _record(client, PLAN_B, _finding(summary="new"), binding=True)
    elif action == "revision":
        record_revision(client, ACME_TICKET, asked_ids=[finding_id], disputes={})
    else:
        record_decision_park(client, ACME_TICKET, ordinal=1, finding_ids=[finding_id])


@pytest.mark.parametrize("action", ["review", "revision", "decision_park"])
def test_a_stale_compare_and_set_emits_nothing(
    client: ClientConfig, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    (gap,) = _record(client, PLAN_A, _finding(), binding=True).findings
    _stale_commits(monkeypatch)

    with pytest.raises(LedgerTransitionError):
        _write(client, action, gap.id)

    assert len(_events()) == 1


@pytest.mark.parametrize("error", [OSError("disk full"), CwError("lock timeout")])
def test_a_failed_event_keeps_the_ledger_and_warns(
    client: ClientConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(codex_review_signals, "record_event", boom)

    with caplog.at_level(logging.WARNING, logger="cw.codex_review_signals"):
        stored = _record(client, PLAN_A, _finding(), binding=True)
        (gap,) = stored.findings
        revised = record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
        parked = record_decision_park(
            client, ACME_TICKET, ordinal=1, finding_ids=[gap.id]
        )

    assert read_ledger(queue_row()) == parked
    assert revised.revision < parked.revision
    assert caplog.text.count("plan.ledger_recorded") == 3
    assert SUMMARY_TEXT not in caplog.text


def test_reset_and_complete_emit_nothing(client: ClientConfig) -> None:
    (gap,) = _record(client, PLAN_A, _finding(), binding=True).findings
    record_revision(client, ACME_TICKET, asked_ids=[gap.id], disputes={})
    before = len(_events())

    assert reset_revisions(client, ACME_TICKET) is not None
    assert complete_lineage(client, ACME_TICKET) is not None

    assert len(_events()) == before


def test_the_event_is_not_forwarded_by_default() -> None:
    assert (
        OrchestratorEventType.PLAN_LEDGER_RECORDED not in _DEFAULT_OPERATOR_EVENT_TYPES
    )
