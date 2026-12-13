"""The codex PLAN text turn: one read-only turn that returns ``plan_markdown`` (#3464).

Shared by the Working-plan revision (:mod:`cw.codex_plan._revise`) and the
format re-emit (:mod:`cw.codex_plan._reemit`). Both launch the same strict
:class:`~cw.codex_plan._result.ReviseTurnDocument` schema through
:meth:`cw.codex_plan._run._Run.turn`, and both need the same launch, capacity
and parse handling. This module does that once. It never validates the text:
each caller applies its own rules to what comes back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from cw.codex_plan._exits import _Exit
from cw.codex_plan._result import ReviseTurnDocument
from cw.codex_review import _is_model_capacity_error
from cw.openai_strict_schema import to_openai_strict_schema

if TYPE_CHECKING:
    from cw.codex_plan._run import _McpTarget, _Run

#: The strict ``-o`` schema the text turn answers with.
REVISE_TURN_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    ReviseTurnDocument.model_json_schema()
)


@dataclass(frozen=True)
class RevisionOutcome:
    """A text turn's result: the returned text, or why there is none.

    ``capacity`` marks a provider capacity failure (retryable); ``exit`` is a
    cw-built exit the turn itself returned (a tracker-MCP argv refusal).
    """

    text: str | None
    reason: str = ""
    capacity: bool = False
    exit: _Exit | None = None


def _parse(content: str | None) -> str | None:
    if content is None or not content.strip():
        return None
    try:
        return ReviseTurnDocument.model_validate_json(content).plan_markdown
    except ValidationError:
        return None


def plan_text_turn(
    run: _Run, target: _McpTarget, prompt: str, *, label: str
) -> RevisionOutcome:
    """Launch one text turn on *prompt* and return its raw ``plan_markdown``.

    The text is not cleaned or checked here. *label* names the turn in the
    failure reasons: ``"revision"`` keeps the revision's historical strings.
    """
    turn = run.turn(prompt, target, schema=REVISE_TURN_SCHEMA)
    if isinstance(turn, _Exit):
        return RevisionOutcome(None, f"the {label} turn could not launch", exit=turn)
    if turn.returncode != 0 or turn.timed_out:
        if _is_model_capacity_error(turn):
            return RevisionOutcome(None, "model capacity", capacity=True)
        return RevisionOutcome(None, f"the {label} turn exited {turn.returncode}")
    text = _parse(turn.output_file_content)
    if text is None:
        return RevisionOutcome(None, f"the {label} turn wrote no valid document")
    return RevisionOutcome(text)


__all__ = ["REVISE_TURN_SCHEMA", "RevisionOutcome", "plan_text_turn"]
