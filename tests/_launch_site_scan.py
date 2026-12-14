"""Shared AST scan for codex/claude launch sites under ``src/cw`` (#3063, #4249).

A launch takes one of two shapes: a string literal ``"exec"`` in an argv
builder, or ``<...runner>.run(...)``. :func:`scan_launch_sites` returns every
``(file, enclosing function)`` holding either shape, keyed by file relative to
``src/cw`` and by function name (not line number), so an unrelated edit does
not break a classification table.

Two drift guards consume it: ``tests/test_codex_usage_launch_sites.py`` (usage
accounting) and ``tests/test_read_only_guard_sites.py`` (read-only turn
guard). One scan, so the two tables classify the same set of sites.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "cw"


def enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    """Return the name of the innermost function holding *node*."""
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return node.name
    return "<module>"


def _runner_name(call: ast.Call) -> str | None:
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "run"):
        return None
    value = func.value
    if isinstance(value, ast.Name):
        return value.id
    if isinstance(value, ast.Attribute):
        return value.attr
    return None


def is_launch_node(node: ast.AST) -> bool:
    """Whether *node* is an ``"exec"`` literal or a ``*runner.run(...)`` call."""
    if isinstance(node, ast.Constant) and node.value == "exec":
        return True
    name = _runner_name(node) if isinstance(node, ast.Call) else None
    return name is not None and name.endswith("runner")


def parse_module(path: Path) -> tuple[ast.Module, dict[ast.AST, ast.AST]]:
    """Parse *path* and return its tree with a child-to-parent map."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    return tree, parents


def scan_launch_sites(src: Path = SRC) -> set[tuple[str, str]]:
    """Return every ``(file, enclosing function)`` launch site under *src*."""
    found: set[tuple[str, str]] = set()
    for path in sorted(src.rglob("*.py")):
        tree, parents = parse_module(path)
        relative = path.relative_to(src).as_posix()
        for node in ast.walk(tree):
            if is_launch_node(node):
                found.add((relative, enclosing_function(node, parents)))
    return found
