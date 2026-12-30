"""Tests for the plan ledger's decision park (RFC 0024 P4, #4256).

``record_decision_park`` (``cw.plan_ledger._record``) stores the park's
ordinal, ``parked_at`` and the item-number to finding-id map;
``coerce_decision_statuses`` (``cw.plan_ledger._review``) turns a reviewer's
unattributable ``resolved`` on a decision back into ``open``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from freezegun import freeze_time
from pydantic import ValidationError

from cw.plan_ledger import (
    DecisionPark,
    FindingStatusReport,
    LedgerTransitionError,
    PlanLedger,
    coerce_decision_statuses,
    commit_ledger,
    complete_lineage,
    read_ledger,
    record_decision_park,
)
from cw.plan_ledger import _record as ledger_record
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import (
    PLAN_A,
    make_ledger,
    make_ledger_finding,
    make_reviewed_finding,
    record_plan_round,
    seed_ledger,
)
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig

_DECISION = "PF-aaaaaaaa-1"
_GAP = "PF-aaaaaaaa-2"
_PARKED = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def _stored() -> PlanLedger:
    ledger = read_ledger(queue_row())
    assert ledger is not None
    return ledger


@pytest.fixture
def client(tmp_path: Path) -> ClientConfig:
    """A row whose ledger holds one open decision."""
    digest = seed_ledger(
        make_ledger_finding(_DECISION, kind="decision"),
        ticket_id=ACME_TICKET,
        client=ACME,
    )
    seed_queue([make_task(plan_ledger_digest=digest, session_id="sess-1")])
    return client_config(tmp_path)


class TestRecordDecisionPark:
    @freeze_time(_PARKED)
    def test_stores_the_ordinal_ids_and_time(self, client: ClientConfig) -> None:
        before = _stored()
        stored = record_decision_park(
            client, ACME_TICKET, ordinal=1, finding_ids=(_DECISION,)
        )
        assert stored == _stored()
        assert stored.decision_park == DecisionPark(
            ordinal=1, parked_at=_PARKED, finding_ids=(_DECISION,)
        )
        # The codex lane names no session, so no resolution binds to it.
        assert stored.decision_park.session_id is None
        assert stored.revision == before.revision + 1
        assert stored.schema_version == 2

    def test_overwrites_an_earlier_park(self, client: ClientConfig) -> None:
        record_decision_park(client, ACME_TICKET, ordinal=1, finding_ids=(_DECISION,))
        record_decision_park(client, ACME_TICKET, ordinal=2, finding_ids=("PF-x-9",))
        park = _stored().decision_park
        assert park is not None
        assert park.ordinal == 2
        assert park.finding_ids == ("PF-x-9",)

    def test_a_stale_digest_is_refused(
        self, client: ClientConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def racing_commit(ledger: PlanLedger, *, expected_digest: str | None) -> str:
            # Another writer moves the row between this writer's read and commit.
            rival = _stored().model_copy(update={"round": 7})
            commit_ledger(rival, expected_digest=expected_digest)
            return commit_ledger(ledger, expected_digest=expected_digest)

        monkeypatch.setattr(ledger_record, "commit_ledger", racing_commit)
        with pytest.raises(LedgerTransitionError) as exc_info:
            record_decision_park(
                client, ACME_TICKET, ordinal=1, finding_ids=(_DECISION,)
            )
        assert exc_info.value.reason == "stale"
        assert _stored().decision_park is None


def test_a_completed_lineage_starts_with_no_park(tmp_path: Path) -> None:
    seed_queue([make_task()])
    client = client_config(tmp_path)
    first = record_plan_round(client, PLAN_A, make_reviewed_finding("one"))
    record_decision_park(
        client, ACME_TICKET, ordinal=1, finding_ids=(first.findings[0].id,)
    )
    assert _stored().decision_park is not None
    complete_lineage(client, ACME_TICKET)
    record_plan_round(client, PLAN_A.replace("widget", "gadget"))
    fresh = _stored()
    assert fresh.lineage_id != first.lineage_id
    assert fresh.decision_park is None


@pytest.mark.parametrize(
    "updates",
    [
        {"ordinal": 0},
        {"finding_ids": ()},
        {"parked_at": _PARKED.replace(tzinfo=None)},
        {"extra": 1},
    ],
    ids=["ordinal-zero", "no-ids", "naive-time", "extra-key"],
)
def test_decision_park_validation(updates: dict[str, object]) -> None:
    data: dict[str, object] = {
        "ordinal": 1,
        "parked_at": _PARKED,
        "finding_ids": (_DECISION,),
        **updates,
    }
    with pytest.raises(ValidationError):
        DecisionPark.model_validate(data)


def _ledger() -> PlanLedger:
    return make_ledger(
        make_ledger_finding(_DECISION, kind="decision"),
        make_ledger_finding(_GAP),
        make_ledger_finding("PF-aaaaaaaa-3", kind="decision", status="resolved"),
        make_ledger_finding("PF-aaaaaaaa-4", kind="decision", status="reopened"),
        carried_obligations=(make_ledger_finding("PF-0-1", kind="decision"),),
    )


class TestCoerceDecisionStatuses:
    def test_an_unanswered_resolved_decision_becomes_open(self) -> None:
        reports = [FindingStatusReport(_DECISION, "resolved", cause="x")]
        coerced, ids = coerce_decision_statuses(_ledger(), reports, set())
        assert coerced == (FindingStatusReport(_DECISION, "open"),)
        assert ids == (_DECISION,)

    def test_an_answered_decision_keeps_resolved(self) -> None:
        reports = [FindingStatusReport(_DECISION, "resolved")]
        coerced, ids = coerce_decision_statuses(_ledger(), reports, {_DECISION})
        assert coerced == tuple(reports)
        assert ids == ()

    def test_a_gap_is_untouched(self) -> None:
        reports = [FindingStatusReport(_GAP, "resolved")]
        assert coerce_decision_statuses(_ledger(), reports, set()) == (
            tuple(reports),
            (),
        )

    @pytest.mark.parametrize("status", ["open", "reopened"])
    def test_open_and_reopened_pass_through(self, status: str) -> None:
        reports = [FindingStatusReport(_DECISION, status, cause="c")]
        assert coerce_decision_statuses(_ledger(), reports, set()) == (
            tuple(reports),
            (),
        )

    @pytest.mark.parametrize("finding_id", ["PF-0-1", "PF-aaaaaaaa-4"])
    def test_carried_and_reopened_decisions_are_coerced(self, finding_id: str) -> None:
        reports = [FindingStatusReport(finding_id, "resolved")]
        coerced, ids = coerce_decision_statuses(_ledger(), reports, set())
        assert coerced == (FindingStatusReport(finding_id, "open"),)
        assert ids == (finding_id,)

    def test_a_resolved_id_is_never_touched(self) -> None:
        reports = [FindingStatusReport("PF-aaaaaaaa-3", "resolved")]
        assert coerce_decision_statuses(_ledger(), reports, set()) == (
            tuple(reports),
            (),
        )

    def test_order_is_kept(self) -> None:
        reports = [
            FindingStatusReport(_GAP, "resolved"),
            FindingStatusReport(_DECISION, "resolved"),
            FindingStatusReport("PF-0-1", "resolved"),
        ]
        coerced, ids = coerce_decision_statuses(_ledger(), reports, set())
        assert [r.finding_id for r in coerced] == [_GAP, _DECISION, "PF-0-1"]
        assert [r.status for r in coerced] == ["resolved", "open", "open"]
        assert ids == (_DECISION, "PF-0-1")
