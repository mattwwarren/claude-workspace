"""The codex PLAN format re-emit: at most one extra read-only turn per dispatch (#4247).

A codex PLAN turn whose text fails only a named mechanical format gate (see
:data:`cw.stage_verification.plan_gates.MECHANICAL_FORMAT_GATES`) gets one
re-emit turn that fixes only that format. cw then checks the new text against
the original line by line (:func:`reemit_rejection`) and reruns every gate on
it. A re-emit that is refused, fails, or runs out of budget keeps the original
text, so the existing gate blocks with its original details.

The budget lives on the run (:class:`ReemitBudget`), in memory only. It is
shared across a dispatch, so a revision reached after a re-emit cannot spend a
second one. The re-emit never charges an unproductive attempt, and its tokens
are recorded by the turn it runs through (:meth:`_Run.turn`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from cw.codex_plan._exits import _gate
from cw.codex_plan._result import clean_plan_text
from cw.codex_plan._text_turn import RevisionOutcome, plan_text_turn, refusal_block
from cw.stage_preamble import CW_POSTS_RULE
from cw.stage_verification.plan_gates import (
    SCOPE_TIER_LINE_GATE,
    WORKING_PLAN_HEADING_GATE,
    FormatDefects,
    apply_heading_fixes,
    check_scope_tier,
    heading_format_fixes,
    mechanical_gate_defects,
    reemit_rejection,
    tier_line_repairable,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._exits import _Exit
    from cw.codex_plan._run import _McpTarget, _Run

_log = logging.getLogger(__name__)

#: The re-emit prompt's first line. It never matches a scan or revision header.
REEMIT_HEADER: Final = "Codex PLAN format re-emit turn"
#: The friction token prefix; each re-emit adds one token, applied or not.
REEMIT_FRICTION_PREFIX: Final = "plan_format_reemit: "


@dataclass
class ReemitBudget:
    """The dispatch's one re-emit: whether it was spent, and its friction tokens.

    Mutable and never persisted. The run holds one instance for the whole
    dispatch, so every turn of the dispatch shares the same budget.
    """

    used: bool = False
    friction: list[str] = field(default_factory=list)


def _fix_bullets(defects: FormatDefects) -> list[str]:
    bullets: list[str] = []
    if SCOPE_TIER_LINE_GATE in defects.gates:
        canonical = f"`**Scope tier:** {defects.tier}`"
        bullets.append(
            "- Tier: the result must have exactly one line starting "
            f"{canonical}; add that line if no line you keep starts with it. "
            "Remove only lines that consist of nothing but a tier declaration. "
            "Keep every other line exactly as written, including one that mentions "
            "the tier with extra text. Every parenthetical on a tier line in the "
            "current plan must remain on a tier line, copied unchanged. If you "
            "remove the line carrying one, append it to the "
            f"{canonical} line (adding that line if needed). If the {canonical} "
            "line you keep already has other text or a different parenthetical, "
            "leave it unchanged and do not remove the line carrying the "
            "parenthetical. Never add a parenthetical that the current plan does "
            "not have, and add no other text."
        )
    for written, canonical in defects.heading_fixes:
        bullets.append(f'- Heading: replace the line "{written}" with "{canonical}".')
    return bullets


def render_reemit_prompt(*, text: str, defects: FormatDefects) -> str:
    """The re-emit's stdin: the named fixes and the plan to fix, nothing else."""
    rules = (
        f"{REEMIT_HEADER}.\n\n"
        "cw refused one plan on formatting only. You write no files and run no "
        f"state-changing command. {CW_POSTS_RULE} Return one JSON object with one "
        "string field, plan_markdown: the whole plan.\n\n"
        "Change only what is listed under ## Fix. Return every other non-blank line "
        "exactly as written and in order. Do not add, remove, reword or reorder any "
        "assertion, scope statement or file.\n"
    )
    fixes = "\n".join(_fix_bullets(defects))
    return f"{rules}\n## Fix\n\n{fixes}\n\n## Current plan\n\n{text.rstrip()}\n"


def _gates_text(defects: FormatDefects) -> str:
    return ",".join(defects.gates)


def _note(run: _Run, token: str) -> None:
    run.reemit.friction.append(f"{REEMIT_FRICTION_PREFIX}{token}")
    _log.info(
        "codex plan: %s%s ticket_id=%s",
        REEMIT_FRICTION_PREFIX,
        token,
        run.task.ticket_id,
    )


def reemit_format(
    run: _Run,
    target: _McpTarget,
    *,
    text: str,
    defects: FormatDefects,
    rerun: Callable[[str], str | None],
) -> RevisionOutcome | None:
    """Spend the dispatch's one re-emit on *text*; ``None`` when it is already spent.

    On success the outcome carries the cleaned, accepted text. An exit or a
    backend refusal (capacity or usage limit) is passed through for the caller
    to block on. Any other failure returns a rejection, which the caller uses
    to keep the original.
    """
    if run.reemit.used:
        return None
    run.reemit.used = True
    original = clean_plan_text(text)
    prompt = render_reemit_prompt(text=original, defects=defects)
    outcome = plan_text_turn(run, target, prompt, label="format re-emit")
    if outcome.exit is not None or outcome.backend_refusal or outcome.text is None:
        _note(run, f"not applied gates={_gates_text(defects)} ({outcome.reason})")
        return outcome
    cleaned = clean_plan_text(outcome.text)
    rejection = reemit_rejection(original, cleaned, defects) or rerun(cleaned)
    if rejection is not None:
        _note(run, f"not applied gates={_gates_text(defects)} ({rejection})")
        return RevisionOutcome(None, rejection)
    _note(run, f"applied gates={_gates_text(defects)}")
    return RevisionOutcome(cleaned)


def _scan_rerun(result: AutoDevResult) -> Callable[[str], str | None]:
    """The scan's gate set B, as the re-emit's acceptance test."""

    def rerun(text: str) -> str | None:
        failure = _gate(result, text)
        return None if failure is None else failure.details

    return rerun


def repair_gate_set_b(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    target: _McpTarget,
    *,
    stage: str,
    fingerprint: str | None = None,
) -> str | _Exit:
    """Re-emit a mechanically defective plan once, or return *plan_text* unchanged.

    Returning *plan_text* lets the existing gate set B block with its original
    details. A backend refusal of the re-emit turn (capacity or usage limit) is
    the only refusal this makes itself, and it is retry-eligible.
    """
    defects = _repairable_defects(run, result, clean_plan_text(plan_text))
    if defects is None:
        return plan_text
    outcome = reemit_format(
        run,
        target,
        text=plan_text,
        defects=defects,
        rerun=_scan_rerun(result),
    )
    return _repaired_text(run, outcome, plan_text, stage, fingerprint)


def _repairable_defects(
    run: _Run, result: AutoDevResult, text: str
) -> FormatDefects | None:
    """The named defects of a plan failing gate set B, while the budget is unspent."""
    if _gate(result, text) is None or run.reemit.used:
        return None
    return mechanical_gate_defects(text, result.scope.tier)


def _repaired_text(
    run: _Run,
    outcome: RevisionOutcome | None,
    plan_text: str,
    stage: str,
    fingerprint: str | None,
) -> str | _Exit:
    """The accepted text, the re-emit's exit or refusal block, or *plan_text*."""
    if outcome is None:
        return plan_text
    if outcome.exit is not None:
        return outcome.exit
    if outcome.backend_refusal:
        return _refusal_block(run, outcome, stage, fingerprint)
    if outcome.text is None:
        return plan_text
    return outcome.text


def _refusal_block(
    run: _Run, outcome: RevisionOutcome, stage: str, fingerprint: str | None
) -> _Exit:
    reason, details = refusal_block(outcome, "the format re-emit turn")
    return run.blocked(
        stage,
        reason,
        details,
        retry_eligible=True,
        plan_draft_fingerprint=fingerprint,
    )


def _working_plan_rerun(
    rerun: Callable[[str], str | None],
    sentinel_tier: str | None,
    tier_repaired: bool,
) -> Callable[[str], str | None]:
    """The revision's acceptance test: the Working-plan rule, and the tier line
    when the tier line is one of the named defects."""

    def check(text: str) -> str | None:
        rejection = rerun(text)
        if rejection is not None or not tier_repaired:
            return rejection
        failure = check_scope_tier(text, sentinel_tier)
        return None if failure is None else failure.details

    return check


def repair_revision_headings(
    run: _Run,
    target: _McpTarget,
    *,
    text: str,
    headings: Sequence[str],
    rejection: str,
    rerun: Callable[[str], str | None],
    sentinel_tier: str | None = None,
) -> RevisionOutcome:
    """Re-emit a revision that failed the Working-plan rule, or keep its rejection.

    The re-emit is spent only when the rule's named heading defects fix the
    text. When the revision also carries a repairable tier-line count, the same
    re-emit names both fixes.
    """
    fixes = heading_format_fixes(text, headings)
    if not fixes or rerun(apply_heading_fixes(text, fixes)) is not None:
        return RevisionOutcome(None, rejection)
    gates: list[str] = []
    tier: str | None = None
    tier_repaired = tier_line_repairable(text, sentinel_tier)
    if tier_repaired:
        gates.append(SCOPE_TIER_LINE_GATE)
        tier = sentinel_tier
    gates.append(WORKING_PLAN_HEADING_GATE)
    defects = FormatDefects(gates=tuple(gates), heading_fixes=fixes, tier=tier)
    outcome = reemit_format(
        run,
        target,
        text=text,
        defects=defects,
        rerun=_working_plan_rerun(rerun, sentinel_tier, tier_repaired),
    )
    if outcome is None:
        return RevisionOutcome(None, rejection)
    if outcome.exit is not None or outcome.backend_refusal:
        return outcome
    if outcome.text is None:
        return RevisionOutcome(None, rejection)
    return outcome


__all__ = [
    "REEMIT_FRICTION_PREFIX",
    "REEMIT_HEADER",
    "ReemitBudget",
    "reemit_format",
    "render_reemit_prompt",
    "repair_gate_set_b",
    "repair_revision_headings",
]
