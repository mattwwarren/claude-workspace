"""``cw.plan_review`` is a leaf: it never loads ``cw.codex_plan`` (P8)."""

from __future__ import annotations

import ast

from tests._package_split_helpers import _package_files, _run_cold

_MODULES = (
    "_decisions",
    "_friction",
    "_inputs",
    "_instructions",
    "_markers",
    "_next_action",
    "_plan_assess",
    "_plan_rules",
    "_plan_schema",
    "_post_report",
    "_quotes",
    "_service",
    "_verdict",
    "_view",
)


def test_a_cold_import_loads_no_codex_plan_module() -> None:
    imports = "; ".join(f"import cw.plan_review.{name}" for name in _MODULES)
    code = (
        "import sys; import cw.plan_review; "
        + imports
        + "; bad = [m for m in sys.modules if m == 'cw.codex_plan'"
        " or m.startswith('cw.codex_plan.')]; assert not bad, bad"
    )
    _run_cold(code)


def test_both_import_orders_succeed() -> None:
    _run_cold("import cw.codex_plan; import cw.plan_review")
    _run_cold("import cw.plan_review; import cw.codex_plan")


def test_no_module_imports_codex_plan_at_any_depth() -> None:
    offenders: list[str] = []
    for path in _package_files("cw.plan_review"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                targets.append(node.module)
            elif isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            offenders.extend(
                f"{path.name}:{target}"
                for target in targets
                if target == "cw.codex_plan" or target.startswith("cw.codex_plan.")
            )
    assert offenders == []
