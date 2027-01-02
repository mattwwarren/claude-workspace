"""Repository-only inventory for the transition in ADR-0030.

Observe prompt construction and workflow selection independently of the grants.
This is a structural check. Reviewers still assess what the instructions mean.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import TypedDict

from cw.contract_manifest import STAGES, DeferredDisposition, load_manifest, scope_stage
from tests._launch_site_scan import is_launch_node, parse_module
from tests._shared.workflow_text import _REPO_ROOT, _section_between

ADR = "0030-one-skill-per-stage.md"
INVENTORY = _REPO_ROOT / "tests/fixtures/stage_workflow_exceptions.json"


def architecture_pair(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    numbers = []
    for heading in ("## §7 Principles", "## §8 Anti-patterns"):
        section = _section_between(text, heading)
        items = re.split(r"(?m)^(?=\d+\. )", section)[1:]
        (item,) = [entry for entry in items if f"docs/adr/{ADR}" in entry]
        number = item.split(".", 1)[0]
        assert sum(entry.startswith(number + ". ") for entry in items) == 1
        numbers.append(number)
        for term in ("REVIEW", "reviewer", "model", "harness", "skill"):
            assert term in item
    assert numbers[0] == numbers[1]


class Grant(TypedDict):
    backend: str
    stage: str
    owner: int
    scope: str
    remove_when: str
    sites: dict[str, str]
    deferred: dict[str, int]


type Key = tuple[str, str, str]
type Evidence = str | int | tuple[str, ...]
type Observations = dict[Key, Evidence]


def signature(value: Evidence) -> str | int:
    if isinstance(value, tuple):
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:20]
    return value


_OWNERS = {
    "plan": {4722},
    "impl": {4723},
    "finalize": {4724},
    "review": {4719, 4720, 4721},
    "shared": {4718},
}


def baseline(groups: list[Grant]) -> Observations:
    expected: Observations = {}
    for group in groups:
        backend, stage = group["backend"], group["stage"]
        assert stage in (*STAGES, "shared")
        assert group["scope"].strip()
        assert group["remove_when"].strip()
        assert group["owner"] in ({4725} if backend == "opencode" else _OWNERS[stage])
        assert group["sites"] or group["deferred"]
        for name, digest in group["sites"].items():
            key = backend, stage, name
            assert key not in expected, key
            expected[key] = digest
        for element, ticket in group["deferred"].items():
            key = backend, stage, element
            assert stage == "review"
            assert key not in expected, key
            expected[key] = ticket
    return expected


def deferred_cells() -> Observations:
    manifest = load_manifest()
    observed: Observations = {}
    for backend in manifest.backends:
        for element in manifest.ids_with(backend, "deferred"):
            if scope_stage(element, backend) == "review":
                cell = manifest.elements[element].cells[backend]
                assert isinstance(cell, DeferredDisposition)
                observed[backend, "review", element] = cell.ref.number
    return observed


def compare(expected: Observations, actual: Observations) -> None:
    expected = {key: signature(value) for key, value in expected.items()}
    observed = {key: signature(value) for key, value in actual.items()}
    differences = [
        f"{key}: fragment/selection or ticket {expected.get(key, 'unlisted')} -> "
        f"{observed.get(key, 'removed')} {actual.get(key, '')}"
        for key in sorted(expected.keys() | actual.keys())
        if expected.get(key) != observed.get(key)
    ]
    assert not differences, "\n".join(differences)


# Pin decisions at the call site too. A new guard around an existing call
# changes the procedure even if every byte of the prompt stays identical.
_SELECTION = {
    "_full_scope_roles",
    "_select_reviewer_roles",
    "resolve_roster",
    "_prepare_review_pass",
    "_render_role_prompts",
    "run_prepared_roles",
    "run_sharded_roles",
    "run_session_round",
    "run_codex_roles",
    "run_claude_roles",
    "run_claude_session",
    "run_codex_engine_turn",
    "_run_one_turn",
    "_run_manifest_turns",
    "run_codex_aggregator",
    "run_engine_pass",
    "_review_cycle_zero",
    "_rereview",
    "_run_fix_and_commit",
    "_run_repair_turn",
    "run_review",
    "run_claude_review",
    "session_round_for",
    "run_gate_repair",
    "revise_plan",
    "reemit_format",
    "run_plan_stations",
    "_run_station",
    "_run_claude_round",
    "_run_round",
    "_review_and_confirm",
    "_run_engine_pass",
    "_repair_and_recommit",
    "_run_roles",
    "_run_aggregation",
    "delta_category_roles",
}
_CHOICES = {
    "session_round",
    "engine_roster",
    "roles",
    "large_diff",
    "categories",
    "mutates_persisted_state",
    "has_ticket_context",
    "scope_tier",
    "engine_configured",
    "clean_review",
    "subagent",
}
_BUILDERS = {
    "_stage_addendum",
    "_stage_preamble",
    "_sentinel_section",
    "_sentinel_rules",
    "render_finalize_posting",
    "render_posting_section",
    "render_blocking_posting",
    "_posting_section",
    "post_commands",
    "_claimed_ids_section",
    "_feedback_body",
    "_directions_body",
    "_regress_body",
    "_section_text",
    "_repair_standing_sections",
    "_render_role_prompts",
    "_render_prior_open_findings",
    "_render_adjudicated_findings_block",
    "_render_lint_grounding_block",
    "_render_sensitive_block",
    "render_aggregation_envelope",
    "_fix_bullets",
    "edit_in_place_rule",
    "ResumeFacts.render",
    "_reviewers_step",
    "_ticket_step",
    "_posting_step",
    "_plan_parts",
    "_row_constraint_parts",
    "_role_framing",
    "_delivery_parts",
    "_select_output_instructions",
    "_codex_output_format_supplement",
    "_build_output_schema_rules",
    "clean_review_body",
    "_guard_steps",
    "_loop_round_step",
    "_confirm_call",
    "_confirm_failed_call",
    "_confirm_step",
    "_finalize_steps",
    "_exit_table",
    "_full_scope_roles",
    "_select_reviewer_roles",
    "session_round_for",
    "resolve_roster",
}
_BACKEND = re.compile(r"codex|opencode|claude", re.IGNORECASE)
_STAGE = re.compile(r"\b(plan|impl|review|finalize)\b")


def _identity(site: str) -> Key:
    path, _, name = site.removeprefix(".claude/").partition("::")
    backend = _BACKEND.search(path) or _BACKEND.search(name)
    lane = backend[0].lower() if backend else "shared"
    if path.endswith("executor/core.py") or lane == "claude":
        lane = "claude-native"
    if "contract_manifest/" in path:
        lane = "codex"
    words = site.removeprefix(".claude/").lower().replace("_", " ")
    stage = _STAGE.search(words)
    if (
        "codex fix loop" in words
        or "codex background" in words
        or "codex clean confirm" in words
    ):
        return lane, "review", site
    if path.startswith("src/cw/review_engine/"):
        return "codex", "review", site
    if path.startswith("src/cw/tracker_io/"):
        return "codex", "shared", site
    if name == "PLAN_STATION_AGENT_FILES":
        return lane, "plan", site
    if name == "_SHIP_IT_FALLBACK":
        return lane, "finalize", site
    return lane, stage[0] if stage else "shared", site


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _launch_inputs(call: ast.Call) -> list[ast.expr]:
    keys = {"prompt"}
    if is_launch_node(call):
        keys.add("stdin")
    values = [kw.value for kw in call.keywords if kw.arg in keys]
    if _call_name(call) == "build_opencode_argv":
        values.extend(call.args[2:3])
    return values


def _bindings(node: ast.AST) -> tuple[str, ast.expr] | None:
    if isinstance(node, ast.Assign):
        return ast.unparse(node.targets[0]), node.value
    if isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value:
        return ast.unparse(node.target), node.value
    if (
        isinstance(node, ast.Expr)
        and isinstance(call := node.value, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in {"append", "extend", "insert"}
    ):
        return ast.unparse(call.func.value), call
    return None


type Parents = dict[ast.AST, ast.AST]


def _guards(node: ast.AST, parents: Parents) -> list[str]:
    guards = []
    while node in parents:
        parent = parents[node]
        if isinstance(parent, ast.If | ast.IfExp):
            negated = (
                node in parent.orelse
                if isinstance(parent, ast.If)
                else node is parent.orelse
            )
            guards.append(("else " if negated else "") + ast.unparse(parent.test))
        node = parent
    return guards


def _constants(tree: ast.Module) -> dict[str, ast.expr]:
    return {
        pair[0]: pair[1]
        for item in tree.body
        if (pair := _bindings(item)) and pair[0].isupper()
    }


def _fragments(expr: ast.expr, constants: dict[str, ast.expr]) -> list[str]:
    """Keep ordered instructions and choices, never evaluated task values."""
    parts: list[str] = []
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        if text := " ".join(expr.value.split()):
            parts.append(text)
    elif isinstance(expr, ast.Name) and expr.id in constants:
        parts.append(expr.id)
        parts.extend(
            _fragments(
                constants[expr.id], {k: v for k, v in constants.items() if k != expr.id}
            )
        )
    elif isinstance(expr, ast.Call):
        name = _call_name(expr)
        if name in _SELECTION or "prompt" in name or name in _BUILDERS:
            parts.append(name)
        parts.extend(ast.unparse(kw) for kw in expr.keywords if kw.arg in _CHOICES)
    elif isinstance(expr, ast.Dict):
        parts.extend(
            v.id
            for v in expr.values
            if isinstance(v, ast.Name) and v.id.endswith("_prompt")
        )
    elif isinstance(expr, ast.IfExp):
        parts.append(ast.unparse(expr.test))
    for child in ast.iter_child_nodes(expr):
        if isinstance(child, ast.expr):
            parts.extend(_fragments(child, constants))
        elif isinstance(child, ast.keyword) and child.arg not in {
            "model",
            "reasoning_effort",
            "argv",
            "encoding",
        }:
            parts.extend(_fragments(child.value, constants))
    return parts


def _procedure(
    name: str, nodes: list[ast.AST], parents: Parents, constants: dict[str, ast.expr]
) -> list[str]:
    """Slice backwards from launches, builder returns and selection calls."""
    roots: list[ast.expr] = []
    bindings: dict[str, list[ast.expr]] = defaultdict(list)
    builder = name.endswith(("prompt", "_addendum", "_fallback")) or name in _BUILDERS
    for node in nodes:
        if pair := _bindings(node):
            var, value = pair
            bindings[var].append(value)
            selects_roles = var in {"roles", "reviewers"} and isinstance(
                node, ast.Expr | ast.AugAssign
            )
            if selects_roles or var.lower().endswith(
                ("prompt", "addendum", "fallback")
            ):
                roots.append(value)
        if builder and isinstance(node, ast.Return) and node.value:
            roots.append(node.value)
        if name in {
            "_select_reviewer_roles",
            "_full_scope_roles",
            "resolve_roster",
            "session_round_for",
        } and isinstance(node, ast.If):
            roots.append(node.test)
        if isinstance(node, ast.Call):
            roots.extend(_launch_inputs(node))
            if _call_name(node) in _SELECTION:
                roots.append(node)
    return _ordered_fragments(roots, bindings, parents, constants)


def _ordered_fragments(
    roots: list[ast.expr],
    bindings: dict[str, list[ast.expr]],
    parents: Parents,
    constants: dict[str, ast.expr],
) -> list[str]:
    seen: set[ast.expr] = set()
    while roots:
        expr = roots.pop()
        if expr in seen:
            continue
        seen.add(expr)
        if isinstance(expr, ast.Call) and _call_name(expr) in _SELECTION:
            # Follow decision inputs only. The same call carries model, budget,
            # worktree and other runtime arguments unrelated to procedure.
            roots.extend(kw.value for kw in expr.keywords if kw.arg in _CHOICES)
        else:
            for ref in ast.walk(expr):
                if isinstance(ref, ast.Name):
                    roots.extend(bindings.get(ref.id, ()))
    result: list[str] = []
    for expr in sorted(seen, key=lambda e: (e.lineno, e.col_offset)):
        fragments = _fragments(expr, constants)
        if isinstance(expr, ast.Compare | ast.BoolOp | ast.UnaryOp):
            fragments.append(ast.unparse(expr))
        if fragments:
            result.extend([*_guards(expr, parents), *fragments])
        # A join can repeat or swap local fragments without changing any
        # assignment. Keep their use order as well as their definitions.
        if isinstance(expr, ast.BinOp | ast.JoinedStr | ast.List | ast.Tuple) or (
            isinstance(expr, ast.Call) and _call_name(expr) == "join"
        ):
            result.extend(
                ref.id
                for ref in ast.walk(expr)
                if isinstance(ref, ast.Name) and ref.id in bindings
            )
    return result


def _stage_site(site: str, nodes: list[ast.AST]) -> bool:
    """Outside named backends, distinguish stage calls from unrelated CLI prompts."""
    if (
        "stage" in site.lower()
        or "executor/" in site
        or "cli/review/" in site
        or site.startswith("src/cw/review_engine/")
    ):
        return True
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if is_launch_node(node) or _call_name(node) == "build_opencode_argv":
            return True
        if _launch_inputs(node) and (
            _call_name(node) in {"launch", "spawn", "run"}
            or re.search(
                r"auto-dev-|\b(PLAN|IMPL|REVIEW|FINALIZE)\b", ast.unparse(node)
            )
        ):
            return True
    return False


def _imports(tree: ast.Module, root: Path) -> dict[str, ast.expr]:
    constants: dict[str, ast.expr] = {}
    for imp in tree.body:
        if (
            isinstance(imp, ast.ImportFrom)
            and imp.module
            and imp.module.startswith("cw.")
        ):
            source = root / "src" / (imp.module.replace(".", "/") + ".py")
            if source.is_file() and any(alias.name.isupper() for alias in imp.names):
                imported = _constants(ast.parse(source.read_text(encoding="utf-8")))
                for alias in imp.names:
                    if alias.name in imported:
                        constants[alias.asname or alias.name] = imported[alias.name]

    return constants


def module_sites(root: Path, relative: str, path: Path) -> Observations:
    tree, parents = parse_module(path)
    constants = _imports(tree, root) | _constants(tree)
    groups: dict[str, list[ast.AST]] = defaultdict(list)
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt | ast.Call):
            continue
        scope = []
        parent: ast.AST = node
        while parent in parents:
            parent = parents[parent]
            if isinstance(
                parent, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
            ):
                scope.append(parent.name)
        if (
            not scope
            and (pair := _bindings(node))
            and re.search(
                r"(?:_PROMPT|ADDENDUM|_FALLBACK|CONTRACT_INTRO|PLAN_STATIONS|"
                r"PLAN_STATION_AGENT_FILES|_REVIEWER_ROLE_AGENT_FILES|_PROMPT_BUILDERS)$",
                pair[0],
            )
        ):
            groups[pair[0]].append(node)
        else:
            groups[".".join(reversed(scope)) or "<module>"].append(node)
    result: Observations = {}
    for name, nodes in groups.items():
        site = f"{relative}::{name}"
        key = _identity(site)
        if key[0] == "shared" and not _stage_site(site, nodes):
            continue
        parts = _procedure(name, nodes, parents, constants)
        if name.isupper() and name in constants:
            parts = _fragments(constants[name], constants)
            if name.endswith("_FALLBACK") and not any(" " in p for p in parts):
                continue
        if parts:
            result[key] = tuple(parts)
    return result


def workflow_sites(root: Path) -> Observations:
    sites: Observations = {}
    for path in (root / "src/cw").rglob("*.py"):
        source = path.read_text()
        if re.search(
            r"prompt|addendum|fallback|stdin|build_opencode_argv|roles\.|reviewers\.",
            source,
            re.IGNORECASE,
        ) or any(name in source for name in _SELECTION | _BUILDERS):
            sites.update(module_sites(root, path.relative_to(root).as_posix(), path))
    for directory in ("commands", "skills"):
        for path in (root / ".claude" / directory).rglob("*.md"):
            relative = path.relative_to(root).as_posix()
            asset = relative.removeprefix(".claude/").lower().replace("_", " ")
            if _BACKEND.search(asset) and _STAGE.search(asset):
                sites[_identity(relative)] = "backend workflow"
            elif directory == "commands" and path.stem.startswith("auto-dev-"):
                # Count the tagged procedure, not a future delegating command.
                stage = path.stem.removeprefix("auto-dev-")
                if stage in STAGES and f"<!-- el: {stage}." in path.read_text():
                    sites["claude-native", stage, relative] = "command"
    return sites
