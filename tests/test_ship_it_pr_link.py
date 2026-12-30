"""``ship-it.md``'s ticket trailer: ``Closes``, or ``Refs`` when the plan says so.

The trailer fence is extracted from the doc and run in bash.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from tests._shared.git_repos import _clean_git_env
from tests._shared.workflow_text import _bash_fences, _cmd

if TYPE_CHECKING:
    from pathlib import Path


def _run_fence(cwd: Path, needle: str, tail: str = "") -> str:
    """Run ship-it's one bash fence containing *needle*, then *tail*."""
    fences = [f for f in _bash_fences(_cmd("ship-it.md")) if needle in f]
    assert len(fences) == 1
    script = f"{fences[0]}\n{tail}"
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _trailer(cwd: Path) -> str:
    return _run_fence(cwd, "Closes #", "printf '%s' \"$CLOSES_TRAILER\"")


def _context(root: Path, ticket_id: str) -> None:
    path = root / ".claude" / "cw-context.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"ticket_id": ticket_id}))


def _plan(root: Path, text: str) -> None:
    path = root / ".cw" / "plan.md"
    path.parent.mkdir()
    path.write_text(text)


def test_no_plan_closes(tmp_path: Path) -> None:
    _context(tmp_path, "42")
    assert _trailer(tmp_path) == "Closes #42"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("**PR link:** refs", "Refs #42"),
        ("**PR link:** closes", "Closes #42"),
        ("  **PR link:** refs", "Closes #42"),
        ("**PR link:** refs and more", "Closes #42"),
        ("**Scope tier:** small", "Closes #42"),
    ],
)
def test_plan_line_is_matched_exactly(tmp_path: Path, line: str, expected: str) -> None:
    _context(tmp_path, "42")
    _plan(tmp_path, f"# Plan\n\n{line}\n")
    assert _trailer(tmp_path) == expected


@pytest.mark.parametrize("ticket_id", [None, "ENG-42"])
def test_no_numeric_ticket_has_no_trailer(
    tmp_path: Path, ticket_id: str | None
) -> None:
    if ticket_id is not None:
        _context(tmp_path, ticket_id)
    _plan(tmp_path, "**PR link:** refs\n")
    assert _trailer(tmp_path) == ""


def test_body_template_carries_the_plan_notes() -> None:
    doc = _cmd("ship-it.md")
    template = doc[doc.index("```markdown") :]
    template = template[: template.index("\n```\n")]
    assert template.index("$PLAN_PR_NOTES") < template.index("${CLOSES_TRAILER}")
    assert "`## PR Description Notes`" in doc


@pytest.mark.parametrize("tail", ["", "\n## Files Modified\n\n- x.py\n"])
def test_plan_notes_are_printed_without_their_neighbours(
    tmp_path: Path, tail: str
) -> None:
    _plan(tmp_path, f"# Plan\n\n## PR Description Notes\n\n- untested\n{tail}")
    assert _run_fence(tmp_path, "PR Description Notes").strip() == "- untested"


def test_plan_without_notes_prints_nothing(tmp_path: Path) -> None:
    _plan(tmp_path, "# Plan\n\n## Files Modified\n\n- x.py\n")
    assert _run_fence(tmp_path, "PR Description Notes") == ""
