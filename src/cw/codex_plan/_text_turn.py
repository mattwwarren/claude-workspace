"""The codex PLAN text turn: one turn that edits ``.cw/plan-draft.md`` (#3464, #4601).

Shared by the Working-plan revision (:mod:`cw.codex_plan._revise`) and the
format re-emit (:mod:`cw.codex_plan._reemit`). Both launch the same strict
:class:`~cw.codex_plan._result.ReviseTurnDocument` schema through
:meth:`cw.codex_plan._run._Run.turn`, and both need the same launch, capacity
and parse handling. This module does that once: it takes over the edited draft,
or puts the old one back, and records what the turn posted. It never validates
the text: each caller applies its own rules to what comes back.

A findings revision (#4254) answers with
:class:`~cw.codex_plan._result.DisputingReviseDocument` instead, so the
reviser can dispute a finding; its disputes ride back on the outcome.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from cw.codex_plan._exits import _Exit
from cw.codex_plan._result import (
    STAGE_PLAN_GENERATED,
    DisputingReviseDocument,
    FindingDispute,
    ReviseTurnDocument,
)
from cw.codex_plan._turn_io import adopt_draft, draft_turn
from cw.codex_review import (
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
    _is_codex_usage_limit_error,
    _is_model_capacity_error,
    _terminal_message_detail,
)
from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.plan_review import kept_disputes
from cw.stage_verification.plan_gates import CODEX_PLAN_ARTIFACT_MISSING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_plan._turn_io import DraftTurn
    from cw.codex_runner import CodexRunResult

_log = logging.getLogger(__name__)

#: The strict ``-o`` schema the text turn answers with.
REVISE_TURN_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    ReviseTurnDocument.model_json_schema()
)
#: The strict ``-o`` schema a findings revision answers with (#4254).
DISPUTING_REVISE_TURN_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    DisputingReviseDocument.model_json_schema()
)


@dataclass(frozen=True)
class RevisionOutcome:
    """A text turn's result: the returned text, or why there is none.

    ``backend_refusal`` names a retryable backend refusal
    (``codex_usage_limit`` or ``codex_model_capacity``, #4171); ``message`` is
    codex's own redacted failure message; ``exit`` is a cw-built exit the turn
    itself returned (a read-only guard refusal, or the blocker the turn reported).
    ``artifact_missing``: the turn ran and left the draft missing or unchanged.
    """

    text: str | None
    reason: str = ""
    backend_refusal: str | None = None
    message: str = ""
    exit: _Exit | None = None
    disputes: tuple[FindingDispute, ...] = ()
    artifact_missing: bool = False


#: The short note each backend refusal leaves in ``RevisionOutcome.reason``.
_REFUSAL_NOTES: Final = {
    CODEX_USAGE_LIMIT: "codex usage limit",
    CODEX_MODEL_CAPACITY: "model capacity",
}
#: The phrase each backend refusal reads as in blocker details.
_REFUSAL_PHRASES: Final = {
    CODEX_USAGE_LIMIT: "hit a codex usage limit",
    CODEX_MODEL_CAPACITY: "hit a model capacity limit",
}


def refusal_block(
    outcome: RevisionOutcome, subject: str, *, suffix: str = ""
) -> tuple[str, str]:
    """The blocker reason and details for *outcome*'s backend refusal (#4171).

    *subject* names the turn (``"the plan revision turn"``); codex's message
    follows the phrase, and *suffix* follows the message.
    """
    reason = outcome.backend_refusal or CODEX_MODEL_CAPACITY
    details = f"{subject} {_REFUSAL_PHRASES[reason]}"
    if outcome.message:
        details = f"{details}: {outcome.message}"
    return reason, f"{details}{suffix}"


def _refusal_of(turn: CodexRunResult) -> str | None:
    """The backend refusal *turn* failed with, or ``None`` for any other failure."""
    if _is_codex_usage_limit_error(turn):
        return CODEX_USAGE_LIMIT
    if _is_model_capacity_error(turn):
        return CODEX_MODEL_CAPACITY
    return None


def disputes_every(
    asked_ids: Sequence[str], disputes: Sequence[FindingDispute]
) -> bool:
    """Whether *disputes* answer every finding asked, so the draft may stay."""
    kept, _ = kept_disputes(asked_ids, disputes)
    return bool(asked_ids) and set(asked_ids) <= kept.keys()


def unchanged_draft_outcome(label: str) -> RevisionOutcome:
    """The outcome of a *label* turn that left no new draft behind."""
    return RevisionOutcome(
        None,
        f"{CODEX_PLAN_ARTIFACT_MISSING}: the {label} turn left "
        f"{PLAN_DRAFT_RELATIVE_PATH} missing or unchanged",
        artifact_missing=True,
    )


def _parse(content: str | None, *, disputing: bool) -> ReviseTurnDocument | None:
    if content is None or not content.strip():
        return None
    model = DisputingReviseDocument if disputing else ReviseTurnDocument
    try:
        return model.model_validate_json(content)
    except ValidationError:
        return None


def _failed_turn(turn: CodexRunResult, label: str) -> RevisionOutcome | None:
    """Why *turn* did not finish, or ``None`` when it did."""
    if turn.returncode == 0 and not turn.timed_out:
        return None
    message = _terminal_message_detail(turn.stdout)
    refusal = _refusal_of(turn)
    if refusal is not None:
        return RevisionOutcome(
            None, _REFUSAL_NOTES[refusal], backend_refusal=refusal, message=message
        )
    reason = f"the {label} turn exited {turn.returncode}"
    if message:
        reason = f"{reason}: {message}"
    return RevisionOutcome(None, reason, message=message)


def _adopted(
    run: _Run, draft: DraftTurn, *, label: str, require_change: bool
) -> str | None:
    """The turn's draft, taken over by cw; ``None`` when there is no usable one."""
    try:
        return adopt_draft(
            run.worktree,
            draft,
            book=run.book.block,
            require_change=require_change,
        )
    except OSError as exc:
        _log.warning(
            "codex plan draft not adopted ticket=%s turn=%s error=%s",
            run.task.ticket_id,
            label,
            type(exc).__name__,
        )
        return None


def plan_text_turn(
    run: _Run,
    target: _McpTarget,
    prompt: str,
    *,
    label: str,
    disputing: bool = False,
    asked_ids: Sequence[str] = (),
) -> RevisionOutcome:
    """Launch one text turn on *prompt* and return the draft body it left.

    The text is not checked here. *label* names the turn in the failure reasons:
    ``"revision"`` keeps the revision's historical strings. *disputing* selects
    the findings-revision schema and returns its disputes. The draft must change,
    unless the turn disputes every one of *asked_ids* with evidence. An outcome
    with no text leaves the pre-turn draft on disk.
    """
    schema = DISPUTING_REVISE_TURN_SCHEMA if disputing else REVISE_TURN_SCHEMA
    with draft_turn(
        run.worktree,
        client=run.client.name,
        ticket_id=run.task.ticket_id,
        log=run.posts,
    ) as draft:
        turn = run.turn(prompt, target, schema=schema)
        if isinstance(turn, _Exit):
            reason = f"the {label} turn could not launch"
            return RevisionOutcome(None, reason, exit=turn)
        document = _parse(turn.output_file_content, disputing=disputing)
        failed = _failed_turn(turn, label)
        if failed is not None:
            # A turn that failed after posting still posted: keep its report.
            if document is not None:
                run.posts.add(document.posted_comment_ids, document.post_failure_reason)
            return failed
        if document is None:
            return RevisionOutcome(None, f"the {label} turn wrote no valid document")
        return _accept(run, draft, document, label=label, asked_ids=asked_ids)


def _accept(
    run: _Run,
    draft: DraftTurn,
    document: ReviseTurnDocument,
    *,
    label: str,
    asked_ids: Sequence[str],
) -> RevisionOutcome:
    """The outcome of a turn that returned *document*."""
    if document.blocker is not None:
        run.posts.add(document.posted_comment_ids, document.post_failure_reason)
        blocker = document.blocker
        exit_ = run.blocked(STAGE_PLAN_GENERATED, blocker.reason, blocker.details)
        return RevisionOutcome(None, blocker.details, exit=exit_)
    disputes: tuple[FindingDispute, ...] = ()
    if isinstance(document, DisputingReviseDocument):
        disputes = tuple(document.disputes or ())
    require_change = not disputes_every(asked_ids, disputes)
    body = _adopted(run, draft, label=label, require_change=require_change)
    if body is None:
        run.posts.add(document.posted_comment_ids, document.post_failure_reason)
        return unchanged_draft_outcome(label)
    draft.keep()
    run.posts.report(
        document.posted_comment_ids,
        document.post_failure_reason,
        label=label,
        expected=not draft.holds(body),
    )
    return RevisionOutcome(body, disputes=disputes)


__all__ = [
    "DISPUTING_REVISE_TURN_SCHEMA",
    "REVISE_TURN_SCHEMA",
    "RevisionOutcome",
    "disputes_every",
    "plan_text_turn",
    "refusal_block",
    "unchanged_draft_outcome",
]
