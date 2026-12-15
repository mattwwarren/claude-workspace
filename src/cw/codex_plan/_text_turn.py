"""The codex PLAN text turn: one read-only turn that returns ``plan_markdown`` (#3464).

Shared by the Working-plan revision (:mod:`cw.codex_plan._revise`) and the
format re-emit (:mod:`cw.codex_plan._reemit`). Both launch the same strict
:class:`~cw.codex_plan._result.ReviseTurnDocument` schema through
:meth:`cw.codex_plan._run._Run.turn`, and both need the same launch, capacity
and parse handling. This module does that once. It never validates the text:
each caller applies its own rules to what comes back.

A findings revision (#4254) answers with
:class:`~cw.codex_plan._result.DisputingReviseDocument` instead, so the
reviser can dispute a finding; its disputes ride back on the outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from cw.codex_plan._exits import _Exit
from cw.codex_plan._result import (
    DisputingReviseDocument,
    FindingDispute,
    ReviseTurnDocument,
)
from cw.codex_review import (
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
    _is_codex_usage_limit_error,
    _is_model_capacity_error,
    _terminal_message_detail,
)
from cw.openai_strict_schema import to_openai_strict_schema

if TYPE_CHECKING:
    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_runner import CodexRunResult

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
    itself returned (a tracker-MCP argv refusal).
    """

    text: str | None
    reason: str = ""
    backend_refusal: str | None = None
    message: str = ""
    exit: _Exit | None = None
    disputes: tuple[FindingDispute, ...] = ()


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


def _parse(
    content: str | None, *, disputing: bool
) -> tuple[str, tuple[FindingDispute, ...]] | None:
    if content is None or not content.strip():
        return None
    try:
        if disputing:
            document = DisputingReviseDocument.model_validate_json(content)
            return document.plan_markdown, tuple(document.disputes or ())
        return ReviseTurnDocument.model_validate_json(content).plan_markdown, ()
    except ValidationError:
        return None


def plan_text_turn(
    run: _Run, target: _McpTarget, prompt: str, *, label: str, disputing: bool = False
) -> RevisionOutcome:
    """Launch one text turn on *prompt* and return its raw ``plan_markdown``.

    The text is not cleaned or checked here. *label* names the turn in the
    failure reasons: ``"revision"`` keeps the revision's historical strings.
    *disputing* selects the findings-revision schema and returns its disputes.
    """
    schema = DISPUTING_REVISE_TURN_SCHEMA if disputing else REVISE_TURN_SCHEMA
    turn = run.turn(prompt, target, schema=schema)
    if isinstance(turn, _Exit):
        return RevisionOutcome(None, f"the {label} turn could not launch", exit=turn)
    if turn.returncode != 0 or turn.timed_out:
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
    parsed = _parse(turn.output_file_content, disputing=disputing)
    if parsed is None:
        return RevisionOutcome(None, f"the {label} turn wrote no valid document")
    text, disputes = parsed
    return RevisionOutcome(text, disputes=disputes)


__all__ = [
    "DISPUTING_REVISE_TURN_SCHEMA",
    "REVISE_TURN_SCHEMA",
    "RevisionOutcome",
    "plan_text_turn",
    "refusal_block",
]
