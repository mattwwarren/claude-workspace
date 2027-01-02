"""The one-turn engine round of a codex review lane (#4332, RFC 0025 A1).

A skill with no ``cw-engine.json`` runs as one ``codex exec`` turn: codex reads
the materialized ``SKILL.md`` and follows it, spawning whatever sub-agents the
skill asks for, and the skill writes ``summary.json`` itself. cw only brackets
the turn with the read-only guard and leaves validation of the summary to the
shared core (:mod:`cw.review_engine.validate`); it authors no summary field.

The surrounding session reads the ticket and returns a delivery report bound
to the validated summary. The engine itself never posts.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ConfigDict, Field

from cw._git import run_git
from cw.bindings_block import bindings_block_for, tickets_on_github
from cw.codex_review._roles import (
    _process_failure_reason,
    _role_message_detail,
    _run_codex_with_audit_degrade,
)
from cw.codex_review._session_prompt import render_engine_prompt
from cw.codex_runner import _read_output_file, build_codex_exec_argv, engine_tmpdir
from cw.config import state_dir
from cw.models.bindings import Harness
from cw.models.enums import Stage
from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_review._post_report import PostReportFields
from cw.read_only_guard import ENGINE_TURN_ROLE
from cw.review_engine.constants import (
    ENGINE_PREAMBLE,
    ENGINE_SCRATCH_UNAVAILABLE,
    ENGINE_SKILL_INSTRUCTION,
    FRICTION,
    EngineRoundFailure,
)
from cw.review_engine.validate import SummaryFailure

if TYPE_CHECKING:
    from cw.codex_review._role_persist import StreamKeepingRunner
    from cw.codex_review._session_round import SessionRound
    from cw.read_only_guard import TurnOwner


class EngineTurnReport(PostReportFields):
    """The session's answer, separate from the skill's on-disk summary."""

    model_config = ConfigDict(extra="forbid")
    reviewed_sha: str
    ticket_read_error: str | None
    summary_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")


def _turn_failure(reason: str, message: str = "") -> SummaryFailure:
    """The ``engine_turn_failed`` failure for a launch, process or report error.

    The reason rides on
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
    """Share the schema and report with Snap Codex outside checkout and Git data."""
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
        # Use the role runner's state tree because Snap has a private /tmp.
        # Check before mkdir, then allocate a fresh mode-0700 child atomically.
        root = (state_dir() / "codex-review").resolve()
        if any(root.is_relative_to(path) for path in excluded):
            return None
        root.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix="cw-engine-", dir=str(root))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def run_codex_engine_turn(
    *,
    runner: StreamKeepingRunner,
    worktree: Path,
    session_round: SessionRound,
    reviewed_sha: str,
    round_id: str,
    skill: str,
    skill_md: Path,
    args_line: str,
    delta_instructions: str,
    model: str | None,
    reasoning_effort: str | None,
    timeout_seconds: int | None,
    owner: TurnOwner,
) -> SummaryFailure | None:
    """Run the skill as one guarded codex turn; ``None`` when codex exited cleanly.

    The session returns its report through the private scratch directory.
    A timed-out or non-zero turn is ``engine_turn_failed``
    whether or not it wrote a summary. The turn runs under *owner*'s read-only
    guard as ``engine-turn``; a refusal raises ``ReadOnlyTurnRefusedError`` to
    the caller.
    """
    scratch = _private_scratch(worktree)
    if scratch is None:
        return _turn_failure(ENGINE_SCRATCH_UNAVAILABLE)
    invocation = (
        f"{ENGINE_PREAMBLE}\n\n"
        f"{ENGINE_SKILL_INSTRUCTION.format(skill_md=skill_md)}\n\n"
        f"scratch_dir={scratch.name}\n\n"
        f"{args_line}{delta_instructions}"
    )
    with scratch:
        client = session_round.client
        ticket_id = session_round.task.ticket_id
        prompt = render_engine_prompt(
            ticket_id=ticket_id,
            client_name=client.name,
            reviewed_sha=reviewed_sha,
            skill=skill,
            round_id=round_id,
            invocation=invocation,
            posted=session_round.posts.ids,
            github=tickets_on_github(client),
            bindings_block=bindings_block_for(
                client, Harness.CODEX, ticket_id, stage=Stage.REVIEW
            ),
        )
        directory = Path(scratch.name)
        schema_path = directory / "schema.json"
        schema = to_openai_strict_schema(EngineTurnReport.model_json_schema())
        try:
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
        except OSError:
            return _turn_failure(ENGINE_SCRATCH_UNAVAILABLE)
        argv = build_codex_exec_argv(
            model=model,
            reasoning_effort=reasoning_effort,
            add_dir=scratch.name,
            schema_path=schema_path,
            output_path=directory / "output.json",
        )
        token = engine_tmpdir.set(directory)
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
            # TimeoutExpired skips the runner's -o read. Keep any completed
            # report before scratch cleanup, even when guard.verify refused.
            kept = runner.kept
            if kept and kept.result.timed_out and not kept.result.output_file_content:
                kept.result.output_file_content = _read_output_file(kept.argv)
    if result.timed_out or result.returncode != 0:
        return _turn_failure(
            _process_failure_reason(result), _role_message_detail(result)
        )
    return None
