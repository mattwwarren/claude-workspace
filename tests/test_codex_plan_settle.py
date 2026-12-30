"""Tests for cw.codex_plan._settle: settlement validation and stubs (#3464)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._prompt import LEDGER_ORDINAL_NOTE
from cw.codex_plan._settle import (
    DEFERRED_STUB,
    ParkState,
    SettleOutcome,
    effective_park_state,
    park_state,
    settlement_sources,
    unresolved_stubs,
    validate_settlements,
)
from cw.codex_plan._tracker import observe_tracker
from cw.gh import agent_marked_body
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import Stage
from cw.models.operator_resolution import OperatorResolution
from cw.models.posted_comment import ClaimedComment
from cw.plan_fingerprint import LeadingBlock
from cw.plan_ledger import DecisionPark, PlanLedger
from cw.plan_review import PlanSettlement, decision_park_heading
from cw.ticket_snapshot import (
    Purpose,
    SnapshotComment,
    SnapshotContext,
    bound_comments,
)
from cw.tracker_post import split_text, wrap_part
from tests._shared.plan_ledger_builders import (
    make_ledger,
    make_ledger_finding,
    seed_ledger,
)
from tests._shared.plan_park_builders import PARK_BODY as _PARK_BODY
from tests._shared.plan_park_builders import park_comment_raw
from tests._shared.plan_park_builders import settlement_claim as _claim
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._tool_fakes import plan_sentinel
from tests.test_codex_plan_resume import _seed, _settle_setup, _settling_turn, _snap
from tests.test_codex_plan_run import TICKET, add_stations, harness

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
        sources={"c9": "R1: use redis", "row:2": "use redis"},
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
        assert park_state(snapshot).ordinal == 1

    def test_k_counts_every_park_comment_and_newest_is_last(self) -> None:
        empty = f"{PARK_HEADER}\n\nNo open ambiguities or premises."
        snapshot = make_snapshot_from(
            [
                _park("p1", "2026-11-25T00:00:00Z", empty),
                _park("p2", "2026-11-01T00:00:00Z", f"{empty}\n\n- none"),
                _park("p3", "2026-11-02T00:00:00Z"),
            ]
        )
        state = park_state(snapshot)
        assert state.ordinal == 3
        assert state.newest_body == _PARK_BODY

    def test_identical_parks_count_once_at_the_last_ones_position(self) -> None:
        other = f"{PARK_HEADER}\n\n1. Other"
        first = _park("p1", "2026-11-20T00:00:00Z")
        middle = _park("p2", "2026-11-21T00:00:00Z", other)
        again = _park("p3", "2026-11-22T00:00:00Z")
        assert park_state(make_snapshot_from([first, again])) == ParkState(
            ordinal=1, newest_body=_PARK_BODY
        )
        assert park_state(make_snapshot_from([first, middle, again])) == ParkState(
            ordinal=2, newest_body=_PARK_BODY
        )

    def test_this_turns_own_posts_can_be_left_out(self) -> None:
        launched = datetime(2026, 11, 20, 12, 0, 0, 500_000, tzinfo=UTC)
        parks = [
            _park(cid, at, f"{PARK_HEADER}\n\n1. {cid}")
            for cid, at in (
                ("old", "2026-11-20T11:59:59Z"),
                # GitHub times carry whole seconds: this one is not older.
                ("same-second", "2026-11-20T12:00:00Z"),
                ("new", "2026-11-20T12:05:00Z"),
            )
        ]
        snapshot = make_snapshot_from(parks)
        kept = park_state(snapshot, posted_before=launched)
        assert kept.ordinal == 1
        assert kept.item_block(1) == "1. old"
        assert park_state(snapshot, exclude_ids={"new"}).item_block(1) == (
            "1. same-second"
        )

    def test_a_park_with_an_unreadable_time_still_counts(self) -> None:
        launched = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        snapshot = make_snapshot_from([_park("p1", "not a time")])
        assert park_state(snapshot, posted_before=launched).ordinal == 1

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


_PARKED_AT = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_BEFORE = "2026-12-15T09:00:00Z"


def _decision_ledger(ordinal: int = 2, **updates: object) -> PlanLedger:
    """A ledger whose newest park holds two decisions, the second one carried."""
    held = make_ledger_finding(
        "PF-aaaaaaaa-1", kind="decision", summary="Which store?", suggested_fix="disk"
    )
    carried = make_ledger_finding(
        "PF-bbbbbbbb-1", kind="decision", summary="Which queue?", suggested_fix="sqs"
    )
    park = DecisionPark(
        ordinal=ordinal, parked_at=_PARKED_AT, finding_ids=(carried.id, held.id)
    )
    fields: dict[str, object] = {
        "carried_obligations": (carried,),
        "decision_park": park,
        **updates,
    }
    return make_ledger(held, **fields)


def _status_ledger(first: str, second: str) -> PlanLedger:
    """:func:`_decision_ledger` with its two items at the given statuses."""
    park = _decision_ledger().decision_park
    assert park is not None
    records = [
        make_ledger_finding(finding_id, kind="decision", status=status)
        for finding_id, status in zip(park.finding_ids, (first, second), strict=True)
    ]
    return make_ledger(*records, decision_park=park)


def _text_park(name: str, at: str) -> SnapshotComment:
    return _park(name, at, f"{PARK_HEADER}\n\n1. {name}")


def _decision_copy(ordinal: int, at: str) -> SnapshotComment:
    body = f"{PARK_HEADER}\n\n1. Q{ordinal}\n\n{decision_park_heading(ordinal)}\n"
    return _park(f"d{ordinal}", at, body)


class TestEffectiveParkState:
    """#4601: a decision park keeps its ledger ordinal, posted or not."""

    @pytest.mark.parametrize(
        "ledger", [None, make_ledger()], ids=["no-ledger", "no-park"]
    )
    def test_without_a_decision_park_it_is_the_posted_state(
        self, ledger: PlanLedger | None
    ) -> None:
        snapshot = make_snapshot_from([_text_park("s1", _BEFORE)])
        assert effective_park_state(snapshot, ledger) == park_state(snapshot)
        assert effective_park_state(None, ledger) == park_state(None)

    def test_the_newest_posted_copy_keeps_the_printed_ordinal(self) -> None:
        # Posted late, after another park: the ids it prints still carry 2.
        copy = _decision_copy(2, "2026-12-15T12:00:00Z")
        snapshot = make_snapshot_from(
            [
                _text_park("s1", _BEFORE),
                _text_park("s2", "2026-12-15T11:00:00Z"),
                copy,
            ]
        )
        assert park_state(snapshot).ordinal == 3
        state = effective_park_state(snapshot, _decision_ledger())
        assert (state.ordinal, state.newest_body) == (2, copy.body)
        # The park in between holds number 3, so the next one is 4, not 3 again.
        assert state.last_ordinal == 3
        # The ticket shows three parks, yet its items are numbered 2.
        assert state.ledger_numbered is True

    def test_the_legacy_sequence_is_unchanged(self) -> None:
        """cw posted every decision park: the overlay equals the posted count."""
        parks = [
            _text_park("s1", _BEFORE),
            _decision_copy(2, "2026-12-15T10:00:01Z"),
            _text_park("s3", "2026-12-15T11:00:00Z"),
            _text_park("s4", "2026-12-15T12:00:00Z"),
        ]
        for count in (2, 3, 4):
            snapshot = make_snapshot_from(parks[:count])
            assert effective_park_state(snapshot, _decision_ledger()) == park_state(
                snapshot
            )

    def test_a_park_after_the_posted_copy_counts_an_earlier_unposted_park(
        self,
    ) -> None:
        """PF-a04804d2-12: park 2 never reached the ticket, park 4 did."""
        parks = [
            _text_park("s1", "2026-12-15T07:00:00Z"),
            _text_park("s3", "2026-12-15T09:00:00Z"),
            _decision_copy(4, "2026-12-15T10:30:00Z"),
            _text_park("s5", "2026-12-15T11:00:00Z"),
        ]
        snapshot = make_snapshot_from(parks)
        state = effective_park_state(snapshot, _decision_ledger(4))
        assert park_state(snapshot).ordinal == 4
        assert state == ParkState(
            ordinal=5, newest_body=parks[-1].body, ledger_numbered=True
        )
        outcome = _validate(_claim("R5.A1", "ADOPTED"), park=state)
        assert outcome.settled_entries() == ("R5.A1: ADOPTED",)

    def test_a_park_between_the_record_and_its_late_copy_still_counts(self) -> None:
        snapshot = make_snapshot_from(
            [
                _text_park("s1", _BEFORE),
                _text_park("s3", "2026-12-15T11:00:00Z"),
                _decision_copy(2, "2026-12-15T12:00:00Z"),
                _text_park("s4", "2026-12-15T13:00:00Z"),
            ]
        )
        state = effective_park_state(snapshot, _decision_ledger())
        assert state.ordinal == 4
        assert state.decision_unposted is False

    @pytest.mark.parametrize("read", [True, False], ids=["read", "no-snapshot"])
    def test_an_unposted_park_is_rendered_from_the_ledger(self, read: bool) -> None:
        snapshot = make_snapshot_from([_text_park("s1", _BEFORE)]) if read else None
        state = effective_park_state(snapshot, _decision_ledger())
        assert state.ordinal == 2
        assert state.decision_unposted is True
        assert state.newest_body is not None
        assert state.newest_body == state.unposted_decision_body
        assert decision_park_heading(2) in state.newest_body.splitlines()
        first, second = state.item_block(1), state.item_block(2)
        assert first is not None
        assert second is not None
        # Park order, not ledger order: the carried decision is item 1.
        assert first.startswith("1. Which queue?")
        assert "(a) sqs" in first
        assert second.startswith("2. Which store?")
        assert state.item_block(3) is None

    def test_a_resolved_item_keeps_its_number(self) -> None:
        resolved = make_ledger_finding(
            "PF-bbbbbbbb-1",
            kind="decision",
            summary="Which queue?",
            status="resolved",
        )
        ledger = _decision_ledger(carried_obligations=(resolved,))
        state = effective_park_state(None, ledger)
        # One item still open: the whole park shows.
        assert state.decision_unposted is True
        assert state.unposted_decision_body == state.newest_body
        block = state.item_block(2)
        assert block is not None
        assert block.startswith("2. Which store?")

    @pytest.mark.parametrize("posted", [True, False], ids=["older-park", "none"])
    def test_a_fully_answered_unposted_park_is_not_shown_again(
        self, posted: bool
    ) -> None:
        """#4601: it numbers on, and no older park's items pass for its own."""
        parks = [_text_park("s1", _BEFORE)] if posted else []
        snapshot = make_snapshot_from(parks)
        ledger = _status_ledger("resolved", "resolved")
        assert effective_park_state(snapshot, ledger) == ParkState(
            ordinal=2, newest_body=None, ledger_numbered=True
        )

    def test_a_fully_answered_park_keeps_the_later_parks_number(self) -> None:
        later = [
            _text_park("s3", "2026-12-15T11:00:00Z"),
            _text_park("s4", "2026-12-15T12:00:00Z"),
        ]
        snapshot = make_snapshot_from([_text_park("s1", _BEFORE), *later])
        ledger = _status_ledger("resolved", "resolved")
        assert effective_park_state(snapshot, ledger) == ParkState(
            ordinal=4, newest_body=later[-1].body, ledger_numbered=True
        )

    def test_a_reopened_item_shows_the_park_again(self) -> None:
        state = effective_park_state(None, _status_ledger("resolved", "reopened"))
        assert state.decision_unposted is True
        assert state.unposted_decision_body is not None
        assert decision_park_heading(2) in state.unposted_decision_body.splitlines()

    def test_a_later_park_hides_an_unposted_one(self) -> None:
        later = [
            _text_park("s3", "2026-12-15T11:00:00Z"),
            _text_park("s4", "2026-12-15T12:00:00Z"),
        ]
        snapshot = make_snapshot_from([_text_park("s1", _BEFORE), *later])
        assert effective_park_state(snapshot, _decision_ledger()) == ParkState(
            ordinal=4,
            newest_body=later[-1].body,
            decision_unposted=True,
            ledger_numbered=True,
        )

    def test_an_answered_unposted_park_leaves_no_section_but_still_numbers(
        self,
    ) -> None:
        """Scan park, unposted decision park, scan park: two comments, ordinal 3."""
        snapshot = make_snapshot_from(
            [_text_park("s1", _BEFORE), _text_park("s2", "2026-12-15T11:00:00Z")]
        )
        state = effective_park_state(snapshot, _decision_ledger())
        assert park_state(snapshot).ordinal == 2
        assert state.ordinal == 3
        assert state.unposted_decision_body is None
        assert state.ledger_numbered is True
        outcome = _validate(
            _claim("R3.A1", "ADOPTED"), _claim("R2.A1", "ADOPTED"), park=state
        )
        assert outcome.settled_entries() == ("R3.A1: ADOPTED",)
        assert outcome.rejected[0][1] == "round qualifier is not park ordinal 3"

    def test_a_park_posted_twice_is_one_park(self) -> None:
        """Two comments, one text: the ids stay bare."""
        snapshot = make_snapshot_from(
            [_park("p1", _BEFORE), _park("p2", "2026-12-15T11:00:00Z")]
        )
        state = effective_park_state(snapshot, None)
        assert (state.ordinal, state.ledger_numbered) == (1, False)
        outcome = _validate(
            _claim("A1", "ADOPTED"), _claim("R2.A1", "ADOPTED"), park=state
        )
        assert outcome.settled_entries() == ("A1: ADOPTED",)
        assert outcome.rejected[0][1] == "round qualifier is not park ordinal 1"

    def test_a_missing_record_falls_back_to_the_posted_state(self) -> None:
        snapshot = make_snapshot_from([_text_park("s1", _BEFORE)])
        ledger = _decision_ledger(carried_obligations=())
        assert effective_park_state(snapshot, ledger) == park_state(snapshot)

    def test_this_turns_own_posts_are_left_out(self) -> None:
        launched = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
        snapshot = make_snapshot_from(
            [_text_park("s1", _BEFORE), _text_park("s3", "2026-12-15T11:05:00Z")]
        )
        ledger = _decision_ledger()
        assert effective_park_state(snapshot, ledger).ordinal == 3
        for state in (
            effective_park_state(snapshot, ledger, posted_before=launched),
            effective_park_state(snapshot, ledger, exclude_ids={"s3"}),
        ):
            assert state.ordinal == 2
            assert state.unposted_decision_body is not None


def test_the_turn_is_told_when_the_ledger_numbered_the_park(
    harness: Callable[..., Harness],
) -> None:
    """The decision park predates the ticket's one park, which is numbered on."""
    held = make_ledger_finding("PF-aaaaaaaa-1", kind="decision")
    park = DecisionPark(
        ordinal=2,
        parked_at=datetime(2026, 10, 1, tzinfo=UTC),
        finding_ids=(held.id,),
    )
    digest = seed_ledger(held, ticket_id=TICKET, client="test", decision_park=park)
    h = harness(task_updates={"plan_ledger_digest": digest})
    _settle_setup(h)
    _settling_turn(h, [])
    add_stations(h.runner)
    h.run()
    prompt = str(h.plan_calls[0]["stdin"])
    assert "park ordinal: 3 (settlement item ids: R3.A<n>/R3.P<n>)" in prompt
    assert LEDGER_ORDINAL_NOTE in prompt


class TestUnpostedParkSources:
    """An answer settles an item nobody could read on the ticket only by its id."""

    @pytest.mark.parametrize(
        ("text", "accepted"),
        [
            ("R2.A1: use sqs", True),
            ("- **R2.A1**: use sqs\nR2.A2: disk", True),
            ("1: yes", False),
            ("R2.A2: disk, which also decides R2.A1", False),
            ("R2.A1:\nR2.A2: disk", False),
        ],
        ids=["named", "marked-up", "bare-number", "mention", "no-answer"],
    )
    def test_the_source_must_name_the_exact_item(
        self, text: str, accepted: bool
    ) -> None:
        park = effective_park_state(None, _decision_ledger())
        outcome = validate_settlements(
            [_claim("R2.A1", "ADOPTED", "row:1")],
            park=park,
            settled=(),
            sources={"row:1": text},
        )
        assert bool(outcome.accepted) is accepted
        if not accepted:
            assert outcome.rejected[0][1] == (
                "the park is not on the ticket and the source does not name the item id"
            )

    def test_a_posted_park_ignores_the_source_text(self) -> None:
        assert _validate(_claim("A1", "ADOPTED", "row:2")).accepted

    def test_sources_are_the_row_entries_and_the_binding_comments(self) -> None:
        entry = OperatorResolution(
            text="A1: redis", recorded_at=_PARKED_AT, actor="op", round=3
        )
        comments: list[dict[str, object]] = [
            {"id": "c1", "body": "A2: disk"},
            {"id": "c2", "body": None},
        ]
        assert settlement_sources([entry], comments) == {
            "row:3": "A1: redis",
            "c1": "A2: disk",
            "c2": "",
        }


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
