"""Builders for the plan-ledger tests (#4245, #4255).

Plain functions and constants, no fixtures. ``make_ledger`` and
``make_ledger_finding`` build stored-shape models directly; ``record_plan_round``
drives the real codex PLAN writer (``record_station_review``); ``seed_ledger``
writes a ledger to the store and returns the digest a queue row carries.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Final

from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    PLAN_LEDGER_SCHEMA_VERSION,
    LedgerFinding,
    PlanLedger,
    ReviewedFinding,
    canonical_ledger_json,
    ledger_path,
    record_station_review,
    write_ledger,
)
from tests._shared.review_builders import _make_finding
from tests._ticket_view_helpers import ACME, ACME_TICKET

if TYPE_CHECKING:
    from cw.models import ClientConfig

LINEAGE: Final = "a" * 32
OTHER_LINEAGE: Final = "b" * 32
FINGERPRINT: Final = "f" * 64
SECTION: Final = "c" * 64

STATION: Final = "Plan Reviewer"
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
