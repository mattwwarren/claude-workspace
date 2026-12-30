"""Best-effort counts for the flow report, emitted after the ledger commit."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cw.codex_review_signals import record_event_best_effort
from cw.models import OrchestratorEventType
from cw.plan_ledger import _review

if TYPE_CHECKING:
    from cw.plan_ledger._models import PlanLedger


def _rule(rule_id: str | None) -> str | None:
    if rule_id is None or re.fullmatch(r"C[0-9]{1,2}\.[0-9]{1,2}", rule_id):
        return rule_id
    return "other"


def _emit(ledger: PlanLedger, action: str, **details: object) -> None:
    record_event_best_effort(
        OrchestratorEventType.PLAN_LEDGER_RECORDED,
        {
            "ticket_id": ledger.ticket_id,
            "client": ledger.client,
            "action": action,
            **details,
        },
        ledger.ticket_id,
    )


def emit_review(before: PlanLedger, after: PlanLedger, *, binding: bool) -> None:
    """Record only newly added MUST_FIX findings, without any finding text."""
    known = {item.id for item in before.findings}
    _emit(
        after,
        "review",
        binding=binding,
        rule_bar_active=_review.RULE_BAR_ACTIVE,
        decision_park=after.decision_park != before.decision_park,
        must_fix=[
            {
                "rule_id": _rule(item.rule_id),
                "kind": item.kind.value,
                "effective_severity": item.effective_severity,
                "outside_delta": item.outside_delta,
            }
            for item in after.findings
            if item.id not in known and item.original_severity == "MUST_FIX"
        ],
    )


def emit_revision(ledger: PlanLedger) -> None:
    """Count a committed request for revision."""
    _emit(ledger, "revision")


def emit_decision_park(ledger: PlanLedger) -> None:
    """Count a standalone Codex decision park."""
    _emit(ledger, "decision_park", decision_park=True)
