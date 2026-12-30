"""Tests for cw.worker_skill_settings: the claude-native skill and plugin narrowing
(RFC 0022 P4, #4107).

The operator files and the plugin registry live under ``Path.home()/.claude``,
which the autouse isolation points at a per-test HOME. A linked worktree is a
real ``git worktree add`` so ``.git`` is a file, as in production.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw.models import LaneConfig
from cw.models.enums.session import SessionPurpose
from cw.models.worker_profile import WorkerProfile
from cw.worker_skill_settings import (
    BUILTIN_PLUGIN_ID,
    NAME_INVOKED_SKILLS,
    PROMPT_INVOKED_SKILLS,
    SkillOverride,
    SourceReadFailure,
    read_operator_sources,
    worker_skill_settings,
)
from tests._doctor_helpers import make_client
from tests._shared.bindings_builders import bindings_linear_mcp
from tests._shared.claude_home_files import write_command, write_skill
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models.client import ClientConfig

_PLUGIN = "linear@official"
_LOGGER = "cw.worker_skill_settings"


def _home_claude() -> Path:
    return Path.home() / ".claude"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_registry(entries: dict[str, list[dict[str, str]]]) -> None:
    _write_json(
        _home_claude() / "plugins" / "installed_plugins.json",
        {"version": 2, "plugins": entries},
    )


@pytest.fixture
def linked(make_git_repo: Callable[..., Path], tmp_path: Path) -> tuple[Path, Path]:
    """A primary checkout and one linked worktree of it."""
    main = make_git_repo("main")
    worktree = tmp_path / "wt"
    git_in(main, "worktree", "add", "-b", "wt-branch", str(worktree))
    return main, worktree


def _client(
    main: Path, *, extra_plugins: tuple[str, ...] = (), plugin_id: str | None = None
) -> ClientConfig:
    profile = WorkerProfile(extra_plugins=list(extra_plugins))
    bindings = (
        bindings_linear_mcp(plugin_id=plugin_id, harnesses=("claude-native",))
        if plugin_id is not None
        else None
    )
    return make_client(workspace_path=main, profile=profile, bindings=bindings)


def _narrow(client: ClientConfig, worktree: Path) -> dict[str, object]:
    return worker_skill_settings(
        client, None, worktree, purpose=SessionPurpose.IMPL, orchestrator=False
    )


def _write_command_file(root: Path, key: str, body: str) -> None:
    """Write ``commands/<key>.md`` with ``dir:stem`` *key* meaning a nested file."""
    relative = Path(*key.split(":")).with_suffix(".md")
    path = root / "commands" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _overrides(result: dict[str, object]) -> dict[str, object]:
    value = result["skillOverrides"]
    assert isinstance(value, dict)
    return value


# --- gates -----------------------------------------------------------------


def test_no_profile_returns_empty(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    client = make_client(workspace_path=main)

    assert _narrow(client, worktree) == {}


def test_lane_block_opts_the_lane_in(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """A lane's own profile narrows that lane only; the seam forwards ``lane``."""
    main, worktree = linked
    client = make_client(
        LaneConfig(name="fast", worker_profile=WorkerProfile()), workspace_path=main
    )
    caplog.set_level(logging.INFO, logger=_LOGGER)

    opted_in = worker_skill_settings(
        client, "fast", worktree, purpose=SessionPurpose.IMPL, orchestrator=False
    )
    lane_less = worker_skill_settings(
        client, None, worktree, purpose=SessionPurpose.IMPL, orchestrator=False
    )

    assert opted_in["disableBundledSkills"] is True
    assert lane_less == {}
    messages = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert any("lane=fast" in message for message in messages)


def test_orchestrator_flag_returns_empty(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    result = worker_skill_settings(
        _client(main), None, worktree, purpose=SessionPurpose.IMPL, orchestrator=True
    )

    assert result == {}


def test_orchestrate_purpose_returns_empty(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    result = worker_skill_settings(
        _client(main),
        None,
        worktree,
        purpose=SessionPurpose.ORCHESTRATE,
        orchestrator=False,
    )

    assert result == {}


def test_main_checkout_returns_empty(linked: tuple[Path, Path]) -> None:
    main, _worktree = linked

    assert _narrow(_client(main), main) == {}


def test_linked_workspace_path_returns_empty(linked: tuple[Path, Path]) -> None:
    """A client whose workspace_path is itself a linked worktree is a primary here."""
    _main, worktree = linked
    client = make_client(workspace_path=worktree, profile=WorkerProfile())

    assert _narrow(client, worktree) == {}


# --- skills ----------------------------------------------------------------


def test_profile_sets_bundled_and_sync_keys(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    result = _narrow(_client(main), worktree)

    assert result["disableBundledSkills"] is True
    assert result["syncClaudeAiSkills"] is False
    assert result["syncClaudeAiPlugins"] is False


def test_user_skills_and_commands_are_off(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    write_skill(_home_claude(), "my-helper", "helper")
    write_command(_home_claude(), "tidy", "tidy")

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["my-helper"] == SkillOverride.OFF
    assert overrides["tidy"] == SkillOverride.OFF


def test_nested_command_is_keyed_dir_colon_stem(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    _write_command_file(_home_claude(), "nest:solo", "user only")
    _write_command_file(_home_claude(), "nest:deep", "user copy")
    _write_command_file(worktree / ".claude", "nest:deep", "repo copy")

    overrides = _overrides(_narrow(_client(main), worktree))

    # User-level nested command: keyed ``dir:stem`` and turned off.
    assert overrides["nest:solo"] == SkillOverride.OFF
    # Same nested path in the repo: repo-owned, never overridden.
    assert "nest:deep" not in overrides


def test_prompt_invoked_names_are_user_invocable_only(
    linked: tuple[Path, Path],
) -> None:
    main, worktree = linked
    for name in sorted(PROMPT_INVOKED_SKILLS):
        write_skill(_home_claude(), name, name)

    overrides = _overrides(_narrow(_client(main), worktree))

    for name in PROMPT_INVOKED_SKILLS:
        assert overrides[name] == SkillOverride.USER_INVOCABLE_ONLY


def test_name_invoked_names_are_name_only(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    for name in sorted(NAME_INVOKED_SKILLS):
        write_skill(_home_claude(), name, name)

    overrides = _overrides(_narrow(_client(main), worktree))

    for name in NAME_INVOKED_SKILLS:
        assert overrides[name] == SkillOverride.NAME_ONLY


def test_repo_skill_collision_is_not_overridden(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    write_skill(_home_claude(), "shared", "user copy")
    write_skill(worktree / ".claude", "shared", "repo copy")

    overrides = _overrides(_narrow(_client(main), worktree))

    assert "shared" not in overrides


def test_repo_command_collision_is_not_overridden(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    write_command(_home_claude(), "tidy", "user")
    write_command(worktree / ".claude", "tidy", "repo")

    overrides = _overrides(_narrow(_client(main), worktree))

    assert "tidy" not in overrides


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        ("on", SkillOverride.OFF),
        ("name-only", SkillOverride.OFF),
        ("user-invocable-only", SkillOverride.OFF),
        ("off", SkillOverride.OFF),
    ],
)
def test_operator_stricter_value_is_kept(
    linked: tuple[Path, Path], operator: str, expected: SkillOverride
) -> None:
    """A user-level name's floor is OFF; a stricter-or-equal operator value survives."""
    main, worktree = linked
    write_skill(_home_claude(), "my-helper", "helper")
    _write_json(
        _home_claude() / "settings.json", {"skillOverrides": {"my-helper": operator}}
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["my-helper"] == expected


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        ("on", SkillOverride.NAME_ONLY),
        ("name-only", SkillOverride.NAME_ONLY),
        ("user-invocable-only", SkillOverride.USER_INVOCABLE_ONLY),
        ("off", SkillOverride.OFF),
    ],
)
def test_operator_value_is_raised_to_floor_never_lowered(
    linked: tuple[Path, Path], operator: str, expected: SkillOverride
) -> None:
    """A looser operator value rises to the floor; a stricter one is kept."""
    main, worktree = linked
    write_skill(_home_claude(), "prep-pr", "prep")
    _write_json(
        _home_claude() / "settings.json", {"skillOverrides": {"prep-pr": operator}}
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["prep-pr"] == expected


def test_operator_override_for_unenumerated_name_is_carried(
    linked: tuple[Path, Path],
) -> None:
    main, worktree = linked
    _write_json(
        _home_claude() / "settings.json",
        {"skillOverrides": {"not-on-disk": "name-only"}},
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["not-on-disk"] == SkillOverride.NAME_ONLY


@pytest.mark.parametrize("value", ["user-invocable-only", "off"])
def test_project_settings_override_is_honoured(
    linked: tuple[Path, Path], value: str
) -> None:
    """``prep-pr`` floors at name-only, so only the project file can raise it."""
    main, worktree = linked
    write_skill(_home_claude(), "prep-pr", "prep")
    _write_json(
        worktree / ".claude" / "settings.json", {"skillOverrides": {"prep-pr": value}}
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["prep-pr"] == SkillOverride(value)


def test_user_local_settings_override_is_honoured(linked: tuple[Path, Path]) -> None:
    """``~/.claude/settings.local.json`` is the third file the loader reads."""
    main, worktree = linked
    write_skill(_home_claude(), "prep-pr", "prep")
    _write_json(
        _home_claude() / "settings.local.json",
        {"skillOverrides": {"prep-pr": "user-invocable-only"}},
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["prep-pr"] == SkillOverride.USER_INVOCABLE_ONLY


def test_stricter_value_wins_across_settings_files(linked: tuple[Path, Path]) -> None:
    """A looser project value never lowers a stricter user-level one."""
    main, worktree = linked
    write_skill(_home_claude(), "prep-pr", "prep")
    _write_json(
        _home_claude() / "settings.json", {"skillOverrides": {"prep-pr": "off"}}
    )
    _write_json(
        worktree / ".claude" / "settings.json",
        {"skillOverrides": {"prep-pr": "name-only"}},
    )

    overrides = _overrides(_narrow(_client(main), worktree))

    assert overrides["prep-pr"] == SkillOverride.OFF


# --- plugins ---------------------------------------------------------------


def test_unlisted_plugins_from_registry_and_settings_are_false(
    linked: tuple[Path, Path],
) -> None:
    main, worktree = linked
    _write_registry({"stranger@market": [{"installPath": "/nonexistent"}]})
    _write_json(_home_claude() / "settings.json", {"enabledPlugins": {"other@m": True}})

    enabled = _narrow(_client(main), worktree)["enabledPlugins"]

    assert enabled == {
        "other@m": False,
        "stranger@market": False,
        BUILTIN_PLUGIN_ID: False,
    }


def test_list_shaped_enabled_plugins_are_known_ids(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    _write_json(_home_claude() / "settings.json", {"enabledPlugins": ["listed@m"]})

    enabled = _narrow(_client(main), worktree)["enabledPlugins"]

    assert enabled == {"listed@m": False, BUILTIN_PLUGIN_ID: False}


def test_bound_and_extra_plugins_are_not_written(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    _write_registry(
        {
            _PLUGIN: [{"installPath": "/nonexistent"}],
            "kept@m": [{"installPath": "/nonexistent"}],
            "dropped@m": [{"installPath": "/nonexistent"}],
        }
    )
    client = _client(main, extra_plugins=("kept@m",), plugin_id=_PLUGIN)

    enabled = _narrow(client, worktree)["enabledPlugins"]
    assert isinstance(enabled, dict)

    assert _PLUGIN not in enabled
    assert "kept@m" not in enabled
    assert enabled["dropped@m"] is False


def test_no_plugin_is_ever_written_true(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    _write_json(
        _home_claude() / "settings.json",
        {"enabledPlugins": {"a@m": True, "b@m": False}},
    )

    enabled = _narrow(_client(main), worktree)["enabledPlugins"]

    assert isinstance(enabled, dict)
    assert all(value is False for value in enabled.values())


def test_builtin_authoring_plugin_disabled_unless_listed(
    linked: tuple[Path, Path],
) -> None:
    main, worktree = linked
    assert _narrow(_client(main), worktree)["enabledPlugins"] == {
        BUILTIN_PLUGIN_ID: False
    }
    listed = _client(main, extra_plugins=(BUILTIN_PLUGIN_ID,))
    assert _narrow(listed, worktree)["enabledPlugins"] == {}


# --- reporting -------------------------------------------------------------


def test_info_line_names_every_disabled_id_with_client_lane_worktree(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    main, worktree = linked
    _write_registry({"stranger@market": [{"installPath": "/nonexistent"}]})
    caplog.set_level(logging.INFO, logger=_LOGGER)

    _narrow(_client(main), worktree)

    message = next(r.getMessage() for r in caplog.records if r.name == _LOGGER)
    assert "client=client-a" in message
    assert f"worktree={worktree}" in message
    assert "stranger@market" in message
    assert BUILTIN_PLUGIN_ID in message
    assert "synced_claude_ai_plugins=blocked" in message


def test_hooks_json_plugin_is_marked(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    main, worktree = linked
    install = tmp_path / "hooked"
    _write_json(install / "hooks" / "hooks.json", {"hooks": {}})
    _write_registry({"hooked@m": [{"installPath": str(install)}]})
    caplog.set_level(logging.INFO, logger=_LOGGER)

    _narrow(_client(main), worktree)

    message = next(r.getMessage() for r in caplog.records if r.name == _LOGGER)
    assert "hooked@m (hooks)" in message


def test_manifest_hooks_key_plugin_is_marked(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    main, worktree = linked
    install = tmp_path / "manifest"
    _write_json(install / ".claude-plugin" / "plugin.json", {"hooks": "./h.json"})
    _write_registry({"manifest@m": [{"installPath": str(install)}]})
    caplog.set_level(logging.INFO, logger=_LOGGER)

    _narrow(_client(main), worktree)

    message = next(r.getMessage() for r in caplog.records if r.name == _LOGGER)
    assert "manifest@m (hooks)" in message


def test_unreadable_plugin_dir_is_unmarked_and_never_raises(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    main, worktree = linked
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".claude-plugin").write_text("not a directory", encoding="utf-8")
    _write_registry({"broken@m": [{"installPath": str(broken)}]})
    caplog.set_level(logging.INFO, logger=_LOGGER)

    _narrow(_client(main), worktree)

    message = next(r.getMessage() for r in caplog.records if r.name == _LOGGER)
    assert "broken@m" in message
    assert "broken@m (hooks)" not in message


def test_profile_plugin_matching_no_known_id_logs_warning(
    linked: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    main, worktree = linked
    caplog.set_level(logging.WARNING, logger=_LOGGER)

    _narrow(_client(main, extra_plugins=("ghost@m",)), worktree)

    warnings = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert any("unmatched=ghost@m" in message for message in warnings)


# --- robustness ------------------------------------------------------------


_SENTINEL = "SECRET-FILE-CONTENT"
_REASON_BAD_JSON = "malformed JSON"
_REASON_NOT_OBJECT = "not a JSON object"
_REASON_OVERRIDES = "skillOverrides shape not recognized"
_REASON_ENABLED = "enabledPlugins shape not recognized"
_REASON_REGISTRY = "installed_plugins.json shape not recognized"


def _assert_skip_warning(
    caplog: pytest.LogCaptureFixture, source: Path, reason: str
) -> None:
    """One skip warning naming the path and the closed reason, no file content."""
    messages = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    skipped = [m for m in messages if "worker profile narrowing skipped" in m]
    assert len(skipped) == 1
    assert f"source={source} " in skipped[0]
    assert skipped[0].endswith(f"reason={reason}")
    assert not any(_SENTINEL in message for message in messages)


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (f"{{not json {_SENTINEL}", _REASON_BAD_JSON),
        ([_SENTINEL], _REASON_NOT_OBJECT),
        ({"skillOverrides": [_SENTINEL]}, _REASON_OVERRIDES),
        ({"skillOverrides": {_SENTINEL: 3}}, _REASON_OVERRIDES),
        ({"skillOverrides": {_SENTINEL: "bogus"}}, _REASON_OVERRIDES),
        ({"enabledPlugins": {f"{_SENTINEL}@m": "yes"}}, _REASON_ENABLED),
        ({"enabledPlugins": [2, _SENTINEL]}, _REASON_ENABLED),
        ({"enabledPlugins": _SENTINEL}, _REASON_ENABLED),
    ],
    ids=[
        "bad-json",
        "not-object",
        "overrides-not-object",
        "overrides-non-string-value",
        "overrides-unknown-label",
        "enabled-non-boolean",
        "enabled-non-string-item",
        "enabled-string",
    ],
)
def test_unreadable_source_returns_empty_and_warns(
    linked: tuple[Path, Path],
    caplog: pytest.LogCaptureFixture,
    payload: object,
    reason: str,
) -> None:
    main, worktree = linked
    settings = _home_claude() / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        settings.write_text(payload, encoding="utf-8")
    else:
        _write_json(settings, payload)
    caplog.set_level(logging.WARNING, logger=_LOGGER)

    assert _narrow(_client(main), worktree) == {}

    _assert_skip_warning(caplog, settings, reason)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (f"{{not json {_SENTINEL}", _REASON_BAD_JSON),
        (json.dumps({"plugins": [_SENTINEL]}), _REASON_REGISTRY),
        (json.dumps({"plugins": {"a@m": _SENTINEL}}), _REASON_REGISTRY),
        (json.dumps({"plugins": {"a@m": [_SENTINEL]}}), _REASON_REGISTRY),
    ],
    ids=["bad-json", "plugins-not-object", "entries-not-list", "entry-not-object"],
)
def test_unreadable_registry_returns_empty_and_warns(
    linked: tuple[Path, Path],
    caplog: pytest.LogCaptureFixture,
    raw: str,
    reason: str,
) -> None:
    """A bad registry skips narrowing through the spawn seam."""
    main, worktree = linked
    registry = _home_claude() / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(raw, encoding="utf-8")
    caplog.set_level(logging.WARNING, logger=_LOGGER)

    assert _narrow(_client(main), worktree) == {}

    _assert_skip_warning(caplog, registry, reason)


def test_registry_shape_failure_is_reported(linked: tuple[Path, Path]) -> None:
    _main, worktree = linked
    _write_json(_home_claude() / "plugins" / "installed_plugins.json", {"plugins": []})

    sources = read_operator_sources(worktree)

    assert isinstance(sources, SourceReadFailure)
    assert sources.reason == "installed_plugins.json shape not recognized"


def test_absent_claude_home_is_not_an_error(linked: tuple[Path, Path]) -> None:
    main, worktree = linked
    assert not _home_claude().exists()

    result = _narrow(_client(main), worktree)

    assert result["enabledPlugins"] == {BUILTIN_PLUGIN_ID: False}
