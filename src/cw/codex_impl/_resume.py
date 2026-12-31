"""The codex IMPL re-entry glue: the resume note and the advance sentinel (#3529).

:func:`resume_note` is the body of the ``Resume (existing branch work)`` prompt
section: where HEAD is, the commits already on the branch, why the guard judged it
stale, and the files of an adopted unconcluded merge. It lists no ticket comment:
the turn reads the ticket and its comments itself (#4602).
:func:`advance_payload` is the cw-built sentinel for the ``advance`` disposition,
where no turn runs: it vouches for nothing, so its health is as pessimistic as
that of the git-synthesised result the removed local executor built
(``local_runner.synthesize_git_result``, #3995).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from cw.auto_dev_result import Health
from cw.codex_impl._result import IMPL_STAGE_COMPLETE

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cw.branch_git_facts import GitFacts
    from cw.stage_verification.impl_resume import ReentryPlan

_MAX_LISTED_COMMITS: Final = 20
_SHA_PREFIX_CHARS: Final = 12
#: A complete branch on a tracker where cw completes nothing without a turn (#4602).
_FORMER_ADVANCE_NOTE: Final = (
    "HEAD is already marked impl-complete. On this tracker cw does not complete "
    "the stage without a turn, so read the ticket and change files only where the "
    "approved plan's work is not in place. If it is all in place, changing nothing "
    "is a valid completion."
)


def _commit_lines(commits: tuple[str, ...]) -> str:
    shown = [f"- {sha[:_SHA_PREFIX_CHARS]}" for sha in commits[:_MAX_LISTED_COMMITS]]
    extra = len(commits) - _MAX_LISTED_COMMITS
    if extra > 0:
        shown.append(f"- ... and {extra} more")
    return "\n".join(shown)


def resume_note(plan: ReentryPlan, facts: GitFacts, branch_files: Iterable[str]) -> str:
    """The resume section body: HEAD, the commits and files already on the branch."""
    entry = plan.entry
    head = entry.head_sha if entry is not None else (facts["commits"] or [""])[0]
    commits = entry.commits if entry is not None else tuple(facts["commits"])
    lines = [f"This branch already carries work. HEAD is {head}."]
    if commits:
        lines += [
            "Commits already on the branch (newest first):",
            _commit_lines(commits),
        ]
    files = sorted(branch_files)
    if files:
        lines += ["Files the branch already changes:", *(f"- {f}" for f in files)]
    lines.append(
        "Continue on top of them: do not reset, amend or rewrite them, and do "
        "not repeat work they already hold."
    )
    staleness = plan.staleness
    if staleness is not None and staleness.stale:
        why = ", ".join(staleness.reasons)
        lines.append(f"Why the earlier completion no longer stands: {why}.")
    if plan.former_advance:
        lines.append(_FORMER_ADVANCE_NOTE)
    if plan.merge is not None:
        conflicted = "\n".join(
            f"- {path}" for path in sorted(plan.merge.outcome.conflicted)
        )
        lines += [
            "An unconcluded merge of the default branch was left in the worktree "
            f"(MERGE_HEAD {plan.merge.merge_head[:_SHA_PREFIX_CHARS]}). It "
            "conflicts in:",
            conflicted or "- (no conflicted paths remain)",
            "Resolve them (edit the files; do not commit, stage or abort). cw "
            "concludes the merge with its one commit.",
        ]
    return "\n".join(lines)


def advance_payload(facts: GitFacts) -> dict[str, Any]:
    """The cw-built sentinel for an advance: no turn ran, so nothing is vouched for."""
    health = Health(
        lowest_agent_confidence="MEDIUM",
        any_incomplete_risk=True,
        recommendation="EXIT_FOR_HUMAN_REVIEW",
    )
    return {
        "status": IMPL_STAGE_COMPLETE,
        "scope": {
            "forbidden_touched": False,
            "lines_estimate": facts["lines_actual"],
        },
        "health": health.model_dump(mode="json"),
        "friction_highlights": [],
        "ambiguities": [],
        "blocker": None,
        "prior_pr_warnings": [],
        "next_actions": [],
    }
