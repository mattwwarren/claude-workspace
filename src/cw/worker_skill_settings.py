"""Narrow a profiled claude-native worker's skills and plugins (RFC 0022 P4, #4107).

One seam, :func:`worker_skill_settings`, returns the settings keys a
claude-native DAEMON worker in a linked git worktree writes into its
``.claude/settings.local.json``. The spawn merges them in. ``cw doctor`` reads
the same operator files through :func:`read_operator_sources`, so its row
reports the read the spawn makes.

It returns ``{}`` (the spawn writes nothing new) when the lane has no resolved
profile, the session is an orchestrator or ORCHESTRATE, the checkout is not a
linked worktree, or an operator file cannot be read. It never loosens a value
the operator set (D-P3), and it never writes a plugin ``true``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from cw.claude_settings import SettingsReadFailure, parse_enabled_plugins, read_settings
from cw.models.bindings import Harness
from cw.models.enums.session import SessionPurpose
from cw.worker_profile import resolve_worker_profile

if TYPE_CHECKING:
    from cw.models.client import ClientConfig
    from cw.worker_profile import ResolvedWorkerProfile

logger = logging.getLogger(__name__)


class SkillOverride(StrEnum):
    """The closed ``skillOverrides`` vocabulary Claude Code owns."""

    ON = "on"
    NAME_ONLY = "name-only"
    USER_INVOCABLE_ONLY = "user-invocable-only"
    OFF = "off"


# Strictness rank: a higher value hides more. The ceiling keeps the stricter one.
_STRICTNESS: Final[dict[SkillOverride, int]] = {
    SkillOverride.ON: 0,
    SkillOverride.NAME_ONLY: 1,
    SkillOverride.USER_INVOCABLE_ONLY: 2,
    SkillOverride.OFF: 3,
}

# Pipeline names, defined once. They set a floor for user-level names only; a
# repo-owned name is never overridden. Prompt-invoked names are the ones a spawn
# prompt starts with ``/name`` (``user-invocable-only`` still allows that).
PROMPT_INVOKED_SKILLS: Final[frozenset[str]] = frozenset(
    {
        "auto-dev-plan",
        "auto-dev-impl",
        "auto-dev-review",
        "auto-dev-finalize",
        "address-review",
    }
)
# Name-invoked names stay listed bare, so the Skill tool still reaches them.
NAME_INVOKED_SKILLS: Final[frozenset[str]] = frozenset(
    {"prep-pr", "review", "auto-dev-intake"}
)

BUILTIN_PLUGIN_ID: Final = "cc-plugin-plugin-authoring@builtin"

_OVERRIDES_KEY: Final = "skillOverrides"
_ENABLED_KEY: Final = "enabledPlugins"
_SHAPE_OVERRIDES: Final = "skillOverrides shape not recognized"
_SHAPE_ENABLED: Final = "enabledPlugins shape not recognized"
_SHAPE_REGISTRY: Final = "installed_plugins.json shape not recognized"
_SYNCED_BLOCKED: Final = "blocked"


@dataclass(frozen=True)
class SourceReadFailure:
    """The first operator file that could not be read, with a closed reason label."""

    source: Path
    reason: str


@dataclass(frozen=True)
class OperatorSources:
    """What the operator's own files say: overrides, known plugins, install dirs."""

    overrides: dict[str, SkillOverride]
    plugin_ids: frozenset[str]
    install_paths: dict[str, tuple[Path, ...]]


def _stricter(current: SkillOverride | None, floor: SkillOverride) -> SkillOverride:
    if current is None or _STRICTNESS[floor] > _STRICTNESS[current]:
        return floor
    return current


def _parse_overrides(data: dict[str, object]) -> dict[str, SkillOverride] | None:
    if _OVERRIDES_KEY not in data:
        return {}
    raw = data[_OVERRIDES_KEY]
    if not isinstance(raw, dict):
        return None
    parsed: dict[str, SkillOverride] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not isinstance(value, str):
            return None
        try:
            parsed[name] = SkillOverride(value)
        except ValueError:
            return None
    return parsed


def _registry_paths(registry: dict[str, object]) -> dict[str, tuple[Path, ...]] | None:
    """Map each registry plugin id to its ``installPath`` dirs, or None if odd."""
    plugins = registry.get("plugins", {})
    if not isinstance(plugins, dict):
        return None
    paths: dict[str, tuple[Path, ...]] = {}
    for plugin_id, entries in plugins.items():
        if not isinstance(plugin_id, str) or not isinstance(entries, list):
            return None
        install: list[Path] = []
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            raw_path = entry.get("installPath")
            if isinstance(raw_path, str):
                install.append(Path(raw_path))
        paths[plugin_id] = tuple(install)
    return paths


def _read_settings_file(
    path: Path, overrides: dict[str, SkillOverride], enabled_ids: set[str]
) -> SourceReadFailure | None:
    """Fold one settings file into the accumulators; a failure names the file."""
    data = read_settings(path)
    if isinstance(data, SettingsReadFailure):
        return None if data.missing else SourceReadFailure(path, data.reason)
    parsed = _parse_overrides(data)
    if parsed is None:
        return SourceReadFailure(path, _SHAPE_OVERRIDES)
    for name, value in parsed.items():
        overrides[name] = _stricter(overrides.get(name), value)
    if _ENABLED_KEY in data:
        enabled = parse_enabled_plugins(data[_ENABLED_KEY])
        if enabled is None:
            return SourceReadFailure(path, _SHAPE_ENABLED)
        enabled_ids.update(enabled)
    return None


def read_operator_sources(project_root: Path) -> OperatorSources | SourceReadFailure:
    """Read the three operator settings files and the plugin registry, fail open.

    The one loader for the spawn and for ``cw doctor``. A missing file is fine;
    an unreadable or unrecognized one returns a :class:`SourceReadFailure` with
    the path and a closed reason label, never file content.
    """
    claude_home = Path.home() / ".claude"
    overrides: dict[str, SkillOverride] = {}
    enabled_ids: set[str] = set()
    settings_paths = (
        claude_home / "settings.json",
        claude_home / "settings.local.json",
        project_root / ".claude" / "settings.json",
    )
    for path in settings_paths:
        failure = _read_settings_file(path, overrides, enabled_ids)
        if failure is not None:
            return failure

    registry_path = claude_home / "plugins" / "installed_plugins.json"
    registry = read_settings(registry_path)
    if isinstance(registry, SettingsReadFailure):
        if not registry.missing:
            return SourceReadFailure(registry_path, registry.reason)
        registry = {}
    install_paths = _registry_paths(registry)
    if install_paths is None:
        return SourceReadFailure(registry_path, _SHAPE_REGISTRY)

    plugin_ids = frozenset({*enabled_ids, *install_paths, BUILTIN_PLUGIN_ID})
    return OperatorSources(overrides, plugin_ids, install_paths)


def _skill_keys(root: Path) -> set[str]:
    """Skill dir names and command keys (``stem`` or ``dir:stem``) under *root*."""
    keys: set[str] = set()
    skills = root / "skills"
    if skills.is_dir():
        keys.update(path.parent.name for path in skills.glob("*/SKILL.md"))
    commands = root / "commands"
    if commands.is_dir():
        for path in commands.rglob("*.md"):
            keys.add(":".join(path.relative_to(commands).with_suffix("").parts))
    return keys


def _floor(name: str) -> SkillOverride:
    if name in PROMPT_INVOKED_SKILLS:
        return SkillOverride.USER_INVOCABLE_ONLY
    if name in NAME_INVOKED_SKILLS:
        return SkillOverride.NAME_ONLY
    return SkillOverride.OFF


def _skill_overrides(
    sources: OperatorSources, worktree: Path
) -> dict[str, SkillOverride]:
    """Carry every operator entry; raise each user-only name to its floor."""
    repo_names = _skill_keys(worktree / ".claude")
    user_names = _skill_keys(Path.home() / ".claude")
    overrides = dict(sources.overrides)
    for name in user_names - repo_names:
        overrides[name] = _stricter(overrides.get(name), _floor(name))
    return overrides


def _hook_bearing(install_dirs: tuple[Path, ...]) -> bool:
    """True when an install dir has ``hooks/hooks.json`` or a manifest ``hooks`` key.

    An existence read that fails open: an unreadable directory or manifest leaves
    the plugin unmarked and never raises.
    """
    for root in install_dirs:
        try:
            if (root / "hooks" / "hooks.json").is_file():
                return True
            manifest = json.loads(
                (root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and "hooks" in manifest:
            return True
    return False


def _plugin_writes(
    sources: OperatorSources, profile: ResolvedWorkerProfile
) -> dict[str, bool]:
    """``False`` for every known plugin the profile does not keep. Never ``True``."""
    keep = set(profile.plugins)
    return dict.fromkeys(sorted(sources.plugin_ids - keep), False)


def _describe_disabled(writes: dict[str, bool], sources: OperatorSources) -> str:
    if not writes:
        return "none"
    parts = []
    for plugin_id in writes:
        marked = _hook_bearing(sources.install_paths.get(plugin_id, ()))
        parts.append(f"{plugin_id} (hooks)" if marked else plugin_id)
    return ", ".join(parts)


def _is_linked_worktree(client: ClientConfig, worktree: Path) -> bool:
    """A git linked worktree (``.git`` is a file) that is not a primary checkout."""
    if not (worktree / ".git").is_file():
        return False
    primaries = {client.workspace_path.resolve()}
    if client.repo_path is not None:
        primaries.add(client.repo_path.resolve())
    return worktree.resolve() not in primaries


def worker_skill_settings(
    client: ClientConfig,
    lane: str | None,
    worktree: Path,
    *,
    purpose: SessionPurpose,
    orchestrator: bool,
) -> dict[str, object]:
    """The settings keys to merge into a worker's ``settings.local.json``.

    Returns ``{}`` on any gate. Otherwise the five keys: the bundled-skill and
    claude.ai sync switches, the ceiling ``skillOverrides``, and ``enabledPlugins``
    with ``false`` for each known plugin the profile does not keep.
    """
    if orchestrator or purpose is SessionPurpose.ORCHESTRATE:
        return {}
    profile = resolve_worker_profile(client, lane, Harness.CLAUDE_NATIVE)
    if profile is None or not _is_linked_worktree(client, worktree):
        return {}
    where = (client.name, lane, worktree)
    sources = read_operator_sources(worktree)
    if isinstance(sources, SourceReadFailure):
        logger.warning(
            "worker profile narrowing skipped: client=%s lane=%s worktree=%s "
            "source=%s reason=%s",
            *where,
            sources.source,
            sources.reason,
        )
        return {}
    unmatched = sorted(set(profile.plugins) - sources.plugin_ids)
    if unmatched:
        logger.warning(
            "worker profile names unknown plugins: client=%s lane=%s worktree=%s "
            "unmatched=%s",
            *where,
            ", ".join(unmatched),
        )
    writes = _plugin_writes(sources, profile)
    logger.info(
        "worker profile narrowing: client=%s lane=%s worktree=%s "
        "disabled_plugins=%s synced_claude_ai_plugins=%s",
        *where,
        _describe_disabled(writes, sources),
        _SYNCED_BLOCKED,
    )
    return {
        "disableBundledSkills": True,
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        "skillOverrides": _skill_overrides(sources, worktree),
        _ENABLED_KEY: writes,
    }
