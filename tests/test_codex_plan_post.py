"""Tests for cw.codex_plan._post: the plan and park comment text (#3060 R9, #4601)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from cw.codex_plan._post import (
    ASSOCIATION_UNKNOWN_HINT,
    PARK_HEADER,
    PLAN_POST_HEADER,
    CommentNotes,
    compose_plan_post,
    render_decision_items,
    render_park_comment,
)
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_questions import PlanQuestions
from cw.plan_review import decision_park_heading
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from cw.models import TicketTask

_TICKET = "GEN-7"
_SMALL = "## Summary\n\nThe plan.\n\n**Scope tier:** small\n"
_LARGE = _SMALL.replace("small", "large")
_QUESTION = {"question": "Which store?", "recommendation": "(a)"}
_PREMISE = {"claim": "The API is stable"}
_NONE = PlanQuestions(ambiguities=[], premises=[])
_ASKED = PlanQuestions(ambiguities=[_QUESTION], premises=[_PREMISE])


def _park(**overrides: Any) -> str:
    fields: dict[str, Any] = {
        "ticket_id": _TICKET,
        "client_name": "acme",
        "ambiguities": [_QUESTION],
        "premises": [_PREMISE],
        "tier": "small",
        "fingerprint": "d" * 64,
        "approved_fingerprint": None,
        "draft_body": "DRAFT BODY",
        **overrides,
    }
    return render_park_comment(**fields)


class TestParkComment:
    def test_the_sections_are_in_order(self) -> None:
        text = _park(tier="large", approved_fingerprint="e" * 64)
        assert text.startswith(f"{PARK_HEADER}\n\nDraft fingerprint: `{'d' * 64}`\n\n")
        parts = (
            "1. Which store?\n   - recommendation: (a)\n2. The API is stable",
            "### How to answer",
            "### Approval requested",
            "### Draft plan (unreviewed — context only)\n\nDRAFT BODY\n",
        )
        positions = [text.index(part) for part in parts]
        assert positions == sorted(positions)
        assert "e" * 64 in text
        assert "auto-dev-preflight-resolutions" not in text

    def test_a_small_plan_requests_no_approval(self) -> None:
        text = _park()
        assert "### How to answer" in text
        assert "### Approval requested" not in text

    def test_an_approval_park_without_items(self) -> None:
        text = _park(tier="large", ambiguities=[], premises=[], mismatch=True)
        assert "No open ambiguities or premises." in text
        assert "### How to answer" not in text
        assert "fingerprint mismatch" in text
        assert "approved fingerprint: `none`" in text

    def test_approval_section_names_the_row_command_and_no_comment_route(self) -> None:
        text = _park(tier="large", ambiguities=[], premises=[])
        section = text.split("### Approval requested", 1)[1]
        assert f"Run `cw dev-queue approve {_TICKET} -c acme`" in section
        assert "No ticket comment approves a plan." in section
        assert "fingerprint mismatch" not in section
        assert "auto-dev-comment-approval" not in text

    def test_how_to_answer_names_only_the_resolve_command(self) -> None:
        section = _park().split("### How to answer", 1)[1].split("###", 1)[0]
        assert section.strip() == (
            "Write your answers to a decisions file, numbered as the items above, "
            f"then run `cw dev-queue resolve {_TICKET} -c acme --file <decisions.md>`. "
            "It records them on the dev-queue row (no tracker comment needed)."
        )
        hinted = _park(comments=CommentNotes(body_association_unknown=True))
        assert (
            "The ticket body's Pre-flight Resolutions section did not bind: "
            f"{ASSOCIATION_UNKNOWN_HINT}." in hinted
        )

    def test_a_decision_park_lists_the_exact_item_ids(self) -> None:
        items = [_QUESTION, {"question": "Which cache?"}]
        text = _park(tier="large", ambiguities=items, premises=[], decision_ordinal=2)
        assert f"2. Which cache?\n\n{decision_park_heading(2)}\n" in text
        section = text.split("### How to answer", 1)[1].split("###", 1)[0]
        assert "in order: `R2.A1`, `R2.A2`." in section
        command = f"cw dev-queue resolve {_TICKET} -c acme --file <decisions.md>"
        assert f"`{command}`" in section
        assert "### Approval requested" not in text

    def test_the_first_decision_park_uses_bare_ids(self) -> None:
        text = _park(premises=[], decision_ordinal=1)
        assert "in order: `A1`." in text

    def test_decision_items_are_the_comments_own_text(self) -> None:
        text = render_decision_items([_QUESTION], 1)
        assert text.startswith("1. Which store?")
        assert text.endswith(f"\n\n{decision_park_heading(1)}")
        assert text in _park(premises=[], decision_ordinal=1)


def _row(approved: str | None = None) -> TicketTask:
    task = _make_ticket_task(ticket_id=_TICKET, client="acme")
    if approved is None:
        return task
    return task.model_copy(
        update={
            "plan_approved_at": datetime(2026, 11, 1, tzinfo=UTC),
            "plan_approved_fingerprint": approved,
        }
    )


def _compose(
    draft: str,
    questions: PlanQuestions = _NONE,
    *,
    row: TicketTask | None = None,
    plan_only: bool = False,
) -> str:
    return compose_plan_post(
        ticket_id=_TICKET,
        client_name="acme",
        draft_text=draft,
        questions=questions,
        row=row,
        plan_only=plan_only,
        comments=CommentNotes(),
    )


class TestComposePlanPost:
    @pytest.mark.parametrize("draft", [_SMALL, _LARGE])
    def test_open_questions_give_a_park(self, draft: str) -> None:
        text = _compose(draft, _ASKED)
        assert text.startswith(PARK_HEADER)
        assert "2. The API is stable" in text
        assert ("### Approval requested" in text) is (draft is _LARGE)

    def test_a_small_draft_with_nothing_open_is_a_plan_post(self) -> None:
        text = _compose(_SMALL)
        fingerprint = compute_plan_draft_fingerprint(_SMALL)
        assert text == (
            f"{PLAN_POST_HEADER}\n\nDraft fingerprint: `{fingerprint}`\n\n{_SMALL}"
        )

    @pytest.mark.parametrize("row", [None, _row()], ids=["no-row", "unapproved"])
    def test_an_unapproved_large_draft_asks_for_approval(
        self, row: TicketTask | None
    ) -> None:
        text = _compose(_LARGE, row=row)
        assert text.startswith(PARK_HEADER)
        assert "### Approval requested" in text
        assert "fingerprint mismatch" not in text

    def test_an_approved_large_draft_is_a_plan_post(self) -> None:
        row = _row(compute_plan_draft_fingerprint(_LARGE))
        text = _compose(_LARGE, row=row)
        assert text.startswith(PLAN_POST_HEADER)
        assert "### Approval requested" not in text

    def test_an_approved_large_draft_with_questions_asks_for_no_approval(self) -> None:
        row = _row(compute_plan_draft_fingerprint(_LARGE))
        text = _compose(_LARGE, _ASKED, row=row)
        assert text.startswith(PARK_HEADER)
        assert "### Approval requested" not in text

    @pytest.mark.parametrize("plan_only", [False, True])
    def test_a_changed_large_draft_shows_both_fingerprints(
        self, plan_only: bool
    ) -> None:
        text = _compose(_LARGE, row=_row("c" * 64), plan_only=plan_only)
        assert text.startswith(PLAN_POST_HEADER if plan_only else PARK_HEADER)
        assert "fingerprint mismatch" in text
        assert "c" * 64 in text
        assert compute_plan_draft_fingerprint(_LARGE) in text

    def test_plan_only_is_never_a_park(self) -> None:
        text = _compose(_SMALL, _ASKED, plan_only=True)
        assert text.startswith(PLAN_POST_HEADER)
        assert PARK_HEADER not in text
        assert "Which store?" not in text

    def test_the_bookkeeping_and_the_sign_off_markers_are_not_posted(self) -> None:
        leading = (
            "<!-- plan-stage-scan-round: 2 -->\n"
            "<!-- plan-spec-reviewed: 2020-01-01 v2 -->\n"
        )
        assert _compose(leading + _SMALL) == _compose(_SMALL)
