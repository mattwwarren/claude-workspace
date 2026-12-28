"""The launch policy check for the codex IMPL turn (#3061, RFC 0018 C2).

The argv itself comes from :func:`cw.codex_runner.build_codex_exec_argv`, the
one builder every codex stage uses (#4594): the turn runs with the MCP servers,
tools, sandbox and approval policy the developer's codex configuration selects.
The IMPL turn edits files in the ticket worktree, and cw does everything else
(stage, gate, commit, push).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_review import _inherits_exec_policy

if TYPE_CHECKING:
    from collections.abc import Sequence


class ImplArgvPolicyError(ValueError):
    """An IMPL argv is invalid or overrides host policy."""


def require_impl_approval_argv(argv: Sequence[str]) -> None:
    """Reject a stage command that overrides host policy."""
    if not _inherits_exec_policy(argv):
        msg = "invalid codex IMPL command or host policy override"
        raise ImplArgvPolicyError(msg)
