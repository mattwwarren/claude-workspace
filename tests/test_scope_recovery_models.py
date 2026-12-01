"""Tests for :mod:`cw.models.scope_recovery` and the v67 row fields (#4042)."""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, TypedDict

import pytest
from pydantic import ValidationError

from cw.models import (
    CLAUDE_NATIVE_BACKEND,
    CODEX_BACKEND,
    DEV_QUEUE_SCHEMA_VERSION,
    LOCAL_BACKEND,
    OPENCODE_BACKEND,
    DevQueueStore,
    TicketTask,
)
from cw.models.merge_prerequisite import MergePrerequisite
from cw.models.pr_ref import PrRef
from cw.models.review_feedback import ReviewFeedback
from cw.models.scope_recovery import (
    PLAN_REVIEW_BACKENDS,
    PLAN_SIGNATURE_HOLD_DISPOSITION,
    RETRY_IMPL_BACKENDS,
    SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION,
    STAGE_UNAVAILABLE_DISPOSITION,
    ArchivedArtifact,
    ReplacedAuthority,
    ScopeRecoveryReceipt,
    awaits_plan_signature,
    blocker_digest,
    clear_unverified_streak,
    invalidate_open_retry,
    open_retry,
    restored_park,
    settle_open_retry,
    supersede_receipts,
)
from tests._shared.scope_grant_builders import make_grant
from tests._shared.scope_park_builders import (
    PARK_APPLIED_AT,
    PARK_HEAD,
    PARK_PARKED_AT,
    PARK_ROW_CREATED,
    RECOVERY_ONLY_FIELDS,
    make_blocker_binding,
    make_plan_hold,
    make_plan_signature,
    make_receipt,
    make_recovered_task,
)
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from datetime import datetime

_LATER = PARK_APPLIED_AT + timedelta(hours=1)
_SCHEMA_V67 = 67


class _RestoredOverrides(TypedDict, total=False):
    """The row fields a restored park case moves on."""

    completed_at: datetime | None
    created_at: datetime


def _streaked(**overrides: object) -> ScopeRecoveryReceipt:
    fields: dict[str, object] = {
        "unverified_since": PARK_APPLIED_AT,
        "unverified_reported_at": _LATER,
        "unverified_boundary": "worker",
    }
    fields.update(overrides)
    return make_receipt(**fields)


def _replan(**overrides: object) -> ScopeRecoveryReceipt:
    fields: dict[str, object] = {
        "action": "replan",
        "to_stage": "plan",
        "proof": None,
    }
    fields.update(overrides)
    return make_receipt(**fields)


def _streak(receipt: ScopeRecoveryReceipt) -> tuple[object, object, object]:
    return (
        receipt.unverified_since,
        receipt.unverified_reported_at,
        receipt.unverified_boundary,
    )


def _prerequisite(**overrides: object) -> MergePrerequisite:
    fields: dict[str, object] = {
        "pr": PrRef(number=8),
        "repo": "acme/widgets",
        "declared_at": PARK_APPLIED_AT,
    }
    fields.update(overrides)
    return MergePrerequisite.model_validate(fields)


class TestSchema:
    def test_schema_version_is_67(self) -> None:
        assert DEV_QUEUE_SCHEMA_VERSION == _SCHEMA_V67

    def test_recovery_fields_are_appended_to_the_row(self) -> None:
        names = list(TicketTask.model_fields)

        assert names[-4:] == [
            "plan_signature",
            "plan_hold",
            "scope_recoveries",
            "park_blocker_digest",
        ]
        assert set(names[-4:]) == RECOVERY_ONLY_FIELDS

    def test_pre_v67_row_loads_with_them_unset(self) -> None:
        task = TicketTask.model_validate({"ticket_id": "T-1", "client": "acme"})

        assert task.plan_signature is None
        assert task.plan_hold is None
        assert task.scope_recoveries == []
        assert task.park_blocker_digest is None


class TestProjection:
    def test_unconfigured_row_dumps_none_of_the_recovery_fields(self) -> None:
        task = _make_ticket_task()

        dumped = task.model_dump(mode="json")

        assert set(TicketTask.model_fields) - set(dumped) == RECOVERY_ONLY_FIELDS

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("plan_signature", make_plan_signature()),
            ("plan_hold", make_plan_hold()),
            ("scope_recoveries", [make_receipt()]),
            ("park_blocker_digest", "e" * 64),
        ],
    )
    def test_each_populated_field_is_dumped_alone(
        self, field: str, value: object
    ) -> None:
        task = _make_ticket_task(**{field: value})

        dumped = task.model_dump(mode="json")

        assert RECOVERY_ONLY_FIELDS & set(dumped) == {field}

    def test_populated_row_round_trips_through_the_store(self) -> None:
        signature = make_plan_signature()
        replan = _replan(
            replaced=ReplacedAuthority(
                plan_approved_at=PARK_APPLIED_AT,
                plan_approved_fingerprint="f" * 64,
                plan_signature=signature,
                scope_grants=[make_grant()],
                review_feedback=ReviewFeedback(
                    repo="acme/widgets",
                    pr_number=7,
                    reviewed_sha=PARK_HEAD,
                    captured_at=PARK_APPLIED_AT,
                    report="finding",
                ),
            ),
            archived=[
                ArchivedArtifact(name="plan.md", sha256="9" * 64),
                ArchivedArtifact(name="review-findings"),
            ],
        )
        task = make_recovered_task(
            scope_recoveries=[replan, _streaked()],
            merge_prerequisites=[
                _prerequisite(scope_blockers=[make_blocker_binding()])
            ],
        )
        store = DevQueueStore(tasks=[task])

        restored = DevQueueStore.model_validate_json(store.model_dump_json())

        assert restored.tasks[0] == task

    def test_empty_scope_blockers_are_left_out_of_a_prerequisite(self) -> None:
        dumped = _prerequisite().model_dump(mode="json")

        assert "scope_blockers" not in dumped

    def test_bound_scope_blockers_are_dumped(self) -> None:
        entry = _prerequisite(scope_blockers=[make_blocker_binding()])

        dumped = entry.model_dump(mode="json")

        assert dumped["scope_blockers"][0]["fence"] == ["src/widgets.py"]


class TestValidation:
    def test_signature_needs_at_least_one_file(self) -> None:
        with pytest.raises(ValidationError):
            make_plan_signature(files=[])

    def test_naive_timestamp_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_plan_hold(applied_at="2026-11-04T00:00:00")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("action", "retry"),
            ("state", "closed"),
            ("unverified_boundary", "claim"),
        ],
    )
    def test_unknown_receipt_literal_is_rejected(self, field: str, value: str) -> None:
        with pytest.raises(ValidationError):
            make_receipt(**{field: value})

    def test_unknown_signature_mechanism_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_plan_signature(mechanism="drain")

    def test_unknown_park_paths_stay_distinct_from_none_found(self) -> None:
        assert make_receipt(park_extra_files=None).park_extra_files is None
        assert make_receipt(park_extra_files=[]).park_extra_files == []


class TestConstants:
    def test_disposition_values(self) -> None:
        assert PLAN_SIGNATURE_HOLD_DISPOSITION == "plan_signature_hold"
        assert SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION == "scope_archive_incomplete"
        assert STAGE_UNAVAILABLE_DISPOSITION == "stage_unavailable"

    @pytest.mark.parametrize("backends", [PLAN_REVIEW_BACKENDS, RETRY_IMPL_BACKENDS])
    def test_only_claude_native_and_codex_are_supported(
        self, backends: frozenset[str]
    ) -> None:
        assert backends == {CLAUDE_NATIVE_BACKEND, CODEX_BACKEND}
        assert not backends & {LOCAL_BACKEND, OPENCODE_BACKEND}


class TestBlockerDigest:
    def test_hashes_the_compact_json_pair(self) -> None:
        expected = hashlib.sha256(b'["plan_scope_drift","2 files"]').hexdigest()

        assert blocker_digest("plan_scope_drift", "2 files") == expected

    def test_missing_details_differ_from_empty_details(self) -> None:
        expected = hashlib.sha256(b'["plan_scope_drift",null]').hexdigest()

        assert blocker_digest("plan_scope_drift", None) == expected
        assert blocker_digest("plan_scope_drift", "") != expected


class TestAwaitsPlanSignature:
    def test_row_without_a_hold(self) -> None:
        assert not awaits_plan_signature(_make_ticket_task())

    def test_unsigned_hold_awaits(self) -> None:
        hold = make_plan_hold(reviewed_fingerprint="f" * 64)

        assert awaits_plan_signature(_make_ticket_task(plan_hold=hold))

    def test_signed_hold_does_not(self) -> None:
        hold = make_plan_hold(signed_at=_LATER, signed_by="octo")

        assert not awaits_plan_signature(_make_ticket_task(plan_hold=hold))


class TestOpenRetry:
    def test_row_without_receipts(self) -> None:
        assert open_retry(_make_ticket_task()) is None

    @pytest.mark.parametrize(
        "receipt",
        [
            make_receipt(state="settled"),
            make_receipt(state="invalidated"),
            _replan(),
        ],
        ids=["settled", "invalidated", "pending-replan"],
    )
    def test_closed_or_replan_receipt_is_not_open(
        self, receipt: ScopeRecoveryReceipt
    ) -> None:
        task = _make_ticket_task(scope_recoveries=[receipt])

        assert open_retry(task) is None

    def test_returns_the_rows_own_latest_open_retry(self) -> None:
        task = _make_ticket_task(
            scope_recoveries=[
                make_receipt(transition_id="old"),
                make_receipt(transition_id="new"),
                _replan(transition_id="replan"),
            ]
        )

        assert open_retry(task) is task.scope_recoveries[1]


def _restored_task(
    *, receipt: ScopeRecoveryReceipt | None = None, **overrides: object
) -> TicketTask:
    fields: dict[str, object] = {
        "created_at": PARK_ROW_CREATED,
        "completed_at": _LATER,
        "scope_recoveries": [
            receipt or make_receipt(state="invalidated", restored_parked_at=_LATER)
        ],
    }
    fields.update(overrides)
    return _make_ticket_task(**fields)


class TestRestoredPark:
    def test_matches_the_restored_episode(self) -> None:
        task = _restored_task()

        assert restored_park(task) is task.scope_recoveries[0]

    def test_row_without_receipts(self) -> None:
        assert restored_park(_make_ticket_task()) is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"completed_at": PARK_PARKED_AT},
            {"completed_at": None},
            {"created_at": PARK_PARKED_AT},
        ],
        ids=["later-park", "requeued", "other-row"],
    )
    def test_a_moved_on_row_has_none(self, overrides: _RestoredOverrides) -> None:
        assert restored_park(_restored_task(**overrides)) is None

    @pytest.mark.parametrize(
        "receipt",
        [
            make_receipt(state="invalidated"),
            make_receipt(state="settled", restored_parked_at=_LATER),
            _replan(state="invalidated", restored_parked_at=_LATER),
        ],
        ids=["never-restored", "settled", "replan"],
    )
    def test_other_receipts_do_not_restore(self, receipt: ScopeRecoveryReceipt) -> None:
        assert restored_park(_restored_task(receipt=receipt)) is None

    def test_never_restored_receipt_does_not_match_an_unparked_row(self) -> None:
        task = _restored_task(
            receipt=make_receipt(state="invalidated"), completed_at=None
        )

        assert restored_park(task) is None

    def test_only_the_latest_receipt_counts(self) -> None:
        task = _restored_task()
        task.scope_recoveries.append(_replan())

        assert restored_park(task) is None


class TestCloseMutators:
    def test_clear_unverified_streak_nulls_all_three(self) -> None:
        receipt = _streaked()

        clear_unverified_streak(receipt)

        assert _streak(receipt) == (None, None, None)
        assert receipt.state == "pending"

    def test_settle_closes_the_open_retry_and_its_streak(self) -> None:
        task = _make_ticket_task(scope_recoveries=[_streaked()])

        settle_open_retry(task)

        receipt = task.scope_recoveries[0]
        assert receipt.state == "settled"
        assert receipt.closed_reason is None
        assert _streak(receipt) == (None, None, None)

    def test_settle_leaves_a_pending_replan(self) -> None:
        task = _make_ticket_task(scope_recoveries=[_replan()])

        settle_open_retry(task)

        assert task.scope_recoveries[0].state == "pending"

    def test_invalidate_closes_and_returns_the_open_retry(self) -> None:
        task = _make_ticket_task(scope_recoveries=[_streaked()])

        closed = invalidate_open_retry(task, "cancelled")

        assert closed is task.scope_recoveries[0]
        assert closed.state == "invalidated"
        assert closed.closed_reason == "cancelled"
        assert closed.superseded_at is None
        assert _streak(closed) == (None, None, None)

    def test_invalidate_never_touches_a_settled_retry(self) -> None:
        task = _make_ticket_task(scope_recoveries=[make_receipt(state="settled")])

        assert invalidate_open_retry(task, "cancelled") is None
        assert task.scope_recoveries[0].state == "settled"
        assert task.scope_recoveries[0].closed_reason is None


class TestSupersede:
    def test_open_retry_is_invalidated_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        task = _make_ticket_task(client="acme", scope_recoveries=[_streaked()])

        with caplog.at_level(logging.INFO, logger="cw.models.scope_recovery"):
            supersede_receipts(task, "regressed", _LATER)

        receipt = task.scope_recoveries[0]
        assert receipt.state == "invalidated"
        assert receipt.closed_reason == "regressed"
        assert receipt.superseded_at == _LATER
        assert _streak(receipt) == (None, None, None)
        assert caplog.messages == [
            "scope retry invalidated: ticket=T-1 client=acme reason=regressed"
        ]

    @pytest.mark.parametrize(
        "receipt",
        [
            make_receipt(state="settled"),
            make_receipt(state="invalidated", closed_reason="cancelled"),
            _replan(),
            _replan(state="settled"),
        ],
        ids=["settled", "invalidated", "pending-replan", "settled-replan"],
    )
    def test_other_receipts_keep_state_and_reason(
        self, receipt: ScopeRecoveryReceipt, caplog: pytest.LogCaptureFixture
    ) -> None:
        before = (receipt.state, receipt.closed_reason)
        task = _make_ticket_task(scope_recoveries=[receipt.model_copy()])

        with caplog.at_level(logging.INFO, logger="cw.models.scope_recovery"):
            supersede_receipts(task, "superseded", _LATER)

        stamped = task.scope_recoveries[0]
        assert (stamped.state, stamped.closed_reason) == before
        assert stamped.superseded_at == _LATER
        assert caplog.messages == []

    def test_superseded_at_is_stamped_once(self) -> None:
        task = _make_ticket_task(scope_recoveries=[_replan()])
        supersede_receipts(task, "superseded", _LATER)
        task.scope_recoveries.append(make_receipt())
        latest = _LATER + timedelta(hours=1)

        supersede_receipts(task, "regressed", latest)

        assert [r.superseded_at for r in task.scope_recoveries] == [_LATER, latest]
        assert task.scope_recoveries[1].closed_reason == "regressed"
