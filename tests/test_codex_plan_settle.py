"""Tests for cw.codex_plan._settle: settlement validation and stubs (#3464)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._settle import (
    DEFERRED_STUB,
    ParkState,
    SettleOutcome,
    park_state,
    unresolved_stubs,
    validate_settlements,
)
from cw.codex_plan._tracker import observe_tracker
from cw.gh import agent_marked_body
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import Stage
from cw.models.posted_comment import ClaimedComment
from cw.plan_fingerprint import LeadingBlock
from cw.plan_review import PlanSettlement
from cw.ticket_snapshot import (
    Purpose,
    SnapshotComment,
    SnapshotContext,
    bound_comments,
)
from cw.tracker_post import split_text, wrap_part
from tests._shared.plan_park_builders import PARK_BODY as _PARK_BODY
from tests._shared.plan_park_builders import park_comment_raw
from tests._shared.plan_park_builders import settlement_claim as _claim
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._tool_fakes import plan_sentinel
from tests.test_codex_plan_resume import _seed, _settling_turn, _snap
from tests.test_codex_plan_run import add_stations, harness

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.ticket_snapshot import TicketSnapshot
    from tests.test_codex_plan_run import Harness

__all__ = ["harness"]


def _park(comment_id: str, created_at: str, body: str = _PARK_BODY) -> SnapshotComment:
    """The shared park comment, narrowed: its builder is typed ``object``."""
    comment = park_comment_raw(comment_id, created_at, body)
    assert isinstance(comment, SnapshotComment)
    return comment


def _unclaimed(
    snapshot: TicketSnapshot, ctx: SnapshotContext, purpose: Purpose
) -> list[dict[str, object]]:
    return bound_comments(
        snapshot, ctx, purpose, claimed_ids=frozenset(), claim_hold=False
    )


def _state(ordinal: int = 1) -> ParkState:
    return ParkState(ordinal=ordinal, newest_body=_PARK_BODY)


def _validate(
    *claims: PlanSettlement,
    park: ParkState | None = None,
    settled: tuple[str, ...] = (),
) -> SettleOutcome:
    return validate_settlements(
        claims,
        park=park or _state(),
        settled=settled,
        comment_ids={"c9"},
        row_rounds={2},
    )


class TestValidate:
    def test_accepts_a_bare_id_at_park_one(self) -> None:
        outcome = _validate(_claim("A1", "ADOPTED"))
        assert outcome.settled_entries() == ("A1: ADOPTED",)
        assert outcome.rejected == ()

    def test_accepts_a_round_qualified_id_at_park_two(self) -> None:
        outcome = _validate(_claim("R2.P2", "CONFIRMED"), park=_state(2))
        assert outcome.settled_entries() == ("R2.P2: CONFIRMED",)

    @pytest.mark.parametrize(
        ("item_id", "ordinal"), [("R1.A1", 1), ("A1", 2), ("R3.A1", 2), ("R2.A1", 1)]
    )
    def test_rejects_a_qualifier_not_equal_to_k(
        self, item_id: str, ordinal: int
    ) -> None:
        outcome = _validate(_claim(item_id, "ADOPTED"), park=_state(ordinal))
        assert outcome.accepted == ()
        assert "round qualifier" in outcome.rejected[0][1]

    def test_rejects_a_token_of_the_wrong_letter(self) -> None:
        outcome = _validate(_claim("A1", "CONFIRMED"))
        assert outcome.rejected[0][1] == "not a settled-line token for this id"

    def test_rejects_a_non_id(self) -> None:
        assert _validate(_claim("Q1", "ADOPTED")).rejected[0][1] == "not an item id"

    def test_rejects_an_alternative_absent_from_the_item(self) -> None:
        assert _validate(_claim("A1", "ALT-b")).accepted
        outcome = _validate(_claim("A1", "ALT-z"))
        assert outcome.rejected[0][1] == "alternative absent from the item"

    def test_rejects_an_already_settled_id(self) -> None:
        outcome = _validate(_claim("A1", "ADOPTED"), settled=("A1: ALT-a",))
        assert outcome.rejected[0][1] == "already settled"

    def test_rejects_a_repeat_within_one_turn(self) -> None:
        outcome = _validate(_claim("A1", "ADOPTED"), _claim("A1", "ALT-a"))
        assert outcome.settled_entries() == ("A1: ADOPTED",)
        assert outcome.rejected[0][1] == "already settled"

    def test_rejects_an_item_absent_from_the_park_comment(self) -> None:
        outcome = _validate(_claim("A7", "ADOPTED"))
        assert outcome.rejected[0][1] == "item absent from the park comment"

    def test_sources(self) -> None:
        assert _validate(_claim("A1", "ADOPTED", "row:2")).accepted
        outcome = _validate(_claim("A1", "ADOPTED", "row:9"))
        assert outcome.rejected[0][1] == "unknown source"
        assert _validate(_claim("A1", "ADOPTED", "x")).rejected[0][1] == (
            "unknown source"
        )

    def test_fail_closed_without_a_park_comment(self) -> None:
        outcome = _validate(
            _claim("A1", "ADOPTED"), park=ParkState(ordinal=0, newest_body=None)
        )
        assert outcome.rejected[0][1] == "no park comment"


class TestParkState:
    def test_reads_raw_comments_by_header_and_agent_marker(self) -> None:
        imitation = make_comment("human", body=_PARK_BODY, created_at="2026-11-30T0")
        snapshot = make_snapshot_from([_park("p1", "2026-11-20T00:00:00Z"), imitation])
        state = park_state(snapshot)
        assert state.ordinal == 1

    def test_park_comments_survive_a_non_github_context(self) -> None:
        snapshot = make_snapshot_from([_park("p1", "2026-11-20T00:00:00Z")])
        mcp = SnapshotContext(github=False, operator_ids=("operator",))
        assert _unclaimed(snapshot, mcp, Purpose.OPERATOR_TEXT) == []
        assert _unclaimed(snapshot, mcp, Purpose.VOIDED_AND_SETTLE) == []
        assert park_state(snapshot).ordinal == 1

    def test_k_counts_every_park_comment_and_newest_is_last(self) -> None:
        empty = f"{PARK_HEADER}\n\nNo open ambiguities or premises."
        snapshot = make_snapshot_from(
            [
                _park("p1", "2026-11-25T00:00:00Z", empty),
                _park("p2", "2026-11-01T00:00:00Z", empty),
                _park("p3", "2026-11-02T00:00:00Z"),
            ]
        )
        state = park_state(snapshot)
        assert state.ordinal == 3
        assert state.newest_body == _PARK_BODY

    def test_an_equal_created_at_is_tie_broken_by_id(self) -> None:
        same = "2026-11-20T00:00:00Z"
        snapshot = make_snapshot_from(
            [_park("pb", same), _park("pa", same, f"{PARK_HEADER}\n\n1. Only")]
        )
        assert park_state(snapshot).newest_body == _PARK_BODY

    def test_a_split_park_counts_once_with_its_parts_joined(self) -> None:
        # The park text split by cw's own splitter and wrapped by its own wrapper,
        # as the outbox posts it, then marked as the drain posts it.
        text = (
            f"{PARK_HEADER}\n\n1. Which store?\n   - alternatives: (a) redis (b) disk\n"
            f"2. X holds\n3. Which queue?\n   - alternatives: (a) sqs (b) amqp\n"
        )
        chunks = split_text(text, 60)
        assert len(chunks) > 1
        parts = [
            agent_marked_body(wrap_part(chunk, index=i, total=len(chunks)))
            for i, chunk in enumerate(chunks, start=1)
        ]
        assert parts[0].startswith("(part 1 of ")
        same = "2026-11-20T00:00:00Z"
        snapshot = make_snapshot_from(
            [_park("p1", same, _PARK_BODY)]
            + [_park(f"q{i}", same, body) for i, body in enumerate(parts, start=1)]
        )
        state = park_state(snapshot)
        assert state.ordinal == 2
        assert state.newest_body == text.rstrip("\n")
        assert state.item_block(3) == (
            "3. Which queue?\n   - alternatives: (a) sqs (b) amqp"
        )

    def test_a_continuation_part_is_not_a_park(self) -> None:
        later = _park("p2", "2026-11-21T00:00:00Z", f"(part 2 of 2)\n\n{PARK_HEADER}")
        snapshot = make_snapshot_from([_park("p1", "2026-11-20T00:00:00Z"), later])
        assert park_state(snapshot).ordinal == 1

    def test_a_split_park_ignores_a_part_of_another_split(self) -> None:
        head = _park("a1", "2026-11-20T00:00:00Z", f"(part 1 of 2)\n\n{PARK_HEADER}")
        other = _park("x2", "2026-11-20T00:00:01Z", "(part 2 of 3)\n\n3. stray")
        human = make_comment("h", body="(part 2 of 2)\n\n9. human", created_at="z")
        tail = _park("a2", "2026-11-20T00:00:02Z", "(part 2 of 2)\n\n1. Real item")
        state = park_state(make_snapshot_from([head, other, human, tail]))
        assert state.ordinal == 1
        assert state.newest_body == f"{PARK_HEADER}\n1. Real item"

    def test_the_header_mid_body_is_not_a_park(self) -> None:
        mention = _park("m1", "2026-11-20T00:00:00Z", f"see\n\n{PARK_HEADER}\n\n1. x")
        labelled = _park(
            "m2", "2026-11-20T00:00:01Z", f"(part 2 of 3)\n\n{PARK_HEADER}"
        )
        assert park_state(make_snapshot_from([mention, labelled])).ordinal == 0

    def test_no_snapshot(self) -> None:
        assert park_state(None) == ParkState(ordinal=0, newest_body=None)
        assert park_state(make_snapshot_from([])).ordinal == 0

    def test_item_block_is_the_numbered_line_and_its_sub_lines(self) -> None:
        state = _state()
        assert state.item_block(1) == (
            "1. Which store?\n   - alternatives: (a) redis (b) disk"
        )
        assert state.item_block(2) == "2. X holds\n"
        assert ParkState(ordinal=0, newest_body=None).item_block(1) is None


class TestOutcome:
    def test_friction_lines(self) -> None:
        outcome = _validate(_claim("A1", "ADOPTED"), _claim("A9", "ADOPTED"))
        assert outcome.friction(1) == [
            "plan-stage item settled: A1 → ADOPTED — round 1",
            "plan-stage settlements unmappable: 1 (A9: item absent from the park "
            "comment)",
        ]

    def test_evidence_for_a_comment_a_row_and_a_mixed_round(self) -> None:
        assert _validate().evidence() is None
        comment = _validate(_claim("A1", "ADOPTED"))
        row = _validate(_claim("A1", "ADOPTED", "row:2"))
        mixed = _validate(
            _claim("A1", "ADOPTED", "row:2"),
            _claim("P2", "CONFIRMED"),
            _claim("A1", "ALT-a", "c9"),
        )
        assert comment.evidence() == {"comment_id": "c9", "items": ["A1"]}
        assert row.evidence() == {"comment_id": "row:2", "items": ["A1"]}
        assert mixed.evidence() == {"comment_id": "row:2,c9", "items": ["A1", "P2"]}
        for outcome in (comment, row, mixed):
            AutoDevResult.model_validate(
                {
                    **_sentinel_payload(),
                    "resolution_consumed": True,
                    "resolution_evidence": outcome.evidence(),
                }
            )


def _sentinel_payload() -> dict[str, object]:
    block = extract_block(
        plan_sentinel(
            status="ambiguities_pending_resolution",
            next_actions=["user_resolve_ambiguities"],
            ambiguities=[{"question": "Which?"}],
        )
    )
    assert block is not None
    payload: dict[str, object] = json.loads(block)
    return payload


class TestStubs:
    def test_present(self) -> None:
        plan = f"# P\n\n## Deferred Premises\n\n- X holds — {DEFERRED_STUB}\n"
        assert unresolved_stubs(plan) == [f"- X holds — {DEFERRED_STUB}"]

    def test_resolved_and_outside_the_section(self) -> None:
        plan = (
            f"# P\n\n{DEFERRED_STUB}\n\n## Deferred Premises\n\n- X — check y\n"
            f"\n## Other\n\n{DEFERRED_STUB}\n"
        )
        assert unresolved_stubs(plan) == []

    def test_absent_section(self) -> None:
        assert unresolved_stubs("# P\n") == []


# --- reported comments (#4598) ---

_ANSWER = "IC_kwDORXDxKc8AAAAB5JTa6A"


def _posted(comment_id: str) -> ClaimedComment:
    return ClaimedComment(comment_id=comment_id, session_id="s-0", stage=Stage.PLAN)


def _settlement_round(
    harness: Callable[..., Harness], *claims: str, resolutions: bool = True
) -> AutoDevResult:
    """A resumed round whose turn settles A1 from the comment :data:`_ANSWER`.

    The comment is the Pre-flight Resolutions comment the draft was already
    revised from, or a plain one with *resolutions* off.
    """
    marker = f"\n{RESOLUTIONS_MARKER}" if resolutions else ""
    applied = f"comment:{_ANSWER}" if resolutions else "none"
    h = harness(task_updates={"posted_comments": [_posted(c) for c in claims]})
    _seed(h, LeadingBlock(applied=applied))
    _snap(
        h,
        (
            ("p1", agent_marked_body(_PARK_BODY), "2026-11-01T00:00:00Z"),
            (_ANSWER, f"1: use redis{marker}", "2026-11-02T00:00:00Z"),
        ),
    )
    _settling_turn(h, [{"item_id": "A1", "token": "ADOPTED", "source": _ANSWER}])
    add_stations(h.runner)
    return h.run()


@pytest.mark.usefixtures("isolated_backend_layers")
class TestReportedAnswers:
    def test_the_unclaimed_resolutions_comment_settles(
        self, harness: Callable[..., Harness]
    ) -> None:
        assert _settlement_round(harness).resolution_consumed is True

    def test_an_operators_plain_comment_settles_nothing(
        self, harness: Callable[..., Harness]
    ) -> None:
        """#4654: only the binding resolutions answer an item."""
        result = _settlement_round(harness, resolutions=False)
        assert result.resolution_consumed is False
        assert any("unmappable: 1" in f for f in result.friction_highlights)

    def test_claimed_comment_is_not_a_settlement_source(
        self, harness: Callable[..., Harness]
    ) -> None:
        result = _settlement_round(harness, _ANSWER)
        assert result.resolution_consumed is False
        assert any("unmappable: 1" in f for f in result.friction_highlights)

    def test_hold_rejects_comment_settlement(
        self, harness: Callable[..., Harness]
    ) -> None:
        url = "https://github.com/OWNER/REPO/issues/42#issuecomment-900"
        result = _settlement_round(harness, url)
        assert result.resolution_consumed is False
        assert any("unmappable: 1" in f for f in result.friction_highlights)


def test_park_state_ignores_claims() -> None:
    """The park ordinal counts cw's own park comments, claimed or not."""
    snapshot = make_snapshot_from([_park(_ANSWER, "2026-11-20T00:00:00Z")])
    ctx = SnapshotContext(github=True)
    for held in (False, True):
        observation = observe_tracker(
            snapshot, ctx, claimed_ids=frozenset({_ANSWER}), claim_hold=held
        )
        assert observation.snapshot_read
        assert park_state(snapshot).ordinal == 1
        assert park_state(snapshot).newest_body is not None
