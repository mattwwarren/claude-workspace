"""The ``ClaimedComment`` row model (RFC 0028 H2, #4598)."""

from __future__ import annotations

from datetime import UTC, datetime

from cw.models import Stage, TicketTask
from cw.models.posted_comment import ClaimedComment

NODE_ID = "IC_kwDORXDxKc8AAAAB5JTa6A"


def test_a_minimal_claim_is_unsettled() -> None:
    claim = ClaimedComment.model_validate(
        {"comment_id": NODE_ID, "session_id": "s-1", "stage": "plan"}
    )

    assert claim.stage is Stage.PLAN
    assert (claim.looked_up, claim.no_match, claim.unmarked_reported) == (
        False,
        False,
        False,
    )
    assert claim.last_attempt_at is None


def test_a_claim_round_trips_through_the_row() -> None:
    claim = ClaimedComment(
        comment_id=NODE_ID,
        session_id="s-1",
        stage=Stage.REVIEW,
        looked_up=True,
        no_match=True,
        last_attempt_at=datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
        unmarked_reported=True,
    )
    row = TicketTask(ticket_id="T-1", client="acme", posted_comments=[claim])

    loaded = TicketTask.model_validate_json(row.model_dump_json())

    assert loaded.posted_comments == [claim]


def test_an_unknown_key_from_a_newer_cw_is_ignored() -> None:
    claim = ClaimedComment.model_validate(
        {"comment_id": "1", "session_id": "s", "stage": "impl", "later_field": 1}
    )

    assert claim.comment_id == "1"


def test_the_row_field_is_always_dumped() -> None:
    row = TicketTask(ticket_id="T-1", client="acme")

    assert row.model_dump(mode="json")["posted_comments"] == []
