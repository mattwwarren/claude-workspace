"""The pure validate-and-map core of an engine round (R1, #3216).

Ordered checks; the first failure wins:

1. :func:`engine_precheck` -- HEAD is the pinned sha and the tree is untouched.
2. :func:`load_summary` -- the summary file exists and validates.
3. :func:`summary_failure` -- head, coverage and verdict/gating checks.

:func:`validate_engine_summary` runs all three and maps a good summary to the
one ``Repo Review Engine`` document. It writes nothing: the claude-native CLI
adapter (:mod:`cw.review_engine.record`) records the result in the review
workspace, and the codex lane feeds the document straight into its verdict
synthesis. Heavy module (runs git); import it by submodule path.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, NamedTuple

from cw._git import git_clean_env
from cw.models.engine_round import without_settled_echoes
from cw.review_engine.constants import FRICTION, EngineRoundFailure
from cw.review_engine.mapping import engine_document
from cw.review_engine.prior import checkpoint_for, settled_echoes
from cw.review_engine_summary_io import EngineSummaryError, load_review_engine_summary

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models.engine_round import EngineRoundInput
    from cw.models.review_engine_summary import ReviewEngineSummary
    from cw.review_findings import ReviewerFindingsDocument


class SummaryFailure(NamedTuple):
    """Why an engine round failed, and its friction line.

    ``failure_reason`` is the structured cause behind an
    ``engine_aggregation_failed`` failure (``codex_timeout``, ...), so retry
    eligibility never re-parses the friction text (#3446). ``None`` elsewhere.
    """

    reason: EngineRoundFailure
    detail: str
    failure_reason: str | None = None


class ValidatedSummary(NamedTuple):
    """A summary that passed every check, and the document it maps to."""

    summary: ReviewEngineSummary
    document: ReviewerFindingsDocument


def _git(worktree: Path, argv: list[str]) -> str:
    completed = subprocess.run(
        ["git", "-C", str(worktree), *argv],
        capture_output=True,
        check=True,
        text=True,
        env=git_clean_env(),
    )
    return completed.stdout


def engine_precheck(worktree: Path, expect_head: str) -> SummaryFailure | None:
    """HEAD must be the pinned sha and the tree must be untouched by the engine."""
    head = _git(worktree, ["rev-parse", "HEAD"]).strip()
    if head != expect_head:
        reason = EngineRoundFailure.ENGINE_HEAD_MISMATCH
        detail = FRICTION[reason].format(
            summary="-", expected=expect_head[:12], head=head[:12]
        )
        return SummaryFailure(reason, detail)
    dirty = _git(worktree, ["status", "--porcelain"]).strip()
    stat = _git(worktree, ["diff", "HEAD", "--stat"]).strip()
    if dirty or stat:
        reason = EngineRoundFailure.ENGINE_WORKTREE_MUTATED
        return SummaryFailure(reason, FRICTION[reason])
    return None


def load_summary(path: Path) -> ReviewEngineSummary | SummaryFailure:
    """The validated summary, or the failure the loader reports."""
    if not path.is_file():
        reason = EngineRoundFailure.ENGINE_NO_SUMMARY
        return SummaryFailure(reason, FRICTION[reason].format(path=str(path)))
    try:
        return load_review_engine_summary(path)
    except EngineSummaryError as exc:
        reason = EngineRoundFailure.ENGINE_SUMMARY_INVALID
        detail = FRICTION[reason].format(
            reason=str(exc.reason), field_path=exc.field_path or "-"
        )
        return SummaryFailure(reason, detail)


def summary_failure(
    summary: ReviewEngineSummary, expect_head: str
) -> SummaryFailure | None:
    """Head, coverage and gating checks on a summary that validated."""
    if summary.head_sha != expect_head:
        reason = EngineRoundFailure.ENGINE_HEAD_MISMATCH
        detail = FRICTION[reason].format(
            summary=summary.head_sha[:12],
            expected=expect_head[:12],
            head=expect_head[:12],
        )
        return SummaryFailure(reason, detail)
    if summary.coverage != "COMPLETE":
        reason = EngineRoundFailure.ENGINE_COVERAGE_INCOMPLETE
        return SummaryFailure(
            reason, FRICTION[reason].format(coverage=summary.coverage)
        )
    gating = [f for f in summary.findings if f.severity in ("MUST_FIX", "SHOULD_FIX")]
    if summary.verdict == "FAIL" and not gating:
        reason = EngineRoundFailure.ENGINE_SUMMARY_INVALID
        detail = FRICTION[reason].format(
            reason="fail_without_gating_finding", field_path="-"
        )
        return SummaryFailure(reason, detail)
    return None


def validate_engine_summary(
    path: Path, *, expect_head: str, skill: str, setup: EngineRoundInput | None = None
) -> ValidatedSummary | SummaryFailure:
    """The summary at *path* checked and mapped, or why the round failed.

    Steps 2 and 3 only; callers run :func:`engine_precheck` first, because the
    claude-native adapter and the codex lane pin HEAD at different moments.
    """
    loaded = load_summary(path)
    if isinstance(loaded, SummaryFailure):
        return loaded
    failure = summary_failure(loaded, expect_head)
    if failure is not None:
        return failure
    if setup is None:
        return ValidatedSummary(loaded, engine_document(loaded, skill))
    if setup.head != expect_head or setup.skill != skill:
        return SummaryFailure(
            EngineRoundFailure.ENGINE_SUMMARY_INVALID,
            "engine round input does not match the pinned head and skill",
        )
    acceptance_ids = [row.id for row in loaded.acceptance]
    if setup.basis.mode == "delta" and (
        len(set(acceptance_ids)) != len(acceptance_ids)
        or set(acceptance_ids) != set(setup.acceptance_ids)
    ):
        reason = EngineRoundFailure.ENGINE_SUMMARY_INVALID
        detail = FRICTION[reason].format(
            reason="acceptance_ids_changed_or_duplicated", field_path="acceptance"
        )
        return SummaryFailure(reason, detail)
    echoes = settled_echoes(setup, loaded.findings)
    screened = without_settled_echoes(loaded, echoes)
    document = engine_document(screened, skill).model_copy(
        update={"engine_review": checkpoint_for(setup, loaded, echoes)}
    )
    return ValidatedSummary(loaded, document)
