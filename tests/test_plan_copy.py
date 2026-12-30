"""The plan-copy store: cw's own copy of the plan it released (RFC 0028, #4600).

The store and the restore in isolation. Every path that captures is in
``tests/test_plan_copy_capture.py``, the claim-time restore in
``tests/test_dispatch_claim_plan_copy.py`` and the codex restore in
``tests/test_plan_copy_codex_impl.py``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.config import state_dir
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.exceptions import CwError
from cw.models import DEV_QUEUE_SCHEMA_VERSION, DevQueueStore, Stage, TicketTask
from cw.models.repair_entry import is_adopted_repair_entry
from cw.models.review_feedback import ReviewFeedback
from cw.plan_copy import (
    PlanCopyRefusedError,
    PlanCopyWriteError,
    bind_release_copy,
    plan_copy_path,
    read_plan_copy,
    restore_plan_copy,
    write_release_copy,
)
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.ticket_snapshot._plan import recover_plan
from cw.worktree import worktree_path_for
from tests._git_sandbox import git
from tests._shared.review_builders import plan_body
from tests._shared.scope_park_builders import make_plan_hold
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.stage_stop_builders import no_stop_client

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig

CLIENT = "test-client"
TICKET = "T-1"
STAGES = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]


def write_plan(worktree: Path, text: str | None = None) -> str:
    """Write ``.cw/plan.md`` under *worktree* and return its text."""
    body = plan_body() if text is None else text
    plan = worktree / ".cw" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_bytes(body.encode("utf-8"))
    return body


def derived_worktree(client: ClientConfig) -> Path:
    """The ticket's branch-derived worktree, holding the default plan.

    Dispatch never stamps ``worktree_path`` on a row, so production resolves this
    path; the approved-plan bypass reads no other.
    """
    worktree = worktree_path_for(client, f"dev/{TICKET}")
    worktree.mkdir(parents=True)
    git(worktree, "init", "-q", "-b", f"dev/{TICKET}")
    git(worktree, "commit", "-q", "--allow-empty", "-m", "base")
    write_plan(worktree)
    return worktree


def break_store() -> Path:
    """Make every copy write fail: a regular file sits where the store goes."""
    blocker = state_dir() / "plan_copies"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("in the way", encoding="utf-8")
    return blocker


def plan_row(worktree: Path | None, **overrides: object) -> TicketTask:
    fields: dict[str, object] = {
        "ticket_id": TICKET,
        "client": CLIENT,
        "stage": Stage.PLAN,
        "worktree_path": worktree,
        **overrides,
    }
    return _make_ticket_task(**fields)


def release(task: TicketTask, target: Stage = Stage.IMPL) -> str | None:
    return write_release_copy(task, no_stop_client(task.client), STAGES, target)


def stored_row(worktree: Path, text: str | None = None) -> TicketTask:
    """An IMPL row bound to a stored copy whose ``.cw/plan.md`` is gone."""
    write_plan(worktree, text)
    fingerprint = release(plan_row(worktree))
    assert fingerprint is not None
    (worktree / ".cw" / "plan.md").unlink()
    return plan_row(worktree, stage=Stage.IMPL, plan_copy_fingerprint=fingerprint)


def _feedback() -> ReviewFeedback:
    return ReviewFeedback(
        repo="o/r",
        pr_number=7,
        reviewed_sha="a" * 40,
        captured_at=datetime(2026, 11, 1, tzinfo=UTC),
        report="CI failed",
    )


def _repair(task: TicketTask) -> TicketTask:
    repair = task.model_copy(
        update={"review_feedback": _feedback(), "branch": "dev/T-1"}
    )
    assert is_adopted_repair_entry(repair)
    return repair


# --- the store -----------------------------------------------------------------


def test_round_trip_keeps_every_byte_and_private_modes(tmp_path: Path) -> None:
    text = "# Plan\r\n\r\nna\u00efve \u2192 caf\u00e9 \U0001f600\r\nlast"
    write_plan(tmp_path, text)
    task = plan_row(tmp_path, ticket_id="12")

    fingerprint = release(task)

    assert fingerprint == compute_plan_draft_fingerprint(text)
    path = state_dir() / "plan_copies" / CLIENT / "12.json"
    assert plan_copy_path(CLIENT, "#12") == plan_copy_path(CLIENT, "12") == path
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700

    plan = tmp_path / ".cw" / "plan.md"
    plan.unlink()
    row = plan_row(tmp_path, ticket_id="12", plan_copy_fingerprint=fingerprint)
    assert restore_plan_copy(row, tmp_path) is True
    assert plan.read_bytes() == text.encode("utf-8")


def test_loose_store_directories_are_tightened(tmp_path: Path) -> None:
    write_plan(tmp_path)
    store = plan_copy_path(CLIENT, TICKET).parent
    store.mkdir(parents=True)
    for directory in (store.parent, store):
        directory.chmod(0o755)

    release(plan_row(tmp_path))

    for directory in (store.parent, store):
        assert directory.stat().st_mode & 0o777 == 0o700


def test_a_write_under_the_real_state_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1017's guard is a test-isolation fault, not a write failure to park on."""
    write_plan(tmp_path)
    monkeypatch.setattr("cw.config._REAL_STATE_DIR", state_dir())
    with pytest.raises(CwError, match="refusing real-state write") as caught:
        release(plan_row(tmp_path))
    assert not isinstance(caught.value, PlanCopyWriteError)
    assert not plan_copy_path(CLIENT, TICKET).exists()


def test_a_move_that_did_not_cross_plan_keeps_the_binding() -> None:
    row = plan_row(None, stage=Stage.REVIEW, plan_copy_fingerprint="a" * 64)
    bind_release_copy(row, STAGES, Stage.IMPL, None)
    assert row.plan_copy_fingerprint == "a" * 64


def test_restore_recreates_the_cw_directory(tmp_path: Path) -> None:
    row = stored_row(tmp_path / "old")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert restore_plan_copy(row, fresh) is True
    assert (fresh / ".cw" / "plan.md").read_text(encoding="utf-8") == plan_body()


def test_a_second_release_replaces_the_copy(tmp_path: Path) -> None:
    write_plan(tmp_path, "first")
    release(plan_row(tmp_path))
    write_plan(tmp_path, "second")

    fingerprint = release(plan_row(tmp_path))

    record = json.loads(plan_copy_path(CLIENT, TICKET).read_bytes())
    assert record["plan"] == "second"
    assert record["fingerprint"] == fingerprint
    assert (record["client"], record["ticket_id"]) == (CLIENT, TICKET)


@pytest.mark.parametrize("case", ["no_worktree", "plan_absent", "plan_unreadable"])
def test_no_readable_plan_records_nothing_and_does_not_raise(
    tmp_path: Path, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    worktree = None if case == "no_worktree" else tmp_path
    if case == "plan_unreadable":
        (tmp_path / ".cw").mkdir()
        (tmp_path / ".cw" / "plan.md").write_bytes(b"\xff\xfe plan")

    assert release(plan_row(worktree)) is None

    assert not (state_dir() / "plan_copies").exists()
    assert (
        "plan copy: no readable plan, binding cleared"
        f" client={CLIENT} ticket_id={TICKET} reason={case}"
    ) in caplog.text


def test_a_plan_that_is_a_directory_is_not_readable(tmp_path: Path) -> None:
    (tmp_path / ".cw" / "plan.md").mkdir(parents=True)
    assert release(plan_row(tmp_path)) is None


@pytest.mark.parametrize(
    ("old", "target"),
    [(Stage.HARDEN, Stage.PLAN), (Stage.PLAN, Stage.PLAN), (Stage.IMPL, Stage.REVIEW)],
)
def test_a_move_that_does_not_cross_plan_writes_nothing(
    tmp_path: Path, old: Stage, target: Stage
) -> None:
    write_plan(tmp_path)
    assert release(plan_row(tmp_path, stage=old), target) is None
    assert not (state_dir() / "plan_copies").exists()


def test_a_pipeline_without_plan_writes_nothing(tmp_path: Path) -> None:
    write_plan(tmp_path)
    task = plan_row(tmp_path, stage=Stage.HARDEN)
    stages = [Stage.HARDEN, Stage.IMPL]
    assert write_release_copy(task, no_stop_client(), stages, Stage.IMPL) is None
    assert not (state_dir() / "plan_copies").exists()


def test_a_stage_outside_the_pipeline_counts_as_before_plan(tmp_path: Path) -> None:
    write_plan(tmp_path)
    task = plan_row(tmp_path, stage=Stage.HARDEN)
    stages = [Stage.PLAN, Stage.IMPL]
    assert write_release_copy(task, no_stop_client(), stages, Stage.IMPL) is not None


def test_a_write_failure_raises_with_the_path_and_changes_no_row(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_plan(tmp_path)
    blocker = break_store()
    task = plan_row(tmp_path)
    before = task.model_copy(deep=True)

    with pytest.raises(PlanCopyWriteError) as excinfo:
        release(task)

    path = blocker / CLIENT / f"{TICKET}.json"
    detail = excinfo.value.detail
    assert detail.startswith(f"cw could not write {path} (FileExistsError: ")
    assert detail.endswith(")")
    assert str(excinfo.value) == (
        f"Ticket '{TICKET}' stays at stage 'plan': {detail}. Fix the cw state"
        " directory, then run the command again."
    )
    assert task == before
    assert (
        f"plan copy: write failed client={CLIENT} ticket_id={TICKET} error="
        in caplog.text
    )


@pytest.mark.parametrize(
    "unsafe", [{"ticket_id": "../../escape"}, {"client": "../escape"}]
)
def test_an_unsafe_key_is_a_write_failure_and_never_leaves_the_store(
    tmp_path: Path, unsafe: dict[str, str]
) -> None:
    write_plan(tmp_path)
    # model_copy skips the validator that refuses these on a loaded row.
    task = plan_row(tmp_path).model_copy(update=unsafe)

    with pytest.raises(PlanCopyWriteError):
        write_release_copy(task, no_stop_client(), STAGES, Stage.IMPL)

    assert not list(tmp_path.rglob("escape*"))
    assert not (state_dir() / "plan_copies").exists()


def test_a_row_awaiting_a_plan_signature_writes_nothing(tmp_path: Path) -> None:
    write_plan(tmp_path)
    break_store()
    assert release(plan_row(tmp_path, plan_hold=make_plan_hold())) is None


# --- the sign-off read ---------------------------------------------------------


def test_read_plan_copy_returns_the_bound_text(tmp_path: Path) -> None:
    assert read_plan_copy(stored_row(tmp_path, "the plan")) == "the plan"


def test_read_plan_copy_of_an_unbound_row_is_silent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    row = stored_row(tmp_path).model_copy(update={"plan_copy_fingerprint": None})
    assert read_plan_copy(row) is None
    assert caplog.records == []


def test_read_plan_copy_names_the_failed_check(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    row = stored_row(tmp_path).model_copy(update={"plan_copy_fingerprint": "0" * 64})
    assert read_plan_copy(row) is None
    assert "check=fingerprint_mismatch" in caplog.text


# --- the restore ---------------------------------------------------------------


def test_restore_leaves_an_existing_plan_alone(tmp_path: Path) -> None:
    row = stored_row(tmp_path)
    write_plan(tmp_path, "edited since")
    assert restore_plan_copy(row, tmp_path) is False
    assert (tmp_path / ".cw" / "plan.md").read_text(encoding="utf-8") == "edited since"


@pytest.mark.parametrize("repair", [False, True])
def test_an_unbound_row_ignores_a_copy_on_disk(tmp_path: Path, repair: bool) -> None:
    row = stored_row(tmp_path).model_copy(update={"plan_copy_fingerprint": None})
    row = _repair(row) if repair else row
    assert restore_plan_copy(row, tmp_path) is False
    assert not (tmp_path / ".cw" / "plan.md").exists()


def _by_store(row: TicketTask, worktree: Path) -> object:
    return restore_plan_copy(row, worktree)


def _by_codex(row: TicketTask, worktree: Path) -> object:
    client = no_stop_client(row.client)
    return recover_plan(row, client, worktree)


@pytest.mark.parametrize(
    ("restore", "answer"), [(_by_store, True), (_by_codex, "cw_copy")]
)
def test_a_bound_repair_entry_restores(
    tmp_path: Path, restore: Callable[[TicketTask, Path], object], answer: object
) -> None:
    row = _repair(stored_row(tmp_path))
    assert restore(row, tmp_path) == answer
    assert (tmp_path / ".cw" / "plan.md").read_text(encoding="utf-8") == plan_body()


@pytest.mark.parametrize("restore", [_by_store, _by_codex])
def test_a_bound_repair_entry_with_a_bad_copy_is_refused(
    tmp_path: Path, restore: Callable[[TicketTask, Path], object]
) -> None:
    row = _repair(stored_row(tmp_path))
    plan_copy_path(CLIENT, TICKET).unlink()
    with pytest.raises(PlanCopyRefusedError) as excinfo:
        restore(row, tmp_path)
    assert excinfo.value.check == "copy_missing"


def test_an_unbound_repair_entry_recovers_nothing(tmp_path: Path) -> None:
    row = _repair(stored_row(tmp_path)).model_copy(
        update={"plan_copy_fingerprint": None}
    )
    assert _by_codex(row, tmp_path) is None


def _edit(**changes: object) -> None:
    path = plan_copy_path(CLIENT, TICKET)
    path.write_text(json.dumps(json.loads(path.read_bytes()) | changes), "utf-8")


_REFUSALS: dict[str, tuple[str, Callable[[], object]]] = {
    "missing": ("copy_missing", lambda: plan_copy_path(CLIENT, TICKET).unlink()),
    "bad-json": (
        "copy_unreadable",
        lambda: plan_copy_path(CLIENT, TICKET).write_bytes(b"{"),
    ),
    "bad-schema": ("copy_unreadable", lambda: _edit(extra=1)),
    "newer": ("copy_unreadable", lambda: _edit(schema_version=2)),
    "other-client": ("copy_identity_mismatch", lambda: _edit(client="other")),
    "other-ticket": ("copy_identity_mismatch", lambda: _edit(ticket_id="T-2")),
    "corrupt": ("copy_corrupt", lambda: _edit(plan="tampered")),
    "other-plan": (
        "fingerprint_mismatch",
        lambda: _edit(
            plan="another", fingerprint=compute_plan_draft_fingerprint("another")
        ),
    ),
}


@pytest.mark.parametrize("case", list(_REFUSALS))
def test_a_failed_check_is_named_and_writes_no_plan(
    tmp_path: Path, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    row = stored_row(tmp_path)
    check, damage = _REFUSALS[case]
    damage()

    with pytest.raises(PlanCopyRefusedError) as excinfo:
        restore_plan_copy(row, tmp_path)

    assert excinfo.value.check == check
    assert str(excinfo.value) == (
        f".cw/plan.md is missing and cw's plan copy failed check {check}"
    )
    assert not (tmp_path / ".cw" / "plan.md").exists()
    assert (
        f"plan copy: refused client={CLIENT} ticket_id={TICKET} check={check}"
        in caplog.text
    )


def test_an_unreadable_file_and_an_unsafe_key_are_unreadable(tmp_path: Path) -> None:
    row = stored_row(tmp_path)
    path = plan_copy_path(CLIENT, TICKET)
    path.unlink()
    path.mkdir()
    unsafe = row.model_copy(update={"client": "../escape"})
    for refused in (row, unsafe):
        with pytest.raises(PlanCopyRefusedError) as excinfo:
            restore_plan_copy(refused, tmp_path)
        assert excinfo.value.check == "copy_unreadable"


def test_every_log_line_names_the_client(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="cw.plan_copy")
    row = stored_row(tmp_path)
    restore_plan_copy(row, tmp_path)
    (tmp_path / ".cw" / "plan.md").unlink()
    release(plan_row(tmp_path))
    plan_copy_path(CLIENT, TICKET).unlink()
    with pytest.raises(PlanCopyRefusedError):
        restore_plan_copy(row, tmp_path)
    write_plan(tmp_path)
    plan_copy_path(CLIENT, TICKET).parent.rmdir()
    (state_dir() / "plan_copies").rmdir()
    break_store()
    with pytest.raises(PlanCopyWriteError):
        release(plan_row(tmp_path))

    lines = [r.getMessage() for r in caplog.records if r.name == "cw.plan_copy"]
    assert [line.split(" client=")[0] for line in lines] == [
        "plan copy: recorded",
        "plan copy: .cw/plan.md restored",
        "plan copy: no readable plan, binding cleared",
        "plan copy: refused",
        "plan copy: write failed",
    ]
    assert all(f"client={CLIENT} ticket_id={TICKET}" in line for line in lines)


# --- the row field -------------------------------------------------------------


def test_the_field_defaults_unset_and_is_always_dumped() -> None:
    blob = plan_row(None).model_dump(mode="json")
    assert blob["plan_copy_fingerprint"] is None
    blob.pop("plan_copy_fingerprint")
    assert TicketTask.model_validate(blob).plan_copy_fingerprint is None


def test_the_field_round_trips_and_sits_after_the_approval_fingerprint() -> None:
    save_dev_queue(
        DevQueueStore(tasks=[plan_row(None, plan_copy_fingerprint="e" * 64)])
    )
    assert load_dev_queue().tasks[0].plan_copy_fingerprint == "e" * 64
    names = list(TicketTask.model_fields)
    assert (
        names.index("plan_copy_fingerprint")
        == names.index("plan_approved_fingerprint") + 1
    )


def test_schema_version_is_71() -> None:
    assert DEV_QUEUE_SCHEMA_VERSION == 71
