"""In-process reader for a non-Claude backend's MCP server declaration (#3055).

RFC 0018 S3's loud-failure floor needs one fact before an opencode PLAN/IMPL
row spawns, and ``cw doctor`` needs the same fact per lane: **does the
backend's own config declare the tracker's MCP server?** This module answers
it from the user-layer config file alone, parsed in process (``tomllib`` for
codex, strict ``json`` for opencode). It never shells out, so it is safe on
the dispatch tick.

Contracts:

* **Positive evidence only.** ``ABSENT`` and ``DISABLED`` come only from a
  user-layer file that parsed cleanly and either lacks the server entry or
  sets ``enabled = false`` on it. A missing file, an ``OSError``, a parse
  error (including JSONC comments in ``opencode.json``), a wrong container
  type or a non-bool ``enabled`` is ``UNKNOWN`` with a reason: callers fail
  open on it.
* **Other layers downgrade, never upgrade.** Codex and opencode merge project
  and system layers over the user file. Those are not parsed here; when one
  exists (``Path.exists()`` only, never opened), an ``ABSENT``/``DISABLED``
  verdict becomes ``UNKNOWN`` because the server may be declared there. An
  ``ENABLED`` verdict is never downgraded. A false ``UNKNOWN`` costs a
  warning; a false ``ABSENT`` would park a healthy row.
* **Declaration only.** A declared server says nothing about auth, env or
  whether the headless session loads it; ``cw doctor`` says so verbatim.

Known limits: the probe walks the client root, not the ticket worktree's
committed files, and codex ``--profile`` files and ``-c`` overrides are not
probed.

Leaf module: standard library only, so dispatch and doctor can both import it.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

# Backend names, equal to ``cw.models.orchestrator_config.CODEX_BACKEND`` and
# ``OPENCODE_BACKEND`` (pinned by tests/test_backend_mcp_config.py). Literal
# here because this module imports the standard library only.
_CODEX = "codex"
_OPENCODE = "opencode"

_CODEX_HOME_ENV = "CODEX_HOME"
_CODEX_SERVERS_KEY = "mcp_servers"
_OPENCODE_SERVERS_KEY = "mcp"
_ENABLED_KEY = "enabled"
# The codex per-server tool allowlist key (#3744).
_ENABLED_TOOLS_KEY = "enabled_tools"
# The repo-root marker the project-layer walk stops at.
_GIT_MARKER = ".git"

# Env vars that point opencode at a config the user-layer read cannot see.
# A conservative superset: any one being set downgrades a negative verdict.
_OPENCODE_ENV_VARS: tuple[str, ...] = (
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_DIR",
    "OPENCODE_CONFIG_CONTENT",
)

_OPENCODE_PROJECT_NAMES: tuple[Path, ...] = (
    Path("opencode.json"),
    Path("opencode.jsonc"),
    Path(".opencode", "opencode.json"),
    Path(".opencode", "opencode.jsonc"),
)
_CODEX_PROJECT_NAMES: tuple[Path, ...] = (Path(".codex", "config.toml"),)

_PROJECT_LAYER_NAMES: dict[str, tuple[Path, ...]] = {
    _CODEX: _CODEX_PROJECT_NAMES,
    _OPENCODE: _OPENCODE_PROJECT_NAMES,
}

# System-wide layers, probed for existence only. A module constant so the test
# fixture ``isolated_backend_layers`` can empty it; a developer's real
# /etc/opencode or /etc/codex must never leak into a test.
_SYSTEM_LAYERS: Mapping[str, tuple[Path, ...]] = {
    _CODEX: (Path("/etc/codex/config.toml"),),
    _OPENCODE: (
        Path("/etc/opencode/opencode.json"),
        Path("/etc/opencode/opencode.jsonc"),
        Path("/Library/Application Support/opencode/opencode.json"),
        Path("/Library/Application Support/opencode/opencode.jsonc"),
    ),
}


class McpState(StrEnum):
    """What the user-layer config says about one MCP server."""

    ENABLED = "enabled"
    ABSENT = "absent"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class McpConfigReading:
    """One reading: the state, the user-layer path it came from, and why."""

    state: McpState
    path: Path
    reason: str


@dataclass(frozen=True)
class EnabledToolsReading:
    """A codex server's ``enabled_tools`` allowlist, as far as it is known (#3744).

    ``known`` is False on any fail-open case. When ``known``, ``tools`` is the
    allowlist, or ``None`` when the server sets no ``enabled_tools`` key (no
    tool is excluded).
    """

    known: bool
    tools: tuple[str, ...] | None
    path: Path
    reason: str


def user_layer_path(backend: str) -> Path | None:
    """The user-layer config path for *backend*, or ``None`` if unsupported."""
    if backend == _CODEX:
        codex_home = os.environ.get(_CODEX_HOME_ENV)
        base = Path(codex_home) if codex_home else Path.home() / ".codex"
        return base / "config.toml"
    if backend == _OPENCODE:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path.home() / ".config"
        return base / "opencode" / "opencode.json"
    return None


def _parse_toml(text: str) -> object:
    return tomllib.loads(text)


def _parse_json(text: str) -> object:
    parsed: object = json.loads(text)
    return parsed


def _read_layer(
    path: Path, parse: Callable[[str], object]
) -> dict[str, object] | str | None:
    """The parsed top-level object at *path*.

    ``None`` when the file is absent (``FileNotFoundError``, or a missing
    directory component: ``NotADirectoryError``). A ``str`` is the reason the
    layer exists but cannot be read or parsed (O2b, R22). A missing layer is
    never unreadable.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, UnicodeDecodeError) as exc:
        return f"{path} is unreadable ({exc})"
    try:
        parsed = parse(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        return f"{path} does not parse ({exc})"
    if not isinstance(parsed, dict):
        return f"{path} top level is not an object"
    return parsed


def read_json_layer(path: Path) -> dict[str, object] | str | None:
    """The parsed top-level JSON object at *path* (#4106).

    ``None`` when the file is absent; a ``str`` names why it exists but cannot
    be read, does not parse, or is not an object. Never raises ``OSError``.
    """
    return _read_layer(path, _parse_json)


def _load(path: Path, parse: Callable[[str], object]) -> dict[str, object] | str:
    """The parsed top-level object at *path*, or a fail-open reason string."""
    loaded = _read_layer(path, parse)
    if loaded is None:
        return f"{path} does not exist"
    return loaded


def _entry_state(entry: dict[object, object], label: str) -> tuple[McpState, str]:
    """Classify one declared server entry by its ``enabled`` flag."""
    enabled = entry.get(_ENABLED_KEY, True)
    if not isinstance(enabled, bool):
        return McpState.UNKNOWN, f"{label}.enabled is not a bool"
    if not enabled:
        return McpState.DISABLED, f"{label}.enabled is false"
    return McpState.ENABLED, f"{label} is declared"


def _server_state(
    data: dict[str, object], servers_key: str, server: str
) -> tuple[McpState, str]:
    """Classify *server* under *servers_key* in one parsed config object."""
    if servers_key not in data:
        return McpState.ABSENT, f"no {servers_key} section"
    container = data[servers_key]
    if not isinstance(container, dict):
        reason = (
            f"{servers_key} is null"
            if container is None
            else f"{servers_key} is not a table/object"
        )
        return McpState.UNKNOWN, reason
    label = f"{servers_key}.{server}"
    if server not in container:
        return McpState.ABSENT, f"{label} is not declared"
    entry = container[server]
    if not isinstance(entry, dict):
        reason = (
            f"{label} is null" if entry is None else f"{label} is not a table/object"
        )
        return McpState.UNKNOWN, reason
    return _entry_state(entry, label)


def _project_dirs(root: Path) -> list[Path]:
    """*root* and its ancestors up to the first one holding ``.git``.

    With no ``.git`` ancestor, the walk stops at ``Path.home()`` when that is
    an ancestor, else it runs to the filesystem root.
    """
    chain = [root, *root.parents]
    for index, directory in enumerate(chain):
        if (directory / _GIT_MARKER).exists():
            return chain[: index + 1]
    home = Path.home()
    if home in chain:
        return chain[: chain.index(home) + 1]
    return chain


def _other_layers(backend: str, root: Path, user_path: Path) -> str | None:
    """Name the first other config layer that exists, or ``None``.

    Stat only: no candidate is ever opened.
    """
    if backend == _OPENCODE:
        for name in _OPENCODE_ENV_VARS:
            if name in os.environ:
                return f"env {name} is set; not parsed"
    candidates: list[Path] = []
    if backend == _OPENCODE:
        candidates.append(user_path.with_suffix(".jsonc"))
    names = _PROJECT_LAYER_NAMES.get(backend, ())
    candidates.extend(d / name for d in _project_dirs(root) for name in names)
    candidates.extend(_SYSTEM_LAYERS.get(backend, ()))
    for candidate in candidates:
        if candidate != user_path and candidate.exists():
            return f"project/system layer present at {candidate}; not parsed"
    return None


@dataclass(frozen=True)
class DeclaredServers:
    """What the config layers say about declared MCP servers (O2b, R22).

    ``names`` is de-duplicated, user layer first. ``answered`` is true when at
    least one layer was readable. ``unreadable`` lists ``"<path>: <reason>"``
    for every layer that exists but cannot be read, parsed or used.
    """

    names: tuple[str, ...]
    answered: bool
    unreadable: tuple[str, ...]


_NO_DECLARED = DeclaredServers((), False, ())


def _codex_paths(root: Path | None) -> tuple[Path, ...]:
    user_path = user_layer_path(_CODEX)
    project = (
        [
            d / name
            for d in _project_dirs(root)
            for name in _PROJECT_LAYER_NAMES.get(_CODEX, ())
        ]
        if root is not None
        else []
    )
    system = list(_SYSTEM_LAYERS.get(_CODEX, ()))
    candidates = [p for p in ((user_path, *system, *project)) if p is not None]
    return tuple(dict.fromkeys(candidates))


def _table(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _app_denies(config: dict[str, object], server: str, tools: Sequence[str]) -> bool:
    apps = _table(config.get("apps"))
    app = _table(apps.get(server))
    defaults = _table(apps.get("_default"))
    if app.get("enabled", defaults.get("enabled")) is False:
        return True
    entries = _table(app.get("tools"))
    enabled = app.get("default_tools_enabled", defaults.get("default_tools_enabled"))
    return any(
        _table(entries.get(tool.replace("_", ".", 1))).get("enabled", enabled) is False
        for tool in tools
    )


def codex_tool_restriction(
    server: str, tools: Sequence[str], root: Path, *, app: bool
) -> str | None:
    """Refuse to widen a known restriction when narrowing a tracker turn.

    A CLI allowlist replaces the configured list. Respect explicit exclusions
    in each readable layer even if another layer would grant broader access.
    """
    for path in _codex_paths(root):
        config = _read_layer(path, _parse_toml)
        if not isinstance(config, dict):
            continue
        if app:
            denied = _app_denies(config, server, tools)
        else:
            entry = _table(_table(config.get(_CODEX_SERVERS_KEY)).get(server))
            allowed = entry.get("enabled_tools")
            disabled = entry.get("disabled_tools")
            denied = (
                entry.get("enabled") is False
                or (isinstance(allowed, list) and not set(tools).issubset(allowed))
                or (
                    isinstance(disabled, list)
                    and bool(set(tools).intersection(disabled))
                )
            )
        if denied:
            return f"{path} restricts requested tools for {server}"
    return None


def scan_declared_servers(backend: str, root: Path | None = None) -> DeclaredServers:
    """Scan codex's config layers and separate absent from unreadable (O2b, R22).

    Layers in order: the user layer, the system layer, then, when *root* is
    given, the project layers of its cwd chain. A missing layer is ignored; a
    layer that exists but cannot be read, parsed, or whose ``mcp_servers`` is
    not a table is recorded in ``unreadable``. Other backends return no layers.
    """
    if backend != _CODEX:
        return _NO_DECLARED
    names: list[str] = []
    unreadable: list[str] = []
    answered = False
    for path in _codex_paths(root):
        loaded = _read_layer(path, _parse_toml)
        if loaded is None:
            continue
        if isinstance(loaded, str):
            unreadable.append(loaded)
            continue
        container = loaded.get(_CODEX_SERVERS_KEY, {})
        if not isinstance(container, dict):
            unreadable.append(f"{path} {_CODEX_SERVERS_KEY} is not a table")
            continue
        answered = True
        names.extend(str(name) for name in container)
    return DeclaredServers(tuple(dict.fromkeys(names)), answered, tuple(unreadable))


def declared_server_names(
    backend: str, root: Path | None = None
) -> tuple[str, ...] | None:
    """The MCP server names *backend*'s config layers declare (#3057, #3368).

    Codex only: the user layer, then the system layer (``/etc/codex/config.toml``),
    then, when *root* is given, the project layers of its cwd chain. User names
    first, de-duplicated, in declaration order. A system-layer server is enabled
    for every codex turn unless disabled, so a caller that disables every name it
    gets must see those too. Without *root* no project layer is read (the
    pre-O2b contract, kept for the sibling callers).

    ``()`` when a layer parses and has no ``mcp_servers`` section. ``None`` when
    no layer's answer is known (another backend, or every layer missing,
    unreadable, unparseable or holding a non-table section); callers disable
    nothing on ``None``. Unreadable layers are ignored here; use
    :func:`scan_declared_servers` to see them.
    """
    scan = scan_declared_servers(backend, root)
    if not scan.answered:
        return None
    return scan.names


def is_codex_app(server: str) -> bool:
    """Codex connector IDs live under apps, outside mcp_servers."""
    return server.startswith("asdk_app_")


def read_backend_mcp(backend: str, server: str, root: Path) -> McpConfigReading:
    """Read whether *backend*'s config declares MCP *server*.

    *root* is the client root the probe walks for project layers
    (``workspace_path`` on the dispatch tick, ``repo_path or workspace_path``
    in doctor).
    """
    path = user_layer_path(backend)
    if path is None:
        return McpConfigReading(
            McpState.UNKNOWN, Path(), f"no MCP config reader for backend {backend}"
        )
    is_codex = backend == _CODEX
    loaded = _load(path, _parse_toml if is_codex else _parse_json)
    if isinstance(loaded, str):
        return McpConfigReading(McpState.UNKNOWN, path, loaded)
    servers_key = _CODEX_SERVERS_KEY if is_codex else _OPENCODE_SERVERS_KEY
    state, reason = _server_state(loaded, servers_key, server)
    if is_codex and state is McpState.ABSENT and is_codex_app(server):
        apps = loaded.get("apps", {})
        if isinstance(apps, dict):
            app = apps.get(server, {})
            defaults = apps.get("_default", {})
            if (
                isinstance(app, dict)
                and isinstance(defaults, dict)
                and app.get("enabled", defaults.get("enabled")) is False
            ):
                return McpConfigReading(McpState.DISABLED, path, "app disabled")
        return McpConfigReading(
            McpState.UNKNOWN, path, "Codex discovers apps at runtime"
        )
    if state in (McpState.ABSENT, McpState.DISABLED):
        layer = _other_layers(backend, root, path)
        if layer is not None:
            return McpConfigReading(McpState.UNKNOWN, path, f"{reason}, but {layer}")
    return McpConfigReading(state, path, reason)


def _allowlist(entry: object, label: str) -> tuple[str, ...] | None | str:
    """The ``enabled_tools`` list of one server *entry*, ``None``, or a reason."""
    if not isinstance(entry, dict):
        return f"{label} is not a table"
    if _ENABLED_TOOLS_KEY not in entry:
        return None
    raw = entry[_ENABLED_TOOLS_KEY]
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        return f"{label}.{_ENABLED_TOOLS_KEY} is not a list of strings"
    return tuple(raw)


def _server_allowlist(
    loaded: dict[str, object], server: str, label: str
) -> tuple[str, ...] | None | str:
    """*server*'s ``enabled_tools`` in one parsed codex config, or a reason."""
    container = loaded.get(_CODEX_SERVERS_KEY)
    if not isinstance(container, dict) or server not in container:
        return f"{label} is not declared"
    return _allowlist(container[server], label)


def read_enabled_tools(backend: str, server: str, root: Path) -> EnabledToolsReading:
    """Read codex MCP *server*'s ``enabled_tools`` allowlist (#3744).

    Codex only, from the user layer, in process. Fails open (``known=False``)
    for another backend, an unreadable or unparseable file, a server the file
    does not declare as a table, a malformed allowlist, or any other config
    layer present: another layer may change the allowlist, and it is not
    parsed here (other layers downgrade, never upgrade).
    """
    path = user_layer_path(backend)
    if backend != _CODEX or path is None:
        return EnabledToolsReading(
            False, None, path or Path(), f"no tool allowlist reader for {backend}"
        )
    loaded = _load(path, _parse_toml)
    if isinstance(loaded, str):
        return EnabledToolsReading(False, None, path, loaded)
    label = f"{_CODEX_SERVERS_KEY}.{server}"
    allowlist = _server_allowlist(loaded, server, label)
    if isinstance(allowlist, str):
        return EnabledToolsReading(False, None, path, allowlist)
    layer = _other_layers(backend, root, path)
    if layer is not None:
        return EnabledToolsReading(False, None, path, layer)
    if allowlist is None:
        reason = f"{label} sets no {_ENABLED_TOOLS_KEY}"
        return EnabledToolsReading(True, None, path, reason)
    return EnabledToolsReading(True, allowlist, path, f"{label}.{_ENABLED_TOOLS_KEY}")
