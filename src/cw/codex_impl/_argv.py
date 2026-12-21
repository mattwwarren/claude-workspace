"""The write-capable ``codex exec`` argv for the codex IMPL turn (#3061, RFC 0018 C2).

The one ``codex exec`` launch site in :mod:`cw.codex_impl`. Its approval
policy comes from Codex.
cw passes no ``--sandbox`` (#4253): the IMPL turn edits files in the ticket
worktree under the sandbox the developer's codex configuration selects, and cw
does everything else (stage, gate, commit, push).

Fixed choices:

* ``--json`` + ``--ephemeral``: the JSONL event stream (model-capacity
  detection reads it) and no resumable session file.
* ``--output-schema`` / ``-o``: the strict ``{sentinel}`` document, in a uuid
  scratch directory the driver owns.
* No ``--skip-git-repo-check``: the turn runs in the ticket worktree.
* MCP: ticket text comes from the stage-entry snapshot on every tracker (the
  courier refresh is a separate turn in ``cw.tracker_io``), so no MCP server
  is enabled and every declared server is disabled.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_review import (
    _AUDIT_ARGV_FLAGS,
    _inherits_exec_policy,
    _reasoning_effort_argv,
)
from cw.tracker_io._argv import _disable_others

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class ImplArgvPolicyError(ValueError):
    """An IMPL argv is invalid or overrides host policy."""


def build_impl_argv(
    *,
    schema_path: Path,
    output_path: Path,
    model: str | None,
    reasoning_effort: str | None,
    other_servers: Sequence[str],
) -> list[str]:
    """Return the IMPL turn's ``codex exec`` argv (the prompt goes on stdin).

    Raises :class:`~cw.tracker_io.TrackerIoConfigError` when a declared MCP
    server name cannot be disabled by a ``-c`` override.
    """
    argv = [
        "codex",
        "exec",
        *_AUDIT_ARGV_FLAGS,
        *_reasoning_effort_argv(reasoning_effort),
        *_disable_others("", other_servers),
        "--output-schema",
        str(schema_path),
        "-o",
        str(output_path),
    ]
    if model:
        argv += ["-m", model]
    return argv


def require_impl_approval_argv(argv: Sequence[str]) -> None:
    """Reject a stage command that overrides host policy."""
    if not _inherits_exec_policy(argv):
        msg = "invalid codex IMPL command or host policy override"
        raise ImplArgvPolicyError(msg)
