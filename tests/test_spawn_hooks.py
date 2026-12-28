"""Tests for ``cw.spawn_hooks`` removal helpers (#3967).

The hook template itself is covered by ``tests/test_spawn.py`` and
``tests/test_spawn_stop_hook_guard.py``. These tests cover the inverse: strip
only cw's own entries from ``settings.local.json``, and remove
``cw-context.json`` and its lock, while the context file still names the
session whose files are being removed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cw.config import load_state
from cw.exceptions import HookContextConflictError
from cw.models import (
    HOOK_CONTEXT_RELATIVE_PATH,
    ClientConfig,
    SessionPurpose,
    SessionStatus,
)
from cw.native_daemon import FakeNativeDaemonClient, daemon_worker_tmpdir_env
from cw.session_retention import prune_sessions
from cw.spawn import spawn_create_impl
from cw.spawn_hooks import (
    _AGENT_TOOL_MATCHER,
    KeptHookFiles,
    _build_hook_settings,
    check_worker_settings,
    clear_stale_main_checkout_hooks,
    remove_cw_hook_files,
    remove_main_checkout_hook_files,
)
from tests._shared.session_seeding import _make_daemon_session, _seed_sessions
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _stop_payload,
    _write_hook_context_file,
)

_OWNER = "orch0001"
_OTHER = "orch0002"
_LOGGER = "cw.spawn_hooks"

# The PreToolUse entries a release before #4596 wrote, copied from a real
# worker's settings file. A literal, so it cannot follow the current template.
_OLD_PRE_TOOL_USE: list[dict[str, object]] = [
    {
        "matcher": "Bash",
        "hooks": [
            {"type": "command", "command": "cw guard-cwd"},
            {"type": "command", "command": "cw guard-busy-wait"},
            {"type": "command", "command": "cw background-tool-guard-pre"},
            {"type": "command", "command": "cw guard-hook-install"},
            {"type": "command", "command": "cw guard-git-stash"},
            {"type": "command", "command": "cw guard-host-kill"},
        ],
    },
    {
        "matcher": "^(Agent|Task)$",
        "hooks": [{"type": "command", "command": "cw agent-spawn-pre"}],
    },
    {
        "matcher": "Monitor",
        "hooks": [{"type": "command", "command": "cw background-tool-guard-pre"}],
    },
]


def _paths(worktree: Path) -> tuple[Path, Path, Path]:
    """The context, lock and settings paths for *worktree*."""
    context = worktree / HOOK_CONTEXT_RELATIVE_PATH
    return (
        context,
        context.with_name("cw-context.json.lock"),
        context.with_name("settings.local.json"),
    )


def _write_files(worktree: Path, *, session_id: str = _OWNER) -> None:
    """Write both cw files through the production writer, plus the lock file."""
    worktree.mkdir(parents=True, exist_ok=True)
    _write_hook_context_file(worktree, workspace_path=worktree, session_id=session_id)
    _paths(worktree)[1].write_text("", encoding="utf-8")


def _settings(worktree: Path) -> dict[str, object]:
    raw = json.loads(_paths(worktree)[2].read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _write_settings(worktree: Path, settings: dict[str, object]) -> None:
    _paths(worktree)[2].write_text(json.dumps(settings, indent=2), encoding="utf-8")


def _remove(worktree: Path, *, session_id: str = _OWNER) -> None:
    remove_cw_hook_files(worktree, session_id=session_id)


# ---------------------------------------------------------------------------
# remove_cw_hook_files
# ---------------------------------------------------------------------------


def test_matching_owner_removes_context_lock_and_cw_only_settings(
    tmp_path: Path,
) -> None:
    _write_files(tmp_path)

    _remove(tmp_path)

    assert [p.exists() for p in _paths(tmp_path)] == [False, False, False]


def test_non_matching_owner_changes_nothing(tmp_path: Path) -> None:
    _write_files(tmp_path, session_id=_OTHER)
    before = [p.read_bytes() for p in _paths(tmp_path)]

    _remove(tmp_path)

    assert [p.read_bytes() for p in _paths(tmp_path)] == before


def test_missing_context_changes_nothing(tmp_path: Path) -> None:
    _write_files(tmp_path)
    context, _lock, settings = _paths(tmp_path)
    context.unlink()
    before = settings.read_bytes()

    _remove(tmp_path)

    assert settings.read_bytes() == before


def test_owner_change_before_settings_write_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new spawn took the checkout between the check and the settings write."""
    _write_files(tmp_path)
    before = [p.read_bytes() for p in _paths(tmp_path)]
    owners = iter([_OWNER, _OTHER])

    def _owner_changes(_cwd: str) -> dict[str, object]:
        return {"session_id": next(owners, _OTHER)}

    monkeypatch.setattr("cw.spawn_hooks._read_cw_context", _owner_changes)

    _remove(tmp_path)

    assert [p.read_bytes() for p in _paths(tmp_path)] == before


def test_owner_change_before_context_unlink_keeps_context_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_files(tmp_path)
    context, lock, settings = _paths(tmp_path)
    owners = iter([_OWNER, _OWNER])

    def _owner_changes(_cwd: str) -> dict[str, object]:
        return {"session_id": next(owners, _OTHER)}

    monkeypatch.setattr("cw.spawn_hooks._read_cw_context", _owner_changes)

    _remove(tmp_path)

    assert not settings.exists()
    assert context.exists()
    assert lock.exists()


def test_non_cw_entries_survive(tmp_path: Path) -> None:
    _write_files(tmp_path)
    settings = _settings(tmp_path)
    settings["sentinel"] = {"operator": "key"}
    env = settings["env"]
    assert isinstance(env, dict)
    env["OPERATOR_VAR"] = "kept"
    hooks = settings["hooks"]
    assert isinstance(hooks, dict)
    pre_tool_use = hooks["PreToolUse"]
    assert isinstance(pre_tool_use, list)
    agent_entry = pre_tool_use[0]
    assert agent_entry["matcher"] == _AGENT_TOOL_MATCHER
    agent_entry["hooks"].append({"type": "command", "command": "echo operator"})
    _write_settings(tmp_path, settings)

    _remove(tmp_path)

    assert _settings(tmp_path) == {
        "sentinel": {"operator": "key"},
        "env": {"OPERATOR_VAR": "kept"},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": _AGENT_TOOL_MATCHER,
                    "hooks": [{"type": "command", "command": "echo operator"}],
                }
            ]
        },
    }
    assert not _paths(tmp_path)[0].exists()


def _install_old_pre_tool_use(worktree: Path) -> dict[str, object]:
    """Give *worktree* a pre-#4596 settings file; return the parsed settings."""
    settings = _settings(worktree)
    hooks = settings["hooks"]
    assert isinstance(hooks, dict)
    hooks["PreToolUse"] = json.loads(json.dumps(_OLD_PRE_TOOL_USE))
    _write_settings(worktree, settings)
    return settings


def test_retired_guard_hooks_are_removed(tmp_path: Path) -> None:
    """#4596: hooks an older cw wrote are cw's own, so removal strips them."""
    _write_files(tmp_path)
    _install_old_pre_tool_use(tmp_path)

    _remove(tmp_path)

    assert [p.exists() for p in _paths(tmp_path)] == [False, False, False]


def test_operator_command_beside_retired_guard_hooks_survives(tmp_path: Path) -> None:
    _write_files(tmp_path)
    settings = _install_old_pre_tool_use(tmp_path)
    hooks = settings["hooks"]
    assert isinstance(hooks, dict)
    operator = {"type": "command", "command": "echo operator"}
    hooks["PreToolUse"][0]["hooks"].append(operator)
    _write_settings(tmp_path, settings)

    _remove(tmp_path)

    assert _settings(tmp_path) == {
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [operator]}]}
    }


# ---------------------------------------------------------------------------
# check_worker_settings on a worktree an older cw provisioned (#4596)
# ---------------------------------------------------------------------------

_PROFILE_KEYS: dict[str, object] = {
    "disableBundledSkills": True,
    "syncClaudeAiSkills": False,
    "syncClaudeAiPlugins": False,
    "skillOverrides": {"some-skill": "off"},
    "enabledPlugins": {"some-plugin@builtin": False},
}


def _check(worktree: Path) -> None:
    """Run the replace check as a respawn without a worker profile does."""
    context, _lock, settings_path = _paths(worktree)
    generated: dict[str, object] = {
        **_build_hook_settings(context.resolve()),
        "env": daemon_worker_tmpdir_env(worktree.resolve()),
    }
    check_worker_settings(worktree, context, settings_path, generated)


def test_old_guard_settings_are_replaceable(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _install_old_pre_tool_use(tmp_path)

    _check(tmp_path)


def test_old_guard_settings_with_a_worker_profile_are_replaceable(
    tmp_path: Path,
) -> None:
    """The profile opt-out compares whole files, so it needs the strip too."""
    _write_files(tmp_path)
    _write_settings(tmp_path, {**_install_old_pre_tool_use(tmp_path), **_PROFILE_KEYS})

    _check(tmp_path)


@pytest.mark.parametrize("extra", [{}, _PROFILE_KEYS])
def test_old_guard_settings_with_an_operator_hook_are_refused(
    tmp_path: Path, extra: dict[str, object]
) -> None:
    _write_files(tmp_path)
    settings = {**_install_old_pre_tool_use(tmp_path), **extra}
    hooks = settings["hooks"]
    assert isinstance(hooks, dict)
    hooks["PreToolUse"][0]["hooks"].append(
        {"type": "command", "command": "echo operator"}
    )
    _write_settings(tmp_path, settings)

    with pytest.raises(HookContextConflictError):
        _check(tmp_path)


def test_worker_profile_keys_without_hooks_are_refused(tmp_path: Path) -> None:
    """Not a complete cw file, so it is a conflict and not a ``KeyError``."""
    _write_files(tmp_path)
    _write_settings(tmp_path, dict(_PROFILE_KEYS))

    with pytest.raises(HookContextConflictError):
        _check(tmp_path)


def test_operator_tmpdir_override_survives(tmp_path: Path) -> None:
    _write_files(tmp_path)
    settings = _settings(tmp_path)
    env = settings["env"]
    assert isinstance(env, dict)
    env["TMPDIR"] = "/operator/tmp"
    _write_settings(tmp_path, settings)

    _remove(tmp_path)

    assert _settings(tmp_path) == {"env": {"TMPDIR": "/operator/tmp"}}


def test_empty_hook_events_and_non_dict_entries_are_tolerated(tmp_path: Path) -> None:
    """Operator shapes the template never writes pass through untouched."""
    _write_files(tmp_path)
    settings = _settings(tmp_path)
    hooks = settings["hooks"]
    assert isinstance(hooks, dict)
    hooks["PostToolUse"] = [{"matcher": "", "hooks": []}, "not-a-dict"]
    hooks["Custom"] = "not-a-list"
    _write_settings(tmp_path, settings)

    _remove(tmp_path)

    assert _settings(tmp_path) == {
        "hooks": {
            "PostToolUse": [{"matcher": "", "hooks": []}, "not-a-dict"],
            "Custom": "not-a-list",
        }
    }


def test_malformed_settings_left_as_is_context_still_removed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_files(tmp_path)
    context, lock, settings = _paths(tmp_path)
    settings.write_text("{not json", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _remove(tmp_path)

    assert settings.read_text(encoding="utf-8") == "{not json"
    assert not context.exists()
    assert not lock.exists()
    assert any("settings.local.json" in r.getMessage() for r in caplog.records)


def test_non_object_settings_left_as_is(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _paths(tmp_path)[2].write_text("[1, 2]", encoding="utf-8")

    _remove(tmp_path)

    assert _paths(tmp_path)[2].read_text(encoding="utf-8") == "[1, 2]"
    assert not _paths(tmp_path)[0].exists()


def test_missing_settings_still_removes_context(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _paths(tmp_path)[2].unlink()

    _remove(tmp_path)

    assert not _paths(tmp_path)[0].exists()


def test_oserror_on_settings_write_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_files(tmp_path)
    settings = _settings(tmp_path)
    settings["sentinel"] = 1
    _write_settings(tmp_path, settings)

    def _boom(_path: Path, _text: str) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr("cw.spawn_hooks.atomic_write_text", _boom)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _remove(tmp_path)

    assert any("disk full" in r.getMessage() for r in caplog.records)
    assert not _paths(tmp_path)[0].exists()


def test_oserror_on_unlink_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_files(tmp_path)
    real_unlink = Path.unlink

    def _unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "cw-context.json":
            msg = "read-only filesystem"
            raise OSError(msg)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _unlink)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _remove(tmp_path)

    assert any("read-only filesystem" in r.getMessage() for r in caplog.records)
    assert _paths(tmp_path)[0].exists()
    assert not _paths(tmp_path)[1].exists()


# ---------------------------------------------------------------------------
# remove_main_checkout_hook_files
# ---------------------------------------------------------------------------


def test_main_checkout_session_loses_its_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _write_files(ws)
    session = _make_daemon_session(
        id=_OWNER, workspace_path=ws, worktree_path=ws, status=SessionStatus.COMPLETED
    )

    remove_main_checkout_hook_files(session)

    assert not _paths(ws)[0].exists()


def test_session_without_worktree_path_is_homed_on_the_workspace(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_files(ws)
    session = _make_daemon_session(
        id=_OWNER, workspace_path=ws, worktree_path=None, status=SessionStatus.COMPLETED
    )

    remove_main_checkout_hook_files(session)

    assert not _paths(ws)[0].exists()


def test_separate_worktree_is_left_untouched(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    wt = tmp_path / "wt"
    ws.mkdir()
    _write_files(wt)
    before = [p.read_bytes() for p in _paths(wt)]
    session = _make_daemon_session(
        id=_OWNER, workspace_path=ws, worktree_path=wt, status=SessionStatus.COMPLETED
    )

    remove_main_checkout_hook_files(session)

    assert [p.read_bytes() for p in _paths(wt)] == before


# ---------------------------------------------------------------------------
# clear_stale_main_checkout_hooks
# ---------------------------------------------------------------------------


def test_clear_without_context_returns_none(tmp_path: Path) -> None:
    assert clear_stale_main_checkout_hooks(tmp_path) is None


def test_clear_context_without_owner_returns_none(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _paths(tmp_path)[0].write_text(json.dumps({"session_id": ""}), encoding="utf-8")

    assert clear_stale_main_checkout_hooks(tmp_path) is None
    assert _paths(tmp_path)[0].exists()


def test_clear_keeps_files_of_a_live_owner(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _seed_sessions(_make_daemon_session(id=_OWNER, status=SessionStatus.ACTIVE))
    before = [p.read_bytes() for p in _paths(tmp_path)]

    assert clear_stale_main_checkout_hooks(tmp_path) == KeptHookFiles(_OWNER, live=True)
    assert [p.read_bytes() for p in _paths(tmp_path)] == before


def test_clear_removes_files_of_a_terminal_owner_in_hot_state(tmp_path: Path) -> None:
    _write_files(tmp_path)
    _seed_sessions(_make_daemon_session(id=_OWNER, status=SessionStatus.COMPLETED))

    assert clear_stale_main_checkout_hooks(tmp_path) is None
    assert [p.exists() for p in _paths(tmp_path)] == [False, False, False]


def test_clear_removes_files_of_a_terminal_owner_archived_by_prune(
    tmp_path: Path,
) -> None:
    _write_files(tmp_path)
    _seed_sessions(
        _make_daemon_session(
            id=_OWNER,
            name="client-a/cw-orchestrator",
            status=SessionStatus.COMPLETED,
            completed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    result = prune_sessions(before=datetime(2026, 6, 1, tzinfo=UTC))
    assert result.archived_count == 1
    assert load_state().sessions == []

    assert clear_stale_main_checkout_hooks(tmp_path) is None
    assert not _paths(tmp_path)[0].exists()


def test_clear_keeps_files_of_an_unknown_owner(tmp_path: Path) -> None:
    _write_files(tmp_path)

    assert clear_stale_main_checkout_hooks(tmp_path) == KeptHookFiles(
        _OWNER, live=False
    )
    assert _paths(tmp_path)[0].exists()


def test_clear_keeps_files_when_a_prefix_match_names_another_session(
    tmp_path: Path,
) -> None:
    """``find_session_by_id`` prefix-matches; only an exact id proves the owner."""
    _write_files(tmp_path, session_id="orch")
    _seed_sessions(_make_daemon_session(id=_OWNER, status=SessionStatus.COMPLETED))

    assert clear_stale_main_checkout_hooks(tmp_path) == KeptHookFiles(
        "orch", live=False
    )
    assert _paths(tmp_path)[0].exists()


def test_clear_keeps_files_when_the_archive_is_unreadable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from cw.config import state_dir

    _write_files(tmp_path)
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "sessions.2026-01-01.json").write_text("{torn", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        kept = clear_stale_main_checkout_hooks(tmp_path)

    assert kept == KeptHookFiles(_OWNER, live=False)
    assert _paths(tmp_path)[0].exists()
    assert any(_OWNER in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Stop-hook integration
# ---------------------------------------------------------------------------


def _spawn_binding(
    client: ClientConfig, worktree: Path, daemon: FakeNativeDaemonClient
) -> str:
    """A ``cw orchestrate start``-style spawn: files are still written for it."""
    return spawn_create_impl(
        client=client,
        worktree=worktree,
        prompt="orchestrate",
        label="orchestrate",
        native_daemon=daemon,
        purpose=SessionPurpose.ORCHESTRATE,
    )


def _stop_payload_for(session_id: str, worktree: Path) -> dict[str, object]:
    """A Stop payload whose claude session id carries the session's short id."""
    session = load_state().find_by_name_or_id(session_id)
    assert session is not None
    assert session.surface_ref is not None
    return _stop_payload(
        worktree, session_id=f"{session.surface_ref}-0000-0000-0000-000000000000"
    )


def test_stop_completion_removes_main_checkout_files(
    sample_client_config: ClientConfig,
    mock_native_daemon: FakeNativeDaemonClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.get_native_daemon_client", lambda: mock_native_daemon
    )
    ws = sample_client_config.workspace_path
    sid = _spawn_binding(sample_client_config, ws, mock_native_daemon)
    assert _paths(ws)[0].exists()
    assert _paths(ws)[2].exists()

    result = _invoke_hook_command("signal-stop", _stop_payload_for(sid, ws))

    assert result.exit_code == 0, result.output
    session = load_state().find_by_name_or_id(sid)
    assert session is not None
    assert session.status is SessionStatus.COMPLETED
    assert mock_native_daemon.stop_calls == [session.surface_ref]
    assert [p.exists() for p in _paths(ws)] == [False, False, False]


def test_stop_completion_in_a_separate_worktree_keeps_its_files(
    sample_client_config: ClientConfig,
    mock_native_daemon: FakeNativeDaemonClient,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.get_native_daemon_client", lambda: mock_native_daemon
    )
    wt = make_git_repo("separate-worktree")
    ws = sample_client_config.workspace_path
    sid = _spawn_binding(sample_client_config, wt, mock_native_daemon)

    result = _invoke_hook_command("signal-stop", _stop_payload_for(sid, wt))

    assert result.exit_code == 0, result.output
    session = load_state().find_by_name_or_id(sid)
    assert session is not None
    assert session.status is SessionStatus.COMPLETED
    assert _paths(wt)[0].exists()
    assert not _paths(ws)[0].exists()
