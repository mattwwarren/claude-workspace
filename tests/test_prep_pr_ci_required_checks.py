"""Tests for the required-check reader behind ``ci-reuse-plan`` (#4539).

A mapped check that GitHub requires on the base branch, with no bypass for the
arming user, is enforced server-side: auto-merge waits for it. So a pending or
missing one no longer parks the run. ``_required_on_base`` proves "required"
from two sources (rulesets and classic branch protection), each fail closed:
whatever cannot be read proves nothing.

The payloads are captured ``gh api`` responses (``tests/fixtures/gh_rule*.json``
and ``gh_branch_protection_*.json``; the latter are the ``{protected,
protection}`` projection of ``GET repos/{slug}/branches/{branch}``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tests._shared.ci_evidence_fakes import (
    CHECK,
    CONFIG,
    GATE,
    HEAD,
    Github,
    check_run,
    const_gh,
    pr,
)
from tests._tool_fakes import gh_calls, stub_gh_ci
from tests.test_prep_pr_ci_deferral import (
    _TWO_GATE_CONFIG,
    LINT,
    LINT_CHECK,
    _gates,
    _project_repo,
    _reuse_plan,
    _ShimHarness,
)
from tests.test_prep_pr_state import _mod

if TYPE_CHECKING:
    from collections.abc import Callable

_FIXTURES = Path(__file__).parent / "fixtures"
_RULESET_CHECKS = frozenset(
    {"test (macos-latest, 3.13)", "test (ubuntu-latest, 3.13)", "gate-changelog"}
)
_RULESET_ID = 15920395
_QUEUED = check_run(CHECK, status="queued", conclusion="")


def _load(name: str) -> Any:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def _rules() -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = _load("gh_rules_branch_main.json")
    return rules


def _ruleset(**overrides: object) -> dict[str, Any]:
    detail: dict[str, Any] = _load("gh_ruleset_detail_main.json")
    return {**detail, **overrides}


def _branch(level: str) -> dict[str, Any]:
    branch: dict[str, Any] = _load(f"gh_branch_protection_{level}.json")
    return branch


class _Api:
    """A ``_gh_json`` stand-in routed by REST path; an unset route is unreadable."""

    def __init__(
        self, *, rules: object = None, ruleset: object = None, branch: object = None
    ) -> None:
        self.rules = rules
        self.ruleset = ruleset
        self.branch = branch
        self.paths: list[str] = []

    def __call__(self, args: list[str]) -> object:
        assert args[:3] == ["api", "-X", "GET"]
        path = args[3]
        self.paths.append(path)
        if "/rules/branches/" in path:
            return self.rules
        if "/rulesets/" in path:
            return self.ruleset
        assert "/branches/" in path
        return self.branch


def _required(
    monkeypatch: pytest.MonkeyPatch,
    api: _Api,
    *,
    repo: str | None = "o/r",
    base: str = "main",
) -> frozenset[str]:
    monkeypatch.setattr(_mod, "_gh_json", api)
    found: frozenset[str] = _mod._required_on_base(repo, base)
    return found


class TestRequiredOnBase:
    def test_a_ruleset_nobody_here_can_bypass_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = _Api(rules=_rules(), ruleset=_ruleset())
        assert _required(monkeypatch, api) == _RULESET_CHECKS
        assert api.paths == [
            "repos/o/r/rules/branches/main",
            f"repos/o/r/rulesets/{_RULESET_ID}",
            "repos/o/r/branches/main",
        ]

    def test_classic_protection_enforced_for_everyone_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        found = _required(monkeypatch, _Api(rules=[], branch=_branch("everyone")))
        assert "All required checks pass" in found
        assert "lint" in found
        assert len(found) == 7

    @pytest.mark.parametrize("dropped", ["contexts", "checks"])
    def test_classic_names_come_from_contexts_and_from_checks(
        self, monkeypatch: pytest.MonkeyPatch, dropped: str
    ) -> None:
        branch = _branch("everyone")
        del branch["protection"]["required_status_checks"][dropped]
        assert len(_required(monkeypatch, _Api(branch=branch))) == 7

    def test_the_two_sources_are_a_union(self, monkeypatch: pytest.MonkeyPatch) -> None:
        api = _Api(rules=_rules(), ruleset=_ruleset(), branch=_branch("everyone"))
        found = _required(monkeypatch, api)
        assert found > _RULESET_CHECKS
        assert "bedevere/news" in found

    @pytest.mark.parametrize("level", ["non_admins", "off"])
    def test_classic_protection_not_enforced_for_everyone_is_excluded(
        self, monkeypatch: pytest.MonkeyPatch, level: str
    ) -> None:
        assert _required(monkeypatch, _Api(branch=_branch(level))) == frozenset()

    # Only "never" was captured. The other values are GitHub's documented enum,
    # not observations; None and a missing key stand for an unexpected shape.
    @pytest.mark.parametrize(
        "bypass", ["always", "pull_requests_only", "exempt", None, "NEVER"]
    )
    def test_any_bypass_value_but_never_is_excluded(
        self, monkeypatch: pytest.MonkeyPatch, bypass: str | None
    ) -> None:
        api = _Api(rules=_rules(), ruleset=_ruleset(current_user_can_bypass=bypass))
        assert _required(monkeypatch, api) == frozenset()

    @pytest.mark.parametrize("detail", [None, [], "x"])
    def test_an_unreadable_ruleset_detail_is_excluded(
        self, monkeypatch: pytest.MonkeyPatch, detail: object
    ) -> None:
        api = _Api(rules=_rules(), ruleset=detail)
        assert _required(monkeypatch, api) == frozenset()

    @pytest.mark.parametrize(
        "junk",
        [
            None,
            "x",
            {"message": "Not Found"},
            ["x"],
            [{"type": "required_status_checks"}],
            [{"type": "required_status_checks", "ruleset_id": 1, "parameters": []}],
            [
                {
                    "type": "required_status_checks",
                    "ruleset_id": 1,
                    "parameters": {"required_status_checks": ["x", {"context": 3}]},
                }
            ],
        ],
    )
    def test_a_wrong_shape_proves_nothing_and_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch, junk: object
    ) -> None:
        api = _Api(rules=junk, ruleset=_ruleset(), branch=junk)
        assert _required(monkeypatch, api) == frozenset()

    def test_a_ruleset_without_required_checks_is_never_fetched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rules = [r for r in _rules() if r["type"] != "required_status_checks"]
        api = _Api(rules=rules, ruleset=_ruleset())
        assert _required(monkeypatch, api) == frozenset()
        assert not any("/rulesets/" in path for path in api.paths)

    def test_a_rule_that_names_no_ruleset_proves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rules = _rules()
        for rule in rules:
            del rule["ruleset_id"]
        api = _Api(rules=rules, ruleset=_ruleset())
        assert _required(monkeypatch, api) == frozenset()

    def test_only_string_contexts_are_names(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        branch = _branch("everyone")
        section = branch["protection"]["required_status_checks"]
        section["contexts"] = ["lint", 3, None]
        section["checks"] = []
        assert _required(monkeypatch, _Api(branch=branch)) == frozenset({"lint"})

    def test_a_base_with_a_slash_is_one_path_segment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = _Api()
        _required(monkeypatch, api, base="release/1.x")
        assert api.paths == [
            "repos/o/r/rules/branches/release%2F1.x",
            "repos/o/r/branches/release%2F1.x",
        ]

    def test_without_a_repo_gh_fills_the_slug(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = _Api()
        _required(monkeypatch, api, repo=None)
        assert api.paths[0] == "repos/{owner}/{repo}/rules/branches/main"

    def test_nothing_readable_is_nothing_required(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_mod, "_gh_json", const_gh(None))
        assert _mod._required_on_base("o/r", "main") == frozenset()

    def test_gh_never_inherits_git_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, str]] = []

        def fake_run(argv: list[str], **kwargs: Any) -> object:
            seen.append(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        monkeypatch.setenv("GH_HOST", "kept")
        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        assert _mod._gh_json(["api", "x"]) == []
        (env,) = seen
        assert not [key for key in env if key.startswith("GIT_")]
        assert env["GH_HOST"] == "kept"


class TestReusePlanWithRequiredChecks:
    @pytest.mark.parametrize("entries", [[_QUEUED], []], ids=["pending", "missing"])
    def test_a_required_check_not_green_yet_is_skipped_not_parked(
        self, monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, Any]]
    ) -> None:
        _gates(monkeypatch, "ruff", GATE)
        github = Github(pr(), {CHECK: entries}, required=frozenset({CHECK}))
        assert _reuse_plan(monkeypatch, github) == {
            "park": None,
            "skip": [
                {"gate": GATE, "checks": [CHECK], "required": True, "pending": True}
            ],
            "run": ["ruff"],
        }

    def test_a_required_green_check_is_marked_required_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, GATE)
        github = Github(pr(), {CHECK: [check_run(CHECK)]}, required=frozenset({CHECK}))
        plan = _reuse_plan(monkeypatch, github)
        assert plan["skip"] == [{"gate": GATE, "checks": [CHECK], "required": True}]

    def test_an_unproven_pending_check_keeps_the_whole_park(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An unreadable required list looks exactly like this: nothing proven.
        _gates(monkeypatch, "ruff", GATE)
        github = Github(pr(), {CHECK: [_QUEUED]}, required=frozenset({"other"}))
        assert _reuse_plan(monkeypatch, github) == {
            "park": {
                "flavor": "pending",
                "gate": GATE,
                "checks": [CHECK],
                "failed_check": CHECK,
                "check_state": "queued",
                "failed_url": None,
                "sha": HEAD,
            },
            "skip": [],
            "run": [],
        }

    def test_a_required_red_check_still_parks_red(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, GATE)
        run = check_run(CHECK, conclusion="failure")
        github = Github(pr(), {CHECK: [run]}, required=frozenset({CHECK}))
        plan = _reuse_plan(monkeypatch, github)
        assert plan["park"]["flavor"] == "red"
        assert plan["skip"] == []

    def test_a_required_red_check_beside_a_pending_one_parks_red(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The pending gate makes the plan read the required list.
        _gates(monkeypatch, GATE, LINT)
        entries: dict[str, list[dict[str, Any]] | None] = {
            LINT_CHECK: [check_run(LINT_CHECK, conclusion="failure")],
            "second": [check_run("second")],
        }
        required = frozenset({CHECK, LINT_CHECK, "second"})
        github = Github(pr(), entries, required=required)
        plan = _reuse_plan(monkeypatch, github, config=_TWO_GATE_CONFIG)
        assert plan["park"]["flavor"] == "red"
        assert plan["park"]["gate"] == LINT

    def test_a_gate_is_covered_only_when_all_its_checks_are_required(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, LINT)
        entries: dict[str, list[dict[str, Any]] | None] = {
            LINT_CHECK: [],
            "second": [check_run("second")],
        }
        partly = Github(pr(), entries, required=frozenset({LINT_CHECK}))
        plan = _reuse_plan(monkeypatch, partly, config=_TWO_GATE_CONFIG)
        assert plan["park"]["flavor"] == "pending"
        both = Github(pr(), entries, required=frozenset({LINT_CHECK, "second"}))
        plan = _reuse_plan(monkeypatch, both, config=_TWO_GATE_CONFIG)
        assert plan["park"] is None

    @pytest.mark.parametrize("conclusion", ["skipped", "neutral", "cancelled"])
    def test_pending_beside_an_inconclusive_entry_parks(
        self, monkeypatch: pytest.MonkeyPatch, conclusion: str
    ) -> None:
        # GitHub accepts skipped/neutral as a pass, so "required" is no proof here.
        _gates(monkeypatch, GATE)
        entries = [check_run(CHECK, conclusion=conclusion), _QUEUED]
        github = Github(pr(), {CHECK: entries}, required=frozenset({CHECK}))
        assert _reuse_plan(monkeypatch, github)["park"]["flavor"] == "pending"

    def test_an_inconclusive_check_behind_a_pending_one_parks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, LINT)
        github = Github(
            pr(),
            {LINT_CHECK: [], "second": [check_run("second", conclusion="skipped")]},
            required=frozenset({LINT_CHECK, "second"}),
        )
        plan = _reuse_plan(monkeypatch, github, config=_TWO_GATE_CONFIG)
        assert plan["park"]["failed_check"] == LINT_CHECK

    def test_a_required_inconclusive_check_still_runs_locally(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, GATE)
        run = check_run(CHECK, conclusion="skipped")
        github = Github(pr(), {CHECK: [run]}, required=frozenset({CHECK}))
        assert _reuse_plan(monkeypatch, github) == {
            "park": None,
            "skip": [],
            "run": [GATE],
        }

    def test_an_unproven_gate_parks_even_beside_a_covered_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, GATE, LINT)
        github = Github(pr(), {}, required=frozenset({CHECK}))
        plan = _reuse_plan(monkeypatch, github, config=_TWO_GATE_CONFIG)
        assert plan["park"]["gate"] == LINT

    def test_protection_is_read_once_for_the_plans_repo_and_base(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gates(monkeypatch, GATE, LINT)
        github = Github(pr(base="develop"))
        _reuse_plan(
            monkeypatch, github, config=_TWO_GATE_CONFIG, repo="o/r", base="develop"
        )
        assert github.required_calls == [("o/r", "develop")]

    @pytest.mark.parametrize(
        ("conclusion", "gate"),
        [("failure", GATE), ("skipped", GATE), ("success", "unmapped")],
    )
    def test_protection_is_not_read_when_nothing_is_green_or_pending(
        self, monkeypatch: pytest.MonkeyPatch, conclusion: str, gate: str
    ) -> None:
        _gates(monkeypatch, gate)
        github = Github(pr(), {CHECK: [check_run(CHECK, conclusion=conclusion)]})
        _reuse_plan(monkeypatch, github)
        assert github.required_calls == []


class TestRealCliRequiredChecks(_ShimHarness):
    """The real script behind the ``gh`` shim, on the captured payloads."""

    _REQUIRED_CONFIG = CONFIG.replace(CHECK, '"test (ubuntu-latest, 3.13)"')

    def _plan(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        *,
        config: str,
        rules: list[dict[str, Any]] | None,
    ) -> tuple[dict[str, Any], Path]:
        repo = _project_repo(make_git_repo, origin_config=config, branch_config=config)
        bin_dir = stub_gh_ci(
            tmp_path,
            pr=pr(head=self._head(repo)),
            check_runs=[],
            statuses=[],
            branch_rules=rules,
            ruleset=_ruleset(),
            branch=_branch("off"),
        )
        done = self._run(repo, bin_dir, "ci-reuse-plan", "--pr", "7", "--base", "main")
        assert done.returncode == 0, done.stderr
        plan: dict[str, Any] = json.loads(done.stdout)
        return plan, bin_dir

    def test_a_missing_required_check_is_a_skip(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        plan, bin_dir = self._plan(
            tmp_path, make_git_repo, config=self._REQUIRED_CONFIG, rules=_rules()
        )
        assert plan == {
            "park": None,
            "skip": [
                {
                    "gate": GATE,
                    "checks": ["test (ubuntu-latest, 3.13)"],
                    "required": True,
                    "pending": True,
                }
            ],
            "run": ["ruff"],
        }
        assert all(
            argv[:3] == ["api", "-X", "GET"] or argv[:2] == ["pr", "view"]
            for argv in gh_calls(bin_dir)
        )

    def test_a_missing_check_that_is_not_required_parks(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        plan, _ = self._plan(tmp_path, make_git_repo, config=CONFIG, rules=_rules())
        assert plan["park"]["flavor"] == "pending"

    def test_an_unreadable_required_list_parks(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        plan, _ = self._plan(
            tmp_path, make_git_repo, config=self._REQUIRED_CONFIG, rules=None
        )
        assert plan["park"]["check_state"] == "missing"
