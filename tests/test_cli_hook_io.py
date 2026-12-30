"""Tests for ``cw.cli._hook_io``'s shared hook helpers (#1946).

``_hook_io`` backs several independent hook commands (``cw agent-spawn-pre``,
``cw signal-stop``, ...). This file exercises its
helpers directly so a change to the shared behaviour fails here first, rather
than in whichever consumer happens to cover the affected branch. The
cw-context.json lock/read/write primitives moved to ``cw._hook_context``
(#2458); their tests live in ``tests/test_hook_context.py``.
"""

from __future__ import annotations

from pathlib import Path

from cw._hook_context import _read_cw_context
from cw.cli import _hook_io
from cw.cli._hook_io import find_cw_context
from tests._shared.stop_hook_context import _write_hook_context_file


def _seeded_worktree(tmp_path: Path, name: str = "wt") -> Path:
    worktree = tmp_path / name
    worktree.mkdir()
    _write_hook_context_file(worktree)
    return worktree


def test_context_path_has_exactly_one_definition_in_this_module() -> None:
    """#2210: every read path joins ``HOOK_CONTEXT_RELATIVE_PATH``, not a
    second spelling of it.

    ``find_cw_context`` (#2210) and ``_read_cw_context`` each re-spelled the
    ``.claude/cw-context.json`` join inline while ``_write_cw_context_locked``
    used the shared constant — which is exactly how #2226's guard and this
    discovery would drift apart later (the read/write primitives now live in
    ``cw._hook_context``, pinned by the same check in its own test file). A
    literal is the mutation this test catches, so it asserts on the source
    rather than on behaviour (behaviour is identical either way, which is the
    problem).
    """
    source = Path(_hook_io.__file__).read_text(encoding="utf-8")
    assert '"cw-context.json"' not in source
    assert source.count("HOOK_CONTEXT_RELATIVE_PATH") >= 3


def test_find_cw_context_walks_up_to_the_nearest_context(
    tmp_path: Path, ancestor_free_dir: Path
) -> None:
    """The operator-run CLI guard is not handed a worktree root (#2210)."""
    worktree = _seeded_worktree(tmp_path)
    nested = worktree / "src" / "cw"
    nested.mkdir(parents=True)

    found = find_cw_context(nested)
    assert found is not None
    assert found == _read_cw_context(str(worktree))
    assert find_cw_context(ancestor_free_dir / "elsewhere") is None
