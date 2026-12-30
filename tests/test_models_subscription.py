"""Tests for ``cw.models.subscription``: request validators and id helpers (#3979)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cw.models.subscription import (
    SHORT_ID_LEN,
    MarkRequest,
    SubscriptionRequest,
    canonical_ticket,
    short_id,
)


class TestHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("#12", "12"), ("  #12  ", "12"), ("12", "12"), ("##5", "5"), ("#", "")],
    )
    def test_canonical_ticket(self, raw: str, expected: str) -> None:
        assert canonical_ticket(raw) == expected

    def test_short_id_is_first_eight_chars(self) -> None:
        full = "0123456789abcdef" * 2
        assert short_id(full) == "01234567"
        assert len(short_id(full)) == SHORT_ID_LEN

    def test_short_id_of_short_input_is_unchanged(self) -> None:
        assert short_id("abc") == "abc"


class TestMarkRequest:
    def test_ticket_only(self) -> None:
        assert MarkRequest.model_validate({"ticket": "#12"}).ticket == "12"

    def test_pr_only(self) -> None:
        request = MarkRequest.model_validate({"pr": 5})
        assert request.pr == 5
        assert request.ticket is None

    @pytest.mark.parametrize(
        "body",
        [
            {"ticket": "1", "pr": 2},
            {},
            {"ticket": None, "pr": None},
        ],
        ids=["both", "neither", "both-null"],
    )
    def test_exactly_one_required(self, body: dict[str, object]) -> None:
        with pytest.raises(ValidationError, match="exactly one"):
            MarkRequest.model_validate(body)

    @pytest.mark.parametrize("pr", [True, "3", 0, -1, 1.5])
    def test_pr_must_be_a_positive_strict_int(self, pr: object) -> None:
        with pytest.raises(ValidationError):
            MarkRequest.model_validate({"pr": pr})

    def test_blank_ticket_rejected(self) -> None:
        with pytest.raises(ValidationError, match="blank"):
            MarkRequest.model_validate({"ticket": "  #  "})

    def test_extra_key_rejected(self) -> None:
        with pytest.raises(ValidationError):
            MarkRequest.model_validate({"ticket": "1", "other": "x"})


class TestSubscriptionRequest:
    @pytest.mark.parametrize(
        "body",
        [
            {"client": None, "lanes": ["a"]},
            {"client": None, "tickets": ["1"]},
        ],
        ids=["lanes", "tickets"],
    )
    def test_narrowing_needs_a_client(self, body: dict[str, object]) -> None:
        with pytest.raises(ValidationError, match="need a client"):
            SubscriptionRequest.model_validate(body)

    def test_null_client_alone_is_accepted(self) -> None:
        request = SubscriptionRequest.model_validate({"client": None})
        assert request.client is None
        assert request.lanes == []
        assert request.tickets == []

    def test_tickets_are_canonicalised(self) -> None:
        request = SubscriptionRequest.model_validate(
            {"client": "acme", "tickets": ["#7", " 8 "]}
        )
        assert request.tickets == ["7", "8"]

    def test_blank_ticket_rejected(self) -> None:
        with pytest.raises(ValidationError, match="blank"):
            SubscriptionRequest.model_validate({"client": "acme", "tickets": ["#"]})

    def test_blank_lane_rejected(self) -> None:
        with pytest.raises(ValidationError, match="lane is blank"):
            SubscriptionRequest.model_validate({"client": "acme", "lanes": [""]})

    def test_blank_client_rejected(self) -> None:
        with pytest.raises(ValidationError, match="client is blank"):
            SubscriptionRequest.model_validate({"client": "  "})

    def test_extra_key_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SubscriptionRequest.model_validate({"client": "acme", "other": 1})

    def test_missing_client_key_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SubscriptionRequest.model_validate({})
