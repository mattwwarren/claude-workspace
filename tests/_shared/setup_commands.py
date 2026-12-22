"""Real ``worktree_setup`` commands for tests, and a reader of what they did.

Shared by the dispatch-side tests (``test_dispatch_claim_worktree_setup.py``,
#4445) and the reviewer-side ones (``test_cli_worktree_setup.py``, #4389).
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_APPEND = "import os; open('order.txt', 'a').write({text!r} + os.getcwd() + '\\n')"


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _append(text: str) -> list[str]:
    """A command that appends *text* and its cwd to ``order.txt`` in the cwd."""
    return _py(_APPEND.format(text=text))


def _order(worktree: Path) -> list[str]:
    path = worktree / "order.txt"
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()
