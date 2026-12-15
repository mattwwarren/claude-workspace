"""The write-capable ``codex exec`` argv for the codex IMPL turn (#3061, RFC 0018 C2).

The one ``codex exec`` launch site in :mod:`cw.codex_impl`. Its approval
policy comes from the shared seam (:func:`cw.codex_review._exec_policy_argv`).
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

from typing import TYPE_CHECKING, Final

from cw.codex_review import (
    _AUDIT_ARGV_FLAGS,
    _exec_policy_argv,
    _reasoning_effort_argv,
)
from cw.tracker_io._argv import _disable_others

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_EXEC_PREFIX_WIDTH: Final = 2


class ImplArgvPolicyError(ValueError):
    """An IMPL argv does not carry exactly one headless approval override."""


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


def require_impl_approval_argv(argv: Sequence[str]) -> None:
    """Refuse any IMPL argv that does not carry the seam's approval override.

    The seam's ``-c approval_policy=never`` pair must follow ``codex exec``
    contiguously and ``approval_policy=never`` must appear once, so a missing
    or duplicated approval override cannot reach the launch. cw chooses no
    sandbox (#4253), so no sandbox flag is checked here.
    """
    policy = tuple(_exec_policy_argv())
    start = _EXEC_PREFIX_WIDTH
    if (
        tuple(argv[start : start + len(policy)]) != policy
        or list(argv).count(policy[-1]) != 1
    ):
        msg = "codex IMPL argv does not carry exactly one approval_policy=never"
        raise ImplArgvPolicyError(msg)
