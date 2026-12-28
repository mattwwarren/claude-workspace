"""Writers for skill, command, context and supervisor job-state files under a
test's fake ``~/.claude`` tree, plus the skill-listing record builder. Moved
from ``tests/conftest.py`` (#2668); the job-state writer is from #3957.

The Claude Code MCP-source writers (#4106) build ``~/.claude.json``,
``settings*.json``, ``.mcp.json``, ``installed_plugins.json`` and plugin
directories from the redacted captures in ``tests/fixtures/claude_home/``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import pytest

_CLAUDE_HOME_FIXTURES = (
    Path(__file__).resolve().parent.parent / "fixtures" / "claude_home"
)
_TEAMMATE_CAPTURE = _CLAUDE_HOME_FIXTURES.parent / "stop_payload_teammate_capture.json"
#: The project key the captured ``claude.json`` fixture redacts.
_FIXTURE_PROJECT_KEY = "<PROJECT_ROOT>"
_REGISTRY_RELPATH = Path(".claude") / "plugins" / "installed_plugins.json"


def claude_home_fixture(name: str) -> Any:
    """A fresh parse of ``tests/fixtures/claude_home/<name>``.

    ``Any`` is the captured external JSON being returned as written.
    """
    return json.loads((_CLAUDE_HOME_FIXTURES / name).read_text(encoding="utf-8"))


def _write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_claude_json(
    home: Path,
    *,
    user_servers: Mapping[str, object] | None = None,
    project_root: Path | None = None,
    project: Mapping[str, object] | None = None,
) -> Path:
    """Write ``<home>/.claude.json`` from the captured fixture.

    *user_servers* replaces the top-level ``mcpServers``. With *project_root*,
    the fixture's project entry is stored under that key with *project* merged
    over it; without it, the fixture's redacted project key is dropped.
    """
    data = claude_home_fixture("claude.json")
    entry: dict[str, object] = data["projects"].pop(_FIXTURE_PROJECT_KEY)
    if user_servers is not None:
        data["mcpServers"] = dict(user_servers)
    if project_root is not None:
        data["projects"][str(project_root)] = {**entry, **(project or {})}
    return _write_json(home / ".claude.json", data)


def write_settings(root: Path, data: object, *, local: bool = False) -> Path:
    """Write ``<root>/.claude/settings.json`` (or ``settings.local.json``).

    *root* is the home directory for the user layer, the worker directory for
    the project layer, or a checkout for a local layer.
    """
    name = "settings.local.json" if local else "settings.json"
    return _write_json(root / ".claude" / name, data)


def write_mcp_json(
    root: Path, servers: Mapping[str, object], *, wrapped: bool = True
) -> Path:
    """Write ``<root>/.mcp.json``, wrapped in ``mcpServers`` or flat."""
    data = {"mcpServers": dict(servers)} if wrapped else dict(servers)
    return _write_json(root / ".mcp.json", data)


def write_installed_plugins(
    home: Path, plugins: Mapping[str, Sequence[Mapping[str, object]]]
) -> Path:
    """Write the plugin registry with the fixture's ``version`` and *plugins*."""
    data = claude_home_fixture("installed_plugins.json")
    data["plugins"] = {
        key: [dict(e) for e in entries] for key, entries in plugins.items()
    }
    return _write_json(home / _REGISTRY_RELPATH, data)


def write_plugin(
    home: Path,
    plugin_id: str,
    *,
    servers: Mapping[str, object] | None = None,
    wrapped: bool = True,
    manifest: Mapping[str, object] | None = None,
    scope: str = "user",
) -> Path:
    """Install *plugin_id* under *home* and register it; return its install path.

    *servers* writes the plugin's ``.mcp.json`` (none when ``None``);
    *manifest* writes ``.claude-plugin/plugin.json``. The registry entry is the
    captured one with ``installPath`` and ``scope`` replaced, merged into any
    registry already written.
    """
    name, _, marketplace = plugin_id.partition("@")
    root = (
        home / ".claude" / "plugins" / "cache" / (marketplace or "local") / name / "1"
    )
    root.mkdir(parents=True, exist_ok=True)
    if servers is not None:
        write_mcp_json(root, servers, wrapped=wrapped)
    if manifest is not None:
        _write_json(root / ".claude-plugin" / "plugin.json", manifest)
    template = claude_home_fixture("installed_plugins.json")["plugins"]
    entry = copy.deepcopy(next(iter(template.values()))[0])
    entry.update(installPath=str(root), scope=scope)
    registry = home / _REGISTRY_RELPATH
    current = (
        json.loads(registry.read_text(encoding="utf-8")) if registry.exists() else None
    )
    plugins = {} if current is None else current["plugins"]
    plugins[plugin_id] = [entry]
    write_installed_plugins(home, plugins)
    return root


def clear_host_mcp_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the host's managed MCP config and ``CLAUDE_CONFIG_DIR`` (#4106)."""
    monkeypatch.setattr("cw.worker_profile_launch._MANAGED_MCP_PATHS", ())
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def write_skill(claude_dir: Path, name: str, description: str | None) -> Path:
    """Write ``<claude_dir>/skills/<name>/SKILL.md`` with YAML frontmatter.

    ``description=None`` omits the ``description`` key entirely.
    """
    lines = ["---", f"name: {name}"]
    if description is not None:
        dumped = yaml.safe_dump(description, default_flow_style=True, width=10**9)
        lines.append(f"description: {dumped.splitlines()[0]}")
    lines += ["---", "body", ""]
    path = claude_dir / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_command(claude_dir: Path, name: str, description: str | None) -> Path:
    """Write ``<claude_dir>/commands/<name>.md``.

    ``description=None`` writes a body with no frontmatter block at all.
    """
    if description is None:
        text = "body\n"
    else:
        dumped = yaml.safe_dump(description, default_flow_style=True, width=10**9)
        text = f"---\ndescription: {dumped.splitlines()[0]}\n---\nbody\n"
    path = claude_dir / "commands" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_context_files(
    home: Path,
    *,
    claude_md: str = "",
    local_md: str = "",
    rules: Mapping[str, str] | None = None,
) -> None:
    """Write the user-global context files under ``<home>/.claude``.

    A file is written only when its argument is non-empty, so a missing file
    can be distinguished from an empty one.
    """
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    if claude_md:
        (claude_dir / "CLAUDE.md").write_text(claude_md, encoding="utf-8")
    if local_md:
        (claude_dir / "CLAUDE.local.md").write_text(local_md, encoding="utf-8")
    for rel, text in (rules or {}).items():
        rule_path = claude_dir / "rules" / f"{rel}.md"
        rule_path.parent.mkdir(parents=True, exist_ok=True)
        rule_path.write_text(text, encoding="utf-8")


def load_teammate_capture() -> dict[str, Any]:
    """A fresh parse of the idle-teammate capture (#4597, Claude Code 2.1.358).

    Holds the Stop payloads and job states of a session whose teammates work,
    idle, or idle with something of their own still running. Values are
    redacted; no key was added, removed or retyped. ``Any`` is the captured
    external JSON being returned as written.
    """
    capture: dict[str, Any] = json.loads(_TEAMMATE_CAPTURE.read_text(encoding="utf-8"))
    return capture


def nested_subagent_job_state(moment: str) -> dict[str, Any]:
    """The job state at *moment* of the nested-subagent capture (#4597).

    That capture stores ``fan`` beside a trimmed ``job_state``; the harness
    keeps both in one file.
    """
    block = load_teammate_capture()["idle_teammate_with_running_subagent"][moment]
    return {**block["job_state"], "fan": block["fan"]}


def write_job_state(
    jobs_path: Path, short_id: str, payload: Mapping[str, object]
) -> Path:
    """Write ``<jobs_path>/<short_id>/state.json`` and return its path.

    Overwrites an existing file, so a test can change what a session waits on.
    """
    path = jobs_path / short_id / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(payload)), encoding="utf-8")
    return path


def skill_listing_record(
    content: str, skill_count: int, *, is_initial: bool = True
) -> dict[str, Any]:
    """Build the transcript record carrying a ``skill_listing`` attachment.

    ``dict[str, Any]`` is the harness's JSONL wire format being faked, the
    same type ``tests._queue_peek_helpers.make_transcript`` takes.
    """
    return {
        "type": "attachment",
        "attachment": {
            "type": "skill_listing",
            "content": content,
            "skillCount": skill_count,
            "isInitial": is_initial,
            "names": [],
            "digests": [],
        },
    }
