"""Tests for src/cw/claude_mcp_sources.py (RFC 0022 P3, #4106).

Home files are written under ``Path.home()`` (the per-test HOME) with the
shared writers in ``tests/_shared/claude_home_files.py``, which start from the
redacted captures in ``tests/fixtures/claude_home/``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cw.claude_mcp_sources import McpSelection, select_claude_mcp_servers
from tests._shared.claude_home_files import (
    claude_home_fixture,
    write_claude_json,
    write_installed_plugins,
    write_mcp_json,
    write_plugin,
    write_settings,
)

_STDIO = {"command": "srv", "args": ["--x"]}
_HTTP = {"type": "http", "url": "https://mcp.example.invalid/mcp"}
_NO_DEF = "no definition in local, project or user scope"
_NOT_APPROVED = ".mcp.json server is not approved by operator settings"
_DISABLED = "listed in disabledMcpServers"
_DISABLED_JSON = "listed in disabledMcpjsonServers"
_NOT_ENABLED = "plugin is not enabled"
_NOT_INSTALLED = "plugin is not installed at user scope"
_PLACEHOLDER = "uses a placeholder cw cannot expand"
_NOT_OBJECT = "definition is not an object"
_MANIFEST = "plugin declares MCP servers in plugin.json, which cw does not read"
_PLUGIN = "linear@acme-marketplace"


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    """(project_root, cwd): a main checkout and a separate worker directory."""
    project_root = tmp_path / "repo"
    cwd = tmp_path / "wt"
    project_root.mkdir()
    cwd.mkdir()
    return project_root, cwd


def _select(
    roots: tuple[Path, Path],
    servers: tuple[str, ...] = (),
    plugins: tuple[str, ...] = (),
) -> McpSelection:
    project_root, cwd = roots
    return select_claude_mcp_servers(
        servers, plugins, cwd=cwd, project_root=project_root
    )


def _enable(plugin_id: str = _PLUGIN, **servers: object) -> Path:
    """Install *plugin_id* with *servers* and enable it in user settings."""
    write_settings(Path.home(), {"enabledPlugins": {plugin_id: True}})
    return write_plugin(Path.home(), plugin_id, servers=servers or {"s": _STDIO})


# --- named servers -----------------------------------------------------------


def test_user_scope_server_is_copied_verbatim(roots: tuple[Path, Path]) -> None:
    odd = {"command": "x", "unknownKey": [1, None], "env": {"T": "${TOKEN}"}}
    write_claude_json(Path.home(), user_servers={"u": odd})
    selection = _select(roots, ("u",))
    assert selection.servers == {"u": odd}
    assert selection.unresolved == ()


def test_local_scope_wins_over_project_and_user(roots: tuple[Path, Path]) -> None:
    project_root, cwd = roots
    local = {"command": "local"}
    write_claude_json(
        Path.home(),
        user_servers={"s": {"command": "user"}},
        project_root=project_root,
        project={"mcpServers": {"s": local}, "enabledMcpjsonServers": ["s"]},
    )
    write_mcp_json(cwd, {"s": {"command": "project"}})
    assert _select(roots, ("s",)).servers == {"s": local}


def test_approved_project_server_wins_over_user(roots: tuple[Path, Path]) -> None:
    _, cwd = roots
    write_claude_json(Path.home(), user_servers={"s": {"command": "user"}})
    write_settings(Path.home(), {"enabledMcpjsonServers": ["s"]})
    write_mcp_json(cwd, {"s": {"command": "project"}})
    assert _select(roots, ("s",)).servers == {"s": {"command": "project"}}


def test_approval_by_enable_all_or_project_entry(roots: tuple[Path, Path]) -> None:
    project_root, cwd = roots
    write_mcp_json(cwd, {"a": _STDIO, "b": _HTTP})
    write_settings(Path.home(), {"enableAllProjectMcpServers": True})
    write_claude_json(Path.home())
    assert set(_select(roots, ("a", "b")).servers) == {"a", "b"}
    write_settings(Path.home(), {})
    write_claude_json(
        Path.home(),
        project_root=project_root,
        project={"enabledMcpjsonServers": ["a"]},
    )
    selection = _select(roots, ("a", "b"))
    assert set(selection.servers) == {"a"}
    assert selection.unresolved == (("b", _NOT_APPROVED),)


def test_unapproved_project_server_is_not_granted(roots: tuple[Path, Path]) -> None:
    _, cwd = roots
    write_claude_json(Path.home())
    write_mcp_json(cwd, {"s": _STDIO})
    selection = _select(roots, ("s",))
    assert selection.servers == {}
    assert selection.unresolved == (("s", _NOT_APPROVED),)


def test_unapproved_project_server_falls_through_to_user(
    roots: tuple[Path, Path],
) -> None:
    _, cwd = roots
    write_claude_json(Path.home(), user_servers={"s": _HTTP})
    write_mcp_json(cwd, {"s": _STDIO})
    assert _select(roots, ("s",)).servers == {"s": _HTTP}


def test_branch_settings_cannot_approve_project_server(
    roots: tuple[Path, Path],
) -> None:
    project_root, cwd = roots
    write_claude_json(Path.home())
    write_mcp_json(cwd, {"s": _STDIO})
    write_settings(
        cwd, {"enableAllProjectMcpServers": True, "enabledMcpjsonServers": ["s"]}
    )
    write_settings(cwd, {"enabledMcpjsonServers": ["s"]}, local=True)
    write_settings(project_root, {"enabledMcpjsonServers": ["s"]}, local=True)
    assert _select(roots, ("s",)).unresolved == (("s", _NOT_APPROVED),)


@pytest.mark.parametrize(
    "plugin_id", ["linear@acme-marketplace", "probe"], ids=["marketplace", "bare"]
)
def test_disabled_mcp_servers_refuses_named_and_plugin_servers(
    roots: tuple[Path, Path], plugin_id: str
) -> None:
    project_root, _ = roots
    key = f"plugin:{plugin_id.partition('@')[0]}:s"
    write_claude_json(
        Path.home(),
        user_servers={"u": _STDIO},
        project_root=project_root,
        project={"disabledMcpServers": ["u", key]},
    )
    _enable(plugin_id)
    selection = _select(roots, ("u",), (plugin_id,))
    assert selection.servers == {}
    assert selection.unresolved == (("u", _DISABLED), (plugin_id, _DISABLED))
    assert selection.incomplete_plugins == frozenset({plugin_id})


@pytest.mark.parametrize("source", ["claude_json", "user", "project", "local"])
def test_disabled_mcpjson_servers_is_read_from_each_source(
    roots: tuple[Path, Path], source: str
) -> None:
    project_root, cwd = roots
    disabled = {"disabledMcpjsonServers": ["s"]}
    project = disabled if source == "claude_json" else {}
    write_claude_json(Path.home(), project_root=project_root, project=project)
    user = {"enableAllProjectMcpServers": True}
    write_settings(Path.home(), {**user, **disabled} if source == "user" else user)
    if source == "project":
        write_settings(cwd, disabled)
    if source == "local":
        write_settings(project_root, disabled, local=True)
    write_mcp_json(cwd, {"s": _STDIO})
    assert _select(roots, ("s",)).unresolved == (("s", _DISABLED_JSON),)


def test_every_unresolved_name_has_a_reason(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home(), user_servers={"bad": "not-an-object"})
    selection = _select(roots, ("missing", "bad"), ("ghost@m",))
    assert selection.unresolved == (
        ("missing", _NO_DEF),
        ("bad", _NOT_OBJECT),
        ("ghost@m", _NOT_ENABLED),
    )
    assert all(reason for _, reason in selection.unresolved)


def _unreadable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")


@pytest.mark.parametrize(
    ("relpath", "named_ok", "plugin_ok"),
    [
        ("HOME/.claude.json", False, False),
        ("HOME/.claude/settings.json", True, False),
        ("CWD/.claude/settings.json", True, True),
        ("ROOT/.claude/settings.local.json", True, False),
        ("CWD/.claude/settings.local.json", True, False),
        ("CWD/.mcp.json", True, True),
        ("HOME/.claude/plugins/installed_plugins.json", True, False),
    ],
)
def test_unreadable_source_marks_names_unresolved_and_never_raises(
    roots: tuple[Path, Path], relpath: str, named_ok: bool, plugin_ok: bool
) -> None:
    project_root, cwd = roots
    write_claude_json(Path.home(), user_servers={"u": _STDIO})
    _enable("p@m")
    base = {"HOME": Path.home(), "CWD": cwd, "ROOT": project_root}
    head, _, tail = relpath.partition("/")
    target = base[head] / tail
    _unreadable(target)
    selection = _select(roots, ("u",), ("p@m",))
    assert ("u" in selection.servers) is named_ok
    assert ("plugin:p:s" in selection.servers) is plugin_ok
    reasons = dict(selection.unresolved)
    if not named_ok:
        assert reasons["u"].startswith(f"{target} does not parse (")
    if not plugin_ok:
        assert str(target) in reasons["p@m"]


def test_permission_error_is_unreadable(roots: tuple[Path, Path]) -> None:
    target = Path.home() / ".claude.json"
    target.mkdir()
    selection = _select(roots, ("u",))
    assert selection.unresolved[0][1].startswith(f"{target} is unreadable (")


def test_unreadable_mcp_json_reason_names_only_missing_names(
    roots: tuple[Path, Path],
) -> None:
    _, cwd = roots
    write_claude_json(Path.home(), user_servers={"u": _STDIO})
    _unreadable(cwd / ".mcp.json")
    selection = _select(roots, ("u", "gone"))
    assert set(selection.servers) == {"u"}
    assert selection.unresolved[0][0] == "gone"
    assert str(cwd / ".mcp.json") in selection.unresolved[0][1]


def test_unreadable_disable_source_makes_mcp_json_unusable(
    roots: tuple[Path, Path],
) -> None:
    project_root, cwd = roots
    write_claude_json(Path.home(), user_servers={"u": _HTTP})
    write_settings(Path.home(), {"enableAllProjectMcpServers": True})
    write_mcp_json(cwd, {"u": _STDIO, "p": _STDIO})
    _unreadable(project_root / ".claude" / "settings.local.json")
    selection = _select(roots, ("u", "p"))
    assert selection.servers == {"u": _HTTP}
    assert selection.unresolved[0][0] == "p"
    assert "settings.local.json" in selection.unresolved[0][1]


@pytest.mark.parametrize(
    "patch",
    [
        {"mcpServers": []},
        {"projects": []},
        {"project": {"mcpServers": "x"}},
        {"project": {"disabledMcpServers": "x"}},
        {"project": {"disabledMcpServers": [1]}},
        {"project": {"disabledMcpjsonServers": {}}},
        {"project": "not-an-entry"},
    ],
)
def test_wrong_typed_containers_are_unresolved_not_errors(
    roots: tuple[Path, Path], patch: dict[str, object]
) -> None:
    project_root, _ = roots
    data = claude_home_fixture("claude.json")
    entry = data["projects"].pop("<PROJECT_ROOT>")
    data["projects"][str(project_root)] = entry
    if "project" in patch:
        value = patch["project"]
        data["projects"][str(project_root)] = (
            {**entry, **value} if isinstance(value, dict) else value
        )
    else:
        data.update(patch)
    (Path.home() / ".claude.json").write_text(json.dumps(data), encoding="utf-8")
    selection = _select(roots, ("user-server",))
    assert selection.servers == {}
    assert "is unreadable" in selection.unresolved[0][1]


def test_wrong_typed_mcp_json_and_registry_are_unresolved(
    roots: tuple[Path, Path],
) -> None:
    _, cwd = roots
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enableAllProjectMcpServers": True})
    (cwd / ".mcp.json").write_text('{"mcpServers": []}', encoding="utf-8")
    write_installed_plugins(Path.home(), {})
    registry = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
    registry.write_text('{"version": 2, "plugins": []}', encoding="utf-8")
    settings = {"enabledPlugins": {"p@m": True}, "enableAllProjectMcpServers": True}
    write_settings(Path.home(), settings)
    selection = _select(roots, ("s",), ("p@m",))
    reasons = dict(selection.unresolved)
    assert "is unreadable" in reasons["s"]
    assert "is unreadable" in reasons["p@m"]


# --- plugins -----------------------------------------------------------------


def test_plugin_servers_are_keyed_plugin_name_server(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {_PLUGIN: True, "probe": True}})
    write_plugin(Path.home(), _PLUGIN, servers={"issues": _HTTP})
    write_plugin(Path.home(), "probe", servers={"fake": _HTTP})
    selection = _select(roots, (), (_PLUGIN, "probe"))
    assert selection.servers == {
        "plugin:linear:issues": _HTTP,
        "plugin:probe:fake": _HTTP,
    }
    write_settings(Path.home(), {"enabledPlugins": {"linear": True}})
    assert _select(roots, (), (_PLUGIN,)).unresolved == ((_PLUGIN, _NOT_ENABLED),)


def test_same_bare_name_plugins_keep_first_in_resolver_order(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    write_settings(
        Path.home(), {"enabledPlugins": {"probe@mkta": True, "probe@mktb": True}}
    )
    first = {"type": "http", "url": "https://a.example.invalid"}
    second = {"type": "http", "url": "https://b.example.invalid"}
    write_plugin(Path.home(), "probe@mkta", servers={"s": first})
    write_plugin(Path.home(), "probe@mktb", servers={"s": second})
    selection = _select(roots, (), ("probe@mkta", "probe@mktb"))
    assert selection.servers == {"plugin:probe:s": first}
    assert selection.unresolved == (
        ("probe@mktb", "server key already provided by probe@mkta"),
    )
    assert selection.incomplete_plugins == frozenset({"probe@mktb"})


def test_plugin_flat_and_wrapped_shapes(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"w@m": True, "f@m": True}})
    wrapped = claude_home_fixture("plugin_mcp_wrapped.json")["mcpServers"]
    flat = claude_home_fixture("plugin_mcp_flat.json")
    root = write_plugin(Path.home(), "w@m", servers=wrapped)
    write_plugin(Path.home(), "f@m", servers=flat, wrapped=False)
    selection = _select(roots, (), ("w@m", "f@m"))
    assert selection.servers["plugin:f:github"] == flat["github"]
    assert selection.servers["plugin:w:awsknowledge"] == wrapped["awsknowledge"]
    pricing = selection.servers["plugin:w:awspricing"]
    assert isinstance(pricing, dict)
    assert pricing["timeout"] == wrapped["awspricing"]["timeout"]
    assert pricing["env"] == {
        **wrapped["awspricing"]["env"],
        "CLAUDE_PLUGIN_ROOT": str(root),
    }
    assert selection.unresolved == ()


def test_plugin_root_is_substituted_and_exported(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home())
    wrapped = claude_home_fixture("plugin_mcp_wrapped.json")["mcpServers"]
    root = _enable("d@m", discord=wrapped["discord"], remote=_HTTP)
    selection = _select(roots, (), ("d@m",))
    discord = selection.servers["plugin:d:discord"]
    assert isinstance(discord, dict)
    assert str(root) in discord["args"]
    assert "${CLAUDE_PLUGIN_ROOT}" not in json.dumps(discord)
    assert discord["env"] == {"CLAUDE_PLUGIN_ROOT": str(root)}
    assert selection.servers["plugin:d:remote"] == _HTTP


def test_env_placeholders_are_copied_unexpanded(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home())
    flat = claude_home_fixture("plugin_mcp_flat.json")
    write_settings(Path.home(), {"enabledPlugins": {"g@m": True}})
    write_plugin(Path.home(), "g@m", servers=flat, wrapped=False)
    headers = _select(roots, (), ("g@m",)).servers["plugin:g:github"]
    assert isinstance(headers, dict)
    assert headers["headers"] == flat["github"]["headers"]
    assert "${GITHUB_PERSONAL_ACCESS_TOKEN}" in json.dumps(headers)


@pytest.mark.parametrize("placeholder", ["${CLAUDE_PLUGIN_DATA}", "${user_config.key}"])
def test_unsupported_plugin_placeholder_is_unresolved(
    roots: tuple[Path, Path], placeholder: str
) -> None:
    write_claude_json(Path.home())
    _enable("p@m", bad={"command": "x", "args": [placeholder]}, good=_HTTP)
    selection = _select(roots, (), ("p@m",))
    assert set(selection.servers) == {"plugin:p:good"}
    assert selection.unresolved == (("p@m", _PLACEHOLDER),)
    assert selection.incomplete_plugins == frozenset({"p@m"})


def test_plugin_definition_not_an_object_is_unresolved(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    _enable("p@m", bad=["x"])
    assert _select(roots, (), ("p@m",)).unresolved == (("p@m", _NOT_OBJECT),)


def test_disabled_or_uninstalled_plugin_is_unresolved(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"off@m": False, "gone@m": True}})
    write_plugin(Path.home(), "off@m", servers={"s": _STDIO})
    write_plugin(Path.home(), "proj@m", servers={"s": _STDIO}, scope="project")
    write_settings(
        Path.home(),
        {"enabledPlugins": {"off@m": False, "gone@m": True, "proj@m": True}},
    )
    selection = _select(roots, (), ("off@m", "gone@m", "proj@m"))
    assert selection.servers == {}
    assert selection.unresolved == (
        ("off@m", _NOT_ENABLED),
        ("gone@m", _NOT_INSTALLED),
        ("proj@m", _NOT_INSTALLED),
    )


def test_absent_registry_is_not_installed(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"p@m": True}})
    assert _select(roots, (), ("p@m",)).unresolved == (("p@m", _NOT_INSTALLED),)


def test_manifest_declared_servers_are_reported_not_read(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"p@m": True, "q@m": True}})
    write_plugin(
        Path.home(), "p@m", servers={"s": _STDIO}, manifest={"mcpServers": {"x": {}}}
    )
    root = write_plugin(Path.home(), "q@m", servers={"s": _STDIO})
    _unreadable(root / ".claude-plugin" / "plugin.json")
    selection = _select(roots, (), ("p@m", "q@m"))
    assert selection.servers == {}
    reasons = dict(selection.unresolved)
    assert reasons["p@m"] == _MANIFEST
    assert "plugin.json does not parse" in reasons["q@m"]
    assert selection.incomplete_plugins == frozenset({"p@m", "q@m"})


def test_unreadable_plugin_mcp_json_is_unresolved(roots: tuple[Path, Path]) -> None:
    write_claude_json(Path.home())
    root = _enable("p@m")
    _unreadable(root / ".mcp.json")
    reasons = dict(_select(roots, (), ("p@m",)).unresolved)
    assert ".mcp.json does not parse" in reasons["p@m"]
    (root / ".mcp.json").write_text('{"mcpServers": []}', encoding="utf-8")
    reasons = dict(_select(roots, (), ("p@m",)).unresolved)
    assert "is unreadable" in reasons["p@m"]


_LAYER_CASES = [
    # (user enabledPlugins, project enabledPlugins, main local, worker local, enabled)
    ({"p@m": True}, None, None, None, True),
    (["p@m"], None, None, None, True),
    ({"p@m": True}, {"p@m": False}, None, None, False),
    ({"p@m": False}, {"p@m": True}, None, None, True),
    ({"p@m": "yes"}, None, None, None, True),
    (None, None, None, None, False),
    ({"other@m": True}, None, None, None, False),
    ({"p@m": True}, None, {"p@m": False}, None, False),
    (None, {"p@m": True}, None, {"p@m": False}, False),
    ({"p@m": True}, None, {"p@m": False, "bad": 3}, None, False),
    (None, None, {"p@m": True}, {"p@m": True}, False),
    ({"p@m": True}, None, ["p@m"], "garbage", True),
]


@pytest.mark.parametrize(
    ("user", "project", "main_local", "worker_local", "enabled"), _LAYER_CASES
)
def test_enabled_plugins_layers(
    roots: tuple[Path, Path],
    user: object,
    project: object,
    main_local: object,
    worker_local: object,
    enabled: bool,
) -> None:
    project_root, cwd = roots
    write_claude_json(Path.home())
    write_plugin(Path.home(), "p@m", servers={"s": _STDIO})
    for root, value, local in (
        (Path.home(), user, False),
        (cwd, project, False),
        (project_root, main_local, True),
        (cwd, worker_local, True),
    ):
        if value is not None:
            write_settings(root, {"enabledPlugins": value}, local=local)
    selection = _select(roots, (), ("p@m",))
    assert ("plugin:p:s" in selection.servers) is enabled
    if not enabled:
        assert selection.unresolved == (("p@m", _NOT_ENABLED),)


@pytest.mark.parametrize("broken", ["user", "project"])
def test_broken_grant_layer_with_plugin_named_nowhere_is_unresolved(
    roots: tuple[Path, Path], broken: str
) -> None:
    _, cwd = roots
    write_claude_json(Path.home())
    write_plugin(Path.home(), "p@m", servers={"s": _STDIO})
    target = (Path.home() if broken == "user" else cwd) / ".claude" / "settings.json"
    _unreadable(target)
    selection = _select(roots, (), ("p@m",))
    assert selection.servers == {}
    assert selection.unresolved[0][0] == "p@m"
    assert selection.unresolved[0][1].startswith(f"{target} does not parse (")
    other = cwd if broken == "user" else Path.home()
    write_settings(other, {"enabledPlugins": {"p@m": True}})
    assert "plugin:p:s" in _select(roots, (), ("p@m",)).servers


def test_both_grant_layers_broken_names_the_project_layer(
    roots: tuple[Path, Path],
) -> None:
    _, cwd = roots
    write_claude_json(Path.home())
    write_plugin(Path.home(), "p@m", servers={"s": _STDIO})
    _unreadable(Path.home() / ".claude" / "settings.json")
    _unreadable(cwd / ".claude" / "settings.json")
    reason = _select(roots, (), ("p@m",)).unresolved[0][1]
    assert reason.startswith(f"{cwd / '.claude' / 'settings.json'} does not parse")


def test_plugin_without_mcp_server_contributes_nothing(
    roots: tuple[Path, Path],
) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"p@m": True, "e@m": True}})
    write_plugin(Path.home(), "p@m")
    write_plugin(Path.home(), "e@m", servers={})
    selection = _select(roots, (), ("p@m", "e@m"))
    assert selection.servers == {}
    assert selection.unresolved == ()
    assert selection.incomplete_plugins == frozenset({"p@m", "e@m"})


def test_nothing_beyond_requested_names_is_returned(
    roots: tuple[Path, Path],
) -> None:
    project_root, cwd = roots
    write_claude_json(
        Path.home(),
        user_servers={"want": _STDIO, "other": _HTTP},
        project_root=project_root,
        project={"mcpServers": {"local-other": _STDIO}},
    )
    write_settings(
        Path.home(),
        {
            "enableAllProjectMcpServers": True,
            "enabledPlugins": {"p@m": True, "x@m": True},
        },
    )
    write_mcp_json(cwd, {"proj-other": _STDIO})
    write_plugin(Path.home(), "p@m", servers={"s": _STDIO})
    write_plugin(Path.home(), "x@m", servers={"s": _STDIO})
    selection = _select(roots, ("want",), ("p@m",))
    assert set(selection.servers) == {"want", "plugin:p:s"}


def test_no_home_files_resolves_nothing_and_never_raises(
    roots: tuple[Path, Path],
) -> None:
    selection = _select(roots, ("s",), ("p@m",))
    assert selection.servers == {}
    assert selection.unresolved == (("s", _NO_DEF), ("p@m", _NOT_ENABLED))


def test_wrong_typed_disabled_list_in_settings_makes_mcp_json_unusable(
    roots: tuple[Path, Path],
) -> None:
    _, cwd = roots
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enableAllProjectMcpServers": True})
    write_settings(cwd, {"disabledMcpjsonServers": "s"})
    write_mcp_json(cwd, {"s": _STDIO})
    reason = _select(roots, ("s",)).unresolved[0][1]
    assert reason == (
        f"{cwd / '.claude' / 'settings.json'} is unreadable"
        " (disabledMcpjsonServers is not a list of names)"
    )
