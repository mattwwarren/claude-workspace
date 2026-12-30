"""The launch policy check for the codex PLAN turn (#3060, RFC 0018 C1).

The argv itself comes from :func:`cw.codex_runner.build_codex_exec_argv`, the
one builder every codex stage uses (#4594): the turn runs with the MCP servers,
tools, sandbox and approval policy the developer's codex configuration selects.
The PLAN turn is told to write only the draft and its questions file (#4601), and
cw verifies the checkout after the turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_review import _inherits_exec_policy

if TYPE_CHECKING:
    from collections.abc import Sequence


class PlanArgvPolicyError(ValueError):
    """A PLAN argv is invalid or overrides host policy."""


def require_plan_approval_argv(argv: Sequence[str]) -> None:
    """Reject a stage command that overrides host policy."""
    if not _inherits_exec_policy(argv):
        msg = "invalid codex PLAN command or host policy override"
        raise PlanArgvPolicyError(msg)
