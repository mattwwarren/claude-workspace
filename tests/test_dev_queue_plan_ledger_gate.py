"""Tests for ``cw.dev_queue.plan_ledger_gate``: the approve-time ledger gate (#4254).

A plan row whose findings ledger still holds an open blocking gap or decision
must not advance by ``approve``. A codex PLAN lane can clear the ledger, so such
a row is requeued at PLAN; any other lane cannot, so a reviewed plan is refused
rather than requeued into a loop.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

import pytest

from cw.config import get_client
from cw.dev_queue import approve_ticket
from cw.dev_queue.plan_ledger_gate import (
    PLAN_LEDGER_PENDING_KEY,
    plan_lane_clears_ledger,
    plan_ledger_holds,
    plan_ledger_pending,
)
from cw.events import read_events
from cw.exceptions import ApproveGateError
from cw.models import DEFAULT_LANE, OrchestratorEventType, QueueItemStatus, Stage
from cw.plan_ledger import ledger_path, write_ledger
from tests._cli_review_helpers import _enter_operator_machine
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.review_builders import plan_body, stub_fetch_plan
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    PLAN_PENDING,
    bound_session_for,
    invoke_dev_queue,
    make_blocked,
    make_task,
    patch_roster,
    queue_row,
    seed_queue,
)
from tests._tool_fakes import FakeGhCli
from tests.test_plan_ledger_models import _ledger, _record
from tests.test_plan_ledger_store import _v1_digest

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

_LIFECYCLE_FETCH = "cw.dev_queue.lifecycle.fetch_approved_plan_comment"
_GATE_LOGGER = "cw.dev_queue.plan_ledger_gate"
_ECHO = (
    f"Re-queued {ACME_TICKET} ({ACME}) at the plan stage: the plan findings"
    " ledger holds an open blocking finding or decision, or could not be read,"
    " so the plan does not advance. The approval is recorded on the dev-queue"
    " row; it does not clear the ledger. Dispatch to review the plan again; if"
    " that run parks on an open decision, answer it with"
    f" `cw dev-queue resolve {ACME_TICKET} -c {ACME} --file <decisions.md>`."
)


_CODEX: Final = "codex"
_CLAUDE_NATIVE: Final = "claude-native"
_OPENCODE: Final = "opencode"


def _write_client(tmp_path: Path, *, backend: str) -> None:
    """The acme client with its PLAN lane on *backend* (claude-native: the default)."""
    extra: dict[str, object] = (
        {}
        if backend == _CLAUDE_NATIVE
        else {"pipeline": {"executors": {"plan": {"backend": backend}}}}
    )
    write_clients_yaml(
        ClientSpec(
            ACME,
            tmp_path / "ws",
            lanes=[{"name": DEFAULT_LANE}],
            extra=extra,
        ),
        ensure_workspaces=True,
    )


@pytest.fixture(autouse=True)
def _operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    _write_client(tmp_path, backend=_CODEX)
    patch_roster(monkeypatch, set())
    _enter_operator_machine(monkeypatch, tmp_path)
    stub_fetch_plan(monkeypatch, None, target=_LIFECYCLE_FETCH)
    return FakeGhCli().install(monkeypatch)


def _blocking_gap_digest() -> str:
    return write_ledger(
        _ledger(
            _record(original_severity="MUST_FIX", effective_severity="MUST_FIX"),
        )
    )


def _decision_digest() -> str:
    return write_ledger(_ledger(_record(kind="decision")))


def _seed_plan_row(digest: str | None) -> None:
    task = make_blocked(stage=Stage.PLAN, plan_ledger_digest=digest)
    seed_queue([task], [bound_session_for(task, last_result=dict(PLAN_PENDING))])


def _all_events() -> list[object]:
    return list(read_events())


def _task(digest: str | None) -> TicketTask:
    return make_task(plan_ledger_digest=digest)


class TestPlanLedgerPending:
    def test_a_row_without_a_digest_is_not_pending_and_reads_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_read(_task: TicketTask) -> None:
            msg = "a row with no digest must not touch the ledger store"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.plan_ledger.read_ledger", _no_read)
        assert plan_ledger_pending(_task(None)) is False

    def test_an_open_blocking_gap_is_pending(self) -> None:
        assert plan_ledger_pending(_task(_blocking_gap_digest())) is True

    def test_an_open_decision_is_pending(self) -> None:
        assert plan_ledger_pending(_task(_decision_digest())) is True

    def test_a_clean_ledger_is_not_pending(self) -> None:
        digest = write_ledger(_ledger(_record()))
        assert plan_ledger_pending(_task(digest)) is False

    def test_a_completed_lineage_is_not_pending(self) -> None:
        digest = write_ledger(
            _ledger(
                _record(original_severity="MUST_FIX", effective_severity="MUST_FIX"),
                completed=True,
            )
        )
        assert plan_ledger_pending(_task(digest)) is False

    def test_a_v1_ledger_is_not_pending(self) -> None:
        assert plan_ledger_pending(_task(_v1_digest())) is False

    def test_a_digest_mismatch_is_pending_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        digest = _blocking_gap_digest()
        ledger_path(ACME, ACME_TICKET, digest).write_bytes(b"{}")
        with caplog.at_level(logging.WARNING, logger=_GATE_LOGGER):
            assert plan_ledger_pending(_task(digest)) is True
        (record,) = [r for r in caplog.records if r.name == _GATE_LOGGER]
        assert record.levelno == logging.WARNING
        assert "LedgerUntrustedError" in record.getMessage()
        assert f"ticket_id={ACME_TICKET} client={ACME}" in record.getMessage()

    def test_a_missing_file_is_pending_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=_GATE_LOGGER):
            assert plan_ledger_pending(_task("e" * 64)) is True
        assert [r.levelno for r in caplog.records if r.name == _GATE_LOGGER] == [
            logging.WARNING
        ]

    def test_an_unreadable_file_is_pending(self) -> None:
        digest = _blocking_gap_digest()
        path = ledger_path(ACME, ACME_TICKET, digest)
        path.unlink()
        path.mkdir()
        assert plan_ledger_pending(_task(digest)) is True


class TestPlanLedgerHolds:
    def test_a_codex_lane_clears_the_ledger(self) -> None:
        assert plan_lane_clears_ledger(_task(None), get_client(ACME)) is True

    def test_a_claude_native_lane_clears_the_ledger(self, tmp_path: Path) -> None:
        _write_client(tmp_path, backend=_CLAUDE_NATIVE)
        assert plan_lane_clears_ledger(_task(None), get_client(ACME)) is True

    def test_an_opencode_lane_does_not_clear_the_ledger(self, tmp_path: Path) -> None:
        _write_client(tmp_path, backend=_OPENCODE)
        assert plan_lane_clears_ledger(_task(None), get_client(ACME)) is False

    def test_a_clean_row_is_not_held_and_never_reads_the_plan(self) -> None:
        def reviewed() -> bool:
            msg = "reviewed must not be consulted for a clean ledger"
            raise AssertionError(msg)

        assert (
            plan_ledger_holds(_task(None), get_client(ACME), reviewed=reviewed) is False
        )

    def test_a_pending_row_on_a_codex_lane_is_held_without_reading_the_plan(
        self,
    ) -> None:
        def reviewed() -> bool:
            msg = "a codex lane holds regardless of review state"
            raise AssertionError(msg)

        assert (
            plan_ledger_holds(
                _task(_blocking_gap_digest()), get_client(ACME), reviewed=reviewed
            )
            is True
        )

    def test_an_unreviewed_pending_row_on_an_opencode_lane_is_not_held(
        self, tmp_path: Path
    ) -> None:
        _write_client(tmp_path, backend=_OPENCODE)
        client = get_client(ACME)
        task = _task(_blocking_gap_digest())
        assert plan_lane_clears_ledger(task, client) is False
        assert plan_ledger_holds(task, client, reviewed=lambda: False) is False

    def test_a_reviewed_pending_row_on_an_opencode_lane_is_refused(
        self, tmp_path: Path
    ) -> None:
        _write_client(tmp_path, backend=_OPENCODE)
        with pytest.raises(ApproveGateError) as exc_info:
            plan_ledger_holds(
                _task(_blocking_gap_digest()), get_client(ACME), reviewed=lambda: True
            )
        message = str(exc_info.value)
        assert f"Cannot approve ticket '{ACME_TICKET}'" in message
        assert f"cw dev-queue approve {ACME_TICKET} -c {ACME}" in message
        assert f"cw dev-queue requeue {ACME_TICKET} -c {ACME} --stage impl" in message
        assert "no plan-review lane that can clear it" in message


class TestApproveOnACodexLane:
    def test_approve_requeues_plan_despite_a_signed_plan_comment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(_blocking_gap_digest())
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is True
        assert result[PLAN_LEDGER_PENDING_KEY] is True
        assert (result["from_stage"], result["to_stage"]) == ("plan", "plan")
        row = queue_row()
        assert (row.stage, row.status) == (Stage.PLAN, QueueItemStatus.PENDING)

    def test_approve_requeues_plan_for_an_open_decision(self) -> None:
        _seed_plan_row(_decision_digest())
        result = approve_ticket(ACME_TICKET, ACME)
        assert result[PLAN_LEDGER_PENDING_KEY] is True
        assert queue_row().status == QueueItemStatus.PENDING

    def test_approve_advances_when_the_ledger_is_clean(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(write_ledger(_ledger(_record())))
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is False
        assert PLAN_LEDGER_PENDING_KEY not in result
        assert result["to_stage"] == Stage.IMPL.value
        assert queue_row().stage == Stage.IMPL

    def test_an_unreviewed_plan_requeue_carries_no_ledger_key(self) -> None:
        _seed_plan_row(None)
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is True
        assert PLAN_LEDGER_PENDING_KEY not in result

    def test_approve_cli_names_the_ledger_as_the_requeue_cause(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(_blocking_gap_digest())
        result = invoke_dev_queue("approve", ACME_TICKET, "-c", ACME)
        assert result.exit_code == 0, result.output
        assert _ECHO in result.stdout
        assert "plan not yet quality-reviewed" not in result.stdout


class TestApproveOnAClaudeNativeLane:
    @pytest.fixture(autouse=True)
    def _claude_lane(self, tmp_path: Path) -> None:
        _write_client(tmp_path, backend=_CLAUDE_NATIVE)

    def test_approve_requeues_plan_despite_a_signed_plan_comment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(_blocking_gap_digest())
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is True
        assert result[PLAN_LEDGER_PENDING_KEY] is True
        row = queue_row()
        assert (row.stage, row.status) == (Stage.PLAN, QueueItemStatus.PENDING)

    def test_approve_advances_when_the_ledger_is_clean(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(write_ledger(_ledger(_record())))
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is False
        assert queue_row().stage == Stage.IMPL


class TestApproveOnAnOpencodeLane:
    @pytest.fixture(autouse=True)
    def _opencode_lane(self, tmp_path: Path) -> None:
        _write_client(tmp_path, backend=_OPENCODE)

    def test_approve_refuses_a_reviewed_plan_whose_lane_cannot_clear_the_ledger(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(_blocking_gap_digest())
        before_row = queue_row().model_dump()
        before_events = _all_events()
        result = invoke_dev_queue("approve", ACME_TICKET, "-c", ACME)
        assert result.exit_code != 0
        assert "the plan findings ledger holds" in result.output
        assert f"cw dev-queue approve {ACME_TICKET} -c {ACME}" in result.output
        assert (
            f"cw dev-queue requeue {ACME_TICKET} -c {ACME} --stage impl"
            in result.output
        )
        assert queue_row().model_dump() == before_row
        assert _all_events() == before_events

    def test_approve_still_requeues_an_unreviewed_plan_on_an_opencode_lane(
        self,
    ) -> None:
        _seed_plan_row(_blocking_gap_digest())
        result = approve_ticket(ACME_TICKET, ACME)
        assert result["plan_requeued"] is True
        assert PLAN_LEDGER_PENDING_KEY not in result
        assert queue_row().status == QueueItemStatus.PENDING

    def test_requeue_stage_impl_overrides_a_refused_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        _seed_plan_row(_blocking_gap_digest())
        refused = invoke_dev_queue("approve", ACME_TICKET, "-c", ACME)
        assert refused.exit_code != 0
        result = invoke_dev_queue(
            "requeue", ACME_TICKET, "-c", ACME, "--stage", Stage.IMPL.value
        )
        assert result.exit_code == 0, result.output
        assert queue_row().stage == Stage.IMPL

    def test_restoring_the_codex_backend_lets_approve_requeue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(), target=_LIFECYCLE_FETCH)
        _seed_plan_row(_blocking_gap_digest())
        assert invoke_dev_queue("approve", ACME_TICKET, "-c", ACME).exit_code != 0
        _write_client(tmp_path, backend=_CODEX)
        result = invoke_dev_queue("approve", ACME_TICKET, "-c", ACME)
        assert result.exit_code == 0, result.output
        assert _ECHO in result.stdout
        approved = list(
            read_events(event_types=[OrchestratorEventType.TICKET_APPROVED])
        )
        assert len(approved) == 1
        assert approved[0].payload["plan_requeued"] is True
        assert queue_row().status == QueueItemStatus.PENDING
