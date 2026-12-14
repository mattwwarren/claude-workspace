"""The ``codex exec`` argv for the codex FINALIZE turn (#3062, RFC 0018 C3).

The one ``codex exec`` launch site in :mod:`cw.codex_finalize`. Its approval
policy comes from the shared seam (:func:`cw.codex_review._exec_policy_argv`).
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
    _exec_policy_argv,
    _reasoning_effort_argv,
)
from cw.tracker_io._argv import _disable_others

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class FinalizeArgvPolicyError(ValueError):
    """A FINALIZE argv does not carry exactly one headless approval override."""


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
        *_exec_policy_argv(),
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
    """Refuse any FINALIZE argv that does not carry the seam's approval override.

    The seam's ``-c approval_policy=never`` pair must follow ``codex exec``
    contiguously and ``approval_policy=never`` must appear once, so a missing
    or duplicated approval override cannot reach the launch. cw chooses no
    sandbox (#4253), so no sandbox flag is checked here.
    """
    policy = tuple(_exec_policy_argv())
    if tuple(argv[2 : 2 + len(policy)]) != policy or list(argv).count(policy[-1]) != 1:
        msg = "codex FINALIZE argv does not carry exactly one approval_policy=never"
        raise FinalizeArgvPolicyError(msg)
