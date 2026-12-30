"""What a conflict turn may change beyond the plan (#4145).

Run-level tests drive ``run_codex_impl_stage`` through the run tests' own
harness. ``origin/main`` conflicts with the branch in the planned ``clash.py``
and also changes an unrelated, unplanned file cleanly. The turn may keep what
git's merge wrote there; anything else it does to that file is held to the fence
and to gate 2.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.branch_ahead import merge_in_progress
from cw.models import Stage, TicketTask
from cw.stage_verification.impl_gates import run_scope_conformance
from tests._codex_review_helpers import exclude_cw_dir
from tests._shared.git_repos import (
    diverge_origin_default,
    git_in,
    leave_conflicting_merge,
    push_commit_to_origin,
)
from tests._shared.stop_hook_context import _write_hook_context_file
from tests._tool_fakes import (
    editing_reply,
    impl_sentinel,
    impl_turn_result,
    stdin_contains,
)
from tests.test_codex_impl_run import (
    BRANCH,
    IMPL_TURN,
    PLAN,
    TICKET,
    WIDGET,
    Harness,
    _assert_block,
    _repin,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.codex_runner import CodexRunResult

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_CLASH = "clash.py"
_PLAN = PLAN.replace(f"- {WIDGET}\n", f"- {WIDGET}\n- {_CLASH}\n", 1)
_NO_MANIFEST_PLAN = "## Summary\n\nAdd the widget.\n\n**Scope tier:** small\n"
_NEW = "unrelated.py"
_KEPT = "kept.py"
_SCOPE_DRIFT = "codex_fix_scope_drift"

# (what origin/main does, what the turn writes, what it deletes, the file)
_TURN_EDITS = [
    pytest.param("add", {_NEW: "turn\n"}, (), _NEW, id="edits-an-added-file"),
    pytest.param("add", {}, (_NEW,), _NEW, id="deletes-an-added-file"),
    pytest.param("modify", {_KEPT: "turn\n"}, (), _KEPT, id="edits-a-modified-file"),
    pytest.param("modify", {_KEPT: "old\n"}, (), _KEPT, id="reverts-a-base-change"),
    pytest.param("modify", {}, (_KEPT,), _KEPT, id="deletes-a-modified-file"),
    pytest.param("delete", {_KEPT: "old\n"}, (), _KEPT, id="restores-a-deleted-file"),
]


def _diverge(h: Harness, tmp_path: Path, base_change: str) -> None:
    """Conflict in ``clash.py``; origin/main also makes *base_change* cleanly."""
    side = tmp_path / "side"
    push_commit_to_origin(h.origin, "main", side, _KEPT, "old\n")
    git_in(h.worktree, "fetch", "origin")
    git_in(h.worktree, "merge", "origin/main")
    diverge_origin_default(h.worktree, h.origin, BRANCH, side, _CLASH)
    if base_change == "add":
        push_commit_to_origin(h.origin, "main", side, _NEW, "theirs\n")
    elif base_change == "modify":
        push_commit_to_origin(h.origin, "main", side, _KEPT, "new\n")
    else:
        git_in(side, "rm", _KEPT)
        git_in(side, "commit", "-m", f"delete {_KEPT}")
        git_in(side, "push", "origin", "main")


def _turn(h: Harness, write: dict[str, str], delete: tuple[str, ...] = ()) -> None:
    """Script a turn that resolves ``clash.py``, then writes and deletes."""
    reply = editing_reply(
        h.worktree,
        {_CLASH: "resolved\n", **write},
        impl_turn_result(impl_sentinel(ticket_id=TICKET)),
    )

    def _act(argv: list[str], stdin: str | None) -> CodexRunResult:
        for name in delete:
            (h.worktree / name).unlink()
        return reply(argv, stdin)

    h.runner.add(stdin_contains(IMPL_TURN), _act)


def _adopt_mid_merge(h: Harness) -> None:
    """Leave the merge an earlier run began, with the regress marker to adopt it."""
    leave_conflicting_merge(h.worktree)
    task = TicketTask(
        ticket_id=TICKET,
        client="test",
        stage=Stage.IMPL,
        regressed_into_stage=Stage.IMPL,
    )
    _write_hook_context_file(h.worktree, task=task, ticket_id=TICKET, client="test")
    exclude_cw_dir(
        h.worktree, (".claude/cw-context.json*", ".claude/settings.local.json")
    )


def _assert_refused(h: Harness, result: Any, path: str, tip: str) -> None:
    _assert_block(result, _SCOPE_DRIFT)
    assert result.blocker is not None
    assert path in result.blocker.details
    assert h.origin_tip() == tip
    assert merge_in_progress(h.worktree) is False


def _assert_concluded(h: Harness, result: Any) -> None:
    assert result.status == "stage_complete", result.blocker and result.blocker.details
    parents = git_in(h.worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3
    assert h.origin_tip() == h.head()


@pytest.mark.parametrize(("base_change", "write", "delete", "path"), _TURN_EDITS)
def test_a_turn_that_changes_an_unplanned_merge_file_is_blocked(
    harness: Callable[..., Harness],
    tmp_path: Path,
    base_change: str,
    write: dict[str, str],
    delete: tuple[str, ...],
    path: str,
) -> None:
    h = harness(plan=_PLAN)
    _diverge(h, tmp_path, base_change)
    tip = h.origin_tip()
    _turn(h, write, delete)

    _assert_refused(h, h.run(), path, tip)


@pytest.mark.parametrize("base_change", ["add", "modify", "delete"])
def test_a_turn_that_leaves_the_merge_as_git_wrote_it_passes(
    harness: Callable[..., Harness], tmp_path: Path, base_change: str
) -> None:
    h = harness(plan=_PLAN)
    _diverge(h, tmp_path, base_change)
    _turn(h, {})

    _assert_concluded(h, h.run())


@pytest.mark.parametrize(
    ("write", "blocked"),
    [({_NEW: "turn\n"}, True), ({}, False)],
    ids=["edited", "untouched"],
)
def test_an_adopted_merge_is_held_to_the_same_fence(
    harness: Callable[..., Harness],
    tmp_path: Path,
    write: dict[str, str],
    blocked: bool,
) -> None:
    h = harness(plan=_PLAN)
    _diverge(h, tmp_path, "add")
    _adopt_mid_merge(h)
    tip = h.origin_tip()
    _turn(h, write)
    result = h.run()

    if blocked:
        _assert_refused(h, result, _NEW, tip)
    else:
        _assert_concluded(h, result)


def test_a_repair_row_is_held_to_the_same_fence(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = harness(repair=True, plan=_PLAN)
    _diverge(h, tmp_path, "add")
    _repin(h)
    tip = h.origin_tip()
    _turn(h, {_NEW: "turn\n"})

    _assert_refused(h, h.run(), _NEW, tip)


@pytest.mark.parametrize(
    ("write", "expected"),
    [({_NEW: "turn\n"}, {_NEW}), ({}, set())],
    ids=["edited", "untouched"],
)
def test_gate_2_sees_only_what_the_turn_changed(
    harness: Callable[..., Harness],
    tmp_path: Path,
    write: dict[str, str],
    expected: set[str],
) -> None:
    """With no file fence, gate 2 is what holds the turn's merge-side edit."""
    h = harness(plan=_NO_MANIFEST_PLAN)
    _diverge(h, tmp_path, "add")
    _turn(h, write)
    seen: list[set[str]] = []

    def _spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(set(kwargs["touched"]))
        return run_scope_conformance(*args, **kwargs)

    with patch("cw.codex_impl._post_turn.run_scope_conformance", _spy):
        h.run()

    (scoped,) = seen
    # The resume adds the branch's own earlier commit; the merge's files stay out.
    assert scoped - {_CLASH} == expected
