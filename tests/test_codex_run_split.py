"""Pins for the codex IMPL and FINALIZE run-module splits (#4174).

``cw.codex_impl._run`` was split into ``_pre_turn`` and ``_post_turn``, and the
ship tail of ``cw.codex_finalize._run`` moved to ``_ship``; its turn moved to
``_describe`` (#4604). Tests patch the names below by module path, and a patch is
only meaningful on the module whose function bodies read the name.
``monkeypatch.setattr`` and ``mock.patch`` fail
loudly on a missing attribute, but a name bound in two modules lets a patch on
the wrong one pass silently. These pins fail when a name gains or loses a
reader, so a stale patch target cannot go vacuous unnoticed.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Final

import pytest

from tests._package_split_helpers import (
    _imported_modules,
    _module_name,
    _package_files,
    _run_cold,
    _runtime_imports,
)

if TYPE_CHECKING:
    from pathlib import Path

_IMPL: Final = "cw.codex_impl"
_FINALIZE: Final = "cw.codex_finalize"

#: For each patched name, the module stems whose function bodies read it.
_LOOKUP_SITES: Final[dict[str, dict[str, frozenset[str]]]] = {
    _IMPL: {
        "uuid": frozenset({"_run"}),
        "require_impl_approval_argv": frozenset({"_run"}),
        "render_impl_prompt": frozenset({"_run"}),
        "_resolve_repo_slug": frozenset({"_pre_turn"}),
        "approved_extra": frozenset({"_pre_turn"}),
        "ingest_pending": frozenset({"_run"}),
        "_guards": frozenset({"_pre_turn"}),
        "merge_default_on_conflict": frozenset({"_pre_turn"}),
        "check_on_branch": frozenset({"_pre_turn"}),
        "probe_default_branch": frozenset({"_pre_turn"}),
        "check_fix_fence": frozenset({"_post_turn"}),
        "no_plan_sensitive_block": frozenset({"_post_turn"}),
        "push_and_verify_head": frozenset({"_post_turn"}),
        "run_quality_gates": frozenset({"_post_turn"}),
        "_commit": frozenset({"_post_turn"}),
        "run_scope_conformance": frozenset({"_post_turn"}),
        "merge_unresolved_block": frozenset({"_post_turn"}),
        "cycle_touched_paths": frozenset({"_post_turn"}),
        "merge_unconcluded_block": frozenset({"_post_turn"}),
        "staged_totals": frozenset({"_run", "_post_turn"}),
        "stage_cycle": frozenset({"_run", "_post_turn"}),
        "repair_allowed_files": frozenset({"_pre_turn", "_post_turn"}),
        "git_facts": frozenset({"_pre_turn", "_post"}),
    },
    _FINALIZE: {
        "git_facts": frozenset({"_run"}),
        "command_docs_root": frozenset({"_describe"}),
        "render_finalize_prompt": frozenset({"_describe"}),
        "record_pr_link_posted": frozenset({"_describe"}),
        "complete_session_through_door": frozenset({"_run"}),
        "detect_branch_pr": frozenset({"_run"}),
        "run_merge_gate": frozenset({"_run"}),
        "probe_default": frozenset({"_run"}),
        "push_ahead": frozenset({"_run"}),
        "create_pr_for": frozenset({"_run"}),
        "check_mergeability_repairing": frozenset({"_ship"}),
        "resolve_post_push_conflict": frozenset({"_ship"}),
        "mark_adopted_ready": frozenset({"_ship"}),
        "run_approval_fence": frozenset({"_ship"}),
        "run_review_artifacts": frozenset({"_ship"}),
        "check_automerge_allowed": frozenset({"_ship"}),
        "arm": frozenset({"_ship"}),
        "_context": frozenset({"_run", "_ship"}),
        "run_finalize_quality_gates": frozenset({"_run", "_ship"}),
    },
}

#: Modules that must not import a ``._run`` module at runtime (no cycle).
_NO_RUNTIME_RUN_IMPORT: Final = (
    "cw.codex_impl._pre_turn",
    "cw.codex_impl._post_turn",
    "cw.codex_impl._post",
    "cw.codex_impl._type_gate",
    "cw.codex_impl._gate_repair",
    "cw.codex_finalize._describe",
    "cw.codex_finalize._ship",
)

#: The modules the split created.
_NEW_MODULES: Final = (
    "cw.codex_impl._pre_turn",
    "cw.codex_impl._post_turn",
    "cw.codex_finalize._describe",
    "cw.codex_finalize._ship",
)

#: CLAUDE.md's module ceiling.
_CEILING: Final = 1000


def _function_loads(path: Path) -> set[str]:
    """Every name a function body in *path* reads (``Load`` context)."""
    loads: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load):
                    loads.add(inner.id)
    return loads


def _readers(package: str, name: str) -> frozenset[str]:
    return frozenset(
        path.stem for path in _package_files(package) if name in _function_loads(path)
    )


def _lookup_cases() -> list[tuple[str, str, frozenset[str]]]:
    return [
        (package, name, expected)
        for package, sites in _LOOKUP_SITES.items()
        for name, expected in sites.items()
    ]


@pytest.mark.parametrize(("package", "name", "expected"), _lookup_cases())
def test_patched_name_is_read_only_where_the_tests_patch_it(
    package: str, name: str, expected: frozenset[str]
) -> None:
    assert _readers(package, name) == expected


@pytest.mark.parametrize("module", _NO_RUNTIME_RUN_IMPORT)
def test_no_runtime_import_of_a_run_module(module: str) -> None:
    package = module.rsplit(".", 1)[0]
    path = next(
        p for p in _package_files(package) if _module_name(p, package) == module
    )
    imported = [
        name
        for node in _runtime_imports(ast.parse(path.read_text(encoding="utf-8")).body)
        for name in _imported_modules(node)
    ]
    assert not [name for name in imported if name.endswith("._run")]


@pytest.mark.parametrize("module", _NEW_MODULES)
def test_new_module_imports_cold(module: str) -> None:
    _run_cold(f"import {module}")


@pytest.mark.parametrize("package", sorted(_LOOKUP_SITES))
def test_every_module_stays_under_the_ceiling(package: str) -> None:
    sizes = {
        path.name: len(path.read_text(encoding="utf-8").splitlines())
        for path in _package_files(package)
    }
    assert {name: n for name, n in sizes.items() if n >= _CEILING} == {}
