"""cw's own durable copy of the plan it released past PLAN (RFC 0028 H3, #4600).

One record per client and ticket, ``state_dir()/plan_copies/<client>/<ticket>.json``,
replaced by each release. ``TicketTask.plan_copy_fingerprint`` binds a row to
the record: it is the plan-draft fingerprint of the text cw copied, whoever
released it (an operator's approve or an automatic advance).

The two forward stage movers in ``cw.dev_queue.lifecycle`` call
:func:`write_release_copy` before they change the row and
:func:`bind_release_copy` after, so a copy that could not be written leaves the
row at PLAN. :func:`restore_plan_copy` puts a missing ``.cw/plan.md`` back, or
refuses and names the failed check; it never falls back to another source.

Trust: as for the ticket snapshot store. The row's fingerprint exposes an edited
or replaced copy; a process that can rewrite the whole state directory is out of
scope.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cw.atomic import atomic_write_bytes
from cw.config import refuse_real_state_write, state_dir
from cw.exceptions import CwError
from cw.models import Stage
from cw.models.scope_recovery import awaits_plan_signature
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.ticket_snapshot._models import (
    SnapshotRefusedError,
    check_client,
    normalize_ticket_id,
)
from cw.worktree import resolve_task_worktree

if TYPE_CHECKING:
    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger("cw.plan_copy")

PLAN_COPY_SCHEMA_VERSION: Final = 1
PLAN_COPY_DIR_NAME: Final = "plan_copies"
DIR_MODE: Final = 0o700
FILE_MODE: Final = 0o600
_PLAN_PATH: Final = Path(".cw") / "plan.md"

PlanCopyCheck = Literal[
    "copy_missing",
    "copy_unreadable",
    "copy_identity_mismatch",
    "copy_corrupt",
    "fingerprint_mismatch",
]


class PlanCopy(BaseModel):
    """One stored plan. A newer ``schema_version`` fails validation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(le=PLAN_COPY_SCHEMA_VERSION)
    client: str
    ticket_id: str
    fingerprint: str
    recorded_at: datetime
    plan: str


class PlanCopyWriteError(CwError):
    """cw could not write its copy, so the row was not moved past PLAN.

    ``detail`` names the path and the error, for a park to carry.
    """

    def __init__(self, task: TicketTask, path: Path, error: Exception) -> None:
        self.detail = f"cw could not write {path} ({type(error).__name__}: {error})"
        super().__init__(
            f"Ticket '{task.ticket_id}' stays at stage '{task.stage.value}':"
            f" {self.detail}. Fix the cw state directory, then run the command again."
        )


class PlanCopyRefusedError(CwError):
    """``.cw/plan.md`` is missing and cw's copy failed ``check``."""

    def __init__(self, check: PlanCopyCheck) -> None:
        self.check: PlanCopyCheck = check
        super().__init__(
            f".cw/plan.md is missing and cw's plan copy failed check {check}"
        )


def plan_copy_path(client: str, ticket_id: str) -> Path:
    """The store path, composed at call time so a test's state-dir swap moves it.

    Raises :class:`~cw.ticket_snapshot.SnapshotRefusedError` for a client or
    ticket id that is not a safe path segment.
    """

    name = f"{normalize_ticket_id(ticket_id)}.json"
    return state_dir() / PLAN_COPY_DIR_NAME / check_client(client) / name


def _crosses_plan(stages: list[Stage], old: Stage, target: Stage) -> bool:
    """True when a move from *old* to *target* releases the row past PLAN.

    A stage outside *stages* counts as before the first one, as in
    ``lifecycle._advance_stage``.
    """
    if Stage.PLAN not in stages:
        return False
    start = stages.index(old) if old in stages else -1
    return start <= stages.index(Stage.PLAN) < stages.index(target)


def _read_plan(task: TicketTask, client_cfg: ClientConfig) -> str | None:
    """The worktree's plan text with its line endings, or None (logged)."""
    worktree = resolve_task_worktree(task, client_cfg)
    reason = "no_worktree"
    if worktree is not None:
        try:
            return (worktree / _PLAN_PATH).read_bytes().decode("utf-8")
        except FileNotFoundError:
            reason = "plan_absent"
        except (OSError, UnicodeDecodeError):
            reason = "plan_unreadable"
    _log.warning(
        "plan copy: no readable plan, binding cleared client=%s ticket_id=%s reason=%s",
        task.client,
        task.ticket_id,
        reason,
    )
    return None


def _write(task: TicketTask, text: str, fingerprint: str) -> None:
    """Store *text*. Raises :class:`PlanCopyWriteError`."""
    path = state_dir() / PLAN_COPY_DIR_NAME
    try:
        path = plan_copy_path(task.client, task.ticket_id)
        refuse_real_state_write(path)
        for directory in (path.parent.parent, path.parent):
            directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
            directory.chmod(DIR_MODE)
        record = PlanCopy(
            schema_version=PLAN_COPY_SCHEMA_VERSION,
            client=task.client,
            ticket_id=path.stem,
            fingerprint=fingerprint,
            recorded_at=datetime.now(UTC),
            plan=text,
        )
        atomic_write_bytes(
            path, record.model_dump_json().encode("utf-8"), mode=FILE_MODE
        )
    except (OSError, SnapshotRefusedError) as exc:
        _log.warning(
            "plan copy: write failed client=%s ticket_id=%s error=%s",
            task.client,
            task.ticket_id,
            exc,
        )
        raise PlanCopyWriteError(task, path, exc) from exc


def write_release_copy(
    task: TicketTask, client_cfg: ClientConfig, stages: list[Stage], target: Stage
) -> str | None:
    """Copy the plan a move to *target* releases; return its fingerprint.

    Call before the stage changes: it mutates nothing on *task*. None when the
    move does not cross PLAN, when the row's returned plan awaits a signature
    (the mover refuses that move itself), or when there is no readable plan.

    Raises:
        PlanCopyWriteError: there is a plan and the copy could not be written.
    """
    if not _crosses_plan(stages, task.stage, target) or awaits_plan_signature(task):
        return None
    text = _read_plan(task, client_cfg)
    if text is None:
        return None
    fingerprint = compute_plan_draft_fingerprint(text)
    _write(task, text, fingerprint)
    _log.info(
        "plan copy: recorded client=%s ticket_id=%s fingerprint=%s",
        task.client,
        task.ticket_id,
        fingerprint,
    )
    return fingerprint


def bind_release_copy(
    task: TicketTask, stages: list[Stage], old_stage: Stage, fingerprint: str | None
) -> None:
    """Bind the moved row to *fingerprint* (None clears) if it crossed PLAN."""
    if _crosses_plan(stages, old_stage, task.stage):
        task.plan_copy_fingerprint = fingerprint


def _checked_plan(task: TicketTask) -> str:
    """The stored plan text. Raises :class:`PlanCopyRefusedError`."""
    try:
        path = plan_copy_path(task.client, task.ticket_id)
        record = PlanCopy.model_validate_json(path.read_bytes())
    except FileNotFoundError as exc:
        check: PlanCopyCheck = "copy_missing"
        raise PlanCopyRefusedError(check) from exc
    except (OSError, SnapshotRefusedError, ValidationError) as exc:
        check = "copy_unreadable"
        raise PlanCopyRefusedError(check) from exc
    if (record.client, record.ticket_id) != (task.client, path.stem):
        check = "copy_identity_mismatch"
    elif compute_plan_draft_fingerprint(record.plan) != record.fingerprint:
        check = "copy_corrupt"
    elif record.fingerprint != task.plan_copy_fingerprint:
        check = "fingerprint_mismatch"
    else:
        return record.plan
    raise PlanCopyRefusedError(check)


def read_plan_copy(task: TicketTask) -> str | None:
    """The stored plan *task* is bound to, or None when unbound or refused."""
    if task.plan_copy_fingerprint is None:
        return None
    try:
        return _checked_plan(task)
    except PlanCopyRefusedError as exc:
        _log.warning(
            "plan copy: sign-off read refused client=%s ticket_id=%s check=%s",
            task.client,
            task.ticket_id,
            exc.check,
        )
        return None


def restore_plan_copy(task: TicketTask, worktree: Path) -> bool:
    """Put a missing ``.cw/plan.md`` back from cw's copy; True iff written.

    Does nothing when the file exists or the row carries no
    ``plan_copy_fingerprint`` (an adopted repair entry included).

    Raises:
        PlanCopyRefusedError: the row is bound to a copy that failed a check.
    """
    plan_path = worktree / _PLAN_PATH
    if task.plan_copy_fingerprint is None or plan_path.exists():
        return False
    try:
        text = _checked_plan(task)
    except PlanCopyRefusedError as exc:
        _log.warning(
            "plan copy: refused client=%s ticket_id=%s check=%s",
            task.client,
            task.ticket_id,
            exc.check,
        )
        raise
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(plan_path, text.encode("utf-8"))
    _log.warning(
        "plan copy: .cw/plan.md restored client=%s ticket_id=%s fingerprint=%s",
        task.client,
        task.ticket_id,
        task.plan_copy_fingerprint,
    )
    return True
