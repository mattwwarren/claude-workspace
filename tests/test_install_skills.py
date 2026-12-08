"""Tests for scripts/install-skills.sh prune safety invariant.

Verifies that the manifest-scoped prune never removes paths that cw did not
itself install (the "foreign skill safety" guarantee).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._skills_bundle_helpers import _run, _scaffold_fake_install

pytestmark = pytest.mark.platform_sensitive

_SCOPED = "---\nproject-scope: true\n---\n"


def _backed_up(fake_home: Path, relpath: str) -> list[bytes]:
    """Bytes of every saved copy of *relpath* under ``.cw-skills-backups``."""
    root = fake_home / ".claude" / ".cw-skills-backups"
    return [path.read_bytes() for path in sorted(root.glob(f"*/{relpath}"))]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """Minimal fake repo .claude tree: 2 installable commands + 1 skill dir.

    ship-it.md is present in source but is project-scoped, so it must never be
    installed globally — the counts below deliberately exclude it.
    """
    repo = tmp_path / "repo"
    commands = repo / ".claude" / "commands"
    commands.mkdir(parents=True)
    (commands / "auto-dev.md").write_text("# auto-dev\n")
    (commands / "review.md").write_text("# review\n")
    (commands / "ship-it.md").write_text(f"{_SCOPED}# ship-it (project-scoped)\n")

    skill_dir = repo / ".claude" / "skills" / "cw-fanout"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# cw-fanout skill\n")

    return repo


@pytest.fixture
def fake_home(tmp_path: Path) -> Path:
    """Fake HOME directory with .claude subdir."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    return home


@pytest.fixture
def script(fake_repo: Path) -> Path:
    """Script copy placed so PROJECT_DIR === fake_repo."""
    return _scaffold_fake_install(fake_repo.parent, fake_repo)


@pytest.fixture
def fake_repo_with_agents(fake_repo: Path) -> Path:
    """fake_repo plus an agents dir: 1 installable agent + 1 excluded spike.

    spike-isolated.md is present in source but is experiment-scoped (#107),
    so it must never be installed globally.
    """
    agents = fake_repo / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "code-quality-reviewer.md").write_text("# code quality reviewer\n")
    (agents / "spike-isolated.md").write_text(f"{_SCOPED}# spike (excluded)\n")
    return fake_repo


@pytest.fixture
def fake_repo_with_scripts(fake_repo: Path) -> Path:
    """fake_repo plus a .claude/scripts tree shaped like the real one.

    Two top-level scripts, a nested utils/ package (the real
    prep_pr_finalize.py imports it via ``Path(__file__).parent``), the
    repo-scoped check_imports.py that must never be installed, and a
    __pycache__ that must never be installed either.
    """
    scripts = fake_repo / ".claude" / "scripts"
    (scripts / "utils").mkdir(parents=True)
    (scripts / "__pycache__").mkdir()
    (scripts / "prep_pr_state.py").write_text("# fresh: gate-timeout\n")
    (scripts / "review_monitor.py").write_text("# review monitor\n")
    (scripts / "check_imports.py").write_text("# repo-scoped CI gate\n")
    (scripts / "utils" / "__init__.py").write_text("")
    (scripts / "utils" / "runtime_paths.py").write_text("# runtime paths\n")
    (scripts / "utils" / "local_only.py").write_text("# nested, repo-scoped\n")
    (scripts / "__pycache__" / "prep_pr_state.cpython-313.pyc").write_bytes(b"\0")
    return fake_repo


@pytest.fixture
def fake_repo_with_nested_skill(fake_repo: Path) -> Path:
    """fake_repo plus a skill dir with a nested scripts/ subdirectory.

    A skill directory is not always flat (SKILL.md only) — some ship a
    scripts/ subdir alongside SKILL.md.
    """
    skill_dir = fake_repo / ".claude" / "skills" / "some-skill"
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# some-skill\n")
    (scripts_dir / "helper.sh").write_text("#!/usr/bin/env bash\necho hi\n")
    return fake_repo


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestInstallSkillsFirstRun:
    """First run with no prior manifest: files installed, manifest created."""

    def test_commands_copied(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        installed = fake_home / ".claude" / "commands" / "auto-dev.md"
        assert installed.exists()
        assert (fake_home / ".claude" / "commands" / "review.md").exists()
        assert "commands synced : 2" in result.stdout

        # Commands are symlinked, not copied — one copy on disk.
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "commands" / "auto-dev.md"
        assert installed.readlink() == src.resolve()

    def test_skill_dir_copied(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        skill_dir = fake_home / ".claude" / "skills" / "cw-fanout"
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.exists()

        # Skill dirs are symlinked, not recursively copied.
        assert skill_dir.is_symlink()
        src = script.parent.parent / ".claude" / "skills" / "cw-fanout"
        assert skill_dir.readlink() == src.resolve()

    def test_manifest_written(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        assert manifest.exists()
        entries = manifest.read_text().splitlines()
        assert "commands/auto-dev.md" in entries
        assert "commands/review.md" in entries
        assert "skills/cw-fanout" in entries

    def test_no_prune_on_first_run(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert "orphans pruned  : 0" in result.stdout


class TestInstallSkillsNestedFiles:
    """Generic skill-install loop recurses into nested subdirectories.

    The skill directory is a single symlink, so nested files are visible for
    free without any recursive copy step.
    """

    def test_nested_subdirectory_file_installed(
        self, script: Path, fake_repo_with_nested_skill: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        nested = (
            fake_home / ".claude" / "skills" / "some-skill" / "scripts" / "helper.sh"
        )
        assert nested.exists()


class TestInstallSkillsSymlinkMigration:
    """A prior copy-based install (regular file/dir, or a stale symlink) is
    corrected in place on the next run — no manual cleanup required.
    """

    def test_command_migrated_from_copy_to_symlink(
        self, script: Path, fake_home: Path
    ) -> None:
        commands_dst = fake_home / ".claude" / "commands"
        commands_dst.mkdir(parents=True, exist_ok=True)
        stale = commands_dst / "auto-dev.md"
        stale.write_text("# stale copy content\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = commands_dst / "auto-dev.md"
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "commands" / "auto-dev.md"
        assert installed.readlink() == src.resolve()
        assert installed.read_text() == "# auto-dev\n"
        assert _backed_up(fake_home, "commands/auto-dev.md") == [
            b"# stale copy content\n"
        ]
        assert "WARNING: kept a copy of commands/auto-dev.md" in result.stderr

    def test_skill_dir_migrated_from_copy_to_symlink(
        self, script: Path, fake_home: Path
    ) -> None:
        skills_dst = fake_home / ".claude" / "skills"
        skills_dst.mkdir(parents=True, exist_ok=True)
        stale_dir = skills_dst / "cw-fanout"
        stale_dir.mkdir()
        (stale_dir / "SKILL.md").write_text("# stale skill content\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = skills_dst / "cw-fanout"
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "skills" / "cw-fanout"
        assert installed.readlink() == src.resolve()
        assert (installed / "SKILL.md").read_text() == "# cw-fanout skill\n"
        assert _backed_up(fake_home, "skills/cw-fanout/SKILL.md") == [
            b"# stale skill content\n"
        ]

    def test_identical_copies_replaced_without_backup(
        self, script: Path, fake_home: Path
    ) -> None:
        claude = fake_home / ".claude"
        (claude / "commands").mkdir(parents=True, exist_ok=True)
        (claude / "commands" / "auto-dev.md").write_text("# auto-dev\n")
        (claude / "skills" / "cw-fanout").mkdir(parents=True)
        (claude / "skills" / "cw-fanout" / "SKILL.md").write_text("# cw-fanout skill\n")

        result = _run(script, fake_home)

        assert result.returncode == 0, result.stderr
        assert (claude / "commands" / "auto-dev.md").is_symlink()
        assert (claude / "skills" / "cw-fanout").is_symlink()
        assert not (claude / ".cw-skills-backups").exists()
        assert "kept a copy" not in result.stderr

    def test_skill_dir_in_symlinked_skills_root_handed_over(
        self, script: Path, fake_home: Path, tmp_path: Path
    ) -> None:
        """``~/.claude/skills`` symlinked into another repo (#2698).

        The cw skill's real directory there becomes a symlink into this repo;
        a foreign skill beside it and the root symlink itself are untouched.
        """
        global_skills = tmp_path / "global-repo" / "skills"
        stale_dir = global_skills / "cw-fanout"
        stale_dir.mkdir(parents=True)
        (stale_dir / "SKILL.md").write_text("# global copy\n")
        foreign = global_skills / "foreign-skill"
        foreign.mkdir()
        (foreign / "SKILL.md").write_text("# foreign skill\n")
        skills_root = fake_home / ".claude" / "skills"
        skills_root.symlink_to(global_skills)

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = global_skills / "cw-fanout"
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "skills" / "cw-fanout"
        assert installed.readlink() == src.resolve()
        assert (installed / "SKILL.md").read_text() == "# cw-fanout skill\n"
        assert (foreign / "SKILL.md").read_text() == "# foreign skill\n"
        assert skills_root.is_symlink()
        assert skills_root.readlink() == global_skills

    def test_skill_dir_symlink_wrong_target_repointed(
        self, script: Path, fake_home: Path, tmp_path: Path
    ) -> None:
        skills_dst = fake_home / ".claude" / "skills"
        skills_dst.mkdir(parents=True, exist_ok=True)
        decoy = tmp_path / "decoy-skill"
        decoy.mkdir()
        (decoy / "SKILL.md").write_text("# decoy content\n")
        (skills_dst / "cw-fanout").symlink_to(decoy)

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = skills_dst / "cw-fanout"
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "skills" / "cw-fanout"
        assert installed.readlink() == src.resolve()
        assert (installed / "SKILL.md").read_text() == "# cw-fanout skill\n"

    def test_command_symlink_wrong_target_repointed(
        self, script: Path, fake_home: Path, tmp_path: Path
    ) -> None:
        commands_dst = fake_home / ".claude" / "commands"
        commands_dst.mkdir(parents=True, exist_ok=True)
        decoy = tmp_path / "decoy.md"
        decoy.write_text("# decoy\n")
        (commands_dst / "auto-dev.md").symlink_to(decoy)

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = commands_dst / "auto-dev.md"
        assert installed.is_symlink()
        src = script.parent.parent / ".claude" / "commands" / "auto-dev.md"
        assert installed.readlink() == src.resolve()
        assert installed.read_text() == "# auto-dev\n"

    def test_skill_dir_reinstall_over_already_correct_symlink_is_idempotent(
        self, script: Path, fake_home: Path
    ) -> None:
        """Re-running the installer when nothing changed must succeed and
        must not plant a stray symlink inside the source skill directory.

        Regression test: `ln -s` alone, run unconditionally after a guard
        that (correctly) skips clearing an already-correct symlink, still
        has an existing destination to contend with. Since the destination
        resolves through the symlink to an existing directory, `ln -s`
        silently installs a new link *inside* that directory instead of
        erroring — corrupting the tracked source tree on the second and
        every subsequent run (#1535 review).
        """
        skills_dst = fake_home / ".claude" / "skills"
        skill_src = script.parent.parent / ".claude" / "skills" / "cw-fanout"

        # Run 1: fresh install.
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr
        installed = skills_dst / "cw-fanout"
        assert installed.is_symlink()
        assert installed.readlink() == skill_src.resolve()

        # Run 2: nothing changed — must still succeed, symlink must be
        # unchanged, and no stray entry may appear inside the real source
        # skill directory.
        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr
        assert installed.is_symlink()
        assert installed.readlink() == skill_src.resolve()
        assert sorted(p.name for p in skill_src.iterdir()) == ["SKILL.md"], (
            "install-skills.sh planted an unexpected entry inside the real "
            "source skill directory on a steady-state re-run"
        )


class TestInstallSkillsPruneSafety:
    """KEY SAFETY TEST: foreign skills are never pruned.

    Scenario:
    1. Run 1: install auto-dev.md + review.md + cw-fanout skill.
    2. A *foreign* skill (peon-ping-fake) appears in ~/.claude/skills/ —
       NOT from cw, so it is NOT in the manifest.
    3. Remove review.md from the repo source (simulating a dropped command).
    4. Run 2: review.md should be pruned; peon-ping-fake MUST survive.
    """

    def test_foreign_skill_survives_prune(
        self, script: Path, fake_repo: Path, fake_home: Path
    ) -> None:
        # Run 1: install everything
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        # Plant a foreign skill NOT from cw (not in the manifest)
        foreign_skill = fake_home / ".claude" / "skills" / "peon-ping-fake"
        foreign_skill.mkdir(parents=True)
        foreign_skill_md = foreign_skill / "SKILL.md"
        foreign_skill_md.write_text("# foreign\n")

        # Drop review.md from the repo source to trigger a prune on run 2
        (fake_repo / ".claude" / "commands" / "review.md").unlink()

        # Run 2: should prune review.md but NOT peon-ping-fake
        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr

        # --- THE KEY SAFETY ASSERTION ---
        # This scenario's prune target (review.md) is a command file, so it
        # exercises the symlink-to-file prune path only. The prune block's
        # rm -rf on a symlinked skill DIRECTORY (unlinks only the link, never
        # recurses into the real target) is not exercised by this test.
        assert foreign_skill_md.exists(), (
            "Foreign skill peon-ping-fake/SKILL.md was deleted by cw prune — "
            "this violates the manifest-scoped prune safety invariant: cw must "
            "never remove paths it did not itself install."
        )

        # review.md was in the old manifest → must be pruned
        pruned = fake_home / ".claude" / "commands" / "review.md"
        assert not pruned.exists(), (
            "review.md (dropped from repo source) should have been pruned"
        )

        # auto-dev.md still in source → must survive
        assert (fake_home / ".claude" / "commands" / "auto-dev.md").exists()

        # exactly 1 orphan pruned (review.md only)
        assert "orphans pruned  : 1" in r2.stdout

    def test_manifest_updated_after_prune(
        self, script: Path, fake_repo: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        (fake_repo / ".claude" / "commands" / "review.md").unlink()

        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        entries = manifest.read_text().splitlines()
        assert "commands/review.md" not in entries
        assert "commands/auto-dev.md" in entries
        assert "skills/cw-fanout" in entries

    def test_idempotent_second_run(self, script: Path, fake_home: Path) -> None:
        """Running twice with no changes is a no-op (zero orphans pruned)."""
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr

        assert "orphans pruned  : 0" in r2.stdout
        assert (fake_home / ".claude" / "commands" / "auto-dev.md").exists()
        assert (fake_home / ".claude" / "skills" / "cw-fanout" / "SKILL.md").exists()


class TestInstallSkillsAgents:
    """Agents install alongside commands/skills; spike-isolated.md stays excluded."""

    def test_agents_copied(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        agents_dst = fake_home / ".claude" / "agents"
        assert (agents_dst / "code-quality-reviewer.md").exists()
        assert "agents synced   : 1" in result.stdout

    def test_spike_isolated_excluded(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        installed = fake_home / ".claude" / "agents" / "spike-isolated.md"
        assert not installed.exists(), (
            "spike-isolated.md is a throwaway spike probe (#107) and must "
            "never be installed globally"
        )
        assert "agents skipped  : 1 (experiment-scoped)" in result.stdout

    def test_spike_isolated_not_in_manifest(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        entries = manifest.read_text().splitlines()
        assert "agents/spike-isolated.md" not in entries
        assert "agents/code-quality-reviewer.md" in entries

    def test_foreign_agent_survives_prune(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        """Manifest-scoped prune must never remove an agent that exists only
        in global-claude (i.e. was never installed by cw from this repo).
        """
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        # Plant a foreign agent NOT from cw (not in the manifest) -- mirrors
        # an agent that lives only in global-claude.
        foreign_agent = fake_home / ".claude" / "agents" / "foreign-reviewer.md"
        foreign_agent.write_text("# foreign, global-claude-only\n")

        # Drop code-quality-reviewer.md from repo source to trigger a prune.
        agents_src = fake_repo_with_agents / ".claude" / "agents"
        (agents_src / "code-quality-reviewer.md").unlink()

        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr

        assert foreign_agent.exists(), (
            "An agent that exists only in global-claude (never installed by "
            "cw) was deleted by the manifest-scoped prune"
        )
        pruned = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        assert not pruned.exists()

    def test_no_agents_dir_is_a_noop(self, script: Path, fake_home: Path) -> None:
        """Repos without .claude/agents/ still install cleanly (guarded loop)."""
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert "agents synced   : 0" in result.stdout


class TestInstallSkillsAgentOverwriteSafety:
    """Agent copies must refuse to clobber a hand-edited destination (#1784).

    A baseline shadow-copy store at ~/.claude/.cw-agents-baseline/ records the
    exact content cw itself last wrote for each agent. On divergence between
    the destination and BOTH the source and the baseline, install must refuse
    (non-zero exit) instead of silently overwriting — unless --force is
    passed.
    """

    def test_agent_hand_edit_is_not_clobbered(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        assert dest.read_text() == "# code quality reviewer\n"

        # Simulate a hand-edit directly on the destination; source untouched.
        dest.write_text("# hand-edited content B\n")

        r2 = _run(script, fake_home)
        assert r2.returncode != 0, (
            "install must refuse when destination diverges from both source "
            "and baseline"
        )
        assert dest.read_text() == "# hand-edited content B\n", (
            "hand-edited destination must survive untouched on refusal, not "
            "be silently reverted to the source content"
        )

    def test_conflict_message_names_file_and_both_paths_and_remediation(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        dest.write_text("# hand-edited content B\n")
        src = fake_repo_with_agents / ".claude" / "agents" / "code-quality-reviewer.md"

        r2 = _run(script, fake_home)
        assert r2.returncode != 0

        assert "code-quality-reviewer.md" in r2.stderr
        assert str(src.resolve()) in r2.stderr
        assert str(dest.resolve()) in r2.stderr
        assert "--force" in r2.stderr

    def test_cw_copy_legitimately_newer_installs_without_friction(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        # cw's own source is updated; destination untouched by anyone else.
        src = fake_repo_with_agents / ".claude" / "agents" / "code-quality-reviewer.md"
        src.write_text("# code quality reviewer v2\n")

        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr
        assert "ERROR" not in r2.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        assert dest.read_text() == "# code quality reviewer v2\n"

    def test_preexisting_identical_destination_installs_cleanly(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        # Destination pre-populated byte-identical to source, with no prior
        # baseline on disk at all (simulates the #1774-mirror case).
        agents_dst = fake_home / ".claude" / "agents"
        agents_dst.mkdir(parents=True, exist_ok=True)
        (agents_dst / "code-quality-reviewer.md").write_text(
            "# code quality reviewer\n"
        )

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert "ERROR" not in result.stderr
        assert (
            agents_dst / "code-quality-reviewer.md"
        ).read_text() == "# code quality reviewer\n"

    def test_force_flag_overwrites_hand_edit(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        dest.write_text("# hand-edited content B\n")

        r2 = _run(script, fake_home, "--force")
        assert r2.returncode == 0, r2.stderr
        assert dest.read_text() == "# code quality reviewer\n"

    def test_conflict_does_not_write_manifest_or_prune(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        dest.write_text("# hand-edited content B\n")

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        manifest_before = manifest.read_text()

        r2 = _run(script, fake_home)
        assert r2.returncode != 0

        assert manifest.read_text() == manifest_before, (
            "manifest must not be rewritten on a run that aborts due to a conflict"
        )
        assert dest.exists(), (
            "the manifest-scoped prune step must not delete the hand-edited "
            "file as a false orphan"
        )
        assert dest.read_text() == "# hand-edited content B\n"

    def test_other_agents_still_install_when_one_conflicts(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        agents_src = fake_repo_with_agents / ".claude" / "agents"
        (agents_src / "test-generator.md").write_text("# test generator\n")

        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        dest.write_text("# hand-edited content B\n")

        # Update the *other* agent's source so its install is observable.
        (agents_src / "test-generator.md").write_text("# test generator v2\n")

        r2 = _run(script, fake_home)
        assert r2.returncode != 0, "run must still exit non-zero overall"

        other_dest = fake_home / ".claude" / "agents" / "test-generator.md"
        assert other_dest.read_text() == "# test generator v2\n", (
            "an uninvolved sibling agent must still install normally even "
            "though the run overall fails"
        )

    def test_agent_baseline_removed_when_agent_pruned(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        baseline = (
            fake_home / ".claude" / ".cw-agents-baseline" / "code-quality-reviewer.md"
        )
        assert baseline.exists(), "baseline shadow-copy must be written on install"

        agents_src = fake_repo_with_agents / ".claude" / "agents"
        (agents_src / "code-quality-reviewer.md").unlink()

        r2 = _run(script, fake_home)
        assert r2.returncode == 0, r2.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        assert not dest.exists()
        assert not baseline.exists(), (
            "a pruned agent's baseline entry must be removed too, so a "
            "future re-add under the same filename doesn't inherit stale "
            "baseline state"
        )

    def test_conflicting_agent_run_still_installs_skills(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        """Regression test for the abort-placement bug (#1784 round 3): the
        agent_conflicts deferred-abort block used to sit BEFORE the skills
        loop, so a conflicting run exited before a single skill installed.
        """
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        dest.write_text("# hand-edited content B\n")

        # Remove the skill symlink so its presence after run 2 can only be
        # explained by the skills loop having actually run during run 2 —
        # not by leftover state from run 1.
        skill_dst = fake_home / ".claude" / "skills" / "cw-fanout"
        skill_dst.unlink()

        r2 = _run(script, fake_home)
        assert r2.returncode != 0, "agent conflict must still abort the run"

        skill_src = fake_repo_with_agents / ".claude" / "skills" / "cw-fanout"
        assert skill_dst.is_symlink(), (
            "the skills loop must still run (and reinstall the skill) even "
            "though the agent conflict aborts the overall script — proves "
            "the abort now happens after the skills loop, not before it"
        )
        assert skill_dst.readlink() == skill_src.resolve()

    def test_prune_refuses_to_delete_hand_edited_orphaned_agent(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        baseline = (
            fake_home / ".claude" / ".cw-agents-baseline" / "code-quality-reviewer.md"
        )
        assert baseline.exists()

        # Hand-edit the destination directly — diverges from both source and
        # the recorded baseline.
        dest.write_text("# hand-edited content B\n")

        # Drop the agent from repo source entirely so this run's source scan
        # no longer sees it, firing the manifest-scoped prune's "old entry
        # absent from new set" condition.
        agents_src = fake_repo_with_agents / ".claude" / "agents"
        (agents_src / "code-quality-reviewer.md").unlink()

        r2 = _run(script, fake_home)
        assert r2.returncode != 0, (
            "prune must refuse to delete an agent whose destination "
            "diverges from its baseline"
        )

        assert dest.exists(), "hand-edited destination must not be deleted"
        assert dest.read_text() == "# hand-edited content B\n"
        assert baseline.exists(), "baseline entry must not be removed on refusal"

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        entries = manifest.read_text().splitlines()
        assert "agents/code-quality-reviewer.md" in entries, (
            "a refused prune entry must be carried forward into the new "
            "manifest so it is reconsidered next run"
        )

    def test_prune_force_deletes_hand_edited_orphaned_agent(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        r1 = _run(script, fake_home)
        assert r1.returncode == 0, r1.stderr

        dest = fake_home / ".claude" / "agents" / "code-quality-reviewer.md"
        baseline = (
            fake_home / ".claude" / ".cw-agents-baseline" / "code-quality-reviewer.md"
        )

        dest.write_text("# hand-edited content B\n")

        agents_src = fake_repo_with_agents / ".claude" / "agents"
        (agents_src / "code-quality-reviewer.md").unlink()

        r2 = _run(script, fake_home, "--force")
        assert r2.returncode == 0, r2.stderr

        assert not dest.exists(), (
            "--force must bypass the prune-time divergence check too"
        )
        assert not baseline.exists(), "baseline entry must be cleaned up too"

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        entries = manifest.read_text().splitlines()
        assert "agents/code-quality-reviewer.md" not in entries, (
            "a force-pruned entry must not be carried forward"
        )


class TestProjectScopedCommandsExcluded:
    """Project-scoped commands must never reach ~/.claude/commands.

    /prep-pr resolves /ship-it against the current project's
    .claude/commands/ship-it.md and treats its absence as a BLOCK. A global
    copy makes every unrelated repo appear to have one, then ships it with
    claude-workspace's base branch, test plan, and finalize scripts.
    """

    def test_ship_it_not_installed(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        installed = fake_home / ".claude" / "commands" / "ship-it.md"
        assert not installed.exists(), (
            "ship-it.md is project-scoped and must never be installed into "
            "~/.claude/commands — a global copy hijacks /ship-it in every "
            "other repo."
        )

    def test_ship_it_not_in_manifest(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        entries = manifest.read_text().splitlines()
        assert "commands/ship-it.md" not in entries

    def test_installable_commands_still_sync(
        self, script: Path, fake_home: Path
    ) -> None:
        """Excluding ship-it.md must not suppress its siblings."""
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        assert (fake_home / ".claude" / "commands" / "auto-dev.md").exists()
        assert (fake_home / ".claude" / "commands" / "review.md").exists()
        assert "commands synced : 2" in result.stdout
        assert "commands skipped: 1 (project-scoped)" in result.stdout

    def test_previously_installed_ship_it_is_pruned(
        self, script: Path, fake_home: Path
    ) -> None:
        """A ship-it.md installed by an older cw is cleaned up on next run.

        The manifest-scoped prune owns the entry, so dropping it from the
        install set is self-healing — no manual rm required.
        """
        commands_dst = fake_home / ".claude" / "commands"
        commands_dst.mkdir(parents=True, exist_ok=True)
        stale = commands_dst / "ship-it.md"
        stale.write_text("# stale global ship-it\n")

        manifest = fake_home / ".claude" / ".cw-skills-manifest"
        manifest.write_text("commands/ship-it.md\ncommands/auto-dev.md\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        assert not stale.exists(), (
            "A previously-installed global ship-it.md should be pruned once it "
            "is excluded from the install set"
        )
        # Pin the removal to the manifest-scoped prune specifically, not to any
        # code path that happens to delete the file (e.g. a wipe-and-repopulate
        # refactor would silently lose the foreign-file safety invariant).
        assert "orphans pruned  : 1" in result.stdout
        assert "commands/ship-it.md" not in manifest.read_text().splitlines()
        assert _backed_up(fake_home, "commands/ship-it.md") == [
            b"# stale global ship-it\n"
        ]

    def test_pruned_symlink_is_not_backed_up(
        self, script: Path, fake_home: Path, tmp_path: Path
    ) -> None:
        target = tmp_path / "old-ship-it.md"
        target.write_text("# old\n")
        commands_dst = fake_home / ".claude" / "commands"
        commands_dst.mkdir(parents=True, exist_ok=True)
        (commands_dst / "ship-it.md").symlink_to(target)
        (fake_home / ".claude" / ".cw-skills-manifest").write_text(
            "commands/ship-it.md\n"
        )

        result = _run(script, fake_home)

        assert result.returncode == 0, result.stderr
        assert not (commands_dst / "ship-it.md").is_symlink()
        assert target.exists()
        assert not (fake_home / ".claude" / ".cw-skills-backups").exists()


class TestReleaseReceipt:
    """Links supersede a `cw skills install` receipt once a run completes."""

    def test_successful_run_removes_receipt(
        self, script: Path, fake_home: Path
    ) -> None:
        receipt = fake_home / ".claude" / ".cw-skills-receipt.json"
        receipt.write_text("{}\n")

        result = _run(script, fake_home)

        assert result.returncode == 0, result.stderr
        assert not receipt.exists()

    def test_agent_conflict_abort_leaves_receipt(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        receipt = fake_home / ".claude" / ".cw-skills-receipt.json"
        receipt.write_text("{}\n")
        agents_dst = fake_home / ".claude" / "agents"
        agents_dst.mkdir(parents=True)
        (agents_dst / "code-quality-reviewer.md").write_text("# hand edit\n")

        result = _run(script, fake_home)

        assert result.returncode == 1
        assert receipt.exists()


class TestProjectScopeFromFrontmatter:
    """Project scope is read from each file's frontmatter, not a name list.

    A hardcoded name list would pass TestProjectScopedCommandsExcluded but fail
    here: marking review.md scoped must exclude it, and an unmarked ship-it.md
    must install.
    """

    def test_marked_command_excluded_and_unmarked_ship_it_installed(
        self, script: Path, fake_repo: Path, fake_home: Path
    ) -> None:
        commands = fake_repo / ".claude" / "commands"
        (commands / "review.md").write_text(f"{_SCOPED}# review\n")
        (commands / "ship-it.md").write_text("# ship-it, unmarked\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        commands_dst = fake_home / ".claude" / "commands"
        assert not (commands_dst / "review.md").exists()
        assert (commands_dst / "ship-it.md").exists()
        assert "commands skipped: 1 (project-scoped)" in result.stdout

    def test_marked_agent_excluded_and_unmarked_spike_installed(
        self, script: Path, fake_repo_with_agents: Path, fake_home: Path
    ) -> None:
        agents = fake_repo_with_agents / ".claude" / "agents"
        (agents / "code-quality-reviewer.md").write_text(f"{_SCOPED}# cqr\n")
        (agents / "spike-isolated.md").write_text("# spike, unmarked\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        agents_dst = fake_home / ".claude" / "agents"
        assert not (agents_dst / "code-quality-reviewer.md").exists()
        assert (agents_dst / "spike-isolated.md").exists()
        assert "agents skipped  : 1 (experiment-scoped)" in result.stdout

    def test_key_outside_frontmatter_does_not_scope(
        self, script: Path, fake_repo: Path, fake_home: Path
    ) -> None:
        commands = fake_repo / ".claude" / "commands"
        (commands / "review.md").write_text(
            "---\ndescription: x\n---\nproject-scope: true\n"
        )

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert (fake_home / ".claude" / "commands" / "review.md").exists()


class TestScriptsInstalled:
    """`.claude/scripts/` is installed file-by-file into ~/.claude/scripts.

    The motivating incident (#2090): /prep-pr's backing script lives in this
    repo, but nothing installed it, so the `~/.claude/scripts/` copy came from
    a separate checkout and silently went stale. Files (never directories) are
    linked so a scripts/ or utils/ that also holds foreign files keeps them.
    """

    def test_scripts_symlinked_per_file_including_nested_utils(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        dst = fake_home / ".claude" / "scripts"
        src = fake_repo_with_scripts / ".claude" / "scripts"

        for rel in ("prep_pr_state.py", "review_monitor.py", "utils/runtime_paths.py"):
            installed = dst / rel
            assert installed.is_symlink(), rel
            assert installed.readlink() == (src / rel).resolve()
        # utils/ itself is a real directory, not a link to the source dir.
        assert (dst / "utils").is_dir()
        assert not (dst / "utils").is_symlink()
        assert "scripts synced  : 5" in result.stdout

    def test_repo_scoped_script_and_pycache_never_installed(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        dst = fake_home / ".claude" / "scripts"
        assert not (dst / "check_imports.py").exists()
        assert not (dst / "__pycache__").exists()
        assert "scripts skipped : 1 (repo-scoped)" in result.stdout
        entries = (fake_home / ".claude" / ".cw-skills-manifest").read_text()
        assert "scripts/check_imports.py" not in entries
        assert "scripts/prep_pr_state.py" in entries.splitlines()
        assert "scripts/utils/runtime_paths.py" in entries.splitlines()

    def test_stale_regular_file_replaced_named_and_backed_up(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """A pre-existing copy (global-claude's stale duplicate) becomes the
        symlink and the summary names it so it can be untracked over there.
        Its differing bytes survive beside the link — ln -sf would otherwise
        have unlinked them with no reversal path but git history.
        """
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        stale = dst / "prep_pr_state.py"
        stale.write_text("# stale: no gate-timeout\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert stale.is_symlink()
        assert "gate-timeout" in stale.read_text()
        backup = dst / "prep_pr_state.py.pre-symlink.bak"
        assert not backup.is_symlink()
        assert backup.read_text() == "# stale: no gate-timeout\n"
        assert "scripts replaced (regular file -> symlink):" in result.stdout
        assert "    - scripts/prep_pr_state.py" in result.stdout
        assert "git rm --cached" in result.stdout
        assert (
            "replaced copies that differed from cw's source were kept beside the link:"
            in result.stdout
        )
        assert f"    - {backup}" in result.stdout
        # Only the replaced file is named — fresh installs are not.
        assert "    - scripts/review_monitor.py" not in result.stdout
        # The backup is not cw's to prune: it never enters the manifest.
        entries = (fake_home / ".claude" / ".cw-skills-manifest").read_text()
        assert "pre-symlink.bak" not in entries

    def test_second_divergent_replacement_keeps_earlier_backup(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """Until the global-claude hand-over is done, a checkout there can
        restore the tracked file over cw's link; a later run must not clobber
        the first generation's backup with the second's.
        """
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        target = dst / "prep_pr_state.py"
        target.write_text("# generation one\n")
        first = _run(script, fake_home)
        assert first.returncode == 0, first.stderr

        # Simulate `git checkout` in global-claude restoring the tracked copy.
        target.unlink()
        target.write_text("# generation two\n")
        second = _run(script, fake_home)
        assert second.returncode == 0, second.stderr

        assert target.is_symlink()
        gen1 = dst / "prep_pr_state.py.pre-symlink.bak"
        gen2 = dst / "prep_pr_state.py.pre-symlink.1.bak"
        assert gen1.read_text() == "# generation one\n"
        assert gen2.read_text() == "# generation two\n"
        assert f"    - {gen2}" in second.stdout
        assert f"    - {gen1}" not in second.stdout

    def test_identical_regular_file_replaced_without_backup(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """A byte-identical copy has nothing worth keeping: replaced, named,
        no .bak dropped into the destination tree.
        """
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        same = dst / "prep_pr_state.py"
        same.write_text("# fresh: gate-timeout\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert same.is_symlink()
        assert "    - scripts/prep_pr_state.py" in result.stdout
        assert not (dst / "prep_pr_state.py.pre-symlink.bak").exists()
        assert "kept beside the link" not in result.stdout
        assert "WARNING:" not in result.stderr

    def test_no_replacement_notice_on_clean_or_repeat_run(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        first = _run(script, fake_home)
        assert first.returncode == 0, first.stderr
        assert "scripts replaced" not in first.stdout
        second = _run(script, fake_home)
        assert second.returncode == 0, second.stderr
        assert "scripts replaced" not in second.stdout
        assert "scripts synced  : 5" in second.stdout
        assert "orphans pruned  : 0" in second.stdout

    def test_foreign_scripts_survive_install_and_prune(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """Scripts cw never installed — in scripts/ or inside utils/ — are
        untouched on install, and untouched when cw's own entries are pruned.
        """
        dst = fake_home / ".claude" / "scripts"
        (dst / "utils").mkdir(parents=True)
        foreign = dst / "generate_handoff.py"
        foreign.write_text("# global-claude only\n")
        foreign_util = dst / "utils" / "other.py"
        foreign_util.write_text("# global-claude only\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert foreign.read_text() == "# global-claude only\n"
        assert foreign_util.read_text() == "# global-claude only\n"

        # Drop every cw script from source: cw's links are pruned, foreign stay.
        shutil.rmtree(fake_repo_with_scripts / ".claude" / "scripts")
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert not (dst / "prep_pr_state.py").exists()
        assert not (dst / "utils" / "runtime_paths.py").exists()
        assert foreign.exists()
        assert foreign_util.exists()
        assert "orphans pruned  : 5" in result.stdout

    def test_no_scripts_dir_is_a_noop(self, script: Path, fake_home: Path) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert "scripts synced  : 0" in result.stdout
        assert not (fake_home / ".claude" / "scripts").exists()

    def test_installer_reads_scripts_exclusion_file_not_hardcoded(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """Swapping the fixture's excluded-scripts.txt changes what is skipped."""
        (script.parent / "excluded-scripts.txt").write_text("review_monitor.py\n")
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        dst = fake_home / ".claude" / "scripts"
        assert (dst / "check_imports.py").is_symlink()
        assert not (dst / "review_monitor.py").exists()

    def test_nested_exclusion_entry_matches_full_relative_path(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """Exclusion entries are paths relative to .claude/scripts/, so a
        `utils/<name>` entry skips exactly that nested file — not its
        basename anywhere, and not the rest of utils/.
        """
        (script.parent / "excluded-scripts.txt").write_text(
            "check_imports.py\nutils/local_only.py\n"
        )
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        dst = fake_home / ".claude" / "scripts"
        assert not (dst / "utils" / "local_only.py").exists()
        assert (dst / "utils" / "runtime_paths.py").is_symlink()
        assert "scripts skipped : 2 (repo-scoped)" in result.stdout
        entries = (fake_home / ".claude" / ".cw-skills-manifest").read_text()
        assert "scripts/utils/local_only.py" not in entries.splitlines()

    def test_basename_only_exclusion_does_not_match_nested_file(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """The complement: a bare `local_only.py` entry names a top-level file
        that does not exist, so the nested utils/local_only.py still installs.
        """
        (script.parent / "excluded-scripts.txt").write_text("local_only.py\n")
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        dst = fake_home / ".claude" / "scripts"
        assert (dst / "utils" / "local_only.py").is_symlink()
        assert "scripts skipped : 0 (repo-scoped)" in result.stdout

    def test_warns_loudly_when_local_changes_are_replaced(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """The operator sees the WARNING immediately on stderr, not just
        buried in the end-of-run stdout summary.
        """
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        stale = dst / "prep_pr_state.py"
        stale.write_text("# stale: no gate-timeout\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        backup = dst / "prep_pr_state.py.pre-symlink.bak"
        assert "WARNING:" in result.stderr
        assert "prep_pr_state.py" in result.stderr
        assert str(backup) in result.stderr
        assert "CW_CANONICAL_REPO_PATHS" not in result.stderr

    def test_review_monitor_py_warning_names_canonical_repo_paths_env_var(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        stale = dst / "review_monitor.py"
        stale.write_text("# stale: no canonical repo paths\n")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        backup = dst / "review_monitor.py.pre-symlink.bak"
        assert "WARNING:" in result.stderr
        assert "review_monitor.py" in result.stderr
        assert str(backup) in result.stderr
        assert "CW_CANONICAL_REPO_PATHS" in result.stderr
        assert ".claude/scripts/utils/runtime_paths.py" not in result.stderr

    def test_no_warning_on_fresh_install(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr
        assert "WARNING:" not in result.stderr

    def test_second_divergent_replacement_warns_naming_second_backup(
        self, script: Path, fake_repo_with_scripts: Path, fake_home: Path
    ) -> None:
        """The loud warning fires again on a second divergent replacement,
        naming the second-generation backup — not the first's.
        """
        dst = fake_home / ".claude" / "scripts"
        dst.mkdir()
        target = dst / "prep_pr_state.py"
        target.write_text("# generation one\n")
        first = _run(script, fake_home)
        assert first.returncode == 0, first.stderr

        target.unlink()
        target.write_text("# generation two\n")
        second = _run(script, fake_home)
        assert second.returncode == 0, second.stderr

        gen1 = dst / "prep_pr_state.py.pre-symlink.bak"
        gen2 = dst / "prep_pr_state.py.pre-symlink.1.bak"
        assert "WARNING:" in second.stderr
        assert str(gen2) in second.stderr
        assert str(gen1) not in second.stderr


# ---------------------------------------------------------------------------
# #2226 — the installer must never write a user-level Stop hook
# ---------------------------------------------------------------------------


class TestInstallSkillsNeverWritesHooks:
    """Regression guard: no install path may add ``cw signal-stop`` to ~/.claude.

    cw injects the Stop hook per-worktree (``<worktree>/.claude/
    settings.local.json``); a user-level copy costs an interpreter start on
    every turn of every Claude session, cw-managed or not. The installer is
    already clean — these tests pin it that way.
    """

    def test_run_creates_no_user_level_settings_files(
        self, script: Path, fake_home: Path
    ) -> None:
        """A normal install leaves ~/.claude/settings{,.local}.json absent."""
        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        assert not (fake_home / ".claude" / "settings.json").exists()
        assert not (fake_home / ".claude" / "settings.local.json").exists()

    def test_script_text_never_mentions_hooks_or_settings(self, script: Path) -> None:
        """Static guard: the script names no settings file and no Stop hook."""
        text = script.read_text(encoding="utf-8")

        assert "signal-stop" not in text
        assert "settings.json" not in text
        assert "settings.local.json" not in text

    def test_preexisting_settings_json_is_byte_identical_after_run(
        self, script: Path, fake_home: Path
    ) -> None:
        """An operator's own settings.json survives the install untouched."""
        settings = fake_home / ".claude" / "settings.json"
        original = json.dumps({"permissions": {"allow": ["Bash(cw:*)"]}}, indent=2)
        settings.write_text(original, encoding="utf-8")

        result = _run(script, fake_home)
        assert result.returncode == 0, result.stderr

        assert settings.read_text(encoding="utf-8") == original
        assert "hooks" not in json.loads(settings.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# #3662: relinks are renames, never unlink-then-create
# ---------------------------------------------------------------------------

_REAL_TOOL = {name: shutil.which(name) for name in ("rm", "ln", "mv")}


def _logging_bin(
    tmp_path: Path, *, mv_rejects_flags: bool = False
) -> tuple[Path, Path]:
    """PATH shims for rm/ln/mv that log argv, then exec the real tool.

    With *mv_rejects_flags*, mv exits 64 on -T and -h, which is the fallback
    host (neither no-follow rename flag works).
    """
    bin_dir = tmp_path / "shimbin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "shim.log"
    log.touch()
    for name in ("rm", "ln", "mv"):
        reject = ""
        if name == "mv" and mv_rejects_flags:
            reject = 'for a in "$@"; do case "$a" in -T|-h) exit 64;; esac; done\n'
        body = (
            "#!/bin/sh\n"
            f'printf "{name} %s\\n" "$*" >> "{log}"\n'
            f"{reject}"
            f'exec "{_REAL_TOOL[name]}" "$@"\n'
        )
        shim = bin_dir / name
        shim.write_text(body, encoding="utf-8")
        shim.chmod(0o755)
    return bin_dir, log


def _run_shimmed(
    script: Path, fake_home: Path, bin_dir: Path
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    }
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, check=False
    )


def _calls_on(log: Path, dst: Path, verbs: tuple[str, ...]) -> list[str]:
    return [
        line
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.split(" ", 1)[0] in verbs and str(dst) in line.split()
    ]


class TestAtomicRelink:
    def test_wrong_target_command_link_is_renamed_over_not_unlinked(
        self, tmp_path: Path, fake_repo: Path, fake_home: Path, script: Path
    ) -> None:
        assert _run(script, fake_home).returncode == 0
        dst = fake_home / ".claude" / "commands" / "auto-dev.md"
        decoy = tmp_path / "decoy.md"
        decoy.write_text("decoy\n", encoding="utf-8")
        dst.unlink()
        Path(dst).symlink_to(decoy)
        bin_dir, log = _logging_bin(tmp_path)

        result = _run_shimmed(script, fake_home, bin_dir)

        assert result.returncode == 0, result.stderr
        assert str(Path(dst).readlink()) == str(
            fake_repo / ".claude" / "commands" / "auto-dev.md"
        )
        assert _calls_on(log, dst, ("rm", "ln")) == []
        assert any(line.endswith(f" {dst}") for line in _calls_on(log, dst, ("mv",)))

    def test_skill_repoint_renames_and_leaves_decoy_clean(
        self, tmp_path: Path, fake_repo: Path, fake_home: Path, script: Path
    ) -> None:
        assert _run(script, fake_home).returncode == 0
        skill_dst = fake_home / ".claude" / "skills" / "cw-fanout"
        decoy_dir = tmp_path / "decoy-skill"
        decoy_dir.mkdir()
        (decoy_dir / "SKILL.md").write_text("decoy\n", encoding="utf-8")
        skill_dst.unlink()
        Path(skill_dst).symlink_to(decoy_dir)
        bin_dir, _log = _logging_bin(tmp_path)

        result = _run_shimmed(script, fake_home, bin_dir)

        assert result.returncode == 0, result.stderr
        assert str(Path(skill_dst).readlink()) == str(
            fake_repo / ".claude" / "skills" / "cw-fanout"
        )
        # A mv that followed the symlink would have planted the new link
        # inside the decoy directory.
        assert sorted(p.name for p in decoy_dir.iterdir()) == ["SKILL.md"]

    def test_already_correct_links_are_not_touched(
        self, tmp_path: Path, fake_repo: Path, fake_home: Path, script: Path
    ) -> None:
        assert _run(script, fake_home).returncode == 0
        cmd = fake_home / ".claude" / "commands" / "review.md"
        past = 1_000_000_000
        os.utime(cmd, (past, past), follow_symlinks=False)
        bin_dir, log = _logging_bin(tmp_path)

        result = _run_shimmed(script, fake_home, bin_dir)

        assert result.returncode == 0, result.stderr
        assert os.lstat(cmd).st_mtime == past
        assert _calls_on(log, cmd, ("ln", "mv", "rm")) == []

    def test_no_temp_names_left_behind(
        self, fake_repo: Path, fake_home: Path, script: Path
    ) -> None:
        assert _run(script, fake_home).returncode == 0
        assert _run(script, fake_home).returncode == 0
        leftovers = [
            p
            for base in (
                fake_home / ".claude" / "commands",
                fake_home / ".claude" / "skills",
            )
            for p in base.glob(".*cw-tmp*")
        ]
        assert leftovers == []

    def test_mv_without_no_follow_flags_falls_back_to_rm_and_ln(
        self, tmp_path: Path, fake_repo: Path, fake_home: Path, script: Path
    ) -> None:
        assert _run(script, fake_home).returncode == 0
        skill_dst = fake_home / ".claude" / "skills" / "cw-fanout"
        decoy_dir = tmp_path / "decoy-skill"
        decoy_dir.mkdir()
        (decoy_dir / "SKILL.md").write_text("decoy\n", encoding="utf-8")
        skill_dst.unlink()
        Path(skill_dst).symlink_to(decoy_dir)
        bin_dir, _log = _logging_bin(tmp_path, mv_rejects_flags=True)

        result = _run_shimmed(script, fake_home, bin_dir)

        assert result.returncode == 0, result.stderr
        assert str(Path(skill_dst).readlink()) == str(
            fake_repo / ".claude" / "skills" / "cw-fanout"
        )
        assert sorted(p.name for p in decoy_dir.iterdir()) == ["SKILL.md"]
