"""No-op stand-ins for the worker guard hook commands #4596 removed (RFC 0028 G1).

A worker started before the upgrade keeps the ``settings.local.json`` it was
spawned with and runs these names on every matching tool call. An unknown
command exits 2, which Claude Code reads as "block this call", so each name
still resolves, hidden, and exits 0. They read no input and load no config.
"""

from __future__ import annotations

from cw.cli._base import main

__all__ = [
    "background_tool_guard_pre",
    "guard_busy_wait",
    "guard_cwd",
    "guard_git_stash",
    "guard_hook_install",
    "guard_host_kill",
]


@main.command(name="background-tool-guard-pre", hidden=True)
def background_tool_guard_pre() -> None:
    """Retired (#4596): does nothing and exits 0."""


@main.command(name="guard-busy-wait", hidden=True)
def guard_busy_wait() -> None:
    """Retired (#4596): does nothing and exits 0."""


@main.command(name="guard-cwd", hidden=True)
def guard_cwd() -> None:
    """Retired (#4596): does nothing and exits 0."""


@main.command(name="guard-git-stash", hidden=True)
def guard_git_stash() -> None:
    """Retired (#4596): does nothing and exits 0."""


@main.command(name="guard-hook-install", hidden=True)
def guard_hook_install() -> None:
    """Retired (#4596): does nothing and exits 0."""


@main.command(name="guard-host-kill", hidden=True)
def guard_host_kill() -> None:
    """Retired (#4596): does nothing and exits 0."""
