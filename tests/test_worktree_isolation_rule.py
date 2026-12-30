"""Tests for ``cw.models.worktree_isolation_rule`` (#4595, closes #4002).

cw no longer denies ``EnterWorktree`` to its workers; the prompt says why the
call is unnecessary instead. The stage docs must therefore never instruct it.
"""

from __future__ import annotations

from pathlib import Path

from cw.models.worktree_isolation_rule import WORKTREE_ISOLATION_RULE
from tests._reconcile_helpers import WORKTREE_ISOLATION_SENTENCE

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOL = "EnterWorktree"
# The one line in each doc that names the tool, and why it is not an instruction.
_ALLOWED_MENTIONS = {
    # A heading: skip the redundant call.
    ".claude/commands/auto-dev-impl.md": (
        "### Dispatch Detection — #766 "
        "(skip redundant EnterWorktree when already in a cw worktree)"
    ),
    # A warning: the call hangs.
    ".claude/commands/auto-dev-finalize.md": (
        "> `EnterWorktree` into the real worktree, and "
        "**that call hangs with no result, killing both"
    ),
}


def test_rule_wording_is_pinned() -> None:
    assert WORKTREE_ISOLATION_RULE == WORKTREE_ISOLATION_SENTENCE
    assert "Do not call `EnterWorktree`" in WORKTREE_ISOLATION_RULE
    assert "inside its own git worktree" in WORKTREE_ISOLATION_RULE


def test_no_stage_doc_or_skill_instructs_the_call() -> None:
    """#4002: a doc that told a worker to enter a worktree would contradict the rule."""
    mentions = {
        str(path.relative_to(_REPO_ROOT)): [
            line.strip() for line in text.splitlines() if _TOOL in line
        ]
        for tree in ("commands", "skills")
        for path in sorted((_REPO_ROOT / ".claude" / tree).rglob("*"))
        if path.is_file()
        and _TOOL in (text := path.read_text(encoding="utf-8", errors="replace"))
    }
    assert mentions == {doc: [line] for doc, line in _ALLOWED_MENTIONS.items()}
