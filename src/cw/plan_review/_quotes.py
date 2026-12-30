"""Mechanical ticket-quote verdicts as Check 5 findings (RFC 0024 P8).

The Step 1f.2a pre-pass (``check_ticket_quotes.py``) prints which ticket
quotes the plan does not reproduce. On the Claude-native lane cw owns
Check 5: each unmatched quote becomes a binding, mechanical ``Citation``
MUST_FIX (exempt from the rule bar), the reviewer's own Check 5 findings are
dropped, and the status of every open mechanical record is coerced from the
verdicts. Omitted verdicts (the pre-pass was ``unavailable``) leave Check 5
N/A.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict

from cw.plan_ledger import (
    FindingKind,
    FindingStatus,
    FindingStatusReport,
    ReviewedFinding,
)
from cw.review_findings import Finding

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.plan_ledger import PlanLedger

_STRICT = ConfigDict(extra="forbid", strict=True, frozen=True)
_PLAN_FILE: Final = ".cw/plan.md"
_MUST_FIX: Final = "MUST_FIX"
_OPEN: Final = FindingStatus.OPEN.value
_RESOLVED: Final = FindingStatus.RESOLVED.value
#: The summary every ticket-quote finding carries. A reviewer's own Citation
#: finding can be mechanical too (exempt from the rule bar), so the summary
#: is what tells a quote record apart.
_QUOTE_SUMMARY: Final = "Ticket quote not reproduced verbatim: "
#: The check a ticket-quote finding belongs to.
QUOTE_CHECK: Final = "5"


class UnmatchedQuote(BaseModel):
    """One ticket quote the plan does not reproduce."""

    model_config = _STRICT

    quote: str
    fragment: str
    line: int
    trigger: str


class QuoteVerdicts(BaseModel):
    """The pre-pass output: ``{"quotes_checked", "unmatched": [...]}``."""

    model_config = _STRICT

    quotes_checked: int
    unmatched: list[UnmatchedQuote]


def _finding(entry: UnmatchedQuote) -> ReviewedFinding:
    finding = Finding.model_validate(
        {
            "severity": _MUST_FIX,
            "file": _PLAN_FILE,
            "line_start": None,
            "line_end": None,
            "summary": f"{_QUOTE_SUMMARY}{entry.fragment}",
            "consequence": (
                f"The plan cites ticket line {entry.line} ({entry.trigger}) in "
                "words the ticket does not contain."
            ),
            "suggested_fix": (
                "Quote the ticket verbatim, or stop presenting it as a quote."
            ),
            "evidence": entry.quote,
            "confidence": "HIGH",
        }
    )
    return ReviewedFinding(
        finding=finding,
        kind=FindingKind.GAP,
        effective_severity=_MUST_FIX,
        mechanical=True,
    )


def _open_mechanical(ledger: PlanLedger) -> dict[str, str]:
    """Open ticket-quote record ids by the quote their evidence stores.

    Only a record that carries a ticket quote counts: a mechanical record
    without the quote summary (a reviewer's exempt Citation) keeps the
    status the reviewer gave it.
    """
    return {
        record.evidence: record.id
        for record in ledger.findings
        if record.mechanical
        and record.summary.startswith(_QUOTE_SUMMARY)
        and record.status is not FindingStatus.RESOLVED
    }


def quote_findings(
    verdicts: QuoteVerdicts, ledger: PlanLedger
) -> list[ReviewedFinding]:
    """One mechanical Citation MUST_FIX per unmatched quote, deduplicated.

    A quote that is already an open mechanical record on *ledger* is not
    raised again; its status carries it.
    """
    open_quotes = _open_mechanical(ledger)
    seen: set[str] = set()
    findings: list[ReviewedFinding] = []
    for entry in verdicts.unmatched:
        if entry.quote in seen or entry.quote in open_quotes:
            continue
        seen.add(entry.quote)
        findings.append(_finding(entry))
    return findings


def coerce_mechanical_statuses(
    verdicts: QuoteVerdicts,
    ledger: PlanLedger,
    reports: Sequence[FindingStatusReport],
) -> tuple[FindingStatusReport, ...]:
    """*reports* with each open mechanical record's status taken from *verdicts*.

    A record is ``resolved`` iff its quote is no longer unmatched; the
    reviewer's own status for that id is replaced.
    """
    open_quotes = _open_mechanical(ledger)
    mechanical = set(open_quotes.values())
    unmatched = {entry.quote for entry in verdicts.unmatched}
    kept = [report for report in reports if report.finding_id not in mechanical]
    kept.extend(
        FindingStatusReport(finding_id, _OPEN if quote in unmatched else _RESOLVED)
        for quote, finding_id in open_quotes.items()
    )
    return tuple(kept)


__all__ = [
    "QUOTE_CHECK",
    "QuoteVerdicts",
    "UnmatchedQuote",
    "coerce_mechanical_statuses",
    "quote_findings",
]
