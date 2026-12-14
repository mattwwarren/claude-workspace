"""Argv pins, launch-site inventory and static guards for the codex exec policy.

#1767 introduced the seam; #4253 (RFC 0024 S2) removed ``--sandbox`` from it.
A deliberate cross-module static guard: it departs from the one-test-file-per-
source-module mapping because the property it pins (every cw-launched
``codex exec`` carries ``-c approval_policy=never`` from ONE seam,
:func:`cw.codex_review._const._exec_policy_argv`, and no ``--sandbox`` or
``--ignore-user-config``) spans every builder in several packages.

- The default argv of each role is hard-coded as a literal.
- Every launch site, driven through its production code path against a
  recording fake runner, carries the override and no sandbox flag.
- An AST inventory pins which modules hold a ``codex exec`` argv literal, and
  that each of them calls the seam.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import cw
from cw.codex_finalize._argv import build_finalize_argv
from cw.codex_fix_loop.commit import _build_fix_codex_argv
from cw.codex_impl._argv import build_impl_argv
from cw.codex_plan._argv import build_plan_argv
from cw.codex_review._capability import (
    _PROBE_ARGV,
    _PROBE_SENTINEL,
    _build_probe_argv,
    _probe_filesystem_capability,
)
from cw.codex_review._roles import _build_generic_codex_argv, run_codex_roles
from cw.codex_runner import FakeCodexRunner
from cw.tracker_io._argv import build_tracker_io_argv
from tests._codex_review_helpers import (
    TEST_OWNER,
    _doc_json,
    _is_fix_argv,
    guard_repo,
)
from tests.test_codex_fix_loop import _MF_DOC, _run_loop, _worktree
from tests.test_codex_review_const import _LEAN_LITERAL

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_SRC = Path(cw.__file__).parent
_SEAM = "_exec_policy_argv"
_SEAM_MODULE = "codex_review/_const.py"
_LAUNCH_SITES = frozenset(
    {
        "codex_review/_roles.py",
        "codex_review/_capability.py",
        "codex_fix_loop/commit.py",
        "tracker_io/_argv.py",
        "codex_plan/_argv.py",
        "codex_impl/_argv.py",
        "codex_finalize/_argv.py",
    }
)
_OVERRIDE = ["-c", "approval_policy=never"]
#: Substrings of the lean-profile flags (#1711) that only the seam may spell.
_LEAN_FLAG_FRAGMENTS = (
    "--strict-config",
    "project_doc_max_bytes",
)
#: Flags cw no longer passes (#4253); no src constant may equal either.
_REMOVED_FLAGS = ("--sandbox", "--ignore-user-config")

_S = Path("/scratch/schema.json")
_O = Path("/scratch/output.json")


def _reviewer_argv() -> list[str]:
    return _build_generic_codex_argv(
        model="m", reasoning_effort="high", schema_path=_S, output_path=_O
    )


def _fix_argv() -> list[str]:
    return _build_fix_codex_argv(model="m", reasoning_effort="high")


_REVIEWER_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    *_LEAN_LITERAL,
    "--json",
    "--ephemeral",
    "-c",
    "model_reasoning_effort=high",
    "--output-schema",
    str(_S),
    "-o",
    str(_O),
    "-m",
    "m",
]
_REVIEWER_UNPINNED_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    *_LEAN_LITERAL,
    "--json",
    "--ephemeral",
    "--output-schema",
    str(_S),
    "-o",
    str(_O),
]
_FIX_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    "--json",
    "-c",
    "model_reasoning_effort=high",
    "-m",
    "m",
]
_PLAN_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    "--json",
    "--ephemeral",
    "-c",
    "model_reasoning_effort=high",
    "--output-schema",
    str(_S),
    "-o",
    str(_O),
    "-m",
    "m",
]
_IMPL_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    "--json",
    "--ephemeral",
    "-c",
    "model_reasoning_effort=high",
    "--output-schema",
    str(_S),
    "-o",
    str(_O),
    "-m",
    "m",
]
#: The FINALIZE turn's argv: the same shape as PLAN (#3062).
_FINALIZE_LITERAL = _PLAN_LITERAL
_PROBE_LITERAL = [
    "codex",
    "exec",
    "-c",
    "approval_policy=never",
    "--skip-git-repo-check",
]


def _impl_argv() -> list[str]:
    return build_impl_argv(
        schema_path=_S,
        output_path=_O,
        model="m",
        reasoning_effort="high",
        other_servers=(),
    )


def _assert_exec_policy(argv: list[str]) -> None:
    assert argv[2:4] == _OVERRIDE, argv
    assert argv.count("approval_policy=never") == 1, argv
    assert "--sandbox" not in argv, argv
    assert "--ignore-user-config" not in argv, argv


def _argvs(runner: FakeCodexRunner) -> list[list[str]]:
    argvs: list[list[str]] = []
    for call in runner.calls:
        argv = call["argv"]
        assert isinstance(argv, list)
        argvs.append([str(a) for a in argv])
    return argvs


# ---------------------------------------------------------------------------
# Default argv pins (AC2 as revised)
# ---------------------------------------------------------------------------


class TestDefaultArgvLiterals:
    def test_reviewer_default_argv(self) -> None:
        assert _reviewer_argv() == _REVIEWER_LITERAL

    def test_reviewer_default_argv_unpinned(self) -> None:
        argv = _build_generic_codex_argv(
            model=None, reasoning_effort=None, schema_path=_S, output_path=_O
        )
        assert argv == _REVIEWER_UNPINNED_LITERAL

    def test_fix_default_argv(self) -> None:
        assert _fix_argv() == _FIX_LITERAL

    def test_probe_default_argv(self) -> None:
        assert list(_PROBE_ARGV) == _PROBE_LITERAL

    def test_plan_default_argv(self) -> None:
        # The plan, impl, finalize and probe literals stay lean-free (#1711).
        argv = build_plan_argv(
            schema_path=_S,
            output_path=_O,
            model="m",
            reasoning_effort="high",
            mcp_server=None,
            read_tools=None,
            other_servers=(),
        )
        assert argv == _PLAN_LITERAL

    def test_finalize_default_argv(self) -> None:
        argv = build_finalize_argv(
            schema_path=_S,
            output_path=_O,
            model="m",
            reasoning_effort="high",
            other_servers=(),
        )
        assert argv == _FINALIZE_LITERAL

    def test_impl_default_argv(self) -> None:
        assert _impl_argv() == _IMPL_LITERAL

    def test_probe_builder_matches_the_constant(self) -> None:
        assert _build_probe_argv() == _PROBE_LITERAL


# ---------------------------------------------------------------------------
# The fix/review discriminator is tied to the real builders
# ---------------------------------------------------------------------------


class TestFixDiscriminatorPin:
    """``_is_fix_argv`` must classify the real builders' output.

    The fix-loop doubles route calls by it, so a flag change in any builder
    fails here instead of silently misbooking calls in those doubles.
    """

    def test_only_the_fix_argv_is_a_fix(self) -> None:
        assert _is_fix_argv(_fix_argv()) is True
        assert _is_fix_argv(_reviewer_argv()) is False
        assert _is_fix_argv(_build_probe_argv()) is False
        assert _is_fix_argv(_impl_argv()) is False


# ---------------------------------------------------------------------------
# Every launch site carries the override (Decision regression test)
# ---------------------------------------------------------------------------


class TestEveryLaunchSiteCarriesTheOverride:
    """Each site's argv, recorded by a fake runner where production builds it."""

    def test_reviewer_launch(self, tmp_path: Path) -> None:
        runner = FakeCodexRunner(output_file_content=_doc_json())
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "p"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-site-reviewer",
        )
        (argv,) = _argvs(runner)
        _assert_exec_policy(argv)

    def test_probe_launch(self) -> None:
        runner = FakeCodexRunner(stdout=f"{_PROBE_SENTINEL}\n")
        _probe_filesystem_capability(
            owner=TEST_OWNER,
            runner=runner,
            session_id="s-site-probe",
        )
        (argv,) = _argvs(runner)
        _assert_exec_policy(argv)

    def test_plan_launch(self) -> None:
        argv = build_plan_argv(
            schema_path=_S,
            output_path=_O,
            model=None,
            reasoning_effort=None,
            mcp_server=None,
            read_tools=None,
            other_servers=(),
        )
        _assert_exec_policy(argv)

    def test_finalize_launch(self) -> None:
        argv = build_finalize_argv(
            schema_path=_S,
            output_path=_O,
            model=None,
            reasoning_effort=None,
            other_servers=("linear",),
        )
        _assert_exec_policy(argv)

    def test_impl_launch(self) -> None:
        _assert_exec_policy(_impl_argv())

    def test_tracker_io_launch(self) -> None:
        argv = build_tracker_io_argv(
            server="linear",
            tools=("create_comment", "list_comments"),
            schema_path=_S,
            output_path=_O,
            other_servers=("other",),
        )
        _assert_exec_policy(argv)

    def test_fix_launch(self, make_git_repo: Callable[..., Path]) -> None:
        worktree = _worktree(make_git_repo, "wt-site-fix")
        runner = FakeCodexRunner(output_file_content=_MF_DOC)
        _run_loop(runner, worktree, session_id="s-site-fix")
        argvs = _argvs(runner)
        fix_argvs = [a for a in argvs if _is_fix_argv(a)]
        assert fix_argvs
        for argv in argvs:
            _assert_exec_policy(argv)


# ---------------------------------------------------------------------------
# Static guards over src/cw
# ---------------------------------------------------------------------------


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        yield rel, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _docstring_ids(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, owners) or not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            ids.add(id(first.value))
    return ids


def _str_constants(tree: ast.Module) -> Iterator[ast.Constant]:
    skip = _docstring_ids(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
        ):
            yield node


def _is_const(node: ast.expr, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def _codex_exec_literals(tree: ast.Module) -> list[int]:
    """Line numbers of ``[..., "codex", "exec", ...]`` list/tuple literals."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        elts = node.elts
        if any(
            _is_const(elts[i], "codex") and _is_const(elts[i + 1], "exec")
            for i in range(len(elts) - 1)
        ):
            lines.append(node.lineno)
    return lines


def _calls_seam(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Name) and func.id == _SEAM) or (
            isinstance(func, ast.Attribute) and func.attr == _SEAM
        ):
            return True
    return False


class TestLaunchSiteInventory:
    """Every ``codex exec`` argv literal in src/cw is a known, seam-calling site.

    Documented limitation: the rule is syntactic. A builder that constructs
    its argv via ``shlex.split("codex exec ...")``, ``" ".join``,
    ``["codex"] + ["exec", ...]``, ``["codex", *rest]`` or list
    ``.append``/``.extend`` is NOT detected. The backstops are
    :class:`TestNoSandboxLiteralOutsideTheSeam` (which catches any builder
    that spells ``approval_policy=never`` itself, or either removed flag) and the
    argv-builder grep pasted in the PR body. This inventory is a tripwire for
    the common case, not a proof.
    """

    def test_codex_exec_literals_live_only_in_known_launch_sites(self) -> None:
        found: dict[str, list[int]] = {}
        for rel, tree in _modules():
            lines = _codex_exec_literals(tree)
            if lines:
                found[rel] = lines
        strays = [
            f"codex exec argv literal at {rel}:{line} is not a known launch site; "
            "build its `-c approval_policy=never` pair with "
            "cw.codex_review._const._exec_policy_argv and add the module to "
            "this inventory"
            for rel, lines in sorted(found.items())
            if rel not in _LAUNCH_SITES
            for line in lines
        ]
        assert not strays, "\n".join(strays)
        assert set(found) == _LAUNCH_SITES

    def test_every_launch_site_calls_the_seam(self) -> None:
        trees = dict(_modules())
        missing = [
            f"codex exec argv literal in {rel} does not call {_SEAM}; build its "
            "`-c approval_policy=never` pair with "
            "cw.codex_review._const._exec_policy_argv"
            for rel in sorted(_LAUNCH_SITES)
            if not _calls_seam(trees[rel])
        ]
        assert not missing, "\n".join(missing)


class TestNoSandboxLiteralOutsideTheSeam:
    def test_approval_literal_lives_only_in_the_seam_module(self) -> None:
        holders = {
            rel
            for rel, tree in _modules()
            for node in _str_constants(tree)
            if node.value == "approval_policy=never"
        }
        assert holders == {_SEAM_MODULE}

    @pytest.mark.parametrize("flag", _REMOVED_FLAGS)
    def test_no_src_constant_equals_a_removed_flag(self, flag: str) -> None:
        # Equality, not containment: the removed-key message names --sandbox
        # inside a sentence (#4253).
        holders = [
            f"{rel}:{node.lineno}"
            for rel, tree in _modules()
            for node in _str_constants(tree)
            if node.value == flag
        ]
        assert not holders, holders

    @pytest.mark.parametrize("fragment", _LEAN_FLAG_FRAGMENTS)
    def test_lean_flag_literal_lives_only_in_the_seam_module(
        self, fragment: str
    ) -> None:
        # Substring containment: the project-doc flag is spelled
        # ``project_doc_max_bytes=0``, so equality would never match it.
        holders = {
            rel
            for rel, tree in _modules()
            for node in _str_constants(tree)
            if fragment in node.value
        }
        assert holders == {_SEAM_MODULE}
