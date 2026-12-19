"""The one-turn engine round of a codex review lane (#4332, RFC 0025 A1).

A skill with no ``cw-engine.json`` runs as one ``codex exec`` turn: codex reads
the materialized ``SKILL.md`` and follows it, spawning whatever sub-agents the
skill asks for, and the skill writes ``summary.json`` itself. cw only brackets
the turn with the read-only guard and leaves validation of the summary to the
shared core (:mod:`cw.review_engine.validate`); it authors no summary field.

A sibling of :mod:`cw.codex_review._engine_aggregate`, not a part of it: the
aggregator needs an output schema and writes the summary
itself, so it is deleted with the manifest path while this turn stays.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from cw._git import run_git
from cw.codex_review._roles import (
    _build_generic_codex_argv,
    _process_failure_reason,
    _role_message_detail,
    _run_codex_with_audit_degrade,
)
from cw.codex_runner import engine_tmpdir
from cw.read_only_guard import ENGINE_TURN_ROLE
from cw.review_engine.constants import (
    ENGINE_PREAMBLE,
    ENGINE_SKILL_INSTRUCTION,
    FRICTION,
    EngineRoundFailure,
)
from cw.review_engine.validate import SummaryFailure

if TYPE_CHECKING:
    from cw.codex_runner import CodexRunner
    from cw.read_only_guard import TurnOwner


def _turn_failure(reason: str, message: str = "") -> SummaryFailure:
    """The ``engine_turn_failed`` failure for a process failure *reason*.

    *reason* is :func:`~cw.codex_review._roles._process_failure_reason` of a
    failed turn or engine_scratch_unavailable before launch. It rides on
    ``failure_reason`` so retry eligibility never re-parses the
    friction text. Codex's own failure *message* (#4171) follows the friction
    line when there is one.
    """
    failure = EngineRoundFailure.ENGINE_TURN_FAILED
    detail = FRICTION[failure].format(reason=reason)
    if message:
        detail = f"{detail} {message}"
    return SummaryFailure(failure, detail, failure_reason=reason)


def _private_scratch(worktree: Path) -> tempfile.TemporaryDirectory[str] | None:
    """Avoid the worker's checkout-local TMPDIR, even for linked worktrees."""
    try:
        result = run_git(
            ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            cwd=worktree,
            capture_output=True,
            check=True,
            timeout=10,
        )
        git_dir, common = result.stdout.splitlines()
        excluded = [
            p.resolve(strict=True) for p in (worktree, Path(git_dir), Path(common))
        ]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    # TemporaryDirectory creates a random private child atomically.
    for parent in (Path("/var/tmp"), Path("/tmp")):  # noqa: S108
        try:
            root = parent.resolve(strict=True)
            if not any(root.is_relative_to(path) for path in excluded):
                return tempfile.TemporaryDirectory(prefix="cw-engine-", dir=str(root))
        except (OSError, RuntimeError):
            continue
    return None


def run_codex_engine_turn(
    *,
    runner: CodexRunner,
    worktree: Path,
    skill_md: Path,
    args_line: str,
    delta_instructions: str,
    model: str | None,
    reasoning_effort: str | None,
    timeout_seconds: int | None,
    owner: TurnOwner,
) -> SummaryFailure | None:
    """Run the skill as one guarded codex turn; ``None`` when codex exited cleanly.

    The prompt is the engine preamble, the one-line instruction naming
    *skill_md*, the private scratch path and the args line, followed by
    any *delta_instructions*. The argv carries no output schema or ``-o`` file.
    A timed-out or non-zero turn is ``engine_turn_failed``
    whether or not it wrote a summary. The turn runs under *owner*'s read-only
    guard as ``engine-turn``; a refusal raises ``ReadOnlyTurnRefusedError`` to
    the caller.
    """
    scratch = _private_scratch(worktree)
    if scratch is None:
        return _turn_failure("engine_scratch_unavailable")
    prompt = (
        f"{ENGINE_PREAMBLE}\n\n"
        f"{ENGINE_SKILL_INSTRUCTION.format(skill_md=skill_md)}\n\n"
        f"scratch_dir={scratch.name}\n\n"
        f"{args_line}{delta_instructions}"
    )
    argv = _build_generic_codex_argv(model=model, reasoning_effort=reasoning_effort)
    argv.extend(["--add-dir", scratch.name])
    with scratch:
        token = engine_tmpdir.set(Path(scratch.name))
        try:
            result, _argv = _run_codex_with_audit_degrade(
                runner,
                worktree,
                argv,
                timeout_seconds,
                prompt,
                guard=owner.guard(worktree, ENGINE_TURN_ROLE),
            )
        finally:
            engine_tmpdir.reset(token)
    if result.timed_out or result.returncode != 0:
        return _turn_failure(
            _process_failure_reason(result), _role_message_detail(result)
        )
    return None
