"""Tests for ``cw skills install``."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

import cw
from cw.cli import main
from cw.skills_bundle import SkillsBundle, load_bundle
from tests._skills_bundle_helpers import make_checkout_install, make_data_dir


def _bundle(root: Path, commands: dict[str, str] | None = None) -> SkillsBundle:
    data = make_data_dir(
        root,
        commands={"auto-dev.md": "# auto-dev\n"} if commands is None else commands,
        agents={"spike.md": "---\nproject-scope: true\n---\n"},
        skills={"cw-fanout": {"SKILL.md": "# fanout\n"}},
        scripts={"tool.py": "#!/usr/bin/env python3\n", "check_imports.py": "# x\n"},
        excluded=("check_imports.py",),
    )
    bundle = load_bundle(data)
    assert bundle is not None
    return bundle


def _wire(monkeypatch: pytest.MonkeyPatch, bundle: SkillsBundle | None) -> None:
    monkeypatch.setattr("cw.cli.skills.load_bundle", lambda: bundle)


def _home() -> Path:
    return Path.home() / ".claude"


def test_success_prints_actions_and_trailers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _wire(monkeypatch, _bundle(tmp_path / "data"))

    result = CliRunner().invoke(main, ["skills", "install"])

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines == [
        "wrote scripts/tool.py",
        "wrote skills/cw-fanout/SKILL.md",
        "wrote commands/auto-dev.md",
        "skipped 1 project-scoped files and 1 repo-only scripts",
        f"cw {cw.__version__} -> {_home()}: 3 written, 0 unchanged, 0 pruned, "
        "0 refused",
    ]
    assert result.stderr == ""


def test_replaced_link_line_names_old_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".claude/commands").mkdir(parents=True)
    (checkout / ".claude/commands/auto-dev.md").write_text("# old\n")
    _home().mkdir(parents=True)
    make_checkout_install(_home(), checkout, ("commands/auto-dev.md",))
    _wire(monkeypatch, _bundle(tmp_path / "data"))

    result = CliRunner().invoke(main, ["skills", "install"])

    assert result.exit_code == 0, result.output
    expected = (
        "replaced link commands/auto-dev.md "
        f"(was {checkout / '.claude/commands/auto-dev.md'})"
    )
    assert expected in result.stdout.splitlines()


def test_refusal_goes_to_stderr_with_hint_and_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (_home() / "commands").mkdir(parents=True)
    (_home() / "commands/auto-dev.md").write_text("# mine\n")
    _wire(monkeypatch, _bundle(tmp_path / "data"))

    result = CliRunner().invoke(main, ["skills", "install"])

    assert result.exit_code == 1
    assert result.stderr.splitlines() == [
        "refused commands/auto-dev.md: not installed by cw",
        "Re-run with --force to overwrite; each current copy is backed up first.",
    ]
    assert "2 written, 0 unchanged, 0 pruned, 1 refused" in result.stdout


def test_force_backs_up_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (_home() / "commands").mkdir(parents=True)
    (_home() / "commands/auto-dev.md").write_text("# mine\n")
    _wire(monkeypatch, _bundle(tmp_path / "data"))

    result = CliRunner().invoke(main, ["skills", "install", "--force"])

    assert result.exit_code == 0, result.output
    backed = [
        line for line in result.stdout.splitlines() if line.startswith("backed up ")
    ]
    assert len(backed) == 1
    assert backed[0].startswith("backed up commands/auto-dev.md -> .cw-skills-backups/")
    assert backed[0].endswith("/commands/auto-dev.md")


def test_pruned_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _wire(monkeypatch, _bundle(tmp_path / "data"))
    CliRunner().invoke(main, ["skills", "install"])
    _wire(monkeypatch, _bundle(tmp_path / "data2", commands={}))

    result = CliRunner().invoke(main, ["skills", "install"])

    assert result.exit_code == 0, result.output
    assert "pruned commands/auto-dev.md" in result.stdout.splitlines()
    assert "0 written, 2 unchanged, 1 pruned, 0 refused" in result.stdout


def test_no_bundle_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, None)

    result = CliRunner().invoke(main, ["skills", "install"])

    assert result.exit_code == 1
    assert result.stderr == (
        "Error: this cw install carries no packaged skills (editable or "
        "source-tree install). From a checkout, run scripts/install-skills.sh.\n"
    )
