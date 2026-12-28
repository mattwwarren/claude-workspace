"""``build_queue_metadata``: the cw-context.json ``queue_metadata`` block (#2702).

Extracted from ``spawn.py``; the existing keys keep their exact values, and
``operator_resolutions`` is always a full list in round order (``[]`` when
empty, never absent or null).
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.context_queue_metadata import (
    BRANCH_KEY,
    OPERATOR_RESOLUTIONS_SOURCE_KEY,
    PLAN_RETURN_KEY,
    POSTED_COMMENT_HOLD_KEY,
    POSTED_COMMENT_IDS_KEY,
    REVIEW_APPROVAL_KEY,
    SCOPE_RETRY_KEY,
    base_branch_from_context,
    build_queue_metadata,
    operator_resolutions_source,
)
from cw.dev_queue.operator_resolutions import MAX_RESOLUTION_BYTES
from cw.models import (
    MUST_FIX_OVERRIDE_KEY,
    PLAN_APPROVED_FINGERPRINT_KEY,
    SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY,
    SCOPE_DRIFT_APPROVED_HEAD_KEY,
    MustFixOverride,
    Stage,
)
from cw.models.gate_release import GATE_RELEASES_KEY, GateRelease
from cw.models.operator_resolution import OPERATOR_RESOLUTIONS_KEY, OperatorResolution
from cw.models.posted_comment import ClaimedComment
from cw.models.review_attestation import (
    REVIEW_ATTESTATION_KEY,
    AttestationCounts,
    ReviewAttestation,
)
from cw.models.review_feedback import REVIEW_FEEDBACK_KEY, ReviewFeedback
from cw.models.scope_recovery import ReplacedAuthority
from tests._shared.operator_direction_builders import (
    make_impl_row,
    make_operator_constraint,
    make_resolution,
)
from tests._shared.scope_park_builders import (
    PARK_BASE,
    PARK_HEAD,
    make_plan_hold,
    make_receipt,
    make_retry_proof,
)
from tests._shared.session_seeding import _make_ticket_task
from tests._ticket_view_helpers import make_resolutions

if TYPE_CHECKING:
    from cw.models import TicketTask
    from cw.models.scope_recovery import ScopeRecoveryReceipt

_APPROVED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
_RECORDED_AT = datetime(2026, 10, 2, 9, 30, tzinfo=UTC)
_PRE_EXISTING_KEYS = {
    "scope_hint",
    "plan_source",
    "headless_timeout_override",
    "regressed_into_stage",
    "pending_operator_comment",
    "plan_approved_at",
    PLAN_APPROVED_FINGERPRINT_KEY,
    SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY,
    SCOPE_DRIFT_APPROVED_HEAD_KEY,
    MUST_FIX_OVERRIDE_KEY,
}


def _resolution(round_: int, text: str) -> OperatorResolution:
    return OperatorResolution(
        text=text, recorded_at=_RECORDED_AT, actor="octo", round=round_
    )


def test_key_set_is_the_old_one_plus_operator_resolutions() -> None:
    metadata = build_queue_metadata(_make_ticket_task())
    assert set(metadata) == _PRE_EXISTING_KEYS | {
        OPERATOR_RESOLUTIONS_KEY,
        OPERATOR_RESOLUTIONS_SOURCE_KEY,
        REVIEW_APPROVAL_KEY,
        BRANCH_KEY,
        REVIEW_FEEDBACK_KEY,
        REVIEW_ATTESTATION_KEY,
        PLAN_RETURN_KEY,
        SCOPE_RETRY_KEY,
        GATE_RELEASES_KEY,
    }


def test_populated_task_values_match_the_old_inline_dict() -> None:
    override = MustFixOverride(
        actor="octocat",
        reason="ship it",
        reviewed_sha="0123abcd" * 5,
        finding_ids=[("src/a.py", "bug here")],
        recorded_at=_RECORDED_AT,
    )
    task = _make_ticket_task(
        scope_hint="large",
        plan_source="tracker",
        headless_timeout_override=900,
        regressed_into_stage=Stage.IMPL,
        pending_operator_comment=True,
        plan_approved_at=_APPROVED_AT,
        plan_approved_fingerprint="a" * 64,
        scope_drift_approved_extra_files=["docs/x.md"],
        scope_drift_approved_head="f" * 40,
        must_fix_override=override,
    )
    metadata = build_queue_metadata(task)
    assert metadata == {
        "scope_hint": "large",
        "plan_source": "tracker",
        "headless_timeout_override": 900,
        "regressed_into_stage": Stage.IMPL,
        "pending_operator_comment": True,
        "plan_approved_at": _APPROVED_AT.isoformat(),
        PLAN_APPROVED_FINGERPRINT_KEY: "a" * 64,
        SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY: ["docs/x.md"],
        SCOPE_DRIFT_APPROVED_HEAD_KEY: "f" * 40,
        MUST_FIX_OVERRIDE_KEY: override.model_dump(mode="json"),
        OPERATOR_RESOLUTIONS_KEY: [],
        OPERATOR_RESOLUTIONS_SOURCE_KEY: None,
        REVIEW_APPROVAL_KEY: None,
        BRANCH_KEY: None,
        REVIEW_FEEDBACK_KEY: None,
        REVIEW_ATTESTATION_KEY: None,
        PLAN_RETURN_KEY: None,
        SCOPE_RETRY_KEY: None,
        GATE_RELEASES_KEY: [],
    }


def test_gate_releases_carry_every_recorded_release_in_order() -> None:
    """v29 (#4605): the next stage reads what each gate recipe released."""
    first = GateRelease(
        recipe="auto_adopt_clean_plan",
        from_stage=Stage.PLAN,
        session_id="sess-1",
        predicate_snapshot={"files": 3, "plan_reviewed": True},
        released_at=_APPROVED_AT,
    )
    second = first.model_copy(
        update={"recipe": "auto_approve_clean_review", "from_stage": Stage.REVIEW}
    )

    metadata = build_queue_metadata(_make_ticket_task(gate_releases=[first, second]))

    plan_entry = {
        "recipe": "auto_adopt_clean_plan",
        "from_stage": "plan",
        "session_id": "sess-1",
        "predicate_snapshot": {"files": 3, "plan_reviewed": True},
        "released_at": "2026-10-01T12:00:00Z",
    }
    assert metadata[GATE_RELEASES_KEY] == [
        plan_entry,
        {
            **plan_entry,
            "recipe": "auto_approve_clean_review",
            "from_stage": "review",
        },
    ]


def test_branch_projects_the_rows_recorded_branch() -> None:
    """#2948 (v17): the worker's ``<branch-name>`` source; null when unset."""
    assert build_queue_metadata(_make_ticket_task())[BRANCH_KEY] is None
    task = _make_ticket_task(branch="feature/x")
    assert build_queue_metadata(task)[BRANCH_KEY] == "feature/x"


def test_unset_task_threads_nulls() -> None:
    metadata = build_queue_metadata(_make_ticket_task())
    assert metadata["plan_approved_at"] is None
    assert metadata[MUST_FIX_OVERRIDE_KEY] is None
    assert metadata[REVIEW_APPROVAL_KEY] is None
    assert metadata[REVIEW_FEEDBACK_KEY] is None
    assert metadata[REVIEW_ATTESTATION_KEY] is None


def test_review_attestation_key_is_always_present_and_serialized() -> None:
    """#3040 (v20): null when absent, the stored attestation verbatim when set."""
    assert REVIEW_ATTESTATION_KEY in build_queue_metadata(_make_ticket_task())
    att = ReviewAttestation(
        ticket_id="GEN-1",
        client="acme",
        head_sha="c" * 40,
        written_at=_APPROVED_AT,
        reviewer_backend="codex",
        verdict="PASS",
        counts=AttestationCounts(),
    )
    metadata = build_queue_metadata(_make_ticket_task(review_attestation=att))
    assert metadata[REVIEW_ATTESTATION_KEY] == att.model_dump(mode="json")
    projected = metadata[REVIEW_ATTESTATION_KEY]
    assert isinstance(projected, dict)
    assert projected["deferrals"] is None


def test_review_feedback_is_serialized_into_queue_metadata() -> None:
    feedback = ReviewFeedback(
        repo="octo/project",
        pr_number=42,
        reviewed_sha="0123456789abcdef0123456789abcdef01234567",
        captured_at=_APPROVED_AT,
        report="Review report:\n- verify finding\n",
    )

    metadata = build_queue_metadata(_make_ticket_task(review_feedback=feedback))

    assert metadata[REVIEW_FEEDBACK_KEY] == feedback.model_dump(mode="json")


def test_adopted_repair_row_feedback_matches_its_pin_and_branch() -> None:
    """#2944: the Stage 2 guard checks exactly the pin and branch adoption set."""
    from tests._adopt_pr_helpers import (
        ADOPT_BRANCH,
        ADOPT_PIN,
        make_adopted_repair_task,
    )

    metadata = build_queue_metadata(make_adopted_repair_task())
    feedback = metadata[REVIEW_FEEDBACK_KEY]
    assert isinstance(feedback, dict)
    assert feedback["reviewed_sha"] == ADOPT_PIN
    assert metadata[BRANCH_KEY] == ADOPT_BRANCH


def test_review_approval_is_an_iso_record_when_stamped() -> None:
    """#2767 (v14): the row's v48 record rides as one object for Step 4.0."""
    task = _make_ticket_task(
        review_approved_at=_APPROVED_AT,
        review_approver_kind="recipe",
        review_approved_sha="c" * 40,
    )
    assert build_queue_metadata(task)[REVIEW_APPROVAL_KEY] == {
        "approved_at": _APPROVED_AT.isoformat(),
        "approver_kind": "recipe",
        "reviewed_sha": "c" * 40,
    }


def test_review_approval_keeps_a_none_reviewed_sha() -> None:
    """A stamped kind with no head is threaded as-is (recorded absence)."""
    task = _make_ticket_task(
        review_approved_at=_APPROVED_AT, review_approver_kind="operator"
    )
    record = build_queue_metadata(task)[REVIEW_APPROVAL_KEY]
    assert record == {
        "approved_at": _APPROVED_AT.isoformat(),
        "approver_kind": "operator",
        "reviewed_sha": None,
    }


def test_over_cap_resolutions_are_delivered_whole_and_untruncated() -> None:
    # A row grown past the record-time total cap (#2727) still delivers every
    # binding resolution, in round order, with no truncation.
    resolutions = make_resolutions([MAX_RESOLUTION_BYTES] * 5)
    task = _make_ticket_task(operator_resolutions=resolutions)
    delivered = build_queue_metadata(task)[OPERATOR_RESOLUTIONS_KEY]
    assert isinstance(delivered, list)
    assert [entry["round"] for entry in delivered] == [1, 2, 3, 4, 5]
    assert [entry["text"] for entry in delivered] == [r.text for r in resolutions]


def test_resolutions_are_a_list_of_dicts_in_round_order() -> None:
    task = _make_ticket_task(
        operator_resolutions=[_resolution(1, "first"), _resolution(2, "second")]
    )
    assert build_queue_metadata(task)[OPERATOR_RESOLUTIONS_KEY] == [
        {
            "text": "first",
            "recorded_at": "2026-10-02T09:30:00Z",
            "actor": "octo",
            "round": 1,
        },
        {
            "text": "second",
            "recorded_at": "2026-10-02T09:30:00Z",
            "actor": "octo",
            "round": 2,
        },
    ]


def test_the_parked_session_is_not_delivered() -> None:
    entry = _resolution(1, "first").model_copy(update={"parked_session_id": "sess-1"})
    task = _make_ticket_task(operator_resolutions=[entry])
    entries = build_queue_metadata(task)[OPERATOR_RESOLUTIONS_KEY]
    assert isinstance(entries, list)
    (delivered,) = entries
    assert set(delivered) == {"text", "recorded_at", "actor", "round"}


def test_empty_resolutions_are_an_empty_list() -> None:
    metadata = build_queue_metadata(_make_ticket_task())
    assert metadata[OPERATOR_RESOLUTIONS_KEY] == []


_IDENTITY_RE = re.compile(r"row:[0-9]+:[0-9a-f]{64}")


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class TestOperatorResolutionsSource:
    """#2728: ``row:<N>:<sha256>`` -- cw computes the content-bound identity of
    the row's resolutions list and delivers it, so a re-enqueued row whose
    round 1 differs never equals a surviving draft's stale applied line."""

    def test_empty_list_has_no_identity(self) -> None:
        assert operator_resolutions_source([]) is None
        assert (
            build_queue_metadata(_make_ticket_task())[OPERATOR_RESOLUTIONS_SOURCE_KEY]
            is None
        )

    def test_one_entry_digest_covers_the_json_list_of_texts(self) -> None:
        assert operator_resolutions_source([_resolution(1, "first")]) == (
            "row:1:" + _digest(b'["first"]')
        )

    def test_two_entries_use_the_highest_round_and_digest_every_text(self) -> None:
        resolutions = [_resolution(1, "first"), _resolution(2, "second")]
        assert operator_resolutions_source(resolutions) == (
            "row:2:" + _digest(b'["first","second"]')
        )

    def test_threaded_into_queue_metadata(self) -> None:
        task = _make_ticket_task(
            operator_resolutions=[_resolution(1, "first"), _resolution(2, "second")]
        )
        assert build_queue_metadata(task)[OPERATOR_RESOLUTIONS_SOURCE_KEY] == (
            "row:2:" + _digest(b'["first","second"]')
        )

    def test_re_enqueued_row_with_different_round_one_text_differs(self) -> None:
        """The ticket's acceptance case: same ``N``, different content."""
        before = operator_resolutions_source([_resolution(1, "old text")])
        after = operator_resolutions_source([_resolution(1, "new text")])
        assert before is not None
        assert after is not None
        assert before.startswith("row:1:")
        assert after.startswith("row:1:")
        assert before != after

    def test_same_list_gives_the_same_identity(self) -> None:
        assert operator_resolutions_source(
            [_resolution(1, "a"), _resolution(2, "b")]
        ) == operator_resolutions_source([_resolution(1, "a"), _resolution(2, "b")])

    def test_same_latest_text_with_a_different_earlier_round_differs(self) -> None:
        """Latest-text-only hashing would collide on [A, B] vs [X, B]."""
        assert operator_resolutions_source(
            [_resolution(1, "A"), _resolution(2, "B")]
        ) != operator_resolutions_source([_resolution(1, "X"), _resolution(2, "B")])

    def test_entry_boundaries_are_unambiguous(self) -> None:
        assert operator_resolutions_source(
            [_resolution(1, "ab"), _resolution(2, "c")]
        ) != operator_resolutions_source([_resolution(1, "a"), _resolution(2, "bc")])

    def test_non_ascii_and_lone_surrogate_text_do_not_raise(self) -> None:
        for text in ("é✓", "\ud800"):
            identity = operator_resolutions_source([_resolution(1, text)])
            assert identity is not None
            assert _IDENTITY_RE.fullmatch(identity)

    def test_entries_out_of_round_order_are_normalized(self) -> None:
        assert operator_resolutions_source(
            [_resolution(2, "second"), _resolution(1, "first")]
        ) == ("row:2:" + _digest(b'["first","second"]'))


class TestRegressReviewFindingsKey:
    """The #3694 key is derived at spawn, so the pure serializer never emits it."""

    def test_key_constant_is_pinned(self) -> None:
        from cw.context_queue_metadata import REGRESS_REVIEW_FINDINGS_KEY

        assert REGRESS_REVIEW_FINDINGS_KEY == "regress_review_findings"

    def test_build_queue_metadata_does_not_emit_the_key(self) -> None:
        from cw.context_queue_metadata import (
            REGRESS_REVIEW_FINDINGS_KEY,
            build_queue_metadata,
        )
        from cw.models import TicketTask

        metadata = build_queue_metadata(TicketTask(ticket_id="T-1", client="c"))
        assert REGRESS_REVIEW_FINDINGS_KEY not in metadata


class TestOperatorDirectionsKey:
    """The #3761 key is derived at spawn, so the pure serializer never emits it."""

    def test_key_constant_is_pinned(self) -> None:
        from cw.context_queue_metadata import OPERATOR_DIRECTIONS_KEY

        assert OPERATOR_DIRECTIONS_KEY == "operator_directions"

    def test_build_queue_metadata_does_not_emit_the_key(self) -> None:
        from cw.context_queue_metadata import OPERATOR_DIRECTIONS_KEY
        from cw.models import TicketTask

        metadata = build_queue_metadata(TicketTask(ticket_id="T-1", client="c"))
        assert OPERATOR_DIRECTIONS_KEY not in metadata

    def test_entry_holding_row_does_not_emit_the_key(self) -> None:
        from cw.context_queue_metadata import OPERATOR_DIRECTIONS_KEY

        row = make_impl_row(
            resolutions=[make_resolution()],
            constraints=[make_operator_constraint()],
        )

        assert OPERATOR_DIRECTIONS_KEY not in build_queue_metadata(row)


class TestBaseBranchFromContext:
    """``base_branch_from_context``: v23 top-level key, v22 fallback (RFC 0020 S3a)."""

    def test_top_level_base_wins(self) -> None:
        context = {
            "base_branch": "epic/x",
            "world_state_snapshot": {"origin_main_branch": "main"},
        }
        assert base_branch_from_context(context) == "epic/x"

    def test_v22_context_falls_back_to_origin_main(self) -> None:
        context = {"world_state_snapshot": {"origin_main_branch": "main"}}
        assert base_branch_from_context(context) == "main"

    def test_none_context_returns_none(self) -> None:
        assert base_branch_from_context(None) is None

    def test_empty_top_level_falls_back(self) -> None:
        context = {
            "base_branch": "",
            "world_state_snapshot": {"origin_main_branch": "main"},
        }
        assert base_branch_from_context(context) == "main"

    def test_non_string_top_level_falls_back(self) -> None:
        context = {
            "base_branch": 7,
            "world_state_snapshot": {"origin_main_branch": "main"},
        }
        assert base_branch_from_context(context) == "main"

    def test_snapshot_not_mapping_returns_none(self) -> None:
        assert base_branch_from_context({"world_state_snapshot": "oops"}) is None

    def test_empty_origin_main_returns_none(self) -> None:
        assert (
            base_branch_from_context(
                {"world_state_snapshot": {"origin_main_branch": ""}}
            )
            is None
        )

    def test_missing_everything_returns_none(self) -> None:
        assert base_branch_from_context({}) is None


def _returned_row(**overrides: object) -> TicketTask:
    """A row holding a returned plan, with the replan receipt it came from."""
    feedback = ReviewFeedback(
        repo="acme/widgets",
        pr_number=7,
        reviewed_sha=PARK_HEAD,
        captured_at=_APPROVED_AT,
        report="Cover the widget.",
    )
    hold = make_plan_hold()
    receipt = make_receipt(
        action="replan",
        proof=None,
        to_stage="plan",
        transition_id=hold.transition_id,
        replaced=ReplacedAuthority(review_feedback=feedback),
    )
    fields: dict[str, object] = {
        "stage": Stage.PLAN,
        "adopted_head_sha": PARK_HEAD,
        "branch": "topic/widgets",
        "plan_hold": hold,
        "scope_recoveries": [receipt],
    }
    fields.update(overrides)
    return _make_ticket_task(**fields)


class TestPlanReturn:
    """#4042 (v25): what a planner is told about a returned plan."""

    def test_pending_hold_describes_the_return_with_matching_feedback(self) -> None:
        row = _returned_row()
        [receipt] = row.scope_recoveries
        assert receipt.replaced is not None
        feedback = receipt.replaced.review_feedback
        assert feedback is not None

        metadata = build_queue_metadata(row)

        assert metadata[PLAN_RETURN_KEY] == {
            "transition_id": receipt.transition_id,
            "returned_at": receipt.applied_at.isoformat(),
            "head_sha": PARK_HEAD,
            "park_extra_files": ["src/upstream.py"],
            "historical_review_feedback": feedback.model_dump(mode="json"),
        }
        # Never active review authority.
        assert metadata[REVIEW_FEEDBACK_KEY] is None

    @pytest.mark.parametrize(
        "row",
        [
            {"adopted_head_sha": "9" * 40},
            {
                "scope_recoveries": [
                    make_receipt(action="replan", proof=None, transition_id="1" * 32)
                ]
            },
        ],
        ids=["moved-head", "nothing-replaced"],
    )
    def test_feedback_is_withheld(self, row: dict[str, object]) -> None:
        metadata = build_queue_metadata(_returned_row(**row))

        plan_return = metadata[PLAN_RETURN_KEY]
        assert isinstance(plan_return, dict)
        assert plan_return["historical_review_feedback"] is None
        assert plan_return["head_sha"] == PARK_HEAD

    @pytest.mark.parametrize(
        "row",
        [
            {"plan_hold": None},
            {"plan_hold": make_plan_hold(signed_at=_APPROVED_AT)},
            {"scope_recoveries": []},
        ],
        ids=["no-hold", "signed", "no-receipt"],
    )
    def test_null_without_a_pending_hold(self, row: dict[str, object]) -> None:
        assert build_queue_metadata(_returned_row(**row))[PLAN_RETURN_KEY] is None


class TestScopeRetry:
    """#4042 (v25): the boundary a retry worker rechecks before writing."""

    def test_open_retry_at_impl(self) -> None:
        receipt = make_receipt()
        row = _make_ticket_task(stage=Stage.IMPL, scope_recoveries=[receipt])

        assert build_queue_metadata(row)[SCOPE_RETRY_KEY] == {
            "transition_id": receipt.transition_id,
            "head_sha": PARK_HEAD,
            "base_branch": "main",
            "bound_base_oid": PARK_BASE,
            "proof_base_oid": make_retry_proof().proof_base_oid,
        }

    @pytest.mark.parametrize(
        ("stage", "receipt"),
        [
            (Stage.REVIEW, make_receipt()),
            (Stage.IMPL, make_receipt(state="settled")),
            (Stage.IMPL, make_receipt(state="invalidated")),
            (Stage.IMPL, make_receipt(proof=None)),
        ],
        ids=["past-impl", "settled", "invalidated", "no-proof"],
    )
    def test_null_otherwise(self, stage: Stage, receipt: ScopeRecoveryReceipt) -> None:
        row = _make_ticket_task(stage=stage, scope_recoveries=[receipt])

        assert build_queue_metadata(row)[SCOPE_RETRY_KEY] is None


def _claims(
    *values: str, looked_up: bool = False, no_match: bool = False
) -> list[ClaimedComment]:
    return [
        ClaimedComment(
            comment_id=v,
            session_id="s-0",
            stage=Stage.PLAN,
            looked_up=looked_up,
            no_match=no_match,
        )
        for v in values
    ]


class TestPostedComments:
    """v28 (#4598): each key is present only when it says something."""

    def test_keys_are_absent_without_claims(self) -> None:
        metadata = build_queue_metadata(_make_ticket_task())
        assert POSTED_COMMENT_IDS_KEY not in metadata
        assert POSTED_COMMENT_HOLD_KEY not in metadata

    def test_ids_are_sorted_and_a_resolved_claim_holds_nothing(self) -> None:
        metadata = build_queue_metadata(
            _make_ticket_task(posted_comments=_claims("IC_b", "IC_a"))
        )
        assert metadata["posted_comment_ids"] == ["IC_a", "IC_b"]
        assert "posted_comment_hold" not in metadata

    def test_an_unresolved_claim_sets_the_hold(self) -> None:
        task = _make_ticket_task(posted_comments=_claims("900"))
        metadata = build_queue_metadata(task)
        assert metadata["posted_comment_ids"] == ["900"]
        assert metadata["posted_comment_hold"] is True

    def test_a_released_claim_stays_listed_without_a_hold(self) -> None:
        released = _claims("900", looked_up=True, no_match=True)
        metadata = build_queue_metadata(_make_ticket_task(posted_comments=released))
        assert metadata["posted_comment_ids"] == ["900"]
        assert "posted_comment_hold" not in metadata
