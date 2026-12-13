"""Drift and doc conformance for the RFC 0022 P4 skill narrowing (#4107).

The pipeline name sets in ``cw.worker_skill_settings`` must match what the stage
docs and spawn prompts actually invoke. These tests fail when a new invocation
appears that the sets do not cover, so the narrowing cannot silently hide a
skill the pipeline needs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from cw.models.enums.pipeline import Stage
from cw.worker_skill_settings import NAME_INVOKED_SKILLS, PROMPT_INVOKED_SKILLS
from tests._shared.workflow_text import changelog_entry

_REPO_ROOT = Path(__file__).resolve().parents[1]
_COMMANDS = _REPO_ROOT / ".claude" / "commands"
_SKILLS = _REPO_ROOT / ".claude" / "skills"
_EXCLUDED = _REPO_ROOT / "scripts" / "excluded-commands.txt"
_CONFIG_REFERENCE = _REPO_ROOT / "config" / "CONFIG_REFERENCE.md"
_INSTALL = _REPO_ROOT / "docs" / "INSTALL.md"
_FINDINGS = _REPO_ROOT / "docs" / "skills-catalog-budget-2026-11.md"

_SCANNED = (
    "auto-dev-plan*.md",
    "auto-dev-impl*.md",
    "auto-dev-review*.md",
    "auto-dev-finalize*.md",
    "auto-dev-intake*.md",
    "prep-pr.md",
    "ship-it.md",
    "review.md",
)
_INVOKE_RE = re.compile(r"invoke[sd]?( the)? `/([a-z0-9-]+)`", re.IGNORECASE)
_SKILL_TOOL_RE = re.compile(r"`Skill` tool \(`([a-z0-9-]+)`\)", re.IGNORECASE)
_PROSE_RE = re.compile(r"prose-delegate to `([a-z0-9-]+)\.md`")
_SPAWN_RE = re.compile(r'prompt=f?"/')


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for pattern in _SCANNED:
        files.extend(_COMMANDS.glob(pattern))
    files.extend(_SKILLS.glob("address-review/SKILL.md"))
    return sorted(files)


def _excluded() -> set[str]:
    return {
        line.strip().removesuffix(".md")
        for line in _EXCLUDED.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def _norm(text: str) -> str:
    return " ".join(text.split())


def test_every_stage_command_doc_is_prompt_invoked() -> None:
    """A stage whose ``auto-dev-<stage>.md`` exists is started by a ``/`` prompt."""
    checked: set[Stage] = set()
    for stage in Stage:
        name = f"auto-dev-{stage.value}"
        if not (_COMMANDS / f"{name}.md").exists():
            continue  # HARDEN has no command doc: nothing to prompt-invoke
        checked.add(stage)
        assert name in PROMPT_INVOKED_SKILLS, name
    assert {Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE} <= checked
    assert Stage.HARDEN not in checked
    assert not (_COMMANDS / "auto-dev-harden.md").exists()


def test_spawn_prompt_literals_are_covered() -> None:
    """Exactly the two known spawn prompts start with ``/``.

    A new one forces an update here.
    """
    sites: set[str] = set()
    for path in (_REPO_ROOT / "src" / "cw").rglob("*.py"):
        if _SPAWN_RE.search(path.read_text(encoding="utf-8")):
            sites.add(path.relative_to(_REPO_ROOT / "src" / "cw").as_posix())
    assert sites == {
        "executor/core.py",
        "reconcile/review_recipes/address_review.py",
    }


def test_scanned_list_covers_the_added_files() -> None:
    names = {path.name for path in _scanned_files()}
    assert "auto-dev-intake.md" in names
    assert "review.md" in names
    assert "SKILL.md" in {path.name for path in _SKILLS.glob("address-review/*")}


def test_stage_doc_invocations_are_covered() -> None:
    """Each ``invoke `/name``, or Skill-tool name, is listed or excluded."""
    excluded = _excluded()
    covered = PROMPT_INVOKED_SKILLS | NAME_INVOKED_SKILLS | excluded
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        names = {m.group(2) for m in _INVOKE_RE.finditer(text)}
        names |= {m.group(1) for m in _SKILL_TOOL_RE.finditer(text)}
        for name in names:
            assert name in covered, f"{path.name} invokes /{name}, not covered"


def test_prose_delegations_are_covered() -> None:
    for path in _scanned_files():
        for match in _PROSE_RE.finditer(path.read_text(encoding="utf-8")):
            name = match.group(1)
            assert name in NAME_INVOKED_SKILLS or name in PROMPT_INVOKED_SKILLS, (
                f"{path.name} prose-delegates to {name}.md, not covered"
            )


@pytest.mark.parametrize("name", sorted(PROMPT_INVOKED_SKILLS | NAME_INVOKED_SKILLS))
def test_pipeline_names_exist_in_repo(name: str) -> None:
    assert (_COMMANDS / f"{name}.md").exists() or (
        _SKILLS / name / "SKILL.md"
    ).exists(), name


_CONFIG_NEEDLES = (
    "Opting in turns off each installed or settings-listed plugin",
    "that no bound role names as its `plugin_id` and that `extra_plugins` "
    "does not list",
    "hooks, MCP servers, agents and LSP servers go off with its skills",
    "To keep a plugin, add its full `name@marketplace` id to `extra_plugins`",
    "never enables a plugin you disabled yourself",
    "does not keep the plugin that supplies it",
    "Plugins synced from claude.ai are blocked as a group and cannot be kept",
    "visible with `cw -v`",
    "does not forward",
    "marking `(hooks)`",
    "`disableBundledSkills`",
    "`syncClaudeAiSkills`",
    "`syncClaudeAiPlugins`",
    "`skillOverrides`",
    "`enabledPlugins`",
    "`user-invocable-only`",
    "`name-only`",
    "never loosens a value you set",
    "A repo-owned skill or command is never overridden",
    "linked git worktree",
    "the spawn proceeds without narrowing",
    "takes effect on the next spawn",
)


def _worker_profile_section() -> str:
    text = _CONFIG_REFERENCE.read_text(encoding="utf-8")
    start = text.index("### Worker profile")
    end = text.index("\n### ", start + 1)
    return _norm(text[start:end])


@pytest.mark.parametrize("needle", _CONFIG_NEEDLES)
def test_config_reference_states(needle: str) -> None:
    assert _norm(needle) in _worker_profile_section()


def test_doctor_read_failure_is_documented() -> None:
    for doc in (_INSTALL, _CONFIG_REFERENCE):
        assert "settings read failed" in doc.read_text(encoding="utf-8"), doc.name


def test_findings_doc_records_decision() -> None:
    text = _FINDINGS.read_text(encoding="utf-8")
    assert "#4107" in text
    assert "#3410" in text


def test_changelog_entry() -> None:
    assert "#3410" in changelog_entry("#4107")
