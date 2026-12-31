"""The codex PLAN revision turn and its Working-plan validation (#3464).

A revision is a second ``codex exec`` turn through
:meth:`cw.codex_plan._run._Run.turn`. It edits ``.cw/plan-draft.md`` in place,
posts the result and answers with the strict
:class:`~cw.codex_plan._result.ReviseTurnDocument`; this module never launches a
runner itself. Two callers use it: the resume gate's resolutions
revision (Step 1a.0b) and the Plan Reviewer MUST_FIX revision (Step 1f.4).

cw validates the edited draft with the *Working-plan rule*: non-empty, no
leading ``plan-stage-`` line, the required headings present, every
accumulator section the prior draft carried still carried, and the
``## Self-Verified Premises`` entries byte-for-byte. On any failure the
prior draft is put back.

A findings revision (#4254) answers with the disputing schema: the reviser
fixes each listed finding or disputes it with evidence. The review rounds
that drive it live in :mod:`cw.codex_plan._rounds`; this module keeps the
turn, the Working-plan rule and the block for findings that persist.
"""

from __future__ import annotations

import dataclasses
import functools
from typing import TYPE_CHECKING, Final

from cw.codex_plan._exits import (
    _Exit,
    _with_friction,
    _write_draft_best_effort,
)
from cw.codex_plan._prompt import render_posting_section
from cw.codex_plan._reemit import edit_in_place_rule, repair_revision_headings
from cw.codex_plan._result import (
    STAGE_PLAN_REVIEWED,
)
from cw.codex_plan._text_turn import (
    RevisionOutcome,
    disputes_every,
    plan_text_turn,
    unchanged_draft_outcome,
)
from cw.codex_plan._turn_io import draft_turn
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_plan._stations import StationBlock

#: The revision prompt's first line. It never contains the PLAN addendum
#: header, so a revision turn is never mistaken for a scan turn.
REVISION_HEADER: Final = "Codex PLAN revision turn"

REQUIRED_HEADINGS: Final[tuple[str, ...]] = (
    "## Patterns Found",
    "## Touch-point Contract",
    "## Files Modified",
    "## Non-Goals",
    "## Ambiguities",
)
ACCUMULATOR_HEADINGS: Final[tuple[str, ...]] = (
    "## Adopted Assumptions",
    "## Self-Verified Premises",
    "## Deferred Premises",
    "## Settled Plan Items",
)
CONFORMANCE_HEADING: Final = "## Pre-flight Resolution Conformance"
_SELF_VERIFIED: Final = "## Self-Verified Premises"
_AMBIGUITIES: Final = "## Ambiguities"
_BOOKKEEPING_PREFIX: Final = "<!-- plan-stage-"
#: The ``stage.errored`` kind of an exhausted cycle whose revision ran.
PLAN_REVISION_FAILED: Final = "plan_revision_failed"
BLOCKING_FRICTION_PREFIX: Final = "blocking findings posted: "
#: The report fields every text turn answers with.
_REPORT_FIELDS: Final = (
    "posted_comment_ids, post_failure_reason, and blocker (null unless you could "
    "not do the work)"
)
_PLAIN_ANSWER: Final = f"Return one JSON object with three fields: {_REPORT_FIELDS}."
_DISPUTING_ANSWER: Final = (
    f"Return one JSON object with four fields: {_REPORT_FIELDS}, and disputes: a "
    "list of {id, evidence}, [] when you dispute nothing. "
    "Dispute a finding only when it is wrong: give its PF- id from the "
    "findings below and evidence that shows why, quoting the plan or a source "
    "file and line. A disputed finding stays open until the reviewer resolves "
    "it. Fix every finding you do not dispute."
)
_CHANGE_RULE: Final = "The file must change"
_DISPUTE_EXCEPTION: Final = ", unless you dispute every finding below"
_CONFORMANCE_SOURCES: Final = (
    f"Under {CONFORMANCE_HEADING} name the source of each resolution you applied."
)


def _headings(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if line.startswith("## ")]


def _section_lines(text: str, heading: str) -> list[str]:
    """The ``- `` entry lines under *heading* (until the next ``## ``)."""
    entries: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.rstrip() == heading
            continue
        if inside and line.startswith("- "):
            entries.append(line)
    return entries


def _conformance_rejection(headings: list[str]) -> str | None:
    if CONFORMANCE_HEADING not in headings:
        return f"missing {CONFORMANCE_HEADING}"
    before = headings[headings.index(_AMBIGUITIES) - 1]
    if before != CONFORMANCE_HEADING:
        return f"{CONFORMANCE_HEADING} is not immediately before {_AMBIGUITIES}"
    return None


def check_working_plan(prior: str, revised: str, *, resolutions: bool) -> str | None:
    """Why *revised* fails the Working-plan rule against *prior*; ``None`` if valid.

    *resolutions* (a binding resolutions source exists) also requires
    ``## Pre-flight Resolution Conformance`` immediately before
    ``## Ambiguities``.
    """
    if not revised.strip():
        return "the revision is empty"
    if revised.lstrip().startswith(_BOOKKEEPING_PREFIX):
        return "the revision starts with a plan-stage- line"
    headings = _headings(revised)
    missing = [h for h in REQUIRED_HEADINGS if h not in headings]
    carried = [h for h in ACCUMULATOR_HEADINGS if h in _headings(prior)]
    missing.extend(h for h in carried if h not in headings)
    if missing:
        return f"missing {', '.join(missing)}"
    if resolutions:
        rejection = _conformance_rejection(headings)
        if rejection is not None:
            return rejection
    if _section_lines(prior, _SELF_VERIFIED) != _section_lines(revised, _SELF_VERIFIED):
        return f"{_SELF_VERIFIED} entries changed"
    return None


def render_revision_prompt(
    *,
    ticket_id: str,
    client_name: str,
    body: str,
    github: bool,
    findings: Sequence[str] = (),
    resolutions: str | None = None,
) -> str:
    """The revision turn's stdin: the draft, what to address, and the rules.

    With *findings* the turn may dispute a finding (#4254), so the answer
    sentence names that field too, and disputing every finding is the one case
    where the draft may stay as it is.
    """
    answer = _DISPUTING_ANSWER if findings else _PLAIN_ANSWER
    change = f"{_CHANGE_RULE}{_DISPUTE_EXCEPTION if findings else ''}."
    parts = [
        f"{REVISION_HEADER}.\n\n"
        f"You revise one plan. {edit_in_place_rule(change)} "
        f"{CODEX_SESSION_POSTS_RULE} {answer}\n",
        "Keep every one of these headings: "
        + ", ".join((*REQUIRED_HEADINGS, *ACCUMULATOR_HEADINGS))
        + " (the last four only when the draft has them). Carry every "
        f"{_SELF_VERIFIED} entry byte-for-byte.\n",
    ]
    if resolutions is not None:
        parts.append(
            "## Binding Pre-flight Resolutions\n\n"
            f"{resolutions.rstrip()}\n\n"
            "Apply every resolution above in this pass and re-emit "
            f"{CONFORMANCE_HEADING} immediately before {_AMBIGUITIES}. "
            f"{_CONFORMANCE_SOURCES}\n"
        )
    if findings:
        parts.append(
            "## Review findings to address (MUST_FIX)\n\n" + "\n".join(findings) + "\n"
        )
    posting = render_posting_section(
        ticket_id, client_name, plan_only=True, github=github
    )
    parts.append(posting)
    parts.append(f"## Current draft\n\n{body.rstrip()}\n")
    return "\n".join(parts)


def revise_plan(
    run: _Run,
    target: _McpTarget,
    *,
    body: str,
    findings: Sequence[str] = (),
    resolutions: str | None = None,
    sentinel_tier: str | None = None,
    asked_ids: Sequence[str] = (),
) -> RevisionOutcome:
    """Run one revision turn on *body* and validate it (never raises on output).

    *body* is the draft on disk. *asked_ids* are the findings the turn may
    dispute. An outcome with no text leaves the pre-turn draft on disk.

    A Working-plan rejection gets the dispatch's format re-emit when the defect is
    only a misformatted heading (and, with *sentinel_tier*, a repairable tier-line
    count). Every other rejection stands as is.
    """
    prompt = render_revision_prompt(
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
        body=body,
        github=target.github,
        findings=findings,
        resolutions=resolutions,
    )
    with draft_turn(
        run.worktree,
        client=run.client.name,
        ticket_id=run.task.ticket_id,
        log=run.posts,
    ) as draft:
        outcome = plan_text_turn(
            run,
            target,
            prompt,
            label="revision",
            disputing=bool(findings),
            asked_ids=asked_ids,
        )
        if outcome.text is None:
            return outcome
        resolved = resolutions is not None
        rejection = check_working_plan(body, outcome.text, resolutions=resolved)
        if rejection is not None:
            repaired = repair_revision_headings(
                run,
                target,
                text=outcome.text,
                headings=(
                    *REQUIRED_HEADINGS,
                    *ACCUMULATOR_HEADINGS,
                    CONFORMANCE_HEADING,
                ),
                rejection=rejection,
                rerun=functools.partial(check_working_plan, body, resolutions=resolved),
                sentinel_tier=sentinel_tier,
            )
            outcome = dataclasses.replace(repaired, disputes=outcome.disputes)
        # The re-emit must change the revision, not the original: it can put
        # the original straight back.
        if (
            outcome.text is not None
            and draft.holds(outcome.text)
            and not disputes_every(asked_ids, outcome.disputes)
        ):
            return unchanged_draft_outcome("revision")
        if outcome.text is not None:
            draft.keep()
        return outcome


def blocking_findings_exit(
    run: _Run, plan_text: str, block: StationBlock, *, revision_ran: bool
) -> _Exit:
    """A persisting MUST_FIX: blocked with the draft; the station posted it."""
    fingerprint = _write_draft_best_effort(run, plan_text)
    exit_ = run.blocked(
        STAGE_PLAN_REVIEWED,
        block.reason,
        block.details,
        plan_draft_fingerprint=fingerprint,
        error_kind=PLAN_REVISION_FAILED if revision_ran else None,
    )
    result = _with_friction(exit_.result, [f"{BLOCKING_FRICTION_PREFIX}{block.role}"])
    return _Exit(result)


__all__ = [
    "BLOCKING_FRICTION_PREFIX",
    "REQUIRED_HEADINGS",
    "REVISION_HEADER",
    "RevisionOutcome",
    "blocking_findings_exit",
    "check_working_plan",
    "render_revision_prompt",
    "revise_plan",
]
