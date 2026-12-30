"""claude-workspace: Multi-session workspace orchestrator for Claude Code."""

from importlib.metadata import PackageNotFoundError, version
from typing import Final

#: ``__version__`` of a source tree with no installed distribution.
UNKNOWN_VERSION: Final = "0.0.0+unknown"


def _resolve_version() -> str:
    """Single source of truth: the installed distribution's version (built from
    pyproject.toml). Never hardcode here — it drifts (see v1.1.1)."""
    try:
        return version("claude-workspace")
    except PackageNotFoundError:  # running from a source tree with no installed dist
        return UNKNOWN_VERSION


__version__ = _resolve_version()
