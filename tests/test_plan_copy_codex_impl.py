"""Codex IMPL recovers a missing plan from cw's own copy first (#4600)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.outbox import OutboxRole
from cw.plan_copy import write_release_copy
from cw.ticket_snapshot import normalize_ticket_id
from tests._shared.outbox_builders import enqueue
from tests._shared.stage_stop_builders import no_stop_client
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests.test_codex_impl_run import (
    PLAN,
    Harness,
    _assert_block,
    harness,
)
from tests.test_codex_plan_run import TICKET
from tests.test_plan_copy import STAGES, plan_row, write_plan

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["harness"]

_CLIENT = "test"
_MARKER = "<!-- plan-spec-reviewed: 2026-11-19 -->\n"
_COPIED = _MARKER + PLAN
_POSTED = _MARKER + PLAN.replace("blue", "red")


def _store_copy(tmp_path: Path) -> str:
    source = tmp_path / "released"
    write_plan(source, _COPIED)
    row = plan_row(source, ticket_id=TICKET, client=_CLIENT)
    fingerprint = write_release_copy(row, no_stop_client(_CLIENT), STAGES, STAGES[2])
    assert fingerprint is not None
    return fingerprint


def _seed(
    build: Callable[..., Harness], fingerprint: str | None, author: str = "operator-1"
) -> Harness:
    """A plan-less IMPL run whose outbox and ticket both hold another plan."""
    ticket = normalize_ticket_id(TICKET)
    enqueue(
        client=_CLIENT,
        ticket=ticket,
        marker="plan-s1",
        producer="codex-plan",
        role=OutboxRole.TICKETS,
        parts=[_POSTED],
    )
    snapshot = make_snapshot_from(
        [make_comment("p1", body=_POSTED, author_id=author)],
        ticket_id=ticket,
        client=_CLIENT,
    )
    updates = {"plan_copy_fingerprint": fingerprint}
    return build(plan=None, snapshot=snapshot, task_updates=updates)


def _plan_file(run: Harness) -> Path:
    return run.worktree / ".cw" / "plan.md"


def test_the_copy_wins_over_the_outbox_and_the_ticket_comment(
    harness: Callable[..., Harness],
    tmp_path: Path,
) -> None:
    run = _seed(harness, _store_copy(tmp_path))
    run.turn()

    result = run.run()

    assert result.status == "stage_complete"
    assert "plan_recovered: cw_copy" in result.friction_highlights
    assert _plan_file(run).read_text(encoding="utf-8") == _COPIED


def test_a_mismatched_copy_blocks_without_a_turn_or_a_fallback(
    harness: Callable[..., Harness],
    tmp_path: Path,
) -> None:
    _store_copy(tmp_path)
    run = _seed(harness, "f" * 64)

    result = run.run()

    _assert_block(result, "plan_missing")
    assert result.blocker is not None
    assert result.blocker.details == (
        ".cw/plan.md is missing and cw's plan copy failed check fingerprint_mismatch;"
        " cw does not fall back to the outbox or ticket comment for this row. Re-run"
        f" planning with: cw dev-queue requeue {TICKET} -c {_CLIENT}"
        " --stage plan --regress"
    )
    assert run.impl_calls == []
    assert not _plan_file(run).exists()


def test_an_unbound_row_still_recovers_from_the_outbox(
    harness: Callable[..., Harness],
    tmp_path: Path,
) -> None:
    _store_copy(tmp_path)
    run = _seed(harness, None)
    run.turn()

    result = run.run()

    assert "plan_recovered: outbox" in result.friction_highlights
    assert _plan_file(run).read_text(encoding="utf-8") == _POSTED
