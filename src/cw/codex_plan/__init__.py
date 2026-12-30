"""The codex PLAN executor (#3060, RFC 0018 C1).

One ``codex exec`` turn reads the ticket, writes the plan and its open questions
under ``.cw/``, posts its own ticket comment and returns a framed sentinel, its
settlement claims and what it posted (#4601); cw, outside the turn, does
everything else: the resumed-round contract (resolutions delta, fast path,
round counter and cap, settlement lines, #3464), gate set B, the two plan
review stations and their revision cycle, the sign-off markers, the draft's
leading block, ``.cw/plan.md``, the cw-stamped sentinel, the stage events and the
completion door. cw posts nothing.

Modules: :mod:`._argv` (the launch policy check), :mod:`._prompt` (the
command-doc source, the ticket text and the prompt), :mod:`._result` (the turn
documents, the stamper and the artifacts), :mod:`._tracker` (the tracker
fingerprint and the resolutions source), :mod:`._settle` (settlement validation
and the deferred stubs), :mod:`._resume` (the resume gate, the fast path and the
round cap),
:mod:`._revise` (the revision turn and its block),
:mod:`._turn_io` (the draft, the questions and the post report a turn leaves),
:mod:`._draft_store` (the pre-turn draft, kept against a killed driver),
:mod:`._rounds` (the review rounds loop, #4254), :mod:`._ledger_review`
(the Plan Reviewer's findings-ledger context and gate, #4254),
:mod:`._text_turn` (the text turn the revision and the format
re-emit share), :mod:`._reemit` (the one format re-emit per dispatch),
:mod:`._stations` (the review stations and markers), :mod:`._plan_record`
(the station friction records and the classification sidecar, #4246; the
rule list, schema and classifier live in :mod:`cw.plan_review`),
:mod:`._soundness_schema` (the Soundness station's typed verdict and
degraded causes, #4250), :mod:`._soundness_waiver` (the
confirmed-missing optional-document waiver, #4250), :mod:`._post` (the
text of the plan and park comments), :mod:`._exits` (the park and completion exits)
and :mod:`._run` (the ordered flow, :func:`run_plan_stage_and_complete`).
"""

from __future__ import annotations

from cw.codex_plan._argv import PlanArgvPolicyError, require_plan_approval_argv
from cw.codex_plan._post import CommentNotes, compose_plan_post
from cw.codex_plan._prompt import command_docs_root, render_plan_prompt
from cw.codex_plan._result import (
    PARK_STATUSES,
    PLAN_AMBIGUITIES_PENDING,
    PLAN_BLOCKED,
    PLAN_NO_OP,
    PLAN_PREMISES_PENDING,
    PLAN_STATUSES,
    ResumeDraft,
    draft_body,
    read_resume_draft,
)
from cw.codex_plan._run import run_plan_stage_and_complete
from cw.stage_verification.plan_gates import (
    CODEX_PLAN_ARTIFACT_MISSING,
    CODEX_PLAN_GATE_FAILED,
    PLAN_APPROVAL_NEXT_ACTIONS,
    PLAN_PENDING_APPROVAL,
    PLAN_STAGE_COMPLETE,
)

__all__ = [
    "CODEX_PLAN_ARTIFACT_MISSING",
    "CODEX_PLAN_GATE_FAILED",
    "PARK_STATUSES",
    "PLAN_AMBIGUITIES_PENDING",
    "PLAN_APPROVAL_NEXT_ACTIONS",
    "PLAN_BLOCKED",
    "PLAN_NO_OP",
    "PLAN_PENDING_APPROVAL",
    "PLAN_PREMISES_PENDING",
    "PLAN_STAGE_COMPLETE",
    "PLAN_STATUSES",
    "CommentNotes",
    "PlanArgvPolicyError",
    "ResumeDraft",
    "command_docs_root",
    "compose_plan_post",
    "draft_body",
    "read_resume_draft",
    "render_plan_prompt",
    "require_plan_approval_argv",
    "run_plan_stage_and_complete",
]
