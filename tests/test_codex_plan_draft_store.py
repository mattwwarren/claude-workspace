"""``cw.codex_plan._draft_store``: the pre-turn draft of an open turn (#4601)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.codex_plan._draft_store import (
    PRE_TURN_DRAFT_DIR_NAME,
    clear_pre_turn_draft,
    pre_turn_draft_path,
    restore_interrupted_draft,
    save_pre_turn_draft,
)
from cw.config import state_dir
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.ticket_snapshot import SnapshotRefusedError

if TYPE_CHECKING:
    from pathlib import Path

_CLIENT = "acme"
_TICKET = "ACM-1"
_NON_UTF8 = b"# plan \xff\xfe\n"


def _draft(worktree: Path, content: bytes | None = None) -> Path:
    path = worktree / PLAN_DRAFT_RELATIVE_PATH
    if content is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return path


def _save(worktree: Path, content: bytes | None) -> bool:
    return save_pre_turn_draft(
        client=_CLIENT, ticket_id=_TICKET, worktree=worktree, content=content
    )


def _restore(worktree: Path) -> bool:
    return restore_interrupted_draft(
        client=_CLIENT, ticket_id=_TICKET, worktree=worktree
    )


def _record() -> Path:
    return pre_turn_draft_path(_CLIENT, _TICKET)


def test_the_first_record_wins(tmp_path: Path) -> None:
    assert _save(tmp_path, b"first") is True
    assert _save(tmp_path, b"second") is False
    assert _restore(tmp_path) is True
    assert _draft(tmp_path).read_bytes() == b"first"


def test_the_record_is_private_and_under_the_state_dir(tmp_path: Path) -> None:
    _save(tmp_path, b"x")
    path = _record()
    assert path == state_dir() / PRE_TURN_DRAFT_DIR_NAME / _CLIENT / f"{_TICKET}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700


def test_restore_writes_the_recorded_bytes_and_backs_up_the_turns_text(
    tmp_path: Path,
) -> None:
    _save(tmp_path, _NON_UTF8)
    draft = _draft(tmp_path, b"half-written")
    assert _restore(tmp_path) is True
    assert draft.read_bytes() == _NON_UTF8
    backups = list(draft.parent.glob(f"{draft.name}.bak-*"))
    assert [path.read_bytes() for path in backups] == [b"half-written"]
    assert not _record().exists()


def test_restore_of_an_unchanged_draft_takes_no_backup(tmp_path: Path) -> None:
    draft = _draft(tmp_path, b"same")
    _save(tmp_path, b"same")
    assert _restore(tmp_path) is True
    assert list(draft.parent.iterdir()) == [draft]
    assert not _record().exists()


def test_restore_removes_a_draft_that_did_not_exist_before(tmp_path: Path) -> None:
    _save(tmp_path, None)
    draft = _draft(tmp_path, b"new")
    assert _restore(tmp_path) is True
    assert not draft.exists()
    assert not _record().exists()


def test_a_record_of_another_worktree_is_dropped(tmp_path: Path) -> None:
    _save(tmp_path / "old", b"old")
    draft = _draft(tmp_path / "new", b"current")
    assert _restore(tmp_path / "new") is False
    assert draft.read_bytes() == b"current"
    assert list(draft.parent.iterdir()) == [draft]
    assert not _record().exists()


def test_no_record_is_a_no_op(tmp_path: Path) -> None:
    draft = _draft(tmp_path, b"current")
    assert _restore(tmp_path) is False
    assert draft.read_bytes() == b"current"


@pytest.mark.parametrize(
    "record", ["{not json", '{"worktree": "WT", "content_b64": "***"}']
)
def test_an_unreadable_record_raises_and_stays(tmp_path: Path, record: str) -> None:
    _save(tmp_path, b"x")
    _record().write_text(
        record.replace("WT", str(tmp_path.resolve())), encoding="utf-8"
    )
    draft = _draft(tmp_path, b"current")
    with pytest.raises(ValueError, match="PreTurnDraft"):
        _restore(tmp_path)
    assert draft.read_bytes() == b"current"
    assert _record().exists()


def test_a_failed_restore_keeps_the_record(tmp_path: Path) -> None:
    _save(tmp_path, b"x")
    _draft(tmp_path).mkdir(parents=True)
    with pytest.raises(OSError, match=r"plan-draft\.md"):
        _restore(tmp_path)
    assert _record().exists()


@pytest.mark.parametrize("before", [b"before", None], ids=["a-draft", "no-draft"])
def test_bytes_with_no_backup_are_never_replaced(
    tmp_path: Path, before: bytes | None
) -> None:
    """rotate_backup is best-effort: ``None`` leaves the only copy on disk."""
    _save(tmp_path, before)
    draft = _draft(tmp_path, b"the only copy")
    with (
        patch("cw.codex_plan._draft_store.rotate_backup", return_value=None),
        pytest.raises(OSError, match="could not be backed up"),
    ):
        _restore(tmp_path)
    assert draft.read_bytes() == b"the only copy"
    assert _record().exists()


def test_clear_is_idempotent(tmp_path: Path) -> None:
    _save(tmp_path, b"x")
    clear_pre_turn_draft(client=_CLIENT, ticket_id=_TICKET)
    assert not _record().exists()
    clear_pre_turn_draft(client=_CLIENT, ticket_id=_TICKET)


@pytest.mark.parametrize(
    ("client", "ticket_id"), [("../evil", _TICKET), (_CLIENT, "../../evil")]
)
def test_an_unsafe_segment_is_refused(
    tmp_path: Path, client: str, ticket_id: str
) -> None:
    with pytest.raises(SnapshotRefusedError):
        save_pre_turn_draft(
            client=client, ticket_id=ticket_id, worktree=tmp_path, content=b"x"
        )
