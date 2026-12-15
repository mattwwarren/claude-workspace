"""The codex PLAN executor (#3060, RFC 0018 C1).

One ``codex exec`` turn, told to write nothing, returns the plan text, a
framed sentinel and its settlement claims; cw, outside the turn, does
everything else: the resumed-round contract (resolutions delta, fast path,
round counter and cap, settlement lines, #3464), gate set B, the two plan
review stations and their revision cycle, the sign-off markers,
``.cw/plan-draft.md`` and ``.cw/plan.md``, the cw-stamped sentinel, the stage
events, the completion door and the tracker post.

Modules: :mod:`._argv` (the launch site), :mod:`._prompt` (the command-doc
source, the prefetch and the prompt), :mod:`._result` (the turn documents, the
stamper and the artifacts), :mod:`._tracker` (the tracker fingerprint and the
resolutions source), :mod:`._settle` (settlement validation and the deferred
stubs), :mod:`._resume` (the resume gate, the fast path and the round cap),
:mod:`._revise` (the revision turn and the blocking-findings comment),
:mod:`._rounds` (the review rounds loop, #4254), :mod:`._ledger_review`
(the Plan Reviewer's findings-ledger context and gate, #4254),
:mod:`._text_turn` (the read-only text turn the revision and the format
re-emit share), :mod:`._reemit` (the one format re-emit per dispatch),
:mod:`._stations` (the review stations and markers), :mod:`._plan_rules` (the
Plan Reviewer's closed rule list), :mod:`._plan_schema` (its output schema and
parser), :mod:`._plan_assess` (the record-only rule classifier),
:mod:`._plan_record` (the station friction records and the classification
sidecar, #4246), :mod:`._soundness_schema` (the Soundness station's typed
verdict and degraded causes, #4250), :mod:`._soundness_waiver` (the
confirmed-missing optional-document waiver, #4250), :mod:`._post` (the plan,
park and blocking comments), :mod:`._exits` (the park and completion exits)
and :mod:`._run` (the ordered flow, :func:`run_plan_stage_and_complete`).
"""

from __future__ import annotations

from cw.codex_plan._argv import (
    PLAN_TRACKER_READ_TOOLS,
    PlanArgvPolicyError,
    build_plan_argv,
    require_plan_approval_argv,
)
from cw.codex_plan._plan_assess import (
    PlanFindingAssessment,
    assess_finding,
)
from cw.codex_plan._plan_rules import (
    ABSENCE_RULE_IDS,
    PLAN_CHECKS,
    PLAN_RULE_LIST_VERSION,
    PLAN_RULES,
    render_rule_list,
)
from cw.codex_plan._plan_schema import (
    PLAN_CATEGORIES,
    PLAN_KINDS,
    PlanFinding,
)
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
    "ABSENCE_RULE_IDS",
    "CODEX_PLAN_ARTIFACT_MISSING",
    "CODEX_PLAN_GATE_FAILED",
    "PARK_STATUSES",
    "PLAN_AMBIGUITIES_PENDING",
    "PLAN_APPROVAL_NEXT_ACTIONS",
    "PLAN_BLOCKED",
    "PLAN_CATEGORIES",
    "PLAN_CHECKS",
    "PLAN_KINDS",
    "PLAN_NO_OP",
    "PLAN_PENDING_APPROVAL",
    "PLAN_PREMISES_PENDING",
    "PLAN_RULES",
    "PLAN_RULE_LIST_VERSION",
    "PLAN_STAGE_COMPLETE",
    "PLAN_STATUSES",
    "PLAN_TRACKER_READ_TOOLS",
    "PlanArgvPolicyError",
    "PlanFinding",
    "PlanFindingAssessment",
    "ResumeDraft",
    "assess_finding",
    "build_plan_argv",
    "command_docs_root",
    "draft_body",
    "read_resume_draft",
    "render_plan_prompt",
    "render_rule_list",
    "require_plan_approval_argv",
    "run_plan_stage_and_complete",
]
