"""Tests for cw.plan_review._quotes: ticket-quote verdicts as Check 5 (RFC 0024 P8)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.plan_ledger import FindingStatus, FindingStatusReport, read_ledger
from cw.plan_review import Disposition
from cw.plan_review import _service as service
from cw.plan_review._plan_assess import assess_finding
from cw.plan_review._plan_schema import PlanFinding
from cw.plan_review._quotes import (
    QUOTE_CHECK,
    QuoteVerdicts,
    UnmatchedQuote,
    coerce_mechanical_statuses,
    quote_findings,
)
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import PLAN_A, make_ledger, make_ledger_finding
from tests._ticket_view_helpers import ACME_TICKET, make_task, queue_row, seed_queue

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig
    from cw.plan_ledger import PlanLedger
    from cw.plan_review import LedgerVerdict

_QUOTE = "the widget must be blue"
_QUOTE_SUMMARY = "Ticket quote not reproduced verbatim: must be blue"


def _entry(quote: str = _QUOTE) -> UnmatchedQuote:
    return UnmatchedQuote(quote=quote, fragment="must be blue", line=4, trigger="says")


def _verdicts(*entries: UnmatchedQuote) -> QuoteVerdicts:
    return QuoteVerdicts(quotes_checked=3, unmatched=list(entries))


def test_verdicts_parse_the_pre_pass_output() -> None:
    raw = {
        "quotes_checked": 2,
        "unmatched": [{"quote": "q", "fragment": "f", "line": 7, "trigger": "t"}],
    }
    parsed = QuoteVerdicts.model_validate_json(json.dumps(raw))
    assert parsed.unmatched == [
        UnmatchedQuote(quote="q", fragment="f", line=7, trigger="t")
    ]


@pytest.mark.parametrize(
    "raw",
    [
        {"quotes_checked": 1, "unmatched": [], "extra": 1},
        {"quotes_checked": 1},
        {"quotes_checked": "1", "unmatched": []},
        {"quotes_checked": 1, "unmatched": [{"quote": "q"}]},
    ],
)
def test_verdicts_are_strict(raw: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        QuoteVerdicts.model_validate_json(json.dumps(raw))


def test_each_unmatched_quote_is_one_mechanical_must_fix() -> None:
    other = _entry("another quote")
    findings = quote_findings(_verdicts(_entry(), _entry(), other), make_ledger())
    assert [f.finding.evidence for f in findings] == [_QUOTE, "another quote"]
    first = findings[0]
    assert first.mechanical
    assert first.finding.severity == first.effective_severity == "MUST_FIX"
    assert first.finding.summary == "Ticket quote not reproduced verbatim: must be blue"
    assert "ticket line 4 (says)" in first.finding.consequence


def test_a_quote_already_open_on_the_ledger_is_not_raised_again() -> None:
    ledger = make_ledger(
        make_ledger_finding(mechanical=True, evidence=_QUOTE, summary=_QUOTE_SUMMARY)
    )
    assert quote_findings(_verdicts(_entry()), ledger) == []
    resolved = make_ledger(
        make_ledger_finding(
            mechanical=True,
            evidence=_QUOTE,
            summary=_QUOTE_SUMMARY,
            status=FindingStatus.RESOLVED,
        )
    )
    assert len(quote_findings(_verdicts(_entry()), resolved)) == 1


def test_a_reviewer_check_5_citation_is_exempt_from_the_rule_bar() -> None:
    finding = PlanFinding.model_validate(
        {
            "severity": "MUST_FIX",
            "file": ".cw/plan.md",
            "summary": "s",
            "consequence": "c",
            "suggested_fix": "f",
            "evidence": "e",
            "confidence": "HIGH",
            "check": QUOTE_CHECK,
            "category": "Citation",
            "rule_id": None,
            "rule_evidence": None,
            "kind": None,
        }
    )
    assert assess_finding(finding, PLAN_A).effective_severity == "MUST_FIX"


def test_an_open_reviewer_citation_stays_open_when_every_quote_matches() -> None:
    """A reviewer's exempt Check 1 Citation is mechanical but carries no quote."""
    citation = make_ledger_finding(
        "PF-aaaaaaaa-1",
        mechanical=True,
        evidence=_QUOTE,
        summary="Plan cites a section that does not exist",
    )
    reports = (FindingStatusReport("PF-aaaaaaaa-1", "open"),)
    coerced = coerce_mechanical_statuses(_verdicts(), make_ledger(citation), reports)
    assert [(r.finding_id, r.status) for r in coerced] == [("PF-aaaaaaaa-1", "open")]


def test_mechanical_statuses_follow_the_verdicts() -> None:
    still = make_ledger_finding(
        "PF-aaaaaaaa-1", mechanical=True, evidence=_QUOTE, summary=_QUOTE_SUMMARY
    )
    fixed = make_ledger_finding(
        "PF-aaaaaaaa-2",
        mechanical=True,
        evidence="gone",
        summary=_QUOTE_SUMMARY,
    )
    plain = make_ledger_finding("PF-aaaaaaaa-3")
    ledger = make_ledger(still, fixed, plain)
    reports = (
        FindingStatusReport("PF-aaaaaaaa-1", "resolved"),
        FindingStatusReport("PF-aaaaaaaa-3", "open"),
    )
    coerced = coerce_mechanical_statuses(_verdicts(_entry()), ledger, reports)
    assert {(r.finding_id, r.status) for r in coerced} == {
        ("PF-aaaaaaaa-1", "open"),
        ("PF-aaaaaaaa-2", "resolved"),
        ("PF-aaaaaaaa-3", "open"),
    }


# --- through the service ----------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path) -> ClientConfig:
    seed_queue([make_task()])
    return client_config(tmp_path)


def _message(
    *findings: dict[str, object], statuses: dict[str, str] | None = None
) -> str:
    return json.dumps(
        {
            "reviewer_role": "Plan Reviewer",
            "status": "ok",
            "detail": "checked",
            "findings": list(findings),
            "statuses": [
                {"id": key, "status": value, "cause": None}
                for key, value in (statuses or {}).items()
            ],
        }
    )


_REVIEWER_CHECK_5 = {
    "severity": "MUST_FIX",
    "file": ".cw/plan.md",
    "line_start": None,
    "line_end": None,
    "summary": "reviewer's own quote finding",
    "consequence": "c",
    "suggested_fix": "f",
    "evidence": "e",
    "confidence": "HIGH",
    "check": QUOTE_CHECK,
    "category": "Citation",
}


def _stored() -> PlanLedger:
    stored = read_ledger(queue_row())
    assert stored is not None
    return stored


def _record(
    client: ClientConfig, message: str, verdicts: QuoteVerdicts | None
) -> LedgerVerdict:
    return service.record_review(
        client,
        ACME_TICKET,
        plan_text=PLAN_A,
        message=message,
        source=service.SOURCE_FILE,
        quote_verdicts=verdicts,
    )


def test_verdicts_replace_the_reviewer_check_5(client: ClientConfig) -> None:
    _record(client, _message(_REVIEWER_CHECK_5), _verdicts(_entry()))
    (record,) = _stored().findings
    assert record.mechanical
    assert record.evidence == _QUOTE


def test_omitted_verdicts_leave_check_5_to_the_reviewer(client: ClientConfig) -> None:
    _record(client, _message(_REVIEWER_CHECK_5), None)
    (record,) = _stored().findings
    assert record.summary == "reviewer's own quote finding"


def test_matching_ticket_quotes_do_not_close_a_reviewer_check_1_citation(
    client: ClientConfig,
) -> None:
    citation = {
        **_REVIEWER_CHECK_5,
        "summary": "Plan cites a section that does not exist",
        "evidence": "The cited API description is absent from the plan.",
        "check": "1",
    }
    verdict = _record(client, _message(citation), _verdicts())

    (record,) = _stored().findings
    assert verdict.action is Disposition.REVISE
    assert record.status is FindingStatus.OPEN
    assert record.summary == "Plan cites a section that does not exist"


def test_a_fixed_quote_resolves_its_record(client: ClientConfig) -> None:
    _record(client, _message(), _verdicts(_entry()))
    (record,) = _stored().findings
    service.revise_round(client, ACME_TICKET, None)
    verdict = _record(client, _message(statuses={record.id: "open"}), _verdicts())
    (after,) = _stored().findings
    assert after.status is FindingStatus.RESOLVED
    assert verdict.action is Disposition.PROCEED
