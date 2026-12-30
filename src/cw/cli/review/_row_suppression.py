"""Apply the dev-queue row's finding dispositions to a Claude-lane verdict (#4654).

The row (``TicketTask.finding_dispositions``, written by ``cw review settle`` and
``cw review converge operator-settle``) is the only record that can settle a
finding. ``cw review check-voided`` applies it before adjudication, and ``cw
review adjudicate`` recomputes it to prove that an engine finding's ``reject``
is row-backed. Both call :func:`row_suppressed_verdict`, so they read the same
ledger through the same provenance, claim-tier and drift gates as the codex lane.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_lane_config import (
    _refuse_unguarded_claim_tier,
    _resolve_claim_tier_enabled,
    _resolve_disposition_drift_check_enabled,
)
from cw.config import get_client, load_effective_config
from cw.dev_queue.review_records import find_ticket_row
from cw.review_finding_dispositions import suppress_adjudicated_findings

if TYPE_CHECKING:
    from pathlib import Path

    from cw.review_findings import ReviewVerdict


def row_suppressed_verdict(
    verdict: ReviewVerdict,
    *,
    ticket_id: str,
    client: str,
    worktree: Path,
    emit_events: bool,
) -> ReviewVerdict:
    """*verdict* with every finding the row's ledger settles stamped rejected.

    Raises:
        ClaimTierArmingError: the claim tier is armed with the drift check off.
        CwError: no row for the ticket, or the client is not configured.
        OSError, ValueError: the store or the config cannot be read.
    """
    row = find_ticket_row(ticket_id, client)
    client_config = get_client(client)
    config = load_effective_config()
    claim_tier = _resolve_claim_tier_enabled(client_config, row, config)
    drift_check = _resolve_disposition_drift_check_enabled(client_config, row, config)
    _refuse_unguarded_claim_tier(
        lane=row.lane, claim_tier_enabled=claim_tier, drift_check_enabled=drift_check
    )
    return suppress_adjudicated_findings(
        verdict,
        row.finding_dispositions,
        ticket_id=ticket_id,
        claim_tier_enabled=claim_tier,
        disposition_drift_check_enabled=drift_check,
        reviewed_sha=verdict.reviewed_sha,
        worktree=worktree,
        emit_events=emit_events,
    )
