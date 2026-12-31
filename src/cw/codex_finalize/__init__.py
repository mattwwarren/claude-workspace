"""The codex FINALIZE stage executor (#3062, RFC 0018 C3).

``cw codex run --stage finalize`` runs :func:`run_finalize_stage_and_complete`.
The hybrid design: cw creates the pull request with a placeholder description, then
one ``codex exec`` turn reads the ticket, writes the judgement text (PR title, PR
description and operator-override section) to files under ``.cw/``, posts the PR
link on the ticket and returns a strict ``-o`` report (#4604); cw does every
mechanical or ordering-critical step in Python, outside the turn: the MUST_FIX
override check, the Detector Guard, Step 4.0/4.0b (re-run immediately before the
arm), the Step 4a merge gate, the quality gates, the push, PR create or reuse, the
mergeability check, Step 4d (the review-debt re-file, the title, description,
adjudication, override and sign-off sections of the PR, the debt-ticket link and
the UI-evidence gate), the arm via ``prep_pr_finalize.py`` and its verification,
the review-monitor exclude marker in the PR body (``with_review_monitor_exclusion``,
unless ``pipeline.executors.finalize.review_monitor_opt_in`` is true, #3940),
the cw-stamped sentinel and the stage events.

Submodules:

- ``_argv`` — the turn's launch policy check.
- ``_prompt`` — the rendered contract plus cw's injected sections.
- ``cw.stage_verification.finalize_result`` — the turn document, the block value and
  the result builders.
- ``cw.stage_verification.finalize_gates`` — the override check, the approval fence and
  the quality gates.
- ``cw.stage_verification.finalize_merge_gate`` — Step 4a.
- ``cw.stage_verification.finalize_pr`` — the Detector Guard, the live bind, push,
  create, mergeability.
- ``cw.stage_verification.finalize_arm`` — the seam check, the arm and the verification.
- ``cw.stage_verification.finalize_changelog_repair`` — the one-shot CHANGELOG-union
  repair around the mergeability check (#3861) and the arm-refusal repairs (the
  release-cut freeze and the arm-time union sync, #3939).
- ``cw.stage_verification.finalize_review_artifacts`` and
  ``cw.stage_verification.finalize_ui_evidence`` — Step 4d (#3543).
- ``_describe`` — the turn: its prompt, its post report and the text it wrote.
- ``_ship`` — the ship tail: mergeability, Step 4d, the arm, the verification
  and the shipped payload (#4174).
- ``_run`` — the ordered flow.
"""

from cw.codex_finalize._argv import (
    FinalizeArgvPolicyError,
    require_finalize_approval_argv,
)
from cw.codex_finalize._run import run_finalize_stage_and_complete
from cw.stage_verification.finalize_result import (
    MERGE_CONFLICT_POST_PUSH,
    PR_ALREADY_TERMINAL,
    SCOPE_TIER_UNRESOLVABLE,
    FinalizeBlock,
    FinalizeTurnDocument,
)

__all__ = [
    "MERGE_CONFLICT_POST_PUSH",
    "PR_ALREADY_TERMINAL",
    "SCOPE_TIER_UNRESOLVABLE",
    "FinalizeArgvPolicyError",
    "FinalizeBlock",
    "FinalizeTurnDocument",
    "require_finalize_approval_argv",
    "run_finalize_stage_and_complete",
]
