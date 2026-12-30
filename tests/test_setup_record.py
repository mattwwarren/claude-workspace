"""Tests for ``cw.setup_record``: recording what setup wrote, and undoing it (#4419)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw import setup_record
from cw._lock_guard import held_locks
from cw.atomic import atomic_write_bytes
from cw.config import clients_file, clients_lock, init_client, load_clients
from cw.dev_queue import save_dev_queue
from cw.exceptions import CLIENTS_LOCK_NAME, CwError
from cw.models import DevQueueStore, QueueItemStatus
from cw.setup_record import (
    MergeDefaultSetup,
    automation_record_path,
    record_after,
    record_before,
    record_install,
    record_path,
    remove_client_setup,
)
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable

CONFIG = ".claude/project-config.yaml"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The user settings file, redirected into the test's own directory."""
    path = tmp_path / "home" / "settings.json"
    path.parent.mkdir()
    monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", path)
    return path


@pytest.fixture
def client(
    tmp_config_dir: Path, settings: Path, make_git_repo: Callable[..., Path]
) -> Path:
    """Client ``one`` registered before any record existed; its repo."""
    del tmp_config_dir, settings
    repo = make_git_repo("one")
    init_client("one", repo)
    return repo


def _edit(name: str, path: Path, content: str) -> None:
    """One ``/setup`` edit: capture, write, seal."""
    record_before(name, [path])
    path.write_text(content)
    assert record_after(name, [path]) == [(path, "recorded")]


def _steps(name: str, *, dry_run: bool = False) -> dict[str, str]:
    """``{file name or target: "action (detail)"}`` of a removal."""
    return {
        Path(step.target).name: f"{step.action} {step.detail}".strip()
        for step in remove_client_setup(name, dry_run=dry_run)
    }


def _entries(name: str) -> dict[str, dict[str, object]]:
    if not record_path(name).exists():
        return {}
    data = json.loads(record_path(name).read_text())
    entries: dict[str, dict[str, object]] = data["entries"]
    return entries


def test_restore_and_delete_when_unchanged(client: Path) -> None:
    existing = client / "ship.md"
    existing.write_text("before\n")
    existing.chmod(0o755)
    _edit("one", existing, "after\n")
    created = client / "new.md"
    _edit("one", created, "new\n")

    steps = _steps("one")

    assert steps["ship.md"] == "restore"
    assert steps["new.md"] == "delete"
    assert existing.read_text() == "before\n"
    assert existing.stat().st_mode & 0o777 == 0o755
    assert not created.exists()
    # The client predates this setup, so the journal stays to say so.
    assert record_path("one").exists()


def test_record_file_is_private(client: Path) -> None:
    _edit("one", client / "a", "x")
    assert record_path("one").stat().st_mode & 0o777 == 0o600


def test_other_client_edits_mcp_json_between_setup_and_undo(client: Path) -> None:
    mcp = client / ".mcp.json"
    _edit("one", mcp, "{}\n")
    mcp.write_text('{"other": 1}\n')

    assert _steps("one")[".mcp.json"] == "keep edited since setup"
    assert mcp.read_text() == '{"other": 1}\n'


def test_file_deleted_since_setup_is_kept_and_already_restored_is_said(
    client: Path,
) -> None:
    gone = client / "gone.md"
    gone.write_text("before")
    _edit("one", gone, "after")
    gone.unlink()
    back = client / "back.md"
    _edit("one", back, "new")
    back.unlink()

    steps = _steps("one")

    assert steps["gone.md"] == "keep edited since setup"
    assert steps["back.md"] == "already restored"
    assert not gone.exists()


def test_second_capture_keeps_first_baseline(client: Path) -> None:
    path = client / "a.md"
    path.write_text("zero")
    _edit("one", path, "first")
    _edit("one", path, "second")
    assert _steps("one")["a.md"] == "restore"
    assert path.read_text() == "zero"


def test_capture_on_an_open_capture_of_an_unchanged_file_changes_nothing(
    client: Path,
) -> None:
    path = client / "a.md"
    path.write_text("zero")
    record_before("one", [path])
    before = _entries("one")
    record_before("one", [path])
    assert _entries("one") == before

    path.write_text("setup")
    assert record_after("one", [path]) == [(path, "recorded")]
    assert _steps("one")["a.md"] == "restore"
    assert path.read_text() == "zero"


def test_owner_edit_during_an_abandoned_capture_is_kept(client: Path) -> None:
    path = client / "a.md"
    path.write_text("zero")
    record_before("one", [path])
    pre_image = _entries("one")[str(path)]["pre_image"]
    path.write_text("owner's edit")

    _edit("one", path, "owner's edit, then setup's")

    entry = _entries("one")[str(path)]
    assert entry["diverged"] is True
    assert entry["pre_image"] == pre_image
    assert _steps("one")["a.md"] == "keep edited since setup"
    assert path.read_text() == "owner's edit, then setup's"


def test_abandoned_capture_is_still_reported_when_the_next_run_writes_nothing(
    client: Path,
) -> None:
    path = client / "a.md"
    path.write_text("zero")
    record_before("one", [path])
    path.write_text("changed")
    record_before("one", [path])
    assert _entries("one")[str(path)]["diverged"] is True
    assert record_after("one", [path]) == [(path, "unchanged")]

    assert _steps("one")["a.md"] == "keep setup did not finish recording it"
    assert path.read_text() == "changed"


def test_external_edit_marks_diverged(client: Path) -> None:
    path = client / "a.md"
    _edit("one", path, "first")
    path.write_text("owner's edit")
    _edit("one", path, "second")

    assert _entries("one")[str(path)]["diverged"] is True
    assert _steps("one")["a.md"] == "keep edited since setup"
    assert path.read_text() == "second"


def test_seal_ignores_paths_not_captured_this_run(client: Path) -> None:
    path = client / "a.md"
    _edit("one", path, "setup")
    path.write_text("owner's edit")
    assert record_after("one", [path, client / "never.md"]) == [
        (path, "not captured"),
        (client / "never.md", "not captured"),
    ]
    assert _steps("one")["a.md"] == "keep edited since setup"


def test_seal_hashes_supplied_bytes_not_current_file(client: Path) -> None:
    path = client / "a.md"

    def _install(seal: Callable[[bytes], None]) -> bool:
        path.write_text("ours")
        seal(b"ours")
        path.write_text("someone else's")
        return True

    assert record_install("one", path, _install) is True
    assert _steps("one")["a.md"] == "keep edited since setup"
    assert path.read_text() == "someone else's"


def test_install_that_raises_before_writing_leaves_no_entry(client: Path) -> None:
    def _boom(_seal: Callable[[bytes], None]) -> bool:
        msg = "helper failed"
        raise ValueError(msg)

    with pytest.raises(ValueError, match="helper failed"):
        record_install("one", client / "a.md", _boom)
    assert _entries("one") == {}


def test_unsealed_entry_is_kept(client: Path) -> None:
    path = client / "a.md"
    record_before("one", [path])
    path.write_text("half done")
    assert _steps("one")["a.md"] == "keep setup did not finish recording it"
    assert path.exists()


def test_record_after_a_deleted_file_stays_unsealed(client: Path) -> None:
    path = client / "a.md"
    path.write_text("x")
    record_before("one", [path])
    path.unlink()
    assert record_after("one", [path]) == [(path, "missing, not recorded")]


def test_remove_record_without_registry_entry_keeps_client(client: Path) -> None:
    path = client / "a.md"
    _edit("one", path, "setup")
    registry = clients_file().read_bytes()

    steps = _steps("one")

    assert steps["client one"] == (
        "keep it was registered before this setup; not removed"
    )
    assert clients_file().read_bytes() == registry
    assert not path.exists()


def test_second_remove_keeps_a_client_registered_before_setup(client: Path) -> None:
    _edit("one", client / "a.md", "setup")
    registry = clients_file().read_bytes()

    for _ in range(2):
        steps = _steps("one")
        assert steps["client one"] == (
            "keep it was registered before this setup; not removed"
        )
        assert clients_file().read_bytes() == registry


# --- The journal kept after a removal -------------------------------------------------

GRANT = '{"permissions": {"allow": ["Bash(cw:*)"]}}\n'


def _setup_edits(repo: Path, settings: Path) -> None:
    """One setup of client ``one``: a changed file, a new file and the grant."""
    _edit("one", repo / "ship.md", "setup's\n")
    _edit("one", repo / "new.md", "setup's\n")
    _edit("one", settings, GRANT)


def _register_by_setup(repo: Path) -> None:
    setup = MergeDefaultSetup("one", repo, "main")
    init_client(
        "one", repo, before_write=setup.before_write, after_write=setup.after_write
    )


@pytest.mark.parametrize("had_settings", [True, False])
def test_second_remove_restores_the_second_setup(
    client: Path, settings: Path, had_settings: bool
) -> None:
    (client / "ship.md").write_text("before\n")
    if had_settings:
        settings.write_text("{}\n")

    for _ in range(2):
        _setup_edits(client, settings)
        steps = _steps("one")

        assert steps == {
            "ship.md": "restore",
            "new.md": "delete",
            "settings.json": "restore" if had_settings else "delete",
            "client one": "keep it was registered before this setup; not removed",
        }
        assert (client / "ship.md").read_text() == "before\n"
        assert not (client / "new.md").exists()
        assert (settings.read_text() if settings.exists() else None) == (
            "{}\n" if had_settings else None
        )


@pytest.mark.parametrize("edited", ["ship.md", "new.md", "settings.json"])
def test_owner_edit_between_a_remove_and_the_next_setup_is_kept(
    client: Path, settings: Path, edited: str
) -> None:
    (client / "ship.md").write_text("before\n")
    _setup_edits(client, settings)
    remove_client_setup("one")
    path = settings if edited == "settings.json" else client / edited
    path.write_text("the owner's\n")

    _setup_edits(client, settings)
    steps = _steps("one")

    del steps["client one"]
    kept = {name for name, step in steps.items() if step.startswith("keep")}
    assert kept == {edited}
    assert steps[edited].startswith("keep edited since setup")
    assert path.read_text() == (GRANT if path == settings else "setup's\n")


def test_second_remove_restores_for_a_client_setup_registered(
    client: Path, settings: Path
) -> None:
    clients_file().write_text("clients: {}\n")
    (client / "ship.md").write_text("before\n")

    for _ in range(2):
        _register_by_setup(client)
        _setup_edits(client, settings)
        steps = _steps("one")

        assert not [step for step in steps.values() if step.startswith("keep")]
        assert (client / "ship.md").read_text() == "before\n"
        assert not (client / "new.md").exists()
        assert not (client / CONFIG).exists()
        assert not settings.exists()
        assert load_clients() == {}
        assert not record_path("one").exists()


def test_repeated_remove_keeps_setup_content_the_owner_put_back(
    client: Path, settings: Path
) -> None:
    (client / "ship.md").write_text("before\n")
    _setup_edits(client, settings)
    remove_client_setup("one")
    by_hand = {client / "ship.md": "setup's\n", client / "new.md": "setup's\n"}
    by_hand[settings] = GRANT
    for path, content in by_hand.items():
        path.write_text(content)

    steps = _steps("one")

    assert all(step.startswith("keep") for step in steps.values())
    assert {path: path.read_text() for path in by_hand} == by_hand


def test_remove_rebases_a_diverged_entry_found_already_restored(client: Path) -> None:
    path = client / "a.md"
    path.write_text("zero")
    _edit("one", path, "first")
    path.write_text("owner's edit")
    _edit("one", path, "second")
    path.write_text("zero")
    assert _steps("one")["a.md"] == "already restored"

    _edit("one", path, "third")

    assert _steps("one")["a.md"] == "restore"
    assert path.read_text() == "zero"


def test_remove_closes_an_open_capture_on_a_file_it_restores(client: Path) -> None:
    path = client / "a.md"
    path.write_text("zero")
    _edit("one", path, "setup")
    record_before("one", [path])  # abandoned
    assert _steps("one")["a.md"] == "restore"
    assert _entries("one")[str(path)]["pending"] is None

    _edit("one", path, "setup")

    assert _steps("one")["a.md"] == "restore"
    assert path.read_text() == "zero"


def test_abandoned_capture_kept_by_a_remove_stays_kept(client: Path) -> None:
    """C1 holds across a removal: nobody knows who wrote the content."""
    path = client / "a.md"
    path.write_text("zero")
    record_before("one", [path])
    path.write_text("unknown author")
    before = _entries("one")
    assert _steps("one")["a.md"] == "keep setup did not finish recording it"
    assert _entries("one") == before

    _edit("one", path, "setup")

    assert _steps("one")["a.md"] == "keep edited since setup"
    assert path.read_text() == "setup"


def test_entry_kept_for_an_owner_edit_is_unchanged_by_a_remove(client: Path) -> None:
    path = client / "a.md"
    _edit("one", path, "setup")
    path.write_text("owner's edit")
    before = _entries("one")

    for _ in range(2):
        assert _steps("one")["a.md"] == "keep edited since setup"
        assert _entries("one") == before
    _edit("one", path, "setup")

    assert _steps("one")["a.md"] == "keep edited since setup"
    assert path.read_text() == "setup"


@pytest.mark.parametrize("setup_again", [True, False])
def test_entry_kept_as_shared_is_undone_once_no_longer_shared(
    client: Path, settings: Path, setup_again: bool
) -> None:
    _setup_edits(client, settings)
    registry = clients_file().read_bytes()
    init_client("two", client)
    before = _entries("one")
    steps = _steps("one")
    assert steps["new.md"] == "keep another client uses this repository"
    assert steps["settings.json"].startswith("keep another client uses this grant")
    assert _entries("one") == before

    clients_file().write_bytes(registry)
    if setup_again:
        _edit("one", client / "new.md", "setup's, revised\n")
    steps = _steps("one")

    assert steps["new.md"] == "delete"
    assert steps["settings.json"] == "delete"
    assert not (client / "new.md").exists()
    assert not settings.exists()


def test_files_restored_before_a_failed_remove_are_rebased(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal is kept after a failure too, with some files already undone."""
    done, stuck = client / "new.md", client / "ship.md"
    stuck.write_text("before\n")
    _edit("one", done, "setup's\n")
    _edit("one", stuck, "setup's\n")
    real = atomic_write_bytes

    def _denied(path: Path, data: bytes, *, mode: int | None = None) -> None:
        if path == stuck:
            raise PermissionError(13, "Permission denied", str(path))
        real(path, data, mode=mode)

    with monkeypatch.context() as patched:
        patched.setattr(setup_record, "atomic_write_bytes", _denied)
        with pytest.raises(CwError, match=r"ship\.md: Permission denied; run again"):
            remove_client_setup("one")
    assert not done.exists()

    _edit("one", done, "setup's\n")
    steps = _steps("one")

    assert steps["new.md"] == "delete"
    assert steps["ship.md"] == "restore"


def test_no_record_removes_only_the_registry_entry(client: Path) -> None:
    assert _steps("one") == {
        "one": "unregister no setup record: only the registry entry"
    }
    assert load_clients() == {}
    assert client.exists()


def _automation_record(name: str) -> Path:
    path = automation_record_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    return path


def test_unregistering_deletes_the_automation_record(client: Path) -> None:
    del client
    record = _automation_record("one")
    remove_client_setup("one", dry_run=True)
    assert record.exists()
    remove_client_setup("one")
    assert not record.exists()


def test_a_client_that_stays_keeps_its_automation_record(client: Path) -> None:
    _edit("one", client / "a.md", "setup")
    record = _automation_record("one")
    remove_client_setup("one")
    assert "one" in load_clients()
    assert record.exists()


def test_a_finished_row_still_refuses_a_removal(client: Path) -> None:
    del client
    row = _make_ticket_task(
        ticket_id="T-9", client="one", status=QueueItemStatus.COMPLETED
    )
    save_dev_queue(DevQueueStore(tasks=[row]))
    with pytest.raises(CwError, match="still has dev-queue rows: T-9"):
        remove_client_setup("one")


def test_shared_repo_and_shared_grant_are_kept(
    client: Path, settings: Path, make_git_repo: Callable[..., Path]
) -> None:
    mine = client / "a.md"
    _edit("one", mine, "setup")
    _edit("one", settings, '{"permissions": {"allow": ["Bash(cw:*)"]}}')
    init_client("elsewhere", make_git_repo("elsewhere"))

    grant = _steps("one", dry_run=True)
    assert grant["a.md"] == "delete"
    assert grant["settings.json"] == (
        "keep another client uses this grant; to undo by hand, remove Bash(cw:*)"
    )

    wt = client.parent / "wt"
    git_in(client, "worktree", "add", "-b", "x", str(wt))
    init_client("two", wt)
    assert _steps("one")["a.md"] == "keep another client uses this repository"
    assert mine.exists()
    assert settings.exists()


def test_shared_repo_is_seen_when_the_client_is_already_gone(client: Path) -> None:
    path = client / "a.md"
    _edit("one", path, "setup")
    clients_file().write_text(f"clients:\n  two:\n    workspace_path: {client}\n")
    assert _steps("one")["a.md"] == "keep another client uses this repository"


@pytest.mark.parametrize("registered", [True, False])
def test_machine_files_do_not_make_the_repo_shared(
    client: Path, settings: Path, registered: bool
) -> None:
    """Another client may be the repository that holds clients.yaml (dotfiles)."""
    del settings
    dotfiles = clients_file().parent
    git_in(dotfiles, "init", "-b", "main")
    path = client / "a.md"
    if registered:
        _edit("one", path, "setup")
        init_client("dotfiles", dotfiles)
    else:
        clients_file().write_text("clients: {}\n")
        setup = MergeDefaultSetup("one", client, "main")
        init_client(
            "one",
            client,
            before_write=setup.before_write,
            after_write=setup.after_write,
        )
        _edit("one", path, "setup")
        clients_file().write_text(
            f"clients:\n  dotfiles:\n    workspace_path: {dotfiles}\n"
        )
    assert _steps("one")["a.md"] == "delete"
    assert set(load_clients()) == {"dotfiles"} | ({"one"} if registered else set())


def test_edited_grant_names_the_entry_to_remove(client: Path, settings: Path) -> None:
    del client
    _edit("one", settings, "{}")
    settings.write_text('{"theirs": 1}')
    assert _steps("one")["settings.json"] == (
        "keep edited since setup; to undo by hand, remove Bash(cw:*)"
    )


def test_capture_rejects_outside_repo_symlinks_and_clients_yaml(
    client: Path, tmp_path: Path
) -> None:
    (client / "real.md").write_text("x")
    (client / "link.md").symlink_to("real.md")
    (client / "sub").mkdir()
    (client / "linked").symlink_to("sub")
    cases = {
        tmp_path / "outside.md": "not a file inside",
        client / ".." / "outside.md": "not a file inside",
        client / "sub": "not a file inside",
        client / "link.md": "symlink",
        client / "linked" / "new.md": "symlink",
        clients_file(): "cw init records it itself",
    }
    for path, message in cases.items():
        with pytest.raises(CwError, match=message):
            record_before("one", [path])
    with pytest.raises(CwError, match="'nobody' not found"):
        record_before("nobody", [client / "a.md"])
    assert not record_path("one").exists()


def test_capture_accepts_the_main_checkout_of_a_worktree_client(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = client.parent / "wt"
    git_in(client, "worktree", "add", "-b", "x", str(wt))
    init_client("two", wt)
    monkeypatch.chdir(client)
    assert record_before("two", [Path("a.md"), wt / "b.md"]) == [
        client.resolve() / "a.md",
        wt.resolve() / "b.md",
    ]


def test_unchanged_record_pair_keeps_sealed_entry_and_remove_restores(
    client: Path,
) -> None:
    path = client / "a.md"
    path.write_text("zero")
    _edit("one", path, "setup")
    record_before("one", [path])
    assert record_after("one", [path]) == [(path, "unchanged")]
    assert _steps("one")["a.md"] == "restore"
    assert path.read_text() == "zero"


def test_no_write_capture_drops_only_the_entry_it_created(client: Path) -> None:
    sealed, untouched = client / "a.md", client / "b.md"
    _edit("one", sealed, "setup")
    for path in (sealed, untouched):
        assert record_install("one", path, lambda _seal: False) is False
    assert list(_entries("one")) == [str(sealed)]


def test_remove_aborts_when_clients_change_before_lock(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = client / "a.md"
    _edit("one", path, "setup")
    real = setup_record._uses_shared_repo

    def _race(name: str, clients: object) -> bool:
        shared = real(name, load_clients())
        del clients
        init_client("two", client)
        return shared

    monkeypatch.setattr(setup_record, "_uses_shared_repo", _race)

    with pytest.raises(CwError, match=r"clients\.yaml changed while this ran"):
        remove_client_setup("one")

    assert path.read_text() == "setup"
    assert set(load_clients()) == {"one", "two"}
    assert record_path("one").exists()


def test_remove_reports_a_write_failure_and_can_run_again(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = client / "a.md"
    path.write_text("zero")
    _edit("one", path, "setup")

    def _full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device", str(path))

    with monkeypatch.context() as patched:
        patched.setattr(setup_record, "atomic_write_bytes", _full)
        with pytest.raises(CwError, match="No space left on device; run again"):
            remove_client_setup("one")
    assert record_path("one").exists()
    assert _steps("one")["a.md"] == "restore"


def test_unreadable_record_is_reported(client: Path) -> None:
    del client
    record_path("one").parent.mkdir(parents=True)
    record_path("one").write_text("{")
    with pytest.raises(CwError, match="not a readable setup record"):
        remove_client_setup("one")


def test_journal_updates_hold_clients_lock(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[bool] = []
    real = setup_record._save

    def _save(name: str, record: setup_record.SetupRecord) -> None:
        held.append(CLIENTS_LOCK_NAME in [lock.name for lock in held_locks()])
        real(name, record)

    monkeypatch.setattr(setup_record, "_save", _save)
    _edit("one", client / "a.md", "x")
    in_install: list[tuple[object, ...]] = []

    def _install(seal: Callable[[bytes], None]) -> bool:
        in_install.append(held_locks())
        seal(b"x")
        return True

    record_install("one", client / "b.md", _install)
    record_install("one", client / "c.md", lambda _seal: False)

    assert held == [True] * 6
    assert in_install == [()]


def test_remove_runs_no_subprocess_under_sessions_lock(
    client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edit("one", client / "a.md", "x")
    real: Callable[..., object] = subprocess.run
    held: list[tuple[object, ...]] = []

    def _run(*args: object, **kwargs: object) -> object:
        held.append(held_locks())
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _run)
    remove_client_setup("one")
    assert held
    assert set(held) == {()}


# --- MergeDefaultSetup --------------------------------------------------------------


def test_after_write_failure_warns_and_leaves_the_client(
    client: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del client
    setup = MergeDefaultSetup("two", make_git_repo("two"), "main")

    def _broken(*_args: object) -> None:
        raise OSError

    monkeypatch.setattr(setup_record, "_seal", _broken)
    init_client(
        "two",
        setup.workspace,
        before_write=setup.before_write,
        after_write=setup.after_write,
    )

    assert "setup record for 'two' is incomplete" in capsys.readouterr().err
    assert "two" in load_clients()
    # The registry entry was never sealed, so only its key goes.
    assert _steps("two")["two"].startswith("unregister")
    assert set(load_clients()) == {"one"}


def test_undo_keeps_a_config_someone_else_rewrote(
    client: Path, make_git_repo: Callable[..., Path]
) -> None:
    del client
    repo = make_git_repo("two")
    setup = MergeDefaultSetup("two", repo, "main")
    with clients_lock():
        undo = setup.before_write()
        (repo / CONFIG).write_text("pr:\n  auto_merge: true\n")
        undo()
    assert (repo / CONFIG).exists()
    assert not record_path("two").exists()


def test_remove_restores_symlinked_user_settings_through_the_link(
    client: Path, settings: Path, tmp_path: Path
) -> None:
    del client
    target = tmp_path / "dotfiles.json"
    target.write_text("{}\n")
    settings.symlink_to(target)
    _edit("one", settings, '{"permissions": {"allow": ["Bash(cw:*)"]}}\n')

    steps = _steps("one")

    assert steps["settings.json"] == "restore"
    assert settings.is_symlink()
    assert settings.resolve() == target
    assert target.read_text() == "{}\n"
