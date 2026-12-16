"""Map reviewer status to confidence and distinguish coverage gaps from failures."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from cw.auto_dev_result import AgentHealthEntry, Health
from cw.codex_review._const import _TRANSIENT_FAILURE_REASONS
from cw.executor_diagnostics import append_diagnostics_pointer

if TYPE_CHECKING:
    from cw.review_findings import (
        ReviewerFindingsDocument,
        ReviewerHealthStatus,
        ReviewerRunFailure,
    )


def _has_transient_failure(failures: list[ReviewerRunFailure]) -> bool:
    """True when at least one of *failures* is retry-eligible (#1836).

    Single source of truth for both `synthesize_codex_review_result` blocked
    dispositions (zero-documents and partial-review) that derive
    `Blocker.retry_eligible` from `_TRANSIENT_FAILURE_REASONS` — kept as one
    function so the two branches can't drift on what "transient" means.
    """
    return any(f.reason in _TRANSIENT_FAILURE_REASONS for f in failures)


def _format_failures_detail(
    failures: list[ReviewerRunFailure], *, session_id: str
) -> str:
    """Render *failures* as a short ``role (reason)`` summary for ``details``.

    Appends a pointer to the on-disk diagnostics bundle so an operator reading
    the blocked sentinel knows where the per-role failure artifacts landed.

    A failure's ``detail`` (#2864: the sizes of a prompt-size rejection, the
    ``shard i/n`` of a sharded round) follows its pair after one space, only
    when set, so a summary of detail-less failures is unchanged.
    """
    summary = "; ".join(
        f"{f.role} ({f.reason}) {f.detail}" if f.detail else f"{f.role} ({f.reason})"
        for f in failures
    )
    return append_diagnostics_pointer(summary, session_id=session_id)


_STATUS_TO_CONFIDENCE: dict[ReviewerHealthStatus, Literal["HIGH", "MEDIUM", "LOW"]] = {
    "ok": "HIGH",
    "degraded": "MEDIUM",
    "failed": "LOW",
}


def _format_degraded_document_highlights(
    documents: list[ReviewerFindingsDocument], *, session_id: str
) -> list[str]:
    """Render every non-``"ok"`` *documents* entry as a friction highlight.

    One ``f"{role}: {status} — {detail}"`` line per non-``"ok"`` document,
    plus a trailing bare diagnostics-pointer entry (#2094) so an operator's
    next click lands on the per-role documents :func:`_persist_codex_role_document`
    just wrote. Mirrors
    ``cw.codex_fix_loop.snapshot._with_snapshot_pointer``'s
    list-append-one-pointer-item shape combined with
    :func:`_format_failures_detail`'s ``append_diagnostics_pointer`` call.

    Empty-case contract: when every document's ``status == "ok"``, this
    returns ``[]`` — no per-document entries and no trailing pointer, so a
    fully clean pass adds zero new ``friction_highlights`` items. No document
    is masked, per #2094's non-masking decision.
    """
    highlights = [
        f"{doc.reviewer_role}: {doc.status} — {doc.detail}"
        for doc in documents
        if doc.status != "ok"
    ]
    if not highlights:
        return []
    return [*highlights, append_diagnostics_pointer("", session_id=session_id)]


def _derive_health(documents: list[ReviewerFindingsDocument]) -> Health:
    """Keep coverage gaps visible without vetoing a completed review (#4393).

    Synthesis already handles run failures and MUST_FIX findings. A degraded
    document covers the diff with limitations, while a failed document means
    the role could not evaluate it. Only the latter requires a human.
    """
    statuses = {doc.status for doc in documents}
    worst: ReviewerHealthStatus = "ok"
    if "failed" in statuses:
        worst = "failed"
    elif "degraded" in statuses:
        worst = "degraded"
    return Health(
        lowest_agent_confidence=_STATUS_TO_CONFIDENCE[worst],
        any_incomplete_risk=worst != "ok",
        recommendation="EXIT_FOR_HUMAN_REVIEW" if worst == "failed" else "PROCEED",
        agent_health_summary=[
            AgentHealthEntry(
                agent_id=doc.reviewer_role,
                confidence=_STATUS_TO_CONFIDENCE[doc.status],
            )
            for doc in documents
        ],
    )
