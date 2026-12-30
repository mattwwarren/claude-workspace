"""What outlives the comment-anchored void record (#1814, removed by #4654).

A void was read from a ticket comment, and no comment settles a finding any
more: the dev-queue row's dispositions do (:mod:`cw.review_finding_dispositions`).
Two names stay. ``cw.review_history`` still reads old ``review.finding_voided``
events, and the converge ledger normalizes finding summaries.

Import these names from their owners' packages, not from this private submodule.
"""

from __future__ import annotations

#: The start of the rationale stamped on a voided finding: this text, then
#: the voiding operator comment id, then a space. ``cw.review_history``
#: corroborates an old ``review.finding_voided`` event by this exact shape.
VOIDED_RATIONALE_PREFIX = "suppressed: matches finding voided by operator comment "


def _normalize_finding_text(text: str) -> str:
    """Collapse *text*'s whitespace, leaving every other character alone.

    Deliberately NOT :func:`cw.review_findings._normalize_diff_text`, which
    strips a leading ``+``/``-`` per line. That is right for diff text and
    wrong for a ``summary``, where a leading ``-`` is an ordinary English
    character and stripping it would silently equate two different sentences.
    """
    return " ".join(text.split())
