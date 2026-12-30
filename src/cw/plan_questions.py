"""The open questions of a codex PLAN draft, ``.cw/plan-questions.json`` (#4601).

The scan turn writes the file beside ``.cw/plan-draft.md`` before it posts, with
exactly the ``ambiguities`` and ``premises`` of its sentinel. The command that
renders the ticket comment reads it, so the numbers a reader sees come from this
file, and cw checks it against the sentinel after the turn.

The items are opaque here: the sentinel's own schema owns their shape. A leaf
module, because the CLI and the codex driver both import it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

PLAN_QUESTIONS_RELATIVE_PATH: Final = Path(".cw") / "plan-questions.json"


class PlanQuestionsError(ValueError):
    """The questions file exists and cannot be used."""


class PlanQuestions(BaseModel):
    """The file's content: both lists are required, and nothing else is allowed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ambiguities: list[dict[str, Any]]
    premises: list[dict[str, Any]]


def read_plan_questions(worktree: Path) -> PlanQuestions:
    """The questions under *worktree*; a missing file has none.

    Raises :class:`PlanQuestionsError` for a file that cannot be read or does not
    hold the two lists. The message carries no file content.
    """
    try:
        raw = (worktree / PLAN_QUESTIONS_RELATIVE_PATH).read_bytes()
    except FileNotFoundError:
        return PlanQuestions(ambiguities=[], premises=[])
    except OSError as exc:
        msg = f"{PLAN_QUESTIONS_RELATIVE_PATH} is unreadable: {type(exc).__name__}"
        raise PlanQuestionsError(msg) from exc
    try:
        return PlanQuestions.model_validate_json(raw)
    except ValidationError as exc:
        fault = exc.errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in fault["loc"]) or "document"
        msg = (
            f"{PLAN_QUESTIONS_RELATIVE_PATH} is not a questions document:"
            f" {where}: {fault['type']}"
        )
        raise PlanQuestionsError(msg) from exc


def clear_plan_questions(worktree: Path) -> None:
    """Remove the file, so a scan never sees an earlier round's questions."""
    (worktree / PLAN_QUESTIONS_RELATIVE_PATH).unlink(missing_ok=True)


def questions_mismatch(
    questions: PlanQuestions,
    *,
    ambiguities: Sequence[dict[str, Any]],
    premises: Sequence[dict[str, Any]],
) -> str | None:
    """The name of each list that differs in content or order; ``None`` if equal."""
    differing = [
        name
        for name, ours, theirs in (
            ("ambiguities", questions.ambiguities, ambiguities),
            ("premises", questions.premises, premises),
        )
        if ours != list(theirs)
    ]
    return ", ".join(differing) or None


__all__ = [
    "PLAN_QUESTIONS_RELATIVE_PATH",
    "PlanQuestions",
    "PlanQuestionsError",
    "clear_plan_questions",
    "questions_mismatch",
    "read_plan_questions",
]
