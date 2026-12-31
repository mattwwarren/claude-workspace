"""The draft as it was before a codex PLAN turn, kept where no turn writes (#4601).

A PLAN turn edits ``.cw/plan-draft.md`` itself. cw undoes the edit when it
rejects the turn, but a driver killed mid-turn cannot. So the pre-turn bytes are
recorded under the state directory,
``state_dir()/plan_turn_drafts/<client>/<ticket>.json``, while the turn is open,
and the next dispatch calls :func:`restore_interrupted_draft` before it reads
the draft or its leading block.

One record per ticket: the outermost open turn owns it. The layout and the
modes follow :mod:`cw.plan_copy`, which keeps a different artifact (the released
plan) for a different lifetime.
"""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, field_validator

from cw.atomic import atomic_write_bytes, rotate_backup
from cw.config import refuse_real_state_write, state_dir
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.ticket_snapshot._models import check_client, normalize_ticket_id

if TYPE_CHECKING:
    from pathlib import Path

_log = logging.getLogger("cw.codex_plan")

PRE_TURN_DRAFT_DIR_NAME: Final = "plan_turn_drafts"
_DIR_MODE: Final = 0o700
_FILE_MODE: Final = 0o600


class PreTurnDraft(BaseModel):
    """One recorded draft. ``content_b64`` is ``None`` when there was none."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    worktree: str
    content_b64: str | None

    @field_validator("content_b64")
    @classmethod
    def _decodes(cls, value: str | None) -> str | None:
        if value is not None:
            base64.b64decode(value, validate=True)
        return value

    @property
    def content(self) -> bytes | None:
        """The recorded bytes, ``None`` when there was no draft."""
        if self.content_b64 is None:
            return None
        return base64.b64decode(self.content_b64, validate=True)


def pre_turn_draft_path(client: str, ticket_id: str) -> Path:
    """The record's path, composed at call time.

    Raises :class:`~cw.ticket_snapshot.SnapshotRefusedError` for a client or
    ticket id that is not a safe path segment.
    """
    name = f"{normalize_ticket_id(ticket_id)}.json"
    return state_dir() / PRE_TURN_DRAFT_DIR_NAME / check_client(client) / name


def save_pre_turn_draft(
    *, client: str, ticket_id: str, worktree: Path, content: bytes | None
) -> bool:
    """Record *content*; ``False`` when a record already exists (it is kept)."""
    path = pre_turn_draft_path(client, ticket_id)
    if path.exists():
        return False
    refuse_real_state_write(path)
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        directory.chmod(_DIR_MODE)
    record = PreTurnDraft(
        worktree=str(worktree.resolve()),
        content_b64=None
        if content is None
        else base64.b64encode(content).decode("ascii"),
    )
    atomic_write_bytes(path, record.model_dump_json().encode("utf-8"), mode=_FILE_MODE)
    return True


def clear_pre_turn_draft(*, client: str, ticket_id: str) -> None:
    """Remove the record; nothing happens when there is none."""
    pre_turn_draft_path(client, ticket_id).unlink(missing_ok=True)


def restore_interrupted_draft(*, client: str, ticket_id: str, worktree: Path) -> bool:
    """Put back the draft an interrupted turn left behind; ``True`` iff it did.

    A record that names another worktree is dropped and touches no file. A draft
    that differs from the record is backed up first, so the interrupted turn's
    text is not lost. The record goes only after the restore.

    Raises ``OSError`` or ``ValueError`` (pydantic's ``ValidationError``) when the
    record cannot be read or the draft cannot be backed up or written; the record
    then stays.
    """
    path = pre_turn_draft_path(client, ticket_id)
    try:
        record = PreTurnDraft.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return False
    if record.worktree != str(worktree.resolve()):
        path.unlink(missing_ok=True)
        return False
    put_back(worktree / PLAN_DRAFT_RELATIVE_PATH, record.content)
    path.unlink(missing_ok=True)
    _log.warning(
        "plan draft: restored after an interrupted turn client=%s ticket_id=%s",
        client,
        ticket_id,
    )
    return True


def put_back(draft: Path, content: bytes | None) -> None:
    """Make *draft* hold *content* again; ``None`` means there was no draft.

    Bytes that already match are not rewritten. Anything else on disk is backed
    up first, so an edit made while the turn ran is not lost. When no backup can
    be made it is left as it is and ``OSError`` is raised: it is the only copy.
    """
    current = draft.read_bytes() if draft.exists() else None
    if current == content:
        return
    if rotate_backup(draft) is None and current is not None:
        message = f"{draft} could not be backed up, so it was not replaced"
        raise OSError(message)
    if content is None:
        draft.unlink()
        return
    draft.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(draft, content)


__all__ = [
    "PRE_TURN_DRAFT_DIR_NAME",
    "PreTurnDraft",
    "clear_pre_turn_draft",
    "pre_turn_draft_path",
    "put_back",
    "restore_interrupted_draft",
    "save_pre_turn_draft",
]
