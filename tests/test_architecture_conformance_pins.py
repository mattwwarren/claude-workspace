"""Source-scan pins for ARCHITECTURE.md invariants no other test covers (#4448).

One pin today: ADR-0011 and ARCHITECTURE.md §7.10/§8.10. Every ``TicketTask``
status change goes through ``transition_task_status``. The scan reads any
``.status`` assignment in ``src/``, whatever the target is called, and does not
see ``setattr`` or ``model_copy(update=...)``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests._shared.source_scan import mentions_identifier
from tests._shared.workflow_text import _SRC_ROOT, _iter_src_files

# (file, enclosing function, target): the seam, then three non-task ``status``
# fields (an API error's HTTP status, a watched PR's own status, and a Session
# restored from a saved tuple after a failed close).
_RECORDED_SITES = {
    ("cw/dev_queue/lifecycle.py", "transition_task_status", "task.status"),
    ("cw/operator_client.py", "__init__", "self.status"),
    ("cw/pr_hydrate/watched.py", "retire_terminal_watched_prs", "watched.status"),
    ("cw/reconcile/shipped_release.py", "_close_unpinned", "session.status"),
}


def _status_writes(source: str) -> set[tuple[str, str]]:
    """``(enclosing function, target)`` of each write not of a SessionStatus member."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            session = ast.unparse(node.value).startswith("SessionStatus.")
            found.update(
                (function, ast.unparse(leaf))
                for target in targets
                for leaf in ast.walk(target)
                if isinstance(leaf, ast.Attribute)
                and leaf.attr == "status"
                and not session
            )
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), "<module>")
    return found


def _sites(path: Path) -> set[tuple[str, str, str]]:
    source = path.read_text(encoding="utf-8")
    if not mentions_identifier(source, "status"):
        return set()
    rel = path.relative_to(_SRC_ROOT).as_posix()
    return {(rel, function, target) for function, target in _status_writes(source)}


def test_task_status_is_assigned_only_in_the_transition_seam() -> None:
    found = {site for path in _iter_src_files() for site in _sites(path)}

    assert found == _RECORDED_SITES, (
        "a `.status` write outside transition_task_status (ADR-0011): route a"
        " TicketTask change through the seam, or record a non-task field here"
    )


@pytest.mark.parametrize(
    "line",
    [
        "zz_item.status = QueueItemStatus.FAILED",
        "zz_item.status = new_status",
        "zz_item.status: QueueItemStatus = new_status",
        "zz_item.status, other = new_status, 1",
    ],
)
def test_the_scan_flags_a_write_whatever_the_target_is_called(line: str) -> None:
    assert _status_writes(f"def act():\n    {line}\n") == {("act", "zz_item.status")}


@pytest.mark.parametrize(
    "line",
    ["session.status = SessionStatus.IDLE", "seen = zz_item.status", "x.status: str"],
)
def test_the_scan_ignores_session_writes_reads_and_declarations(line: str) -> None:
    assert _status_writes(line) == set()
