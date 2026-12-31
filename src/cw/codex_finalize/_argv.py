"""The launch policy check for the codex FINALIZE turn (#3062, RFC 0018 C3).

The argv itself comes from :func:`cw.codex_runner.build_codex_exec_argv`, the
one builder every codex stage uses (#4594): the turn runs with the MCP servers,
tools, sandbox and approval policy the developer's codex configuration selects.
The FINALIZE turn is told to write only its description files (cw pushes, creates
the PR, applies the text, arms and verifies itself), and cw verifies the checkout
after the turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_review import _inherits_exec_policy

if TYPE_CHECKING:
    from collections.abc import Sequence


class FinalizeArgvPolicyError(ValueError):
    """A FINALIZE argv is invalid or overrides host policy."""


def require_finalize_approval_argv(argv: Sequence[str]) -> None:
    """Reject a stage command that overrides host policy."""
    if not _inherits_exec_policy(argv):
        msg = "invalid codex FINALIZE command or host policy override"
        raise FinalizeArgvPolicyError(msg)
