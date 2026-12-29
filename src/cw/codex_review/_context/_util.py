"""Shared optional-file read primitive for the prompt-context submodules.

A dependency-free leaf module rather than a member of any one concern:
``_agent_spec``, ``_sensitive_files``, ``_repo_config`` and ``core`` all read
optional repo files this way, and folding the helper into one of them would
make the other three depend on that one's concern.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cw.codex_review._context._default_branch_config import ReviewConfigSource


def _load_optional_text(path: Path) -> str | None:
    """Return *path*'s text, or ``None`` if absent/unreadable/not UTF-8."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_input(source: Path | ReviewConfigSource, relpath: str) -> str | None:
    """Review passes supply a pinned source. Plan and doctor inspect local files."""
    if isinstance(source, Path):
        return _load_optional_text(source / relpath)
    return source.read(relpath)


def _read_pyproject(source: Path | ReviewConfigSource) -> dict[str, Any] | None:
    raw = _read_input(source, "pyproject.toml")
    if raw is None:
        return None
    try:
        return tomllib.loads(raw)
    except tomllib.TOMLDecodeError:
        return None
