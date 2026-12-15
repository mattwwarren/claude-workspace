"""Park-comment and settlement-claim builders for the codex PLAN tests (#4256).

One concern: a cw-authored park comment as the snapshot carries it, and one
settlement claim. Promoted from ``tests/test_codex_plan_settle.py`` so the
decision-park tests reuse them. The body is composed from the production
:data:`~cw.codex_plan._post.PARK_HEADER` and
:data:`~cw.gh.AGENT_COMMENT_MARKER`, so no test keeps its own copy of either.
"""

from __future__ import annotations

from typing import Final

from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._result import PlanSettlement
from cw.gh import AGENT_COMMENT_MARKER
from tests._shared.ticket_context import make_comment

#: A scan park's body: two numbered items and no ``### Decision park`` line.
PARK_BODY: Final = (
    f"{PARK_HEADER}\n\n1. Which store?\n   - alternatives: (a) redis (b) disk\n"
    f"2. X holds\n\n### How to answer\n\n...\n\n{AGENT_COMMENT_MARKER}"
)


def park_comment_raw(comment_id: str, created_at: str, body: str = PARK_BODY) -> object:
    """An agent-authored snapshot comment holding the park *body*."""
    return make_comment(
        comment_id,
        body=body,
        author_id="bot",
        created_at=created_at,
        agent_authored=True,
    )


def settlement_claim(item_id: str, token: str, source: str = "c9") -> PlanSettlement:
    """One settlement claim the PLAN turn makes."""
    return PlanSettlement(item_id=item_id, token=token, source=source)


__all__ = ["PARK_BODY", "park_comment_raw", "settlement_claim"]
