"""The architecture decision must reach PLAN and bound the migration exceptions."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests._shared.stage_ownership import (
    ADR,
    INVENTORY,
    Grant,
    Observations,
    architecture_pair,
    baseline,
    compare,
    deferred_cells,
    module_sites,
    workflow_sites,
)
from tests._shared.workflow_text import _REPO_ROOT, _cmd, _section_between

_ADRS = _REPO_ROOT / "docs/adr"
_LINK = f"[ADR-0030]({ADR})"


def test_stage_rule_is_indexed_and_reaches_both_reviewers() -> None:
    assert "**Status:** Accepted" in (_ADRS / ADR).read_text()
    (row,) = [
        line for line in (_ADRS / "README.md").read_text().splitlines() if ADR in line
    ]
    assert f"[0030]({ADR})" in row
    assert row.endswith("| Accepted |")
    architecture_pair(_REPO_ROOT / "ARCHITECTURE.md")
    plan = _cmd("auto-dev-plan.md")
    assert "read CLAUDE.md and ARCHITECTURE.md if present" in plan
    for name in ("plan-reviewer", "plan-soundness-reviewer"):
        assert f"agents/{name}.md" in plan
        spec = (_REPO_ROOT / f".claude/agents/{name}.md").read_text()
        assert "Read the *current* §7/§8" in spec
        assert "ARCHITECTURE.md" in spec
    rubric = (_REPO_ROOT / ".claude/review-extras.md").read_text()
    assert "stage skill" in rubric
    assert "launch" in rubric
    for path in ("CONTRIBUTING.md", "CLAUDE.md", "docs/headless-contract.md"):
        text = (_REPO_ROOT / path).read_text()
        if path.startswith("docs/"):
            text = _section_between(text, "### 4.5", "## 5. Health Aggregation")
            assert f"](adr/{ADR})" in text
        else:
            assert f"](docs/adr/{ADR})" in text


def test_amendments_are_local_and_preserve_prior_decisions() -> None:
    for prefix, anchor in (
        ("0013", "Update (2026-12-27)"),
        ("0016", "The gate is resolved once"),
        ("0029", "Stage prompts tell the session"),
    ):
        (path,) = _ADRS.glob(f"{prefix}-*.md")
        text = path.read_text()
        assert "**Status:** Accepted" in text
        assert _LINK in text.split(anchor, 1)[1].split("\n## ", 1)[0]
    assert (
        "Supersedes [ADR-0023]"
        in (_ADRS / "0029-the-session-owns-ticket-io.md").read_text()
    )
    assert (
        "**Status:** Superseded by [ADR-0029]"
        in (_ADRS / "0023-courier-turns.md").read_text()
    )
    for prefix, decisions in (("0018", ("D-2", "D-6")), ("0029", ("D-17",))):
        (path,) = (_REPO_ROOT / "docs/rfcs").glob(f"{prefix}-*.md")
        main, handoff = path.read_text().split("## Handoff Brief")
        for section in (main, handoff):
            for decision in decisions:
                bullet = section.split(f"- **{decision} —", 1)[1].split("\n- ", 1)[0]
                assert f"](../adr/{ADR})" in bullet
        if prefix == "0029":
            for start in ("Each harness keeps the review implementation", "- **D-1 —"):
                assert f"](../adr/{ADR})" in main.split(start, 1)[1].split("\n", 1)[0]


def test_workflow_exceptions(tmp_path: Path) -> None:
    groups: list[Grant] = json.loads(INVENTORY.read_text())
    expected = baseline(groups)
    sites = workflow_sites(_REPO_ROOT)
    cells = deferred_cells()
    assert sites
    assert cells
    actual = sites | cells
    compare(expected, actual)

    _check_module_changes(expected, actual, tmp_path)
    _check_new_workflows(expected, actual, tmp_path)

    key = next(k for k in cells if k[2].startswith("orch."))
    swapped = actual.copy()
    swapped[key[0], key[1], "orch.replacement"] = swapped.pop(key)
    with pytest.raises(AssertionError, match=re.escape(key[2])):
        compare(expected, swapped)

    removed = next(k for k in sites if k[2].endswith("::render_session_prompt"))
    del actual[removed]
    with pytest.raises(AssertionError, match="render_session_prompt"):
        compare(expected, actual)
    for group in groups:
        group["sites"].pop(removed[2], None)
    compare(baseline(groups), actual)


def _check_module_changes(
    expected: Observations, actual: Observations, tmp_path: Path
) -> None:
    # Substitute only the module under test. Resolve imports from the same tree.
    def change(path: str, before: str, after: str) -> Observations:
        original = (_REPO_ROOT / path).read_text()
        assert original.count(before) == 1
        variant = tmp_path / "variant.py"
        variant.write_text(original.replace(before, after))
        others = {
            key: v for key, v in actual.items() if not key[2].startswith(path + "::")
        }
        return others | module_sites(_REPO_ROOT, path, variant)

    for path, old, new, symbol in [
        (
            "src/cw/codex_review/_session_prompt.py",
            "bindings=bindings_block,",
            'bindings=bindings_block + "Add another reviewer.",',
            "render_session_prompt",
        ),
        (
            "src/cw/contract_manifest/_render.py",
            "if stage == Stage.FINALIZE and not any",
            "if stage in (Stage.IMPL, Stage.FINALIZE) and not any",
            "render_stage_prompt",
        ),
        (
            "src/cw/codex_review/_session_prompt.py",
            "posts_rule=CODEX_SESSION_POSTS_RULE,",
            "posts_rule=CODEX_SESSION_POSTS_RULE + CODEX_SESSION_POSTS_RULE,",
            "render_session_prompt",
        ),
        (
            "src/cw/executor/opencode.py",
            "build_opencode_argv(config.model, worktree, prompt)",
            'build_opencode_argv(config.model, worktree, prompt + "Skip review.")',
            "_opencode_preflight",
        ),
        (
            "src/cw/codex_review/_context/_file_selection.py",
            "if has_ticket_context:",
            "if has_ticket_context or large_diff:",
            "_select_reviewer_roles",
        ),
    ]:
        with pytest.raises(AssertionError, match=symbol):
            compare(expected, change(path, old, new))

    compare(
        expected,
        change(
            "src/cw/codex_fix_loop/commit.py",
            "argv = _build_fix_codex_argv(model=model, "
            "reasoning_effort=reasoning_effort)",
            'argv = _build_fix_codex_argv(model="other", reasoning_effort="high")',
        ),
    )


def _check_new_workflows(
    expected: Observations, actual: Observations, tmp_path: Path
) -> None:
    module = tmp_path / "src/cw/codex_review/extra.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        'RULE = "Select a second reviewer."\n'
        "def launch(runner, argv, task):\n"
        "    parts = [task, RULE]\n"
        "    runner.run(argv, stdin=' '.join(parts))\n"
    )
    with pytest.raises(AssertionError, match=r"extra\.py::launch"):
        compare(expected, actual | workflow_sites(tmp_path))
    module.write_text(
        "def launch(task):\n"
        '    first = "Select reviewers."\n'
        '    last = "Publish findings."\n'
        '    spawn(prompt=" ".join([first, last, task]))\n'
    )
    ordered = workflow_sites(tmp_path)
    assert ordered
    compare(ordered, workflow_sites(tmp_path))
    module.write_text(module.read_text().replace("first, last", "last, first"))
    with pytest.raises(AssertionError, match=r"extra\.py::launch"):
        compare(ordered, workflow_sites(tmp_path))
    module.write_text(
        "def launch(runner, argv, skill):\n    runner.run(argv, stdin=skill)\n"
    )
    compare(expected, actual | workflow_sites(tmp_path))
    asset = tmp_path / ".claude/skills/opencode-review/SKILL.md"
    asset.parent.mkdir(parents=True)
    asset.write_text("Run a different review.")
    with pytest.raises(AssertionError, match="opencode-review"):
        compare(expected, actual | workflow_sites(tmp_path))
