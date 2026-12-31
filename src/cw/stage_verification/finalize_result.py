"""The FINALIZE turn's document, cw's blocks, and the cw-built results (#3062).

cw, never the model, emits the FINALIZE sentinel (RFC 0018 C3 R10): the turn
writes its text to files and returns a strict report (its status, a blocker and
the comments it posted, #4604); cw copies the adjudication section from the
deferred-findings artifact (#3543). Every result is
built here from cw's own measurements: ``schema_version``, ``ticket_id``,
``stage_reached``, ``worktree_path``, ``branch``, ``fork_point_sha``,
``commits`` (``branch_git_facts.git_facts``; ``stamp_stage_facts`` is not used),
``pr`` (cw's verified :class:`~cw.gh.PrHead`), ``review`` (zeros, as the doc
templates carry), ``scope.tier`` (``resolve_review_scope_tier``) and
``plan_source`` (``resolve_plan_source``).

The three reasons this executor adds to the vocabulary are owned here and
restated as literals in ``cw.auto_dev_result.schema._vocab``; a lockstep test
in ``tests/test_auto_dev_result.py`` pins the two copies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.parse import BLOCKER_REASON_NO_RESULT_EMITTED
from cw.auto_dev_result.schema._vocab import (
    AGENT_BLOCK_BLOCKER_REASON,
    CODEX_MUST_FIX_FINDINGS,
)
from cw.codex_review import (
    STAGE4A_MERGE_GATE,
    STAGE5_POST_CREATE,
    make_codex_blocked,
)
from cw.dev_queue.gates import FINALIZE_PARK_STAGE_REACHED
from cw.plan_review._post_report import PostReportFields
from cw.unavailability import classify_unavailability as _classify

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import PlanSource, ScopeTier, StageReached
    from cw.branch_git_facts import GitFacts

#: ``CODEX_MUST_FIX_FINDINGS`` is imported above from its one definition in
#: ``cw.auto_dev_result.schema._vocab``; ``finalize_gates`` reads it from here.
__all__ = ["CODEX_MUST_FIX_FINDINGS"]

#: New reasons owned by the codex FINALIZE executor (registered in ``_vocab``).
PR_ALREADY_TERMINAL: Final = "pr_already_terminal"
MERGE_CONFLICT_POST_PUSH: Final = "merge_conflict_post_push"
SCOPE_TIER_UNRESOLVABLE: Final = "scope_tier_unresolvable"

#: Existing reasons the FINALIZE stage reuses.
AGENT_BLOCK: Final = AGENT_BLOCK_BLOCKER_REASON
AUTOMERGE_NOT_ARMED: Final = "automerge_not_armed"
OPERATOR_UNAVAILABLE: Final = "operator_unavailable"
PRIOR_PIPELINE_PR_OPEN: Final = "prior_pipeline_pr_open"
PUSH_AUTH_FAILED: Final = "push_auth_failed"
IMPL_NOT_PUSHED: Final = "impl_not_pushed"
REVIEW_DEBT_UNFILED: Final = "review_debt_unfiled"

#: The ``blocker.stage`` of a review-debt re-file failure (the doc's label).
STAGE4_REVIEW_DEBT: Final = "stage4_review_debt"

#: The park reason for a PR left unarmed while mapped CI checks are not green
#: (#3618); restated as a literal in ``cw.auto_dev_result.schema._vocab`` and
#: pinned by a lockstep test in ``tests/test_auto_dev_result.py``.
AWAITING_CI_EVIDENCE: Final = "awaiting_ci_evidence"

#: The ``blocker.stage`` of a must-fix override refusal (the doc's label).
STAGE4_MUST_FIX_OVERRIDE: Final = "stage4_must_fix_override"

#: ``next_actions`` of the gate parks (the doc's templates).
REQUEUE_STAGE_REVIEW: Final = "requeue_stage_review"
REQUEUE_STAGE_FINALIZE: Final = "requeue_stage_finalize"
WAIT_FOR_CI: Final = "wait_for_ci"
#: ``next_actions`` of a shipped result whose UI-evidence gate held the arm
#: (unarmed PR) or fired on an already-armed PR (#3543). ``..._AND_ARM``: the
#: gate held, the PR is unarmed, and the seam check allows the arm.
#: ``ATTACH_UI_EVIDENCE``: the gate held and either the PR is already armed or
#: the seam check disallows arming (#3997).
ATTACH_UI_EVIDENCE_AND_ARM: Final = "attach_ui_evidence_and_enable_automerge"
ATTACH_UI_EVIDENCE: Final = "attach_ui_evidence"
#: Friction when the UI gate fired on a PR that is already armed: cw never
#: disarms, so the result reports the PR as it is.
UI_EVIDENCE_ON_ARMED_PR: Final = "ui_evidence_missing_on_armed_pr"

#: The PR title's maximum length (``/prep-pr``'s title rule).
PR_TITLE_MAX_CHARS: Final = 72

#: The whole-line PR-body marker that keeps review-monitor's automatic
#: discovery off a non-Claude-lane PR (#3940). ``review_monitor_lib.discovery``
#: and ``.claude/commands/review-monitor.md`` hold literal copies (the scripts
#: must not import ``cw``); tests pin the three together.
REVIEW_MONITOR_EXCLUDE_MARKER: Final = "<!-- cw-review-monitor: exclude -->"

#: The whole-line PR-body marker of a pull request cw created before the codex
#: FINALIZE turn described it (#4604). While it is there cw owns the title and
#: the description; once it is gone, whoever removed it does.
DESCRIPTION_PENDING_MARKER: Final = "<!-- cw-finalize: description-pending -->"

_SCHEMA_VERSION: Final = 4
_NUMERIC_TICKET: Final = re.compile(r"[0-9]+")
_MONITOR_EXCLUDE_LINE: Final = re.compile(
    rf"^{re.escape(REVIEW_MONITOR_EXCLUDE_MARKER)}[ \t\r]*$", re.MULTILINE
)
_DESCRIPTION_PENDING_LINE: Final = re.compile(
    rf"^{re.escape(DESCRIPTION_PENDING_MARKER)}[ \t\r]*$", re.MULTILINE
)
_ZERO_REVIEW: Final[dict[str, int]] = {
    "must_fix_initial": 0,
    "should_fix": 0,
    "fix_cycles_used": 0,
}
_PROCEED_HEALTH: Final[dict[str, object]] = {
    "lowest_agent_confidence": "HIGH",
    "any_incomplete_risk": False,
    "shortcuts": [],
    "recommendation": "PROCEED",
    "downgrade_applied": False,
    "fix_loop_escalated": False,
}


class FinalizeTurnBlocker(BaseModel):
    """Why a FINALIZE turn could not describe the PR (#4604)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    reason: Literal["plan_missing_context", "validation_failed"]
    details: str


class FinalizeTurnDocument(PostReportFields):
    """The FINALIZE turn's ``-o`` document: its outcome and its post report.

    The title, description and override text are in the files the turn writes.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: Literal["stage_complete", "blocked"]
    blocker: FinalizeTurnBlocker | None


@dataclass(frozen=True)
class FinalizeBlock:
    """A cw-decided FINALIZE block: reason, details and where it happened.

    *stage* is the wire ``stage_reached``; *blocker_stage* overrides
    ``blocker.stage`` (the override refusal's ``stage4_must_fix_override``).
    *pr_info* is injected into the dumped result for any reason that sets it:
    ``automerge_not_armed``, the adopted ``ready`` ``agent_block`` and a
    ``merge_conflict_post_push`` park once a PR exists (#3542). ``AutoDevResult``
    has no ``pr_info`` field; the dispositions reader does.
    """

    reason: str
    details: str
    retry_eligible: bool = False
    stage: StageReached = STAGE4A_MERGE_GATE
    blocker_stage: str | None = None
    pr_info: dict[str, object] | None = None


@dataclass(frozen=True)
class FinalizeFacts:
    """cw's stamped facts, shared by every result builder."""

    ticket_id: str
    worktree: Path
    git: GitFacts
    tier: ScopeTier
    plan_source: PlanSource
    friction: list[str] = field(default_factory=list)


def parse_finalize_turn(content: str | None) -> FinalizeTurnDocument | FinalizeBlock:
    """Parse the ``-o`` *content* strictly.

    A missing, empty, non-document or extra-key document is
    ``no_result_emitted``. The caller checks the text files.
    """
    if content is None or not content.strip():
        return FinalizeBlock(
            BLOCKER_REASON_NO_RESULT_EMITTED, "the FINALIZE turn wrote no -o document"
        )
    try:
        return FinalizeTurnDocument.model_validate_json(content)
    except ValidationError as exc:
        return FinalizeBlock(
            BLOCKER_REASON_NO_RESULT_EMITTED,
            f"the -o document is not the FINALIZE report object: {exc}",
        )


def compose_pr_title(title: str, ticket_id: str) -> str:
    """The PR title: one line, at most 72 characters, ``(#<id>)`` for GitHub ids.

    The suffix is appended only for a numeric (GitHub issue) id and only when
    the model did not already end the title with it; the title text is
    truncated so the whole title fits.
    """
    line = " ".join(title.split())
    suffix = ""
    if _NUMERIC_TICKET.fullmatch(ticket_id):
        suffix = f" (#{ticket_id})"
        if line.endswith(suffix.strip()):
            line = line[: -len(suffix.strip())].rstrip()
    room = PR_TITLE_MAX_CHARS - len(suffix)
    return line[:room].rstrip() + suffix


def with_closes_trailer(body: str, ticket_id: str) -> str:
    """Lead the PR body with ``Closes #<id>`` for a GitHub (numeric) ticket id.

    The line is prepended, not appended: a later ``apply_body_section`` region
    runs to the next heading, so an appended line could be overwritten. A
    non-numeric id, or a body that already carries the whole line
    (case-insensitive, trailing CR or spaces allowed), is returned unchanged.
    """
    if not _NUMERIC_TICKET.fullmatch(ticket_id):
        return body
    existing = re.compile(
        rf"^closes #{ticket_id}[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
    )
    if existing.search(body):
        return body
    return f"Closes #{ticket_id}\n\n{body}"


def with_review_monitor_exclusion(body: str) -> str:
    """Lead the PR body with the review-monitor exclude marker (#3940).

    The marker is a whole line (trailing blanks and CR allowed) that
    ``review_monitor_lib.discovery`` and review-monitor Step 0.6 read to keep an
    automatic enrolment off the PR. A body that already carries the whole line
    is returned unchanged; otherwise the line is prepended with a blank line,
    for the same reason :func:`with_closes_trailer` prepends.
    """
    if _MONITOR_EXCLUDE_LINE.search(body):
        return body
    return f"{REVIEW_MONITOR_EXCLUDE_MARKER}\n\n{body}"


def has_pending_description(body: str) -> bool:
    """True when *body* carries the description-pending marker as a whole line."""
    return _DESCRIPTION_PENDING_LINE.search(body) is not None


def without_pending_marker(text: str) -> str:
    """*text* with every description-pending marker line emptied."""
    return _DESCRIPTION_PENDING_LINE.sub("", text)


def _scope(facts: FinalizeFacts, tier: ScopeTier | None = None) -> dict[str, Any]:
    git = facts.git
    return {
        "tier": tier or facts.tier,
        "files": git["files"],
        "lines_estimate": git["lines_actual"],
        "lines_actual": git["lines_actual"],
        "forbidden_touched": False,
    }


def _base(facts: FinalizeFacts, *, status: str, stage: StageReached) -> dict[str, Any]:
    git = facts.git
    return {
        "schema_version": _SCHEMA_VERSION,
        "ticket_id": facts.ticket_id,
        "status": status,
        "stage_reached": stage,
        "scope": _scope(facts),
        "plan_source": facts.plan_source,
        "branch": git["branch"] or None,
        "worktree_path": str(facts.worktree),
        "fork_point_sha": git["fork_point"] or None,
        "commits": list(git["commits"]),
        "pr": None,
        "review": dict(_ZERO_REVIEW),
        "health": dict(_PROCEED_HEALTH),
        "friction_highlights": list(facts.friction),
        "blocker": None,
        "next_actions": [],
    }


def finalize_blocked(
    block: FinalizeBlock,
    *,
    ticket_id: str,
    worktree: Path,
    facts: FinalizeFacts | None,
) -> dict[str, Any]:
    """A blocked FINALIZE result as the dumped payload the door persists.

    Built on ``make_codex_blocked`` (the finalize ``next_actions`` label by
    stage); with *facts* the git facts, tier and friction are stamped over.
    """
    result = make_codex_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=block.reason,
        details=block.details,
        retry_eligible=block.retry_eligible,
        stage_reached=block.stage,
    )
    payload = result.model_dump(mode="json")
    if facts is not None:
        git = facts.git
        payload.update(
            {
                "scope": _scope(facts),
                "plan_source": facts.plan_source,
                "branch": git["branch"] or None,
                "fork_point_sha": git["fork_point"] or None,
                "commits": list(git["commits"]),
                "friction_highlights": list(facts.friction),
            }
        )
    if block.blocker_stage is not None:
        payload["blocker"]["stage"] = block.blocker_stage
    payload = AutoDevResult.model_validate(payload).model_dump(mode="json")
    if block.pr_info is not None:
        payload["pr_info"] = dict(block.pr_info)
    return payload


def finalize_approval_park(
    facts: FinalizeFacts,
    *,
    tier: ScopeTier,
    friction: list[str],
    next_action: str = REQUEUE_STAGE_REVIEW,
) -> dict[str, Any]:
    """The Step 4.0 / 4.0b ``review_pending_approval`` park.

    ``stage4a_merge_gate``, ``pr`` and ``blocker`` null; *friction* replaces
    the friction wholesale (the doc's rule for both parks).
    """
    payload = _base(
        facts, status="review_pending_approval", stage=FINALIZE_PARK_STAGE_REACHED
    )
    payload["scope"] = _scope(facts, tier)
    payload["friction_highlights"] = list(friction)
    payload["next_actions"] = [next_action]
    return AutoDevResult.model_validate(payload).model_dump(mode="json")


def finalize_merge_gate_blocked(
    facts: FinalizeFacts, *, details: str
) -> dict[str, Any]:
    """The Step 4a ``merge_gate_blocked`` result (``prior_pipeline_pr_open``)."""
    payload = _base(facts, status="merge_gate_blocked", stage=STAGE4A_MERGE_GATE)
    payload["blocker"] = {
        "stage": STAGE4A_MERGE_GATE,
        "reason": PRIOR_PIPELINE_PR_OPEN,
        "details": details,
        "retry_eligible": True,
    }
    return AutoDevResult.model_validate(payload).model_dump(mode="json")


def finalize_shipped(
    facts: FinalizeFacts,
    *,
    pr_number: int,
    pr_url: str,
    auto_merge: bool,
    base: str,
    extra_actions: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The ``shipped`` result: a verified ``pr``, ``wait_for_ci``, *extra_actions*."""
    payload = _base(facts, status="shipped", stage=STAGE5_POST_CREATE)
    payload["pr"] = {
        "number": pr_number,
        "url": pr_url,
        "auto_merge": auto_merge,
        "base": base,
    }
    payload["next_actions"] = [WAIT_FOR_CI, *extra_actions]
    return AutoDevResult.model_validate(payload).model_dump(mode="json")


def classify_unavailability(stderr: str) -> str | None:
    """``push_auth_failed`` when *stderr* carries an unavailability signature.

    The signatures are the shared table in :mod:`cw.unavailability` (the
    appendix's mirrored list); ``None`` means no signature matched and the
    caller keeps its own reason (``impl_not_pushed`` for a push).
    """
    if _classify(stderr) is None:
        return None
    return PUSH_AUTH_FAILED
