"""Drift guard: every codex/claude launch site is classified for the read-only guard.

The shared :mod:`tests._launch_site_scan` finds every ``(file, function)`` that
launches a turn (an ``"exec"`` argv literal or a ``*runner.run(...)`` call).
Each must be listed in :data:`_SITES` as GUARDED (a read-only role whose turn
runs under :mod:`cw.read_only_guard`) or WRITE_ROLE (a role that is meant to
write, with the reason). For a GUARDED runner call the test also asserts the
shape (#4249): the call sits in the body of a ``try`` whose ``finally`` calls
``<guard>.verify()``, and the named function calls ``<guard>.before()`` first.

The guarded run sites are the small helpers each seam extracted to stay inside
the complexity limits (``_run_guarded_turn``, ``_guarded_probe_run``,
``_guarded_run``, ``_guarded_turn``), not their callers; the plan's table named
the callers.
"""

from __future__ import annotations

import ast
from typing import Final

import pytest

from tests._launch_site_scan import SRC, is_launch_node, parse_module, scan_launch_sites

GUARDED: Final = "guarded"
WRITE_ROLE: Final = "write_role"

# (file, enclosing function) -> (classification, note)
_SITES: Final[dict[tuple[str, str], tuple[str, str]]] = {
    ("cli/guard_host_kill.py", "<module>"): (
        WRITE_ROLE,
        'not a launch: "exec" is the shell builtin in the wrapper table',
    ),
    ("codex_review/_roles.py", "_run_codex_with_audit_degrade"): (
        GUARDED,
        "reviewer roles, the engine aggregator and the one-turn engine turn "
        "(#4332); one before/verify spans the audit-flag retry",
    ),
    ("codex_review/_roles.py", "_build_generic_codex_argv"): (
        GUARDED,
        "argv of the guarded reviewer, aggregator and engine-turn launch",
    ),
    ("codex_plan/_run.py", "_guarded_run"): (GUARDED, "PLAN scan/revision turn"),
    ("codex_plan/_argv.py", "build_plan_argv"): (GUARDED, "PLAN argv"),
    ("codex_finalize/_run.py", "turn"): (GUARDED, "FINALIZE turn"),
    ("codex_finalize/_argv.py", "build_finalize_argv"): (GUARDED, "FINALIZE argv"),
    ("tracker_io/_turn.py", "_run_guarded_turn"): (
        GUARDED,
        "tracker courier turn (scratch guard)",
    ),
    ("tracker_io/_argv.py", "build_tracker_io_argv"): (GUARDED, "courier argv"),
    ("codex_review/_capability.py", "_guarded_probe_run"): (
        GUARDED,
        "capability probe (scratch guard)",
    ),
    ("codex_review/_capability.py", "_build_probe_argv"): (GUARDED, "probe argv"),
    ("claude_review/_roles.py", "_guarded_turn"): (GUARDED, "claude reviewer role"),
    ("codex_impl/_run.py", "turn"): (WRITE_ROLE, "IMPL writes the change"),
    ("codex_impl/_argv.py", "build_impl_argv"): (WRITE_ROLE, "IMPL argv"),
    ("codex_fix_loop/commit.py", "_run_fix_and_commit"): (
        WRITE_ROLE,
        "a fix cycle writes and commits",
    ),
    ("codex_fix_loop/commit.py", "_run_repair_turn"): (
        WRITE_ROLE,
        "the repair turn writes",
    ),
    ("codex_fix_loop/commit.py", "_build_fix_codex_argv"): (
        WRITE_ROLE,
        "fix argv",
    ),
}

# GUARDED runner-call sites: (file, launching function, function calling before()).
_RUN_SITES: Final[list[tuple[str, str, str]]] = [
    ("codex_review/_roles.py", "_run_codex_with_audit_degrade", "same"),
    ("codex_plan/_run.py", "_guarded_run", "same"),
    ("codex_finalize/_run.py", "turn", "same"),
    ("tracker_io/_turn.py", "_run_guarded_turn", "same"),
    ("codex_review/_capability.py", "_guarded_probe_run", "same"),
    ("claude_review/_roles.py", "_guarded_turn", "_run_claude_role"),
]


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    msg = f"function {name!r} not found"
    raise AssertionError(msg)


def _calls_method(nodes: list[ast.stmt], method: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method
        for stmt in nodes
        for node in ast.walk(stmt)
    )


def _run_call_is_verified(function: ast.FunctionDef) -> bool:
    """Every runner call in *function* sits in a ``try`` whose finally verifies."""
    guarded: set[int] = set()
    launches = {
        id(node)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and is_launch_node(node)
    }
    for node in ast.walk(function):
        if isinstance(node, ast.Try) and _calls_method(node.finalbody, "verify"):
            guarded.update(id(inner) for stmt in node.body for inner in ast.walk(stmt))
    return bool(launches) and launches <= guarded


def test_every_launch_site_is_classified() -> None:
    unclassified = sorted(scan_launch_sites() - set(_SITES))

    assert not unclassified, (
        "new launch site(s) not classified for the read-only guard; add each to "
        f"_SITES as GUARDED (and guard it) or WRITE_ROLE with a reason: "
        f"{unclassified}"
    )


def test_the_table_has_no_stale_entries() -> None:
    stale = sorted(set(_SITES) - scan_launch_sites())

    assert not stale, f"classified launch site(s) no longer exist: {stale}"


def test_classifications_are_known_values() -> None:
    assert {kind for kind, _note in _SITES.values()} <= {GUARDED, WRITE_ROLE}


def test_every_guarded_runner_call_is_checked_for_shape() -> None:
    run_sites = {(file, function) for file, function, _holder in _RUN_SITES}
    guarded_runs = {
        site
        for site, (kind, _note) in _SITES.items()
        if kind == GUARDED and not site[1].startswith(("_build", "build"))
    }

    assert guarded_runs == run_sites


@pytest.mark.parametrize(("file", "function", "holder"), _RUN_SITES)
def test_a_guarded_run_verifies_in_a_finally_after_before(
    file: str, function: str, holder: str
) -> None:
    tree, _parents = parse_module(SRC / file)
    launcher = _function(tree, function)
    before_holder = launcher if holder == "same" else _function(tree, holder)

    assert _run_call_is_verified(launcher)
    assert _calls_method(before_holder.body, "before")
