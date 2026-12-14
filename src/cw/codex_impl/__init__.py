"""The codex IMPL executor (#3061, RFC 0018 C2).

One write-capable ``codex exec`` turn edits the ticket worktree and returns a
framed sentinel; it never stages, commits or pushes. cw, outside the turn, does
everything else: the file fence and growth guard, gate 1 (empty diff), gate 2
(plan scope conformance), the repo's quality gates, gate 4 (ruff and mypy on
the touched Python files, #3531), the one commit (carrying
the ``Auto-Dev-Stage: impl-complete`` trailer), the push and tip verification,
the cw-stamped sentinel, the stage events and the completion door.

Modules: :mod:`._argv` (the launch site), :mod:`._prompt` (the rendered prompt
and its injected sections), :mod:`._result` (the turn document, the stamper,
blocked results and the commit message), :mod:`._resume` (the resume prompt note
and the advance sentinel), :mod:`._post` (the early and final result stamping),
:mod:`cw.stage_verification.impl_resume` (the re-entry classification, staleness
check and merge adoption, #3529),
:mod:`cw.stage_verification.impl_plan_pin` (the pin and restore of
``.cw/plan.md`` around the turn, #3920), :mod:`cw.stage_verification.impl_gates`
(the guards, gates and
breach mappers), :mod:`cw.stage_verification.impl_feedback` (the live-PR bind and the
default-branch
merge), :mod:`._type_gate` (gate 4's command runs, with its harness-neutral pieces
in :mod:`cw.stage_verification.impl_type_gate`), :mod:`._pre_turn` (the guards,
the file fence, the prompt assembly, the baseline and the conflict merge),
:mod:`._post_turn` (the post-turn gates, the commit and the push),
:mod:`._gate_repair` (the one repair turn after a repairable gate refusal,
RFC 0024 D-I2, #4248), :mod:`._reapply` (the re-apply of a refused attempt's
preserved edits before the turn, RFC 0024 I2, #4252) and :mod:`._run` (the
turn and the ordered flow, :func:`run_impl_stage_and_complete`).
It composes the stage-neutral :mod:`cw.codex_fix_loop` primitives and calls
neither ``_run_fix_and_commit`` nor ``_commit_fix_cycle``.
"""

from __future__ import annotations

from cw.codex_impl._argv import (
    ImplArgvPolicyError,
    build_impl_argv,
    require_impl_approval_argv,
)
from cw.codex_impl._prompt import render_impl_prompt
from cw.codex_impl._result import (
    IMPL_COMPLETE_TRAILER,
    IMPL_NOT_PUSHED,
    IMPL_STAGE_COMPLETE,
    IMPL_STATUSES,
)
from cw.codex_impl._run import run_impl_stage_and_complete
from cw.stage_verification.impl_block import (
    IMPL_BLOCKED,
    IMPL_FAILED,
    PLAN_MISSING,
)

__all__ = [
    "IMPL_BLOCKED",
    "IMPL_COMPLETE_TRAILER",
    "IMPL_FAILED",
    "IMPL_NOT_PUSHED",
    "IMPL_STAGE_COMPLETE",
    "IMPL_STATUSES",
    "PLAN_MISSING",
    "ImplArgvPolicyError",
    "build_impl_argv",
    "render_impl_prompt",
    "require_impl_approval_argv",
    "run_impl_stage_and_complete",
]
