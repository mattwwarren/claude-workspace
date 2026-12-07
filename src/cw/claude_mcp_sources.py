"""Claude Code MCP sources a claude-native worker loads (RFC 0022 P3, #4106).

:func:`select_claude_mcp_servers` turns a worker profile's names (MCP server
names and plugin ids) into the server definitions the worker would load today,
so cw can hand them to ``claude --mcp-config`` under ``--strict-mcp-config``.
It never adds a source or approval the worker lacks (D-P3: a ceiling, never a
grant).

Named servers, first usable candidate wins: the local scope
(``~/.claude.json`` ``projects[<project_root>].mcpServers``), then an approved,
not rejected ``<cwd>/.mcp.json`` entry, then the user scope
(``~/.claude.json`` ``mcpServers``). Only operator-owned files approve a
``.mcp.json`` server: ``~/.claude/settings.json`` and the ``~/.claude.json``
project entry. ``disabledMcpServers`` (the project entry) refuses any server,
plugin servers by their ``plugin:<plugin>:<server>`` key;
``disabledMcpjsonServers`` (the project entry and three settings files)
refuses ``.mcp.json`` candidates.

Plugins: enabled by the highest grant layer that names them (the worker's
``.claude/settings.json`` over ``~/.claude/settings.json``), never by a
``settings.local.json``, which can only disable. Installed at user scope; the
servers come from ``<installPath>/.mcp.json``.

Unreadable sources never raise: each makes the names it governs unresolved
with a reason naming the file. Reasons never carry definition values.

Leaf module: standard library plus :mod:`cw.backend_mcp_config` only. Never
compares a value to a backend name. The pure ``enabledPlugins`` classifier
:func:`plugin_enabled` lives here so :mod:`cw.binding_probe` shares it (#3309).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from cw.backend_mcp_config import read_json_layer

NO_DEFINITION: Final = "no definition in local, project or user scope"
NOT_APPROVED: Final = ".mcp.json server is not approved by operator settings"
DISABLED_SERVER: Final = "listed in disabledMcpServers"
DISABLED_MCPJSON: Final = "listed in disabledMcpjsonServers"
PLUGIN_NOT_ENABLED: Final = "plugin is not enabled"
PLUGIN_NOT_INSTALLED: Final = "plugin is not installed at user scope"
#: Not reported by the reader (a plugin with no server contributes nothing);
#: the launch helper reports it when the plugin is the tickets binding.
PLUGIN_NO_SERVER: Final = "plugin declares no MCP server"
PLUGIN_MANIFEST_SERVERS: Final = (
    "plugin declares MCP servers in plugin.json, which cw does not read"
)
UNSUPPORTED_PLACEHOLDER: Final = "uses a placeholder cw cannot expand"
NOT_AN_OBJECT: Final = "definition is not an object"
_KEY_TAKEN: Final = "server key already provided by {owner}"

_SERVERS_KEY: Final = "mcpServers"
_PROJECTS_KEY: Final = "projects"
_DISABLED_SERVERS_KEY: Final = "disabledMcpServers"
_DISABLED_MCPJSON_KEY: Final = "disabledMcpjsonServers"
_ENABLED_MCPJSON_KEY: Final = "enabledMcpjsonServers"
_ENABLE_ALL_KEY: Final = "enableAllProjectMcpServers"
_ENABLED_PLUGINS_KEY: Final = "enabledPlugins"
_PLUGINS_KEY: Final = "plugins"
_INSTALL_PATH_KEY: Final = "installPath"
_SCOPE_KEY: Final = "scope"
_USER_SCOPE: Final = "user"
_ENV_KEY: Final = "env"
_TYPE_KEY: Final = "type"
_URL_KEY: Final = "url"
_STDIO_TYPE: Final = "stdio"
_PLUGIN_ROOT_VAR: Final = "CLAUDE_PLUGIN_ROOT"
_PLUGIN_ROOT: Final = "${" + _PLUGIN_ROOT_VAR + "}"
_UNSUPPORTED_PLACEHOLDERS: Final = ("${CLAUDE_PLUGIN_DATA}", "${user_config.")


def plugin_enabled(enabled_plugins_raw: object, plugin_id: str) -> bool | None:
    """Exact-match *plugin_id* against an ``enabledPlugins`` value.

    An object (Claude Code's documented ``"<plugin>@<marketplace>": bool``
    shape) resolves to ``False`` when the key is absent, and to its value when
    that value is a boolean; a list of plugin-id strings resolves by
    membership. The complete container must match those shapes. Anything else
    -- including a non-string key, a non-boolean value, or a non-string list
    item -- returns ``None``: unrecognized, so the caller fails open.
    """
    if isinstance(enabled_plugins_raw, dict):
        if not all(
            isinstance(key, str) and isinstance(value, bool)
            for key, value in enabled_plugins_raw.items()
        ):
            return None
        if plugin_id not in enabled_plugins_raw:
            return False
        return bool(enabled_plugins_raw[plugin_id])
    if isinstance(enabled_plugins_raw, list):
        if not all(isinstance(plugin, str) for plugin in enabled_plugins_raw):
            return None
        return plugin_id in enabled_plugins_raw
    return None


@dataclass(frozen=True)
class McpSelection:
    """The resolved definitions and every name that could not be resolved.

    ``unresolved`` holds ``(name as configured, reason)`` pairs, each once.
    ``incomplete_plugins`` holds the full ids of plugins that yielded no server
    or had a server that was unusable.
    """

    servers: dict[str, object]
    unresolved: tuple[tuple[str, str], ...]
    incomplete_plugins: frozenset[str]


class _UnreadableError(Exception):
    """A wrong-typed container inside a parsed file; carries the reason."""


@dataclass(frozen=True)
class _Layer:
    """One settings or config file: its parsed object, ``None`` (absent) or a reason."""

    path: Path
    data: dict[str, object] | str | None

    @property
    def failure(self) -> str | None:
        return self.data if isinstance(self.data, str) else None

    @property
    def top(self) -> dict[str, object]:
        """The parsed object, or an empty one when absent or unreadable."""
        return self.data if isinstance(self.data, dict) else {}

    def get(self, key: str) -> object:
        return self.top.get(key)

    def wrong(self, key: str, kind: str) -> _UnreadableError:
        return _UnreadableError(f"{self.path} is unreadable ({key} is not {kind})")

    def mapping(self, source: dict[str, object], key: str) -> dict[str, object]:
        value = source.get(key, {})
        if not isinstance(value, dict):
            raise self.wrong(key, "an object")
        return value

    def names(self, source: dict[str, object], key: str) -> frozenset[str]:
        value = source.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise self.wrong(key, "a list of names")
        return frozenset(value)


def _layer(path: Path) -> _Layer:
    return _Layer(path, read_json_layer(path))


@dataclass(frozen=True)
class _ClaudeJson:
    """The parts of ``~/.claude.json`` the reader uses."""

    user_servers: dict[str, object]
    local_servers: dict[str, object]
    disabled: frozenset[str]
    mcpjson_disabled: frozenset[str]
    mcpjson_enabled: frozenset[str]
    enable_all: bool


def _claude_json(layer: _Layer, project_root: Path) -> _ClaudeJson | str:
    if layer.failure is not None:
        return layer.failure
    top = layer.top
    try:
        projects = layer.mapping(top, _PROJECTS_KEY)
        entry = projects.get(str(project_root), {})
        if not isinstance(entry, dict):
            entry_key = f"{_PROJECTS_KEY} entry"
            raise layer.wrong(entry_key, "an object")
        return _ClaudeJson(
            user_servers=layer.mapping(top, _SERVERS_KEY),
            local_servers=layer.mapping(entry, _SERVERS_KEY),
            disabled=layer.names(entry, _DISABLED_SERVERS_KEY),
            mcpjson_disabled=layer.names(entry, _DISABLED_MCPJSON_KEY),
            mcpjson_enabled=layer.names(entry, _ENABLED_MCPJSON_KEY),
            enable_all=entry.get(_ENABLE_ALL_KEY) is True,
        )
    except _UnreadableError as exc:
        return str(exc)


@dataclass(frozen=True)
class _Sources:
    """Every file the reader consults, loaded once per call."""

    claude: _ClaudeJson | str
    user_settings: _Layer
    cwd_settings: _Layer
    project_local: _Layer
    cwd_local: _Layer
    mcp_json: _Layer
    registry: _Layer

    @property
    def grant_layers(self) -> tuple[_Layer, ...]:
        """Plugin grant layers, highest precedence first."""
        return (self.cwd_settings, self.user_settings)

    @property
    def local_layers(self) -> tuple[_Layer, ...]:
        """Disable-only plugin layers."""
        return (self.project_local, self.cwd_local)


def _load_sources(cwd: Path, project_root: Path) -> _Sources:
    home = Path.home()
    return _Sources(
        claude=_claude_json(_layer(home / ".claude.json"), project_root),
        user_settings=_layer(home / ".claude" / "settings.json"),
        cwd_settings=_layer(cwd / ".claude" / "settings.json"),
        project_local=_layer(project_root / ".claude" / "settings.local.json"),
        cwd_local=_layer(cwd / ".claude" / "settings.local.json"),
        mcp_json=_layer(cwd / ".mcp.json"),
        registry=_layer(home / ".claude" / "plugins" / "installed_plugins.json"),
    )


# --- named servers -----------------------------------------------------------


def _candidate(servers: dict[str, object], name: str) -> tuple[object, str | None]:
    """``(definition, None)``, ``(None, reason)``, or ``(None, None)`` if absent."""
    if name not in servers:
        return None, None
    definition = servers[name]
    if not isinstance(definition, dict):
        return None, NOT_AN_OBJECT
    return definition, None


def _mcpjson_disabled(src: _Sources, claude: _ClaudeJson) -> frozenset[str] | str:
    """The union of every ``disabledMcpjsonServers`` list, or why it is unknown."""
    disabled = set(claude.mcpjson_disabled)
    for layer in (src.user_settings, src.cwd_settings, src.project_local):
        if layer.failure is not None:
            return layer.failure
        try:
            disabled |= layer.names(layer.top, _DISABLED_MCPJSON_KEY)
        except _UnreadableError as exc:
            return str(exc)
    return frozenset(disabled)


def _approved(name: str, src: _Sources, claude: _ClaudeJson) -> bool:
    if claude.enable_all or name in claude.mcpjson_enabled:
        return True
    if src.user_settings.get(_ENABLE_ALL_KEY) is True:
        return True
    enabled = src.user_settings.get(_ENABLED_MCPJSON_KEY)
    return isinstance(enabled, list) and name in enabled


def _mcpjson_servers(layer: _Layer) -> dict[str, object] | str:
    """The ``.mcp.json`` server map (empty when absent), or why it is unreadable."""
    if layer.failure is not None:
        return layer.failure
    try:
        return layer.mapping(layer.top, _SERVERS_KEY)
    except _UnreadableError as exc:
        return str(exc)


def _mcpjson_refusal(name: str, src: _Sources, claude: _ClaudeJson) -> str | None:
    """Why the ``.mcp.json`` entry *name* may not be used, or ``None``."""
    disabled = _mcpjson_disabled(src, claude)
    if isinstance(disabled, str):
        return disabled
    if name in disabled:
        return DISABLED_MCPJSON
    if not _approved(name, src, claude):
        return NOT_APPROVED
    return None


def _project_candidate(
    name: str, src: _Sources, claude: _ClaudeJson
) -> tuple[object, str | None]:
    servers = _mcpjson_servers(src.mcp_json)
    if isinstance(servers, str):
        return None, servers
    if name not in servers:
        return None, None
    refusal = _mcpjson_refusal(name, src, claude)
    if refusal is not None:
        return None, refusal
    return _candidate(servers, name)


def _named_server(name: str, src: _Sources) -> tuple[object, str]:
    """``(definition, "")`` for a usable candidate, else ``(None, reason)``."""
    claude = src.claude
    if isinstance(claude, str):
        return None, claude
    if name in claude.disabled:
        return None, DISABLED_SERVER
    reasons: list[str] = []
    for definition, reason in (
        _candidate(claude.local_servers, name),
        _project_candidate(name, src, claude),
        _candidate(claude.user_servers, name),
    ):
        if definition is not None:
            return definition, ""
        if reason is not None:
            reasons.append(reason)
    return None, (reasons or [NO_DEFINITION])[0]


# --- plugins -----------------------------------------------------------------


def _locally_disabled(plugin_id: str, src: _Sources) -> bool:
    """True when a ``settings.local.json`` sets *plugin_id* to ``false``.

    A local file never grants: a ``true``, a list, a malformed value or an
    absent key there is no opinion, and a bad value elsewhere in the object
    does not cancel an explicit ``false``.
    """
    for layer in src.local_layers:
        value = layer.get(_ENABLED_PLUGINS_KEY)
        if isinstance(value, dict) and value.get(plugin_id) is False:
            return True
    return False


def _granted(plugin_id: str, src: _Sources) -> str | None:
    """``None`` when a grant layer enables *plugin_id*, else the reason it is not.

    The highest layer that names the plugin decides. Named nowhere: an
    unreadable grant layer makes it unresolved (that file's reason), else an
    unrecognized ``enabledPlugins`` value fails open, else it is not enabled.
    """
    unrecognized = False
    for layer in src.grant_layers:
        value = layer.get(_ENABLED_PLUGINS_KEY)
        verdict = plugin_enabled(value, plugin_id)
        if verdict is None:
            unrecognized = unrecognized or value is not None
            continue
        if verdict or (isinstance(value, dict) and plugin_id in value):
            return None if verdict else PLUGIN_NOT_ENABLED
    for layer in src.grant_layers:
        if layer.failure is not None:
            return layer.failure
    return None if unrecognized else PLUGIN_NOT_ENABLED


def _plugin_gate(plugin_id: str, src: _Sources) -> str | None:
    """The reason *plugin_id* cannot contribute servers, or ``None``."""
    if isinstance(src.claude, str):
        return src.claude
    for layer in src.local_layers:
        if layer.failure is not None:
            return layer.failure
    if _locally_disabled(plugin_id, src):
        return PLUGIN_NOT_ENABLED
    return _granted(plugin_id, src)


def _install_path(plugin_id: str, src: _Sources) -> Path | str:
    """The user-scope install path of *plugin_id*, or why there is none."""
    layer = src.registry
    if layer.failure is not None:
        return layer.failure
    try:
        plugins = layer.mapping(layer.top, _PLUGINS_KEY)
    except _UnreadableError as exc:
        return str(exc)
    entries = plugins.get(plugin_id)
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get(_SCOPE_KEY) != _USER_SCOPE:
            continue
        install_path = entry.get(_INSTALL_PATH_KEY)
        if isinstance(install_path, str):
            return Path(install_path)
    return PLUGIN_NOT_INSTALLED


def _declared_servers(root: Path) -> dict[str, object] | str:
    """The plugin's ``.mcp.json`` server map (wrapped or flat), or a reason."""
    manifest = _layer(root / ".claude-plugin" / "plugin.json")
    if manifest.failure is not None:
        return manifest.failure
    if _SERVERS_KEY in manifest.top:
        return PLUGIN_MANIFEST_SERVERS
    layer = _layer(root / ".mcp.json")
    if layer.failure is not None:
        return layer.failure
    if _SERVERS_KEY not in layer.top:
        return layer.top
    try:
        return layer.mapping(layer.top, _SERVERS_KEY)
    except _UnreadableError as exc:
        return str(exc)


def _substitute(value: object, root: str) -> object:
    """Replace ``${CLAUDE_PLUGIN_ROOT}`` in every string inside *value*."""
    if isinstance(value, str):
        return value.replace(_PLUGIN_ROOT, root)
    if isinstance(value, list):
        return [_substitute(item, root) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, root) for key, item in value.items()}
    return value


def _plugin_definition(raw: object, root: Path) -> tuple[dict[str, object] | None, str]:
    """The definition with the plugin root expanded, or ``(None, reason)``.

    Other ``${ENV_VAR}`` placeholders are copied unexpanded, so cw never writes
    an env value. A stdio server also gets ``CLAUDE_PLUGIN_ROOT`` in ``env``.
    """
    if not isinstance(raw, dict):
        return None, NOT_AN_OBJECT
    text = json.dumps(raw)
    if any(marker in text for marker in _UNSUPPORTED_PLACEHOLDERS):
        return None, UNSUPPORTED_PLACEHOLDER
    expanded: dict[str, object] = {
        str(key): _substitute(item, str(root)) for key, item in raw.items()
    }
    stdio = expanded.get(_TYPE_KEY, _STDIO_TYPE) == _STDIO_TYPE
    env = expanded.get(_ENV_KEY, {})
    if stdio and _URL_KEY not in expanded and isinstance(env, dict):
        expanded[_ENV_KEY] = {**env, _PLUGIN_ROOT_VAR: str(root)}
    return expanded, ""


@dataclass
class _Collector:
    """Accumulates one selection; ``unresolved`` keeps first-seen order."""

    servers: dict[str, object] = field(default_factory=dict)
    unresolved: dict[tuple[str, str], None] = field(default_factory=dict)
    incomplete: set[str] = field(default_factory=set)
    owners: dict[str, str] = field(default_factory=dict)

    def miss(self, name: str, reason: str, *, plugin: bool = False) -> None:
        self.unresolved[(name, reason)] = None
        if plugin:
            self.incomplete.add(name)

    def add_plugin_server(
        self,
        plugin_id: str,
        key: str,
        raw: object,
        root: Path,
        disabled: frozenset[str],
    ) -> None:
        definition, reason = _plugin_definition(raw, root)
        if definition is None:
            self.miss(plugin_id, reason, plugin=True)
        elif key in disabled:
            self.miss(plugin_id, DISABLED_SERVER, plugin=True)
        elif key in self.owners:
            owner = self.owners[key]
            self.miss(plugin_id, _KEY_TAKEN.format(owner=owner), plugin=True)
        else:
            self.servers[key] = definition
            self.owners[key] = plugin_id


def _add_plugin(plugin_id: str, src: _Sources, out: _Collector) -> None:
    blocked = _plugin_gate(plugin_id, src)
    root = _install_path(plugin_id, src) if blocked is None else blocked
    if isinstance(root, str):
        out.miss(plugin_id, root, plugin=True)
        return
    declared = _declared_servers(root)
    if isinstance(declared, str):
        out.miss(plugin_id, declared, plugin=True)
        return
    if not declared:
        out.incomplete.add(plugin_id)
        return
    disabled = (
        src.claude.disabled if isinstance(src.claude, _ClaudeJson) else frozenset()
    )
    prefix = plugin_id.partition("@")[0]
    for server, raw in declared.items():
        out.add_plugin_server(
            plugin_id, f"plugin:{prefix}:{server}", raw, root, disabled
        )


def select_claude_mcp_servers(
    server_names: tuple[str, ...],
    plugin_ids: tuple[str, ...],
    *,
    cwd: Path,
    project_root: Path,
) -> McpSelection:
    """Resolve *server_names* and *plugin_ids* to definitions. Never raises ``OSError``.

    *project_root* keys the local scope in ``~/.claude.json`` (the resolved
    main checkout); *cwd* is the worker's directory. Nothing beyond the
    requested names is returned.
    """
    src = _load_sources(cwd, project_root)
    out = _Collector()
    for name in server_names:
        definition, reason = _named_server(name, src)
        if definition is None:
            out.miss(name, reason)
        else:
            out.servers[name] = definition
    for plugin_id in plugin_ids:
        _add_plugin(plugin_id, src, out)
    return McpSelection(
        servers=out.servers,
        unresolved=tuple(out.unresolved),
        incomplete_plugins=frozenset(out.incomplete),
    )
