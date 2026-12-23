"""What ``cw init`` and ``/setup`` changed, so one client's setup can be undone.

One JSON journal per client at ``config_dir()/setup-records/<name>.json`` (mode
0600: a pre-image can hold a settings file). Each entry keeps the file's content
from before setup and the hash of what setup last wrote. ``cw init NAME
--remove`` restores a file only while its content still has that hash, so an edit
made since setup is never lost.

The journal is not a second source of truth: only the record and remove paths
read it, and ``clients.yaml`` stays the authority for which clients exist.

Locking: ``clients_lock`` covers every journal read-modify-write. The functions
that take it say so; the underscore ones and :class:`MergeDefaultSetup`'s
callbacks run with it already held (it is not re-entrant).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click
from pydantic import BaseModel, Field, ValidationError

from cw.atomic import atomic_write_bytes
from cw.cli._clients_doc import dump_clients_doc, load_clients_doc
from cw.config import (
    clients_file,
    clients_lock,
    config_dir,
    load_clients,
    load_state,
    refuse_real_state_write,
    sessions_lock,
)
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.exceptions import CwError
from cw.models import TERMINAL_QUEUE_STATUSES, TERMINAL_SESSION_STATUSES
from cw.onboarding import (
    CW_ALLOWLIST_ENTRY,
    VALUE_TRUE,
    MergeDefault,
    MergeOutcome,
    git_common_dir,
    inspect_merge_setting,
    main_checkout_root,
    merge_default_bytes,
    replace_merge_default,
    user_settings_path,
    write_merge_default,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from cw.models import ClientConfig, Session, TicketTask
    from cw.onboarding import OnWrite

_RECORD_MODE = 0o600


class PendingCapture(BaseModel):
    """A capture whose write has not been sealed yet."""

    sha256: str | None
    created: bool


class RecordEntry(BaseModel):
    """One file setup touched. ``pre_image`` is base64, None when it was absent."""

    pre_image: str | None = None
    mode: int | None = None
    sealed_sha256: str | None = None
    pending: PendingCapture | None = None
    diverged: bool = False

    def pre_bytes(self) -> bytes | None:
        return None if self.pre_image is None else base64.b64decode(self.pre_image)


class SetupRecord(BaseModel):
    """One client's journal, keyed by absolute path."""

    entries: dict[str, RecordEntry] = Field(default_factory=dict)


def _sha256(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


# --- Journal ------------------------------------------------------------------


def record_path(name: str) -> Path:
    return config_dir() / "setup-records" / f"{name}.json"


def automation_record_path(name: str) -> Path:
    """The undo record of :mod:`cw.guided_automation`, which imports this module."""
    return config_dir() / "automation-records" / f"{name}.json"


def _load(name: str) -> SetupRecord | None:
    path = record_path(name)
    data = _read(path)
    if data is None:
        return None
    try:
        return SetupRecord.model_validate_json(data)
    except ValidationError as exc:
        msg = f"{path} is not a readable setup record; repair or remove it"
        raise CwError(msg) from exc


def _save(name: str, record: SetupRecord) -> None:
    path = record_path(name)
    refuse_real_state_write(path)
    if not record.entries:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record.model_dump(mode="json"), indent=2) + "\n"
    atomic_write_bytes(path, text.encode("utf-8"), mode=_RECORD_MODE)


def _capture(name: str, paths: Iterable[Path]) -> None:
    """Open a capture on each path; the first pre-image of a path is kept.

    A capture still open from an abandoned run says nothing about who changed the
    file since, so a changed file is marked diverged and an undo keeps it.
    """
    record = _load(name) or SetupRecord()
    for path in paths:
        data = _read(path)
        sha256 = _sha256(data)
        entry = record.entries.get(str(path))
        if entry is None:
            record.entries[str(path)] = RecordEntry(
                pre_image=None if data is None else base64.b64encode(data).decode(),
                mode=None if data is None else path.stat().st_mode & 0o777,
                pending=PendingCapture(sha256=sha256, created=True),
            )
        elif entry.pending is None:
            entry.pending = PendingCapture(sha256=sha256, created=False)
        elif entry.pending.sha256 != sha256:
            entry.diverged = True
            # created=False: closing this capture must not drop the older entry.
            entry.pending = PendingCapture(sha256=sha256, created=False)
    _save(name, record)


def _close(name: str, paths: Iterable[Path]) -> None:
    """Close captures that wrote nothing; drop only entries the capture created."""
    record = _load(name)
    if record is None:
        return
    for path in paths:
        entry = record.entries.get(str(path))
        if entry is None or entry.pending is None:
            continue
        if entry.pending.created:
            del record.entries[str(path)]
        else:
            entry.pending = None
    _save(name, record)


def _seal(name: str, path: Path, data: bytes) -> None:
    """Record *data* as what setup wrote to *path*, if a capture is open on it."""
    record = _load(name)
    entry = record.entries.get(str(path)) if record is not None else None
    if record is None or entry is None or entry.pending is None:
        return
    if not entry.pending.created and entry.pending.sha256 != entry.sealed_sha256:
        entry.diverged = True
    entry.sealed_sha256 = _sha256(data)
    entry.pending = None
    _save(name, record)


def record_install(
    name: str, path: Path, install: Callable[[OnWrite], bool | None]
) -> bool:
    """Run an onboarding helper on *path* between a capture and its seal.

    *install* receives the callback the helper calls with the bytes it wrote; no
    call means nothing was written. Takes ``clients_lock``, unbounded because a
    seal follows a write, and only for the journal updates.

    A *path* that cannot be read has no pre-image to record. The helper reads it
    too, so it runs unrecorded, says so and leaves the file alone.
    """
    try:
        _read(path)
    except OSError:
        return bool(install(lambda _data: None))
    with clients_lock():
        _capture(name, [path])
    sealed: list[bytes] = []
    try:
        changed = install(sealed.append)
    finally:
        with clients_lock():
            if sealed:
                _seal(name, path, sealed[-1])
            else:
                _close(name, [path])
    return bool(changed)


# --- /setup's own edits ---------------------------------------------------------


def _recordable(client: ClientConfig, path: Path) -> Path:
    """*path* made absolute, if setup may record it; raises :class:`CwError`."""
    absolute = Path(os.path.normpath(Path.cwd() / path))  # symlinks kept
    if absolute == user_settings_path():
        return user_settings_path()
    if absolute == clients_file():
        msg = f"{path} cannot be recorded: cw init records it itself"
        raise CwError(msg)
    workspace = _repo_of(client)
    roots = {workspace.resolve(), main_checkout_root(workspace) or workspace.resolve()}
    if absolute.is_symlink() or absolute.resolve() != absolute:
        msg = f"{path} cannot be recorded: it is, or is reached through, a symlink"
        raise CwError(msg)
    if absolute.is_dir() or not any(absolute.is_relative_to(root) for root in roots):
        msg = f"{path} cannot be recorded: it is not a file inside {workspace}"
        raise CwError(msg)
    return absolute


def _registered(name: str) -> ClientConfig:
    client = load_clients().get(name)
    if client is None:
        msg = f"Client '{name}' not found; register it with cw init first"
        raise CwError(msg)
    return client


def record_before(name: str, paths: Iterable[Path]) -> list[Path]:
    """Capture *paths* before ``/setup`` edits them. Takes ``clients_lock``."""
    client = _registered(name)
    checked = [_recordable(client, path) for path in paths]
    with clients_lock():
        _capture(name, checked)
    return checked


def record_after(name: str, paths: Iterable[Path]) -> list[tuple[Path, str]]:
    """Seal *paths* as they are now, right after the edit. Takes ``clients_lock``.

    Only a path with an open capture is sealed, so a later run cannot absorb an
    owner's edit. Unchanged content closes the capture.
    """
    client = _registered(name)
    checked = [_recordable(client, path) for path in paths]
    with clients_lock():
        return [(path, _seal_from_disk(name, path)) for path in checked]


def _seal_from_disk(name: str, path: Path) -> str:
    record = _load(name)
    entry = record.entries.get(str(path)) if record is not None else None
    if entry is None or entry.pending is None:
        return "not captured"
    data = _read(path)
    if _sha256(data) == entry.pending.sha256:
        _close(name, [path])
        return "unchanged"
    if data is None:
        return "missing, not recorded"
    _seal(name, path, data)
    return "recorded"


# --- cw init's merge default ------------------------------------------------------


def _repo_of(client: ClientConfig) -> Path:
    return client.repo_path or client.workspace_path


def _is_shared(name: str, workspace: Path, clients: Mapping[str, ClientConfig]) -> bool:
    """Whether a client other than *name* uses *workspace*'s repository."""
    common = git_common_dir(workspace)
    return common is not None and any(
        git_common_dir(_repo_of(client)) == common
        for other, client in clients.items()
        if other != name
    )


@dataclass
class MergeDefaultSetup:
    """``cw init``'s merge default, written with the registration (ADR-0026).

    :meth:`before_write` and :meth:`after_write` are ``init_client``'s callbacks,
    so both run under ``clients_lock``. ``false`` is on disk before the client is
    registered; ``true`` replaces it only once registration has succeeded, and
    only when *want_true* and *verified* are both set.
    """

    name: str
    workspace: Path
    branch: str
    want_true: bool = False
    verified: bool = False
    result: MergeDefault | None = None
    true_error: str = ""

    def inspect(self) -> MergeDefault:
        """What setup would do; writes nothing and never raises for the repo."""
        return inspect_merge_setting(
            self.workspace,
            default_branch=self.branch,
            shared=_is_shared(self.name, self.workspace, load_clients()),
        )

    def _refuse(self, found: MergeDefault) -> CwError:
        note = f"\n{found.note}." if found.note else ""
        refused = f"client '{self.name}' was not registered"
        return CwError(f"{refused}: {found.cause}. {found.fix}.{note}")

    def before_write(self) -> Callable[[], None]:
        found = self.inspect()
        if found.outcome in (MergeOutcome.COMMIT_FIRST, MergeOutcome.FAILED):
            raise self._refuse(found)
        config = found.path if found.outcome is MergeOutcome.WRITTEN else None
        captured = [clients_file(), *([config] if config is not None else [])]
        made_dir = config is not None and not config.parent.exists()

        def undo() -> None:
            if config is not None:
                _undo_merge_default(config, made_dir=made_dir)
            _close(self.name, captured)

        blocked = record_path(self.name)
        try:
            _capture(self.name, captured)
            if config is not None:
                blocked = config
                note = found.note
                found = replace(
                    write_merge_default(config, auto_merge=False), note=note
                )
        except OSError as exc:
            with contextlib.suppress(OSError):
                undo()
            cause = f"{blocked} could not be written ({exc.strerror})"
            fix = f"Make {blocked} writable, then run cw init again"
            raise self._refuse(
                MergeDefault(MergeOutcome.FAILED, cause=cause, fix=fix)
            ) from exc
        self.result = found
        return undo

    def after_write(self, data: bytes) -> None:
        """Seal both files; a failure here warns, since the client is registered."""
        try:
            _seal(self.name, clients_file(), data)
            if self.result is not None and self.result.outcome is MergeOutcome.WRITTEN:
                self._finish_merge_default(self.result)
        except (OSError, CwError) as exc:
            click.echo(
                f"Warning: the setup record for '{self.name}' is incomplete "
                f"({type(exc).__name__}); cw init {self.name} --remove will keep "
                "files it cannot match",
                err=True,
            )

    def _finish_merge_default(self, written: MergeDefault) -> None:
        if written.path is None:
            return
        final = merge_default_bytes(auto_merge=False)
        if self.want_true and self.verified:
            try:
                final = replace_merge_default(written.path, auto_merge=True)
            except OSError as exc:
                self.true_error = f"{written.path}: {exc.strerror}"
            else:
                self.result = replace(written, value=VALUE_TRUE)
        _seal(self.name, written.path, final)


def _undo_merge_default(config: Path, *, made_dir: bool) -> None:
    """Delete the ``false`` this run wrote, and ``.claude/`` if this run made it."""
    if _read(config) == merge_default_bytes(auto_merge=False):
        config.unlink()
    if made_dir:
        with contextlib.suppress(OSError):
            config.parent.rmdir()


# --- Removal ----------------------------------------------------------------------


class UndoAction(StrEnum):
    RESTORE = "restore"
    DELETE = "delete"
    KEEP = "keep"
    RESTORED = "already restored"
    UNREGISTER = "unregister"


@dataclass(frozen=True)
class UndoStep:
    """One step of a removal, printed as the report."""

    action: UndoAction
    target: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.action}: {self.target}" + (
            f" ({self.detail})" if self.detail else ""
        )


def _entry_action(entry: RecordEntry, current: bytes | None) -> tuple[UndoAction, str]:
    """What to do with one recorded file, and why when it is kept."""
    if current == entry.pre_bytes():
        return UndoAction.RESTORED, ""
    if entry.sealed_sha256 is None:
        return UndoAction.KEEP, "setup did not finish recording it"
    if entry.diverged or _sha256(current) != entry.sealed_sha256:
        return UndoAction.KEEP, "edited since setup"
    return (UndoAction.DELETE if entry.pre_image is None else UndoAction.RESTORE), ""


def _file_step(
    path: Path, entry: RecordEntry, *, shared_repo: bool, other_clients: bool
) -> UndoStep:
    action, reason = _entry_action(entry, _read(path))
    if action is UndoAction.RESTORED:
        return UndoStep(action, str(path))
    if path == user_settings_path():
        if other_clients:
            action, reason = UndoAction.KEEP, "another client uses this grant"
        if action is UndoAction.KEEP:
            reason += f"; to undo by hand, remove {CW_ALLOWLIST_ENTRY}"
    elif shared_repo:
        action, reason = UndoAction.KEEP, "another client uses this repository"
    return UndoStep(action, str(path), reason)


def _registry_step(
    name: str, record: SetupRecord | None, clients: Mapping[str, ClientConfig]
) -> UndoStep:
    path = clients_file()
    if record is None:
        return UndoStep(
            UndoAction.UNREGISTER, name, "no setup record: only the registry entry"
        )
    entry = record.entries.get(str(path))
    if entry is None:
        return UndoStep(
            UndoAction.KEEP,
            f"client {name}",
            "it was registered before this setup; not removed",
        )
    action, _reason = _entry_action(entry, _read(path))
    if action is not UndoAction.KEEP:
        return UndoStep(action, str(path))
    if name not in clients:
        return UndoStep(UndoAction.KEEP, str(path), f"{name} is already gone from it")
    return UndoStep(
        UndoAction.UNREGISTER,
        name,
        f"{path} changed since setup, so its formatting may be normalized",
    )


def _plan(
    name: str, clients: Mapping[str, ClientConfig], *, shared_repo: bool
) -> tuple[SetupRecord | None, list[UndoStep]]:
    record = _load(name)
    if record is None and name not in clients:
        msg = f"Client '{name}' not found, and there is no setup record for it"
        raise CwError(msg)
    registry = str(clients_file())
    steps = [
        _file_step(
            Path(target),
            entry,
            shared_repo=shared_repo,
            other_clients=bool(set(clients) - {name}),
        )
        for target, entry in (record.entries if record is not None else {}).items()
        if target != registry
    ]
    return record, [*steps, _registry_step(name, record, clients)]


def _apply(name: str, record: SetupRecord | None, steps: Iterable[UndoStep]) -> None:
    for step in steps:
        target = Path(step.target)
        if target == user_settings_path():
            target = target.resolve()  # act through an owner's symlink
        if step.action is UndoAction.DELETE:
            target.unlink()
        elif step.action is UndoAction.RESTORE and record is not None:
            entry = record.entries[step.target]
            atomic_write_bytes(target, entry.pre_bytes() or b"", mode=entry.mode)
        elif step.action is UndoAction.UNREGISTER:
            path = clients_file()
            rt, doc = load_clients_doc(path)
            del doc["clients"][name]
            dump_clients_doc(rt, doc, path)


def _rebase(name: str, record: SetupRecord) -> None:
    """Restart each undone entry from its pre-image; kept entries stay as they are.

    A kept journal would otherwise compare the next setup, or the owner's own
    edit, with what the undone setup wrote. No entry is dropped: an empty record
    is deleted, and with it the marker that the client predates setup.
    """
    for target, entry in record.entries.items():
        if _read(Path(target)) == entry.pre_bytes():
            entry.sealed_sha256 = _sha256(entry.pre_bytes())
            entry.pending = None
            entry.diverged = False
    _save(name, record)


class BusyWork(NamedTuple):
    """One client's queue rows and the sessions that have not ended."""

    rows: list[TicketTask]
    sessions: list[Session]


def busy_work(name: str, *, terminal_rows: bool) -> BusyWork:
    """What is in flight for *name*; *terminal_rows* also counts finished rows."""
    return BusyWork(
        rows=[
            task
            for task in load_dev_queue().tasks
            if task.client == name
            and (terminal_rows or task.status not in TERMINAL_QUEUE_STATUSES)
        ],
        sessions=[
            session
            for session in load_state().sessions
            if session.client == name
            and session.status not in TERMINAL_SESSION_STATUSES
        ],
    )


def _refuse_busy(name: str) -> None:
    """Refuse while the client has queue rows or a session that has not ended."""
    busy = busy_work(name, terminal_rows=True)
    if busy.rows:
        rows = ", ".join(task.ticket_id for task in busy.rows)
        msg = f"client '{name}' still has dev-queue rows: {rows}"
        raise CwError(msg)
    if busy.sessions:
        live = [session.name for session in busy.sessions]
        msg = f"client '{name}' still has sessions that have not ended: {live}"
        raise CwError(msg)


def _snapshot(clients: Mapping[str, ClientConfig]) -> dict[str, Path]:
    return {name: _repo_of(client) for name, client in clients.items()}


def _uses_shared_repo(name: str, clients: Mapping[str, ClientConfig]) -> bool:
    """Whether another client uses the repository *name*'s setup wrote to.

    Judged by the recorded files, so it also holds for a client already gone from
    the registry. The two machine-wide files say nothing about the repository.
    """
    machine = {clients_file(), user_settings_path()}
    record = _load(name) or SetupRecord()
    parents = {Path(t).parent for t in record.entries if Path(t) not in machine}
    return any(_is_shared(name, parent, clients) for parent in parents)


def remove_client_setup(name: str, *, dry_run: bool = False) -> list[UndoStep]:
    """Undo one client's setup and return the steps.

    git runs before any lock (ADR-0019), from a snapshot of the registry that is
    compared again under the locks. The three locks stay held through the
    removal, so an enqueue cannot land between the check and the delete.
    *dry_run* takes no lock and changes nothing.
    """
    clients = load_clients()
    shared = _uses_shared_repo(name, clients)
    if dry_run:
        _refuse_busy(name)
        return _plan(name, clients, shared_repo=shared)[1]
    with (
        sessions_lock(bounded=True),
        dev_queue_lock(bounded=True),
        clients_lock(bounded=True),
    ):
        current = load_clients()
        if _snapshot(current) != _snapshot(clients):
            msg = "clients.yaml changed while this ran; run again"
            raise CwError(msg)
        _refuse_busy(name)
        record, steps = _plan(name, current, shared_repo=shared)
        refuse_real_state_write(clients_file())
        try:
            try:
                _apply(name, record, steps)
            finally:  # a failure part way keeps the journal too
                if record is not None:
                    _rebase(name, record)
        except OSError as exc:
            msg = f"could not undo {exc.filename}: {exc.strerror}; run again once fixed"
            raise CwError(msg) from exc
        # A record without a registry entry is what says the client predates this
        # setup. Without it, a second run would unregister that client.
        if record is None or str(clients_file()) in record.entries:
            record_path(name).unlink(missing_ok=True)
        if name not in load_clients():
            automation_record_path(name).unlink(missing_ok=True)
    return steps
