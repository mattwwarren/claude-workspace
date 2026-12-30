"""Builders for the plan-ledger tests (#4245, #4255).

Plain functions and constants, no fixtures. ``make_ledger`` and
``make_ledger_finding`` build stored-shape models directly; ``record_plan_round``
drives the real codex PLAN writer (``record_station_review``); ``seed_ledger``
writes a ledger to the store and returns the digest a queue row carries.

The underscore helpers drive the Claude-native lane
(``cw.plan_review._service``) for the ``acme``/``ACM-1`` row: reviewer messages
as ``PlanReviewerDocument`` JSON, one ``record`` call, and reads of the stored
ledger and verdict.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Final

from cw.plan_fingerprint import (
    LeadingBlock,
    compute_plan_draft_fingerprint,
    render_leading_block,
)
from cw.plan_ledger import (
    PLAN_LEDGER_SCHEMA_VERSION,
    FindingKind,
    FindingStatus,
    LedgerFinding,
    PlanLedger,
    ReviewedFinding,
    canonical_ledger_json,
    ledger_path,
    read_ledger,
    record_station_review,
    write_ledger,
)
from cw.plan_review import (
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    decision_park_heading,
)
from cw.plan_review import _service as service
from tests._shared.review_builders import _make_finding
from tests._ticket_view_helpers import ACME, ACME_TICKET, queue_row

if TYPE_CHECKING:
    from cw.models import ClientConfig
    from cw.plan_review import LedgerVerdict

LINEAGE: Final = "a" * 32
OTHER_LINEAGE: Final = "b" * 32
FINGERPRINT: Final = "f" * 64
SECTION: Final = "c" * 64

STATION: Final = "Plan Reviewer"
_ROLE: Final = STATION
PLAN_A: Final = (
    "## Summary\n\nAdd the widget.\n\n## Files Modified\n\n- src/cw/widget.py\n"
)
FINDING_EVIDENCE_TEXT: Final = "EVIDENCE-TEXT-NOT-FOR-LOGS"


def make_ledger_finding(
    finding_id: str = "PF-aaaaaaaa-1", **updates: object
) -> LedgerFinding:
    """One stored ledger finding; *updates* override any field."""
    data: dict[str, object] = {
        "id": finding_id,
        "source_key": "d" * 64,
        "station": STATION,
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


def make_ledger(*findings: LedgerFinding, **updates: object) -> PlanLedger:
    """A ledger holding *findings*, or one default finding when given none."""
    data: dict[str, object] = {
        "ticket_id": "ACM-1",
        "client": "acme",
        "base_branch": "main",
        "lineage_id": LINEAGE,
        "round": 1,
        "revision": 3,
        "draft_fingerprint": FINGERPRINT,
        "findings": findings or (make_ledger_finding(),),
    }
    data.update(updates)
    return PlanLedger.model_validate(data)


def make_reviewed_finding(
    summary: str, severity: str = "SHOULD_FIX"
) -> ReviewedFinding:
    """One station finding as the codex PLAN writer ingests it."""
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


def record_plan_round(
    client: ClientConfig,
    plan: str = PLAN_A,
    *findings: ReviewedFinding,
    reviewed: bool = True,
) -> PlanLedger:
    """Record one Plan Reviewer round through the real writer."""
    return record_station_review(
        client,
        ACME_TICKET,
        station=STATION,
        plan_text=plan,
        draft_fingerprint=compute_plan_draft_fingerprint(plan),
        findings=findings,
        reviewed=reviewed,
    )


def seed_ledger(
    *findings: LedgerFinding, ticket_id: str, client: str, **updates: object
) -> str:
    """``write_ledger(make_ledger(...))`` for the row's identity; return its digest.

    The ledger's *ticket_id* and *client* must equal the seeded row's exactly,
    or the read reports ``mismatch``.
    """
    ledger = make_ledger(*findings, ticket_id=ticket_id, client=client, **updates)
    return write_ledger(ledger)


def untrusted_digest(
    reason: str, *, ticket_id: str = ACME_TICKET, client: str = ACME
) -> str:
    """A digest for the row ``client`` / ``ticket_id`` whose ledger read fails.

    *reason* is the ``LedgerUntrustedError.reason`` the read reports.
    """
    identity = {"ticket_id": ticket_id, "client": client}
    if reason == "invalid":
        return "not-a-digest"
    if reason == "missing":
        return "e" * 64
    if reason == "mismatch":
        digest = write_ledger(make_ledger(**identity))
        ledger_path(client, ticket_id, digest).write_text(
            canonical_ledger_json(make_ledger(round=9, **identity)), encoding="ascii"
        )
        return digest
    data = json.loads(canonical_ledger_json(make_ledger(**identity)))
    data["schema_version"] = PLAN_LEDGER_SCHEMA_VERSION + 1
    raw = json.dumps(data).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = ledger_path(client, ticket_id, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return digest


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


def _resolved() -> dict[str, str]:
    return dict.fromkeys(_open_ids(), "resolved")


def _draft(*entries: str, plan: str = PLAN_A) -> str:
    """*plan* under a leading block carrying *entries* as settled lines."""
    return render_leading_block(LeadingBlock(scan_round=1, settled=entries)) + plan


def _park_comment(ordinal: int) -> str:
    return f"## Decisions\n\n{decision_park_heading(ordinal)}\n"


def _unattributed(verdict: LedgerVerdict) -> list[str]:
    prefix = PLAN_DECISION_UNATTRIBUTED_PREFIX
    return [token for token in verdict.friction if token.startswith(prefix)]
