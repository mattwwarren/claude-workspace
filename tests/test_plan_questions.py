"""``cw.plan_questions``: the codex PLAN turn's questions file (#4601)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from cw.plan_questions import (
    PLAN_QUESTIONS_RELATIVE_PATH,
    PlanQuestions,
    PlanQuestionsError,
    clear_plan_questions,
    questions_mismatch,
    read_plan_questions,
)

if TYPE_CHECKING:
    from pathlib import Path

_AMBIGUITY: dict[str, Any] = {
    "question": "Which store?",
    "alternatives": ["(a) redis", "(b) disk"],
}
_PREMISE: dict[str, Any] = {"premise": "X holds", "details": "unread"}


def _write(worktree: Path, text: str) -> Path:
    path = worktree / PLAN_QUESTIONS_RELATIVE_PATH
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_missing_file_has_no_questions(tmp_path: Path) -> None:
    assert read_plan_questions(tmp_path) == PlanQuestions(ambiguities=[], premises=[])


def test_a_valid_file_keeps_its_items_unchanged(tmp_path: Path) -> None:
    _write(tmp_path, json.dumps({"ambiguities": [_AMBIGUITY], "premises": [_PREMISE]}))
    questions = read_plan_questions(tmp_path)
    assert questions.ambiguities == [_AMBIGUITY]
    assert questions.premises == [_PREMISE]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("{SECRET", id="invalid-json"),
        pytest.param('["SECRET"]', id="not-an-object"),
        pytest.param(
            '{"ambiguities": [], "premises": [], "note": "SECRET"}', id="unknown-key"
        ),
        pytest.param('{"ambiguities": []}', id="missing-key"),
        pytest.param('{"ambiguities": "SECRET", "premises": []}', id="not-a-list"),
        pytest.param('{"ambiguities": ["SECRET"], "premises": []}', id="not-an-item"),
    ],
)
def test_an_unusable_file_raises_without_quoting_it(tmp_path: Path, text: str) -> None:
    _write(tmp_path, text)
    with pytest.raises(PlanQuestionsError, match=r"plan-questions\.json") as info:
        read_plan_questions(tmp_path)
    assert "SECRET" not in str(info.value)


def test_an_unreadable_file_raises(tmp_path: Path) -> None:
    (tmp_path / PLAN_QUESTIONS_RELATIVE_PATH).mkdir(parents=True)
    with pytest.raises(PlanQuestionsError, match="IsADirectoryError"):
        read_plan_questions(tmp_path)


def test_clear_is_idempotent(tmp_path: Path) -> None:
    path = _write(tmp_path, "{}")
    clear_plan_questions(tmp_path)
    assert not path.exists()
    clear_plan_questions(tmp_path)


def test_mismatch_names_the_list_that_differs() -> None:
    second = {"question": "Which queue?"}
    questions = PlanQuestions(ambiguities=[_AMBIGUITY, second], premises=[_PREMISE])
    both = [_AMBIGUITY, second]

    def _mismatch(
        ambiguities: list[dict[str, Any]], premises: list[dict[str, Any]]
    ) -> str | None:
        return questions_mismatch(questions, ambiguities=ambiguities, premises=premises)

    assert _mismatch(both, [_PREMISE]) is None
    assert _mismatch([second, _AMBIGUITY], [_PREMISE]) == "ambiguities"
    assert _mismatch(both, []) == "premises"
    assert _mismatch([], []) == "ambiguities, premises"
