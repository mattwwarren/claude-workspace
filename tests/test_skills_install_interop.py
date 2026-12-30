"""``cw skills install`` and ``scripts/install-skills.sh`` on one ``~/.claude``.

Both installers share ``.cw-skills-manifest`` and ``.cw-agents-baseline``.
Switching between the release path (copies) and the checkout path (links)
must lose nothing and install the same set.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.skills_bundle import load_bundle
from cw.skills_install import ActionKind, install_skills
from tests._skills_bundle_helpers import (
    _REAL_SCRIPT,
    _run,
    data_dir_from_repo,
    make_data_dir,
    make_fake_checkout,
    snapshot_tree,
)

pytestmark = pytest.mark.platform_sensitive

_COMMANDS = {
    "auto-dev.md": "# auto-dev\n",
    "ship-it.md": "---\nproject-scope: true\n---\n",
}
_AGENTS = {"code-reviewer.md": "# reviewer\n"}
_SKILLS = {"cw-fanout": {"SKILL.md": "# fanout\n", "scripts/run.sh": "#!/bin/sh\n"}}
_SCRIPTS = {"prep_pr_state.py": "#!/usr/bin/env python3\n", "utils/paths.py": "# p\n"}


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    return home


def _python_install(
    claude: Path,
    data: Path,
    *,
    commands: dict[str, str] = _COMMANDS,
    skills: dict[str, dict[str, str]] = _SKILLS,
    scripts: dict[str, str] = _SCRIPTS,
) -> int:
    make_data_dir(
        data, commands=commands, agents=_AGENTS, skills=skills, scripts=scripts
    )
    bundle = load_bundle(data)
    assert bundle is not None
    report = install_skills(claude, bundle, cw_version="9.9.9", force=False)
    return report.count(ActionKind.REFUSED)


def _checkout(tmp_path: Path, **overrides: dict[str, str]) -> Path:
    return make_fake_checkout(
        tmp_path / "checkout",
        commands=overrides.get("commands", _COMMANDS),
        agents=_AGENTS,
        skills=_SKILLS,
        scripts=overrides.get("scripts", _SCRIPTS),
    )


def _saved(claude: Path) -> list[bytes]:
    root = claude / ".cw-skills-backups"
    return sorted(p.read_bytes() for p in root.rglob("*") if p.is_file())


def test_bash_then_python_links_become_copies(tmp_path: Path) -> None:
    home = _home(tmp_path)
    claude = home / ".claude"
    script = _checkout(tmp_path)
    assert _run(script, home).returncode == 0
    checkout = script.parent.parent
    before = snapshot_tree(checkout)

    refused = _python_install(claude, tmp_path / "data")

    assert refused == 0
    assert snapshot_tree(checkout) == before
    for rel in ("commands/auto-dev.md", "skills/cw-fanout", "scripts/prep_pr_state.py"):
        assert not (claude / rel).is_symlink()
    assert (claude / "skills/cw-fanout/SKILL.md").read_text() == "# fanout\n"


def test_python_then_bash_restores_links(tmp_path: Path) -> None:
    home = _home(tmp_path)
    claude = home / ".claude"
    assert _python_install(claude, tmp_path / "data") == 0
    script = _checkout(tmp_path)

    result = _run(script, home)

    assert result.returncode == 0, result.stderr
    assert "agent" not in result.stderr
    for rel in ("commands/auto-dev.md", "skills/cw-fanout", "scripts/prep_pr_state.py"):
        assert (claude / rel).is_symlink()
    assert not (claude / ".cw-skills-receipt.json").exists()
    assert not (claude / ".cw-skills-backups").exists()


def test_bash_keeps_edits_made_after_a_python_install(tmp_path: Path) -> None:
    home = _home(tmp_path)
    claude = home / ".claude"
    assert _python_install(claude, tmp_path / "data") == 0
    (claude / "commands/auto-dev.md").write_text("# my edit\n")
    (claude / "skills/cw-fanout/notes.md").write_text("# my notes\n")
    script = _checkout(tmp_path)

    result = _run(script, home)

    assert result.returncode == 0, result.stderr
    assert (claude / "commands/auto-dev.md").is_symlink()
    assert (claude / "skills/cw-fanout").is_symlink()
    saved = _saved(claude)
    assert b"# my edit\n" in saved
    assert b"# my notes\n" in saved
    assert "kept a copy of commands/auto-dev.md" in result.stderr
    assert "kept a copy of skills/cw-fanout" in result.stderr


def test_bash_keeps_a_refused_orphan(tmp_path: Path) -> None:
    home = _home(tmp_path)
    claude = home / ".claude"
    extra_commands = {**_COMMANDS, "extra.md": "# extra\n"}
    extra_skills = {**_SKILLS, "extra-skill": {"SKILL.md": "# es\n"}}
    extra_scripts = {**_SCRIPTS, "extra.py": "# extra script\n"}
    assert (
        _python_install(
            claude,
            tmp_path / "data",
            commands=extra_commands,
            skills=extra_skills,
            scripts=extra_scripts,
        )
        == 0
    )
    (claude / "commands/extra.md").write_text("# edited extra\n")
    (claude / "skills/extra-skill/SKILL.md").write_text("# edited es\n")
    (claude / "scripts/extra.py").write_text("# edited script\n")
    assert _python_install(claude, tmp_path / "data2") == 3
    script = _checkout(tmp_path)

    result = _run(script, home)

    assert result.returncode == 0, result.stderr
    for rel in ("commands/extra.md", "skills/extra-skill", "scripts/extra.py"):
        assert not (claude / rel).exists()
    saved = _saved(claude)
    for text in (b"# edited extra\n", b"# edited es\n", b"# edited script\n"):
        assert text in saved


def test_python_and_bash_install_the_same_set_from_the_real_tree(
    tmp_path: Path,
) -> None:
    bash_home = _home(tmp_path / "bash")
    result = _run(_REAL_SCRIPT, bash_home)
    assert result.returncode == 0, result.stderr
    py_claude = tmp_path / "py" / ".claude"
    bundle = load_bundle(data_dir_from_repo(tmp_path / "data"))
    assert bundle is not None
    install_skills(py_claude, bundle, cw_version="9.9.9", force=False)

    bash_lines = (bash_home / ".claude/.cw-skills-manifest").read_text().splitlines()
    py_lines = (py_claude / ".cw-skills-manifest").read_text().splitlines()

    assert sorted(py_lines) == sorted(bash_lines)
