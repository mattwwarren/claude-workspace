"""A row resolution is attributed to the decision park it answered (#4506).

End to end on the Claude-native lane: the real ``service.record_review`` parks a
decision, the real ``record_operator_resolution`` records the answer on the
parked row, and the next ``record_review`` runs from a new session. The worker's
``plan-stage-settled`` line and ``--park-comment`` are left out unless a test
passes them. The answer grammar's own cases are in
``tests/test_plan_review_decisions.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.dev_queue import record_operator_resolution
from cw.models import QueueItemStatus, Stage
from cw.plan_ledger import FindingStatus
from cw.plan_review import Disposition
from tests._cli_review_helpers import _enter_operator_machine
from tests._review_history_helpers import client_config
from tests._shared.plan_ledger_builders import (
    PLAN_A,
    _decision,
    _draft,
    _message,
    _open_ids,
    _park_comment,
    _record,
    _resolved,
    _stored,
    _unattributed,
)
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig

_BOTH_LINES = ("A1: ADOPTED", "A2: ADOPTED")


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClientConfig:
    """A PLAN row running as ``sess-1``."""
    install_acme_client(tmp_path, monkeypatch)
    _enter_operator_machine(monkeypatch, tmp_path)
    seed_queue(
        [
            make_task(
                stage=Stage.PLAN, status=QueueItemStatus.RUNNING, session_id="sess-1"
            )
        ]
    )
    return client_config(tmp_path)


def _set_row(status: QueueItemStatus, session_id: str) -> None:
    """Move the row; its ledger digest and resolutions are kept."""
    update = {"status": status, "session_id": session_id}
    seed_queue([queue_row().model_copy(update=update)])


def _resolve(text: str, *, parked: str = "sess-1", resumed: str = "sess-2") -> None:
    """Answer the row parked as *parked*, then resume it as *resumed*."""
    _set_row(QueueItemStatus.BLOCKED_ON_USER, parked)
    record_operator_resolution(ACME_TICKET, ACME, text)
    _set_row(QueueItemStatus.RUNNING, resumed)


def _statuses() -> dict[str, FindingStatus]:
    return {record.summary: record.status for record in _stored().findings}


def _park_ordinal() -> int | None:
    park = _stored().decision_park
    return park.ordinal if park is not None else None


def test_the_claude_lane_park_stores_the_parking_session(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    park = _stored().decision_park
    assert park is not None
    assert park.session_id == "sess-1"


@pytest.mark.parametrize(
    ("plan", "comment"),
    [(_draft("A1: ADOPTED"), None), (PLAN_A, _park_comment(1)), (PLAN_A, None)],
    ids=["line-without-comment", "comment-without-line", "neither"],
)
def test_a_one_item_park_is_answered_by_one_resolution(
    client: ClientConfig, plan: str, comment: str | None
) -> None:
    _record(client, _message(_decision("first?")))
    _resolve("Use the row store.")
    verdict = _record(
        client, _message(statuses=_resolved()), plan, park_comment=comment
    )
    assert verdict.action is Disposition.PROCEED
    assert _unattributed(verdict) == []
    assert _statuses() == {"first?": FindingStatus.RESOLVED}
    assert _park_ordinal() == 1


def test_a_multi_item_park_binds_only_the_named_items(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?"), _decision("second?")))
    _resolve("A1: (b)")
    verdict = _record(client, _message(statuses=_resolved()))
    assert _statuses() == {
        "first?": FindingStatus.RESOLVED,
        "second?": FindingStatus.OPEN,
    }
    assert verdict.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
    assert verdict.decision_item_ids == ["R2.A1"]
    assert len(_unattributed(verdict)) == 1


@pytest.mark.parametrize(
    "settled", [False, True], ids=["no-lines", "lines-and-comment"]
)
def test_a_resolution_naming_no_item_changes_nothing(
    client: ClientConfig, settled: bool
) -> None:
    _record(client, _message(_decision("first?"), _decision("second?")))
    _resolve("## 1. Which store\n\nUse the row store.\n\n## 2. Which key\n\nBoth.")
    plan = _draft(*_BOTH_LINES) if settled else PLAN_A
    comment = _park_comment(1) if settled else None
    verdict = _record(
        client, _message(statuses=_resolved()), plan, park_comment=comment
    )
    expected = FindingStatus.RESOLVED if settled else FindingStatus.OPEN
    assert _statuses() == {"first?": expected, "second?": expected}
    assert _park_ordinal() == (1 if settled else 2)
    assert len(_unattributed(verdict)) == (0 if settled else 2)


def _record_conflicted(client: ClientConfig) -> None:
    """Park two decisions and answer the first one twice, differently."""
    _record(client, _message(_decision("first?"), _decision("second?")))
    _resolve("A1: (a)\nA2: (b)\nA1: (b)")
    _record(
        client,
        _message(statuses=_resolved()),
        _draft(*_BOTH_LINES),
        park_comment=_park_comment(1),
    )


def test_a_conflicted_item_stays_open_despite_its_settlement_line(
    client: ClientConfig,
) -> None:
    _record_conflicted(client)
    assert _statuses() == {
        "first?": FindingStatus.OPEN,
        "second?": FindingStatus.RESOLVED,
    }
    assert _park_ordinal() == 2


def test_a_clear_answer_on_the_new_park_resolves_a_conflicted_item(
    client: ClientConfig,
) -> None:
    _record_conflicted(client)
    _resolve("R2.A1: (b)", parked="sess-2", resumed="sess-3")
    verdict = _record(client, _message(statuses=_resolved()), _draft(*_BOTH_LINES))
    assert verdict.action is Disposition.PROCEED
    assert _statuses()["first?"] is FindingStatus.RESOLVED


def test_a_decision_with_no_recorded_answer_still_parks(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    _set_row(QueueItemStatus.RUNNING, "sess-2")
    verdict = _record(client, _message(statuses=_resolved()))
    assert _statuses() == {"first?": FindingStatus.OPEN}
    assert verdict.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
    assert _park_ordinal() == 2


def test_a_resolution_from_another_park_is_not_attributed(client: ClientConfig) -> None:
    """A later scan park of the same row is another session."""
    _record(client, _message(_decision("first?")))
    _resolve("A1: ADOPTED", parked="sess-2", resumed="sess-3")
    verdict = _record(client, _message(statuses=_resolved()))
    assert _statuses() == {"first?": FindingStatus.OPEN}
    assert len(_unattributed(verdict)) == 1


def test_an_old_answer_does_not_settle_a_later_decision(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    _resolve("Use the row store.")
    parked = _record(client, _message(_decision("later?"), statuses=_resolved()))
    assert parked.decision_item_ids == ["R2.A1"]
    _set_row(QueueItemStatus.RUNNING, "sess-3")
    verdict = _record(client, _message(statuses=_resolved()))
    assert _statuses() == {
        "first?": FindingStatus.RESOLVED,
        "later?": FindingStatus.OPEN,
    }
    assert len(_unattributed(verdict)) == 1


def test_the_reviewer_leaving_an_item_open_re_parks_it(client: ClientConfig) -> None:
    _record(client, _message(_decision("first?")))
    _resolve("A1: (b)")
    verdict = _record(client, _message(statuses=_open_ids()))
    assert _statuses() == {"first?": FindingStatus.OPEN}
    assert _unattributed(verdict) == []
    assert verdict.decision_item_ids == ["R2.A1"]


# --- decisions first recorded by an advisory run --------------------------------


@pytest.mark.parametrize("earlier_park", [False, True])
def test_an_advisory_decision_is_answered_by_a_resolution_naming_its_id(
    client: ClientConfig, earlier_park: bool
) -> None:
    if earlier_park:
        _record(client, _message(_decision("earlier?")))
    _record(client, _message(_decision("advisory?")), advisory=True)
    before = _stored()
    finding_id = before.findings[-1].id
    answers = ["A1: (a)"] if earlier_park else []
    _resolve("\n".join([*answers, f"{finding_id}: (b)"]))
    verdict = _record(client, _message(statuses=_resolved()))
    assert verdict.action is Disposition.PROCEED
    assert _unattributed(verdict) == []
    assert set(_statuses().values()) == {FindingStatus.RESOLVED}
    assert _stored().decision_park == before.decision_park


@pytest.mark.parametrize(
    "answer",
    [
        "Use the row store.",
        "PF-00000000-9: (b)",
        "{id}:",
        "{id}: (a)\nA1: (a)\n{id}: (b)",
    ],
    ids=["no-id", "unknown-id", "empty-section", "conflicting-sections"],
)
def test_an_advisory_decision_without_a_clear_answer_still_parks(
    client: ClientConfig, answer: str
) -> None:
    _record(client, _message(_decision("advisory?")), advisory=True)
    (finding,) = _stored().findings
    _resolve(answer.replace("{id}", finding.id))
    verdict = _record(client, _message(statuses=_resolved()))
    assert _statuses() == {"advisory?": FindingStatus.OPEN}
    assert verdict.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
    assert len(_unattributed(verdict)) == 1
    park = _stored().decision_park
    assert park is not None
    assert park.finding_ids == (finding.id,)
