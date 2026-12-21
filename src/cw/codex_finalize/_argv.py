"""The ``codex exec`` argv for the codex FINALIZE turn (#3062, RFC 0018 C3).

The one ``codex exec`` launch site in :mod:`cw.codex_finalize`. Its approval
policy comes from Codex.
cw passes no ``--sandbox`` (#4253): the turn runs in the sandbox the
developer's codex configuration selects. The FINALIZE turn is told to write
nothing and runs no network step (cw pushes, creates the PR, arms and
verifies itself), and cw verifies the checkout after the turn.

Fixed choices:

* ``--json`` + ``--ephemeral``: the JSONL event stream (model-capacity
  detection reads it) and no resumable session file.
* ``--output-schema`` / ``-o``: the strict three-field document, in a uuid
  scratch directory the driver owns.
* MCP: every declared server is disabled. cw supplies the ticket, the plan,
  the review artifacts and the branch facts in the prompt.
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


class FinalizeArgvPolicyError(ValueError):
    """A FINALIZE argv is invalid or overrides host policy."""


def build_finalize_argv(
    *,
    schema_path: Path,
    output_path: Path,
    model: str | None,
    reasoning_effort: str | None,
    other_servers: Sequence[str],
) -> list[str]:
    """Return the FINALIZE turn's ``codex exec`` argv (the prompt goes on stdin)."""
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


def require_finalize_approval_argv(argv: Sequence[str]) -> None:
    """Reject a stage command that overrides host policy."""
    if not _inherits_exec_policy(argv):
        msg = "invalid codex FINALIZE command or host policy override"
        raise FinalizeArgvPolicyError(msg)
