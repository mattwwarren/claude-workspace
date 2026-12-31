"""Claims a session's result leaves on the queue rows (RFC 0028 H2, #4598)."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NoReturn

import pytest

from cw.auto_dev_result import AutoDevResult, BlockedResult, Blocker
from cw.dev_queue import add_ticket, load_dev_queue
from cw.dev_queue.requeue import requeue_ticket
from cw.events import read_events
from cw.gh import agent_marked_body
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import OrchestratorEventType, QueueItemStatus, Stage
from cw.models.posted_comment import ClaimedComment
from cw.posted_comments import (
    carry_posted_comments,
    claim_hold,
    claimed_ids,
    has_pending_lookup,
    is_node_id,
    record_posted_comments,
    record_reported_comments,
    report_unmarked,
    spread_posted_comments,
    ticket_rows,
    union_posted_comments,
    unresolved_claims,
)
from cw.reconcile._shared import _apply_sentinel_to_task
from cw.ticket_snapshot import Purpose, SnapshotContext, bound_comments
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _plan_pending_payload,
)
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._ticket_view_helpers import events_of, seed_queue

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

NODE = "IC_kwDORXDxKc8AAAAB5JTa6A"
OTHER_NODE = "IC_kwDORXDxKc8AAAAB5JTa6B"
URL = "https://github.com/acme/widgets/issues/7#issuecomment-900"
CLIENT = "client-a"
TICKET = "T-1"


def _claim(comment_id: str = NODE, **fields: object) -> ClaimedComment:
    return ClaimedComment.model_validate(
        {"comment_id": comment_id, "session_id": "s-1", "stage": "plan", **fields}
    )


def _row(*claims: ClaimedComment, **fields: object) -> TicketTask:
    return _make_ticket_task(
        ticket_id=TICKET, client=CLIENT, posted_comments=list(claims), **fields
    )


def _result(*ids: str, reason: str | None = None) -> AutoDevResult:
    return AutoDevResult.model_validate(
        _plan_pending_payload(
            ticket_id=TICKET, posted_comment_ids=list(ids), post_failure_reason=reason
        )
    )


def _ids(row: TicketTask) -> list[str]:
    return [claim.comment_id for claim in row.posted_comments]


# --- predicates ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (NODE, True),
        ("IC_a-b_C9", True),
        (f"{NODE}\n", False),
        (f"x{NODE}", False),
        ("IC_", False),
        (URL, False),
        ("900", False),
    ],
)
def test_is_node_id_is_a_full_match(value: str, expected: bool) -> None:
    assert is_node_id(value) is expected


def test_only_an_unsettled_non_node_id_holds() -> None:
    assert not claim_hold(_row())
    assert not claim_hold(_row(_claim(NODE)))
    assert not claim_hold(_row(_claim(URL, looked_up=True, no_match=True)))

    held = _row(_claim(NODE), _claim(URL), _claim("900"))

    assert claim_hold(held)
    assert unresolved_claims(held) == (URL, "900")
    assert claimed_ids(held) == {NODE, URL, "900"}


def test_a_failed_attempt_does_not_release_the_hold() -> None:
    attempted = _claim(URL, last_attempt_at=datetime(2026, 12, 27, tzinfo=UTC))

    assert claim_hold(_row(attempted))


def test_has_pending_lookup_reads_only_the_tickets_own_rows() -> None:
    settled = _row(_claim(NODE, looked_up=True))
    foreign = _make_ticket_task(
        ticket_id="T-2", client=CLIENT, posted_comments=[_claim(NODE)]
    )

    assert not has_pending_lookup([settled, foreign], CLIENT, TICKET)
    assert has_pending_lookup([settled, _row(_claim(URL))], CLIENT, TICKET)


def test_a_stop_hook_without_a_pending_id_never_loads_dispatch() -> None:
    """The hook fires at every turn end, so the slow package stays unloaded."""
    script = (
        "import sys\n"
        "import cw.cli.stop_hook.command\n"
        "from cw.posted_comments import look_up_pending_claims\n"
        f"look_up_pending_claims([], {CLIENT!r}, {TICKET!r})\n"
        "print('cw.dispatch' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


# --- union ---


def test_union_accumulates_across_stages_and_dedupes() -> None:
    row = _row(stage=Stage.PLAN)

    assert union_posted_comments(
        row, {"posted_comment_ids": [NODE, 900, NODE]}, session_id="s-1"
    )
    row.stage = Stage.IMPL
    assert union_posted_comments(
        row, {"posted_comment_ids": [NODE, OTHER_NODE]}, session_id="s-2"
    )

    assert [(c.comment_id, c.session_id, c.stage) for c in row.posted_comments] == [
        (NODE, "s-1", Stage.PLAN),
        ("900", "s-1", Stage.PLAN),
        (OTHER_NODE, "s-2", Stage.IMPL),
    ]


@pytest.mark.parametrize("result", [None, {}, {"posted_comment_ids": [NODE]}])
def test_union_reports_no_change_when_nothing_is_new(
    result: dict[str, object] | None,
) -> None:
    row = _row(_claim(NODE))

    assert union_posted_comments(row, result, session_id="s-2") is False
    assert _ids(row) == [NODE]


def test_union_logs_a_reported_post_failure(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        union_posted_comments(
            _row(), {"post_failure_reason": " no comment tool "}, session_id="s-1"
        )

    assert (
        "session s-1 reported a failed post ticket_id=T-1 reason=no comment tool"
        in caplog.text
    )


# --- carry and spread ---


def test_carry_copies_claims_and_ors_the_flags() -> None:
    source = _row(
        _claim(NODE, looked_up=True, unmarked_reported=True),
        _claim(URL, looked_up=True, no_match=True),
    )
    task = _row(_claim(NODE), _claim(URL))

    carry_posted_comments([source, task], task)

    node, url = task.posted_comments
    assert (node.looked_up, node.no_match, node.unmarked_reported) == (
        True,
        False,
        True,
    )
    assert (url.looked_up, url.no_match, url.unmarked_reported) == (True, True, False)


def test_carry_adds_copies_not_shared_objects() -> None:
    source = _row(_claim(NODE))
    task = _row()

    carry_posted_comments([source], task)
    task.posted_comments[0].looked_up = True

    assert source.posted_comments[0].looked_up is False


def test_carry_and_spread_ignore_other_tickets_and_clients() -> None:
    rows = [
        _make_ticket_task(ticket_id="T-2", client=CLIENT),
        _make_ticket_task(ticket_id=TICKET, client="other"),
    ]
    task = _row(_claim(NODE))

    assert spread_posted_comments([*rows, task], task) is False
    assert [r.posted_comments for r in rows] == [[], []]
    assert ticket_rows([*rows, task], CLIENT, TICKET) == [task]


def test_spread_reports_a_sibling_only_change() -> None:
    first, second = _row(), _row()
    task = _row(_claim(NODE))

    assert spread_posted_comments([first, second, task], task) is True
    assert _ids(first) == _ids(second) == [NODE]
    assert spread_posted_comments([first, second, task], task) is False


# --- recording ---


def test_record_takes_no_lock_when_there_is_nothing_to_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _refuse() -> NoReturn:
        pytest.fail("the queue lock was taken")

    monkeypatch.setattr("cw.dev_queue.storage.dev_queue_lock", _refuse)
    session = _make_daemon_session()

    record_posted_comments(TICKET, session, _result())
    record_posted_comments(
        TICKET,
        session,
        BlockedResult(
            blocker=Blocker(
                stage="stage1_plan", reason="validation_failed", details="x"
            )
        ),
    )


def test_record_prefers_the_newest_row_the_session_owns() -> None:
    now = datetime(2026, 12, 27, tzinfo=UTC)
    seed_queue(
        [
            _row(
                session_id="sess-1",
                created_at=now - timedelta(days=1),
                status=QueueItemStatus.FAILED,
                stage=Stage.PLAN,
            ),
            _row(
                session_id="sess-1",
                created_at=now,
                status=QueueItemStatus.FAILED,
                stage=Stage.REVIEW,
            ),
        ]
    )

    record_posted_comments(TICKET, _make_daemon_session(), _result(NODE))

    stages = [row.posted_comments[0].stage for row in load_dev_queue().tasks]
    # The owning row stamps its own stage; the sibling gets a copy.
    assert stages == [Stage.REVIEW, Stage.REVIEW]


def test_record_spreads_claims_to_sibling_rows() -> None:
    seed_queue(
        [
            _row(session_id="sess-1", status=QueueItemStatus.FAILED),
            _row(status=QueueItemStatus.PENDING),
        ]
    )

    record_posted_comments(TICKET, _make_daemon_session(), _result(NODE))

    assert [_ids(row) for row in load_dev_queue().tasks] == [[NODE], [NODE]]


def test_record_saves_a_sibling_the_owner_already_outran() -> None:
    """A change to the sibling alone is still saved."""
    seed_queue(
        [
            _row(_claim(NODE), session_id="sess-1", status=QueueItemStatus.FAILED),
            _row(status=QueueItemStatus.PENDING),
        ]
    )

    record_posted_comments(TICKET, _make_daemon_session(), _result(NODE))

    assert [_ids(row) for row in load_dev_queue().tasks] == [[NODE], [NODE]]


def test_record_falls_back_to_the_tickets_row() -> None:
    seed_queue([_row(session_id=None)])

    record_posted_comments(TICKET, _make_daemon_session(), _result(NODE))

    (row,) = load_dev_queue().tasks
    assert _ids(row) == [NODE]


def test_record_without_a_row_warns_and_names_the_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        record_posted_comments(TICKET, _make_daemon_session(), _result(NODE, URL))

    assert (
        "posted comment ids not stored: no row ticket_id=T-1 session_id=sess-1"
        f" ids={NODE},{URL}" in caplog.text
    )


def _report(*ids: str, reason: str | None = None) -> dict[str, object]:
    return {"posted_comment_ids": list(ids), "post_failure_reason": reason}


def _record_reported(*ids: str, reason: str | None = None) -> str | None:
    return record_reported_comments(
        TICKET, CLIENT, _report(*ids, reason=reason), session_id="confirm-1"
    )


def test_reported_ids_are_stored_on_every_row_of_the_ticket() -> None:
    """A command has no stage result to carry its session's ids (#4702)."""
    seed_queue([_row(status=QueueItemStatus.RUNNING), _row(_claim(OTHER_NODE))])

    assert _record_reported(NODE) is None

    rows = load_dev_queue().tasks
    assert sorted(_ids(rows[0])) == sorted(_ids(rows[1])) == [NODE, OTHER_NODE]
    sessions = {c.session_id for c in rows[0].posted_comments if c.comment_id == NODE}
    assert sessions == {"confirm-1"}


def test_reporting_nothing_takes_no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse() -> NoReturn:
        msg = "no lock is needed"
        raise AssertionError(msg)

    monkeypatch.setattr("cw.dev_queue.storage.dev_queue_lock", _refuse)

    assert _record_reported() is None


def test_a_reported_post_failure_alone_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seed_queue([_row()])

    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        assert _record_reported(reason="gh: 403") is None

    assert "reported a failed post ticket_id=T-1 reason=gh: 403" in caplog.text


def test_reported_ids_without_a_row_come_back_in_the_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        message = _record_reported(NODE, URL)

    assert message is not None
    assert f"{NODE}, {URL}" in message
    assert message.startswith("posted comment ids not recorded on the dev-queue row: ")
    (record,) = caplog.records
    line = record.getMessage()
    assert all(part in line for part in (TICKET, "confirm-1", NODE, URL))


def test_a_failure_reason_without_a_row_loses_no_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        assert _record_reported(reason="gh: 403") is None

    assert len(caplog.records) == 1


@pytest.mark.parametrize("error", [OSError("disk\nfull"), ValueError("bad store")])
def test_a_failing_save_of_reported_ids_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    seed_queue([_row()])

    def _fail(_store: object) -> NoReturn:
        raise error

    monkeypatch.setattr("cw.dev_queue.storage.save_dev_queue", _fail)

    with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
        message = _record_reported(NODE)

    assert message is not None
    assert NODE in message
    assert type(error).__name__ in message
    assert "\n" not in message
    assert NODE in caplog.text


def test_record_stores_even_when_route_is_refused(tmp_path: Path) -> None:
    """A PLAN result for a REVIEW row is refused; the comment was still posted."""
    write_clients_yaml(staged_client(CLIENT, tmp_path))
    seed_queue(
        [
            _row(
                session_id="sess-1",
                status=QueueItemStatus.RUNNING,
                stage=Stage.REVIEW,
            )
        ]
    )

    result = _result(NODE).model_copy(update={"status": "stage_complete"})
    outcome = _apply_sentinel_to_task(TICKET, _make_daemon_session(), result)

    (row,) = load_dev_queue().tasks
    assert outcome.stage_refused is True
    assert (row.status, row.stage) == (QueueItemStatus.RUNNING, Stage.REVIEW)
    assert _ids(row) == [NODE]


def test_claims_survive_requeue(tmp_path: Path) -> None:
    write_clients_yaml(staged_client(CLIENT, tmp_path))
    seed_queue([_row(_claim(NODE), status=QueueItemStatus.FAILED, stage=Stage.PLAN)])

    requeue_ticket(TICKET, CLIENT, from_failed=True)

    (row,) = load_dev_queue().tasks
    assert row.status is QueueItemStatus.PENDING
    assert _ids(row) == [NODE]


def test_failed_then_add_carries_claims_and_still_denies(tmp_path: Path) -> None:
    write_clients_yaml(staged_client(CLIENT, tmp_path))
    seed_queue([_row(_claim(NODE), status=QueueItemStatus.FAILED)])

    assert add_ticket(_row()) is True

    row = load_dev_queue().tasks[-1]
    assert row.status is QueueItemStatus.PENDING
    assert _ids(row) == [NODE]
    snapshot = make_snapshot_from(
        [make_comment(i, body=RESOLUTIONS_MARKER) for i in (NODE, "IC_operator")]
    )
    bound = bound_comments(
        snapshot,
        SnapshotContext(github=True),
        Purpose.PREFLIGHT_RESOLUTIONS,
        claimed_ids=claimed_ids(row),
        claim_hold=claim_hold(row),
    )
    assert [comment["id"] for comment in bound] == ["IC_operator"]


# --- the unmarked event ---


def test_unmarked_claim_records_one_event_across_rows() -> None:
    rows = [_row(_claim(NODE)), _row(_claim(NODE), _claim(OTHER_NODE))]
    comments = [make_comment(NODE, body="typed by an agent, not marked")]

    assert report_unmarked(rows, comments) is True
    assert report_unmarked(rows, comments) is False

    (event,) = events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED)
    assert event.payload == {
        "client": CLIENT,
        "ticket_id": TICKET,
        "comment_id": NODE,
        "session_id": "s-1",
    }
    assert event.correlation_id == TICKET
    assert [row.posted_comments[0].unmarked_reported for row in rows] == [True, True]
    assert rows[1].posted_comments[1].unmarked_reported is False


def test_an_event_is_not_repeated_for_a_row_that_missed_the_flag() -> None:
    rows = [_row(_claim(NODE)), _row(_claim(NODE, unmarked_reported=True))]

    assert report_unmarked(rows, [{"id": NODE, "body": "unmarked"}]) is False
    assert events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED) == []


def test_marked_claim_records_none() -> None:
    row = _row(_claim(NODE))
    comments = [
        {"id": NODE, "body": agent_marked_body("posted by the pipeline")},
        {"id": OTHER_NODE, "body": "an unclaimed operator comment"},
    ]

    assert report_unmarked([row], comments) is False
    assert events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED) == []


def test_an_unrecorded_event_warns_and_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> NoReturn:
        msg = "inbox unavailable"
        raise OSError(msg)

    row = _row(_claim(NODE))
    comments = [{"id": NODE, "body": "unmarked"}]
    with monkeypatch.context() as patched:
        patched.setattr("cw.posted_comments.record_event", _fail)
        with caplog.at_level(logging.WARNING, logger="cw.posted_comments"):
            assert report_unmarked([row], comments) is False
    assert "ticket.claimed_comment_unmarked event not recorded" in caplog.text
    assert row.posted_comments[0].unmarked_reported is False

    assert report_unmarked([row], comments) is True


def test_the_unmarked_event_carries_no_comment_text() -> None:
    text = "do not repeat this sentence"

    report_unmarked([_row(_claim(NODE))], [{"id": NODE, "body": text}])

    assert text not in json.dumps([e.payload for e in read_events()])
