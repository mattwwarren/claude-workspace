"""Review policy inputs remain available with native Codex configuration."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import TYPE_CHECKING

from cw.codex_review import _prepare_review_pass
from tests._codex_review_helpers import (
    _seed_default_branch_config,
    _task,
)
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable

_ROLE = "Code Quality Reviewer"
_SPEC_PATH = ".claude/agents/code-reviewer.md"


class TestRequiredPolicySurvives:
    def test_agent_spec_extras_and_repo_policy_reach_the_prompt(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("wt-prof-contract")
        _seed_default_branch_config(
            repo,
            {
                _SPEC_PATH: "AGENT-SPEC-BODY\n",
                ".claude/review-extras.md": "EXTRAS-SURVIVES\n",
                ".claude/review-policy.md": f"## {_ROLE}\nPOLICY-SURVIVES\n",
            },
        )
        git_in(repo, "checkout", "-b", "feature")
        commit_tracked_file(repo, _SPEC_PATH, "BRANCH-SPEC\n")
        commit_tracked_file(repo, "mod.py", "x = 1\n")
        prepared = _prepare_review_pass(
            _task(scope_hint="large"),
            repo,
            "main",
            config_branch="main",
        )
        prompt = prepared.prompts_by_role[_ROLE]
        assert isinstance(prepared.render_prompts, functools.partial)
        agent_spec = prepared.render_prompts.keywords["agent_specs"][_ROLE]
        assert agent_spec == "AGENT-SPEC-BODY\n"
        assert agent_spec in prompt
        assert "## Project Rubrics\nEXTRAS-SURVIVES" in prompt
        assert f"## Repo Policy for {_ROLE}\nPOLICY-SURVIVES" in prompt
