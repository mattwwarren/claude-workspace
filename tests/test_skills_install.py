"""Tests for cw.skills_install: materializing the packaged bundle."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from pathlib import Path

import pytest

from cw import skills_install
from cw.exceptions import CwError
from cw.skills_bundle import SkillsBundle, load_bundle
from cw.skills_install import (
    REASON_DIR,
    REASON_EDITED,
    REASON_FOREIGN,
    REASON_FOREIGN_LINK,
    REASON_ORPHAN_EDITED,
    REASON_PARENT_LINK,
    ActionKind,
    InstallReport,
    install_skills,
    preview_refusals,
    read_receipt,
)
from tests._skills_bundle_helpers import (
    make_checkout_install,
    make_data_dir,
    snapshot_tree,
)

pytestmark = pytest.mark.platform_sensitive

_VERSION = "9.9.9"
_COMMANDS = {"auto-dev.md": "# auto-dev\n", "review.md": "# review\n"}
_AGENTS = {"code-reviewer.md": "# reviewer\n"}
_SKILLS = {
    "cw-fanout": {"SKILL.md": "# fanout\n", "scripts/run.sh": "#!/bin/sh\necho\n"}
}
_SCRIPTS = {
    "prep_pr_state.py": "#!/usr/bin/env python3\n# state\n",
    "utils/runtime_paths.py": "# paths\n",
}


def _bundle(
    root: Path,
    *,
    commands: dict[str, str] | None = None,
    agents: dict[str, str] | None = None,
    skills: dict[str, dict[str, str]] | None = None,
    scripts: dict[str, str] | None = None,
) -> SkillsBundle:
    data = make_data_dir(
        root,
        commands=_COMMANDS if commands is None else commands,
        agents=_AGENTS if agents is None else agents,
        skills=_SKILLS if skills is None else skills,
        scripts=_SCRIPTS if scripts is None else scripts,
    )
    bundle = load_bundle(data)
    assert bundle is not None
    return bundle


@pytest.fixture
def home(tmp_path: Path) -> Path:
    claude = tmp_path / "home" / ".claude"
    claude.mkdir(parents=True)
    return claude


@pytest.fixture
def bundle(tmp_path: Path) -> SkillsBundle:
    return _bundle(tmp_path / "data")


def _install(home: Path, bundle: SkillsBundle, *, force: bool = False) -> InstallReport:
    return install_skills(home, bundle, cw_version=_VERSION, force=force)


def _paths(report: InstallReport, kind: ActionKind) -> list[str]:
    return [a.path for a in report.actions if a.kind is kind]


def _manifest(home: Path) -> list[str]:
    return (home / ".cw-skills-manifest").read_text(encoding="utf-8").splitlines()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestFreshInstall:
    def test_writes_every_file_and_state(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        report = _install(home, bundle)

        assert sorted(_paths(report, ActionKind.WROTE)) == sorted(
            a.relpath for a in bundle.assets
        )
        assert report.count(ActionKind.WROTE) == len(bundle.assets)
        assert (home / "skills/cw-fanout/scripts/run.sh").read_text() == (
            "#!/bin/sh\necho\n"
        )
        assert sorted(_manifest(home)) == sorted(
            [
                "agents/code-reviewer.md",
                "commands/auto-dev.md",
                "commands/review.md",
                "scripts/prep_pr_state.py",
                "scripts/utils/runtime_paths.py",
                "skills/cw-fanout",
            ]
        )
        receipt = read_receipt(home)
        assert receipt is not None
        assert receipt.cw_version == _VERSION
        assert receipt.files["commands/auto-dev.md"] == _sha(b"# auto-dev\n")
        assert "skills/cw-fanout/SKILL.md" in receipt.files
        baseline = home / ".cw-agents-baseline" / "code-reviewer.md"
        assert baseline.read_text() == "# reviewer\n"
        assert not (home / "settings.json").exists()
        assert not (home / "settings.local.json").exists()

    def test_shebang_files_are_executable_others_not(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        _install(home, bundle)

        assert (home / "scripts/prep_pr_state.py").stat().st_mode & 0o777 == 0o755
        assert (home / "skills/cw-fanout/scripts/run.sh").stat().st_mode & 0o777 == (
            0o755
        )
        assert (home / "commands/auto-dev.md").stat().st_mode & 0o777 == 0o644

    def test_second_run_is_all_unchanged(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        _install(home, bundle)
        target = home / "commands/auto-dev.md"
        os.utime(target, (1_000_000, 1_000_000))
        (home / "scripts/prep_pr_state.py").chmod(0o600)

        report = _install(home, bundle)

        assert report.count(ActionKind.UNCHANGED) == len(bundle.assets)
        assert report.count(ActionKind.WROTE) == 0
        assert target.stat().st_mtime == 1_000_000
        assert (home / "scripts/prep_pr_state.py").stat().st_mode & 0o777 == 0o755

    def test_upgrade_overwrites_without_force(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        newer = _bundle(
            tmp_path / "data2", commands={**_COMMANDS, "auto-dev.md": "# v2\n"}
        )

        report = _install(home, newer)

        assert _paths(report, ActionKind.WROTE) == ["commands/auto-dev.md"]
        assert (home / "commands/auto-dev.md").read_text() == "# v2\n"

    def test_agent_matching_baseline_upgrades_without_receipt(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / ".cw-skills-receipt.json").unlink()
        newer = _bundle(tmp_path / "data2", agents={"code-reviewer.md": "# v2\n"})

        report = _install(home, newer)

        assert "agents/code-reviewer.md" in _paths(report, ActionKind.WROTE)
        assert (home / ".cw-agents-baseline/code-reviewer.md").read_text() == "# v2\n"


class TestRefusals:
    def test_edited_file_refused_then_forced(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        edited = home / "commands/auto-dev.md"
        edited.write_text("# mine\n")
        newer = _bundle(
            tmp_path / "data2",
            commands={"auto-dev.md": "# v2\n", "review.md": "# review v2\n"},
        )

        report = _install(home, newer)

        refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
        assert [(a.path, a.reason) for a in refused] == [
            ("commands/auto-dev.md", REASON_EDITED)
        ]
        assert edited.read_text() == "# mine\n"
        assert (home / "commands/review.md").read_text() == "# review v2\n"
        assert "commands/auto-dev.md" in _manifest(home)

        forced = _install(home, newer, force=True)

        backups = [a for a in forced.actions if a.kind is ActionKind.BACKED_UP]
        assert [a.path for a in backups] == ["commands/auto-dev.md"]
        backup = backups[0].backup
        assert backup is not None
        assert backup.startswith(".cw-skills-backups/")
        assert (home / backup).read_bytes() == b"# mine\n"
        assert edited.read_text() == "# v2\n"
        assert forced.count(ActionKind.WROTE) == 1

    def test_foreign_file_refused(self, home: Path, bundle: SkillsBundle) -> None:
        (home / "commands").mkdir()
        (home / "commands/review.md").write_text("# someone else's\n")

        report = _install(home, bundle)

        refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
        assert [(a.path, a.reason) for a in refused] == [
            ("commands/review.md", REASON_FOREIGN)
        ]
        assert "commands/review.md" not in _manifest(home)
        assert (home / "commands/auto-dev.md").exists()

    def test_directory_in_the_way_refused_then_moved(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        (home / "commands/review.md").mkdir(parents=True)
        (home / "commands/review.md/keep.txt").write_text("keep\n")

        report = _install(home, bundle)
        assert [a.reason for a in report.actions if a.kind is ActionKind.REFUSED] == [
            "a directory is in the way"
        ]

        forced = _install(home, bundle, force=True)
        backup = next(a.backup for a in forced.actions if a.backup)
        assert backup is not None
        assert (home / backup / "keep.txt").read_text() == "keep\n"
        assert (home / "commands/review.md").read_text() == "# review\n"

    def test_foreign_skill_directory_refused_whole(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        skill = home / "skills/cw-fanout"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# theirs\n")
        (skill / "extra.md").write_text("# extra\n")

        report = _install(home, bundle)

        refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
        assert [(a.path, a.reason) for a in refused] == [
            ("skills/cw-fanout", REASON_FOREIGN)
        ]
        assert (skill / "SKILL.md").read_text() == "# theirs\n"
        assert "skills/cw-fanout" not in _manifest(home)

    def test_identical_skill_directory_is_adopted(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        skill = home / "skills/cw-fanout"
        (skill / "scripts").mkdir(parents=True)
        (skill / "SKILL.md").write_text("# fanout\n")
        (skill / "scripts/run.sh").write_text("#!/bin/sh\necho\n")

        report = _install(home, bundle)

        assert report.count(ActionKind.REFUSED) == 0
        assert "skills/cw-fanout" in _manifest(home)
        assert not [p for p in _paths(report, ActionKind.WROTE) if "cw-fanout" in p]

    def test_skill_entry_that_is_a_file_refused_then_replaced(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        (home / "skills").mkdir()
        (home / "skills/cw-fanout").write_text("not a dir\n")

        report = _install(home, bundle)
        assert _paths(report, ActionKind.REFUSED) == ["skills/cw-fanout"]

        forced = _install(home, bundle, force=True)
        assert _paths(forced, ActionKind.BACKED_UP) == ["skills/cw-fanout"]
        assert (home / "skills/cw-fanout/SKILL.md").read_text() == "# fanout\n"

    def test_unowned_symlink_refused_then_forced(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        elsewhere = tmp_path / "elsewhere.md"
        elsewhere.write_text("# elsewhere\n")
        (home / "commands").mkdir()
        (home / "commands/review.md").symlink_to(elsewhere)
        foreign_dir = tmp_path / "foreign-skill"
        foreign_dir.mkdir()
        (home / "skills").mkdir()
        (home / "skills/cw-fanout").symlink_to(foreign_dir)

        report = _install(home, bundle)
        refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
        assert sorted((a.path, a.reason) for a in refused) == [
            ("commands/review.md", REASON_FOREIGN_LINK),
            ("skills/cw-fanout", REASON_FOREIGN_LINK),
        ]

        forced = _install(home, bundle, force=True)
        assert sorted(_paths(forced, ActionKind.BACKED_UP)) == [
            "commands/review.md",
            "skills/cw-fanout",
        ]
        assert not (home / "commands/review.md").is_symlink()
        assert not (home / "skills/cw-fanout").is_symlink()
        assert elsewhere.read_text() == "# elsewhere\n"
        assert list(foreign_dir.iterdir()) == []

    def test_report_counts_a_refused_skill_entry_once(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        skill = home / "skills/cw-fanout"
        (skill / "a").mkdir(parents=True)
        for name in ("SKILL.md", "a/one.md", "a/two.md"):
            (skill / name).write_text("# theirs\n")
        checkout = tmp_path / "checkout"
        (checkout / ".claude/commands").mkdir(parents=True)
        (checkout / ".claude/commands/auto-dev.md").write_text("# old\n")
        make_checkout_install(home, checkout, ("commands/auto-dev.md",))
        (home / "scripts/__pycache__").mkdir(parents=True)

        report = _install(home, bundle)

        assert report.count(ActionKind.REFUSED) == 1
        assert report.count(ActionKind.REPLACED_LINK) == 1
        assert report.count(ActionKind.PRUNED) == 0
        assert report.count(ActionKind.WROTE) == len(bundle.assets) - 2

    def test_symlinked_subdirectory_refused_even_with_force(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        utils = tmp_path / "global-utils"
        utils.mkdir()
        (home / "scripts").mkdir()
        (home / "scripts/utils").symlink_to(utils)

        for force in (False, True):
            report = _install(home, bundle, force=force)
            refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
            assert [(a.path, a.reason) for a in refused] == [
                ("scripts/utils/runtime_paths.py", REASON_PARENT_LINK)
            ]
        assert list(utils.iterdir()) == []

    def test_symlinked_top_level_root_is_followed(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        global_commands = tmp_path / "global-claude/commands"
        global_commands.mkdir(parents=True)
        (home / "commands").symlink_to(global_commands)

        report = _install(home, bundle)

        assert report.count(ActionKind.REFUSED) == 0
        assert (global_commands / "auto-dev.md").read_text() == "# auto-dev\n"


def _tree_state(home: Path) -> dict[str, tuple[int, int]]:
    """Mode and mtime of every path, links and empty directories included."""
    return {
        str(p.relative_to(home)): (p.lstat().st_mode, p.lstat().st_mtime_ns)
        for p in home.rglob("*")
    }


def _assert_preview_matches_install(
    home: Path, bundle: SkillsBundle, expected: list[tuple[str, str]]
) -> None:
    """The preview writes nothing and names exactly what a plain install refuses."""
    before = (snapshot_tree(home), _tree_state(home))

    preview = preview_refusals(home, bundle)

    assert (snapshot_tree(home), _tree_state(home)) == before
    assert all(a.kind is ActionKind.REFUSED for a in preview)
    previewed = sorted((a.path, a.reason or "") for a in preview)
    refused = sorted(
        (a.path, a.reason or "")
        for a in _install(home, bundle).actions
        if a.kind is ActionKind.REFUSED
    )
    assert previewed == refused
    assert previewed == sorted(expected)


class TestPreviewRefusals:
    """Parity of ``preview_refusals`` with a real unforced install (#4564)."""

    def test_empty_home(self, home: Path, bundle: SkillsBundle) -> None:
        assert preview_refusals(home, bundle) == ()
        assert list(home.iterdir()) == []

        _assert_preview_matches_install(home, bundle, [])

    def test_clean_reinstall_with_wrong_mode(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        _install(home, bundle)
        (home / "scripts/prep_pr_state.py").chmod(0o600)

        _assert_preview_matches_install(home, bundle, [])

    def test_unmodified_older_copy(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        newer = _bundle(
            tmp_path / "data2",
            commands={**_COMMANDS, "auto-dev.md": "# v2\n"},
            skills={"cw-fanout": {"SKILL.md": "# v2\n", "scripts/run.sh": "v2\n"}},
        )

        _assert_preview_matches_install(home, newer, [])

    def test_manifestless_differing_command(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        (home / "commands").mkdir()
        (home / "commands/auto-dev.md").write_text("# v1.0.0\n")
        (home / "commands/review.md").write_text(_COMMANDS["review.md"])

        _assert_preview_matches_install(
            home, bundle, [("commands/auto-dev.md", REASON_FOREIGN)]
        )

    def test_edited_command(self, home: Path, bundle: SkillsBundle) -> None:
        _install(home, bundle)
        (home / "commands/auto-dev.md").write_text("# mine\n")

        _assert_preview_matches_install(
            home, bundle, [("commands/auto-dev.md", REASON_EDITED)]
        )

    def test_edited_file_in_owned_skill(self, home: Path, bundle: SkillsBundle) -> None:
        _install(home, bundle)
        (home / "skills/cw-fanout/SKILL.md").write_text("# mine\n")

        _assert_preview_matches_install(
            home, bundle, [("skills/cw-fanout/SKILL.md", REASON_EDITED)]
        )

    def test_directory_at_command_path(self, home: Path, bundle: SkillsBundle) -> None:
        (home / "commands/review.md").mkdir(parents=True)

        _assert_preview_matches_install(
            home, bundle, [("commands/review.md", REASON_DIR)]
        )

    def test_unowned_links(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        (home / "commands").mkdir()
        (home / "commands/review.md").symlink_to(tmp_path / "gone.md")
        (home / "skills").mkdir()
        (home / "skills/cw-fanout").symlink_to(tmp_path / "gone-skill")

        _assert_preview_matches_install(
            home,
            bundle,
            [
                ("commands/review.md", REASON_FOREIGN_LINK),
                ("skills/cw-fanout", REASON_FOREIGN_LINK),
            ],
        )

    def test_owned_checkout_links(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        make_checkout_install(
            home,
            tmp_path / "checkout",
            ("commands/auto-dev.md", "commands/gone.md", "skills/cw-fanout"),
        )

        _assert_preview_matches_install(home, bundle, [])

    def test_owned_orphan_link_with_live_target(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        (checkout / ".claude/commands").mkdir(parents=True)
        (checkout / ".claude/commands/gone.md").write_text("# gone\n")
        make_checkout_install(home, checkout, ("commands/gone.md",))

        _assert_preview_matches_install(home, bundle, [])

    def test_unowned_differing_skill_dir(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        skill = home / "skills/cw-fanout"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# theirs\n")

        _assert_preview_matches_install(
            home, bundle, [("skills/cw-fanout", REASON_FOREIGN)]
        )

    def test_unowned_identical_skill_dir(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        for name, text in _SKILLS["cw-fanout"].items():
            path = home / "skills/cw-fanout" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

        _assert_preview_matches_install(home, bundle, [])

    def test_linked_subdirectory(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        utils = tmp_path / "global-utils"
        utils.mkdir()
        (home / "scripts").mkdir()
        (home / "scripts/utils").symlink_to(utils)

        _assert_preview_matches_install(
            home, bundle, [("scripts/utils/runtime_paths.py", REASON_PARENT_LINK)]
        )

    def test_edited_orphans(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "commands/review.md").write_text("# edited\n")
        (home / "skills/cw-fanout/SKILL.md").write_text("# edited\n")
        smaller = _bundle(
            tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"}, skills={}
        )

        _assert_preview_matches_install(
            home,
            smaller,
            [
                ("commands/review.md", REASON_ORPHAN_EDITED),
                ("skills/cw-fanout", REASON_ORPHAN_EDITED),
            ],
        )

    def test_unrecorded_file_in_orphan_skill(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "skills/cw-fanout/notes.md").write_text("# mine\n")

        _assert_preview_matches_install(
            home,
            _bundle(tmp_path / "data2", skills={}),
            [("skills/cw-fanout", REASON_ORPHAN_EDITED)],
        )

    def test_linked_subdirectory_in_orphan_skill(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        scripts = home / "skills/cw-fanout/scripts"
        scripts.rename(tmp_path / "elsewhere-scripts")
        scripts.symlink_to(tmp_path / "elsewhere-scripts")

        _assert_preview_matches_install(
            home,
            _bundle(tmp_path / "data2", skills={}),
            [("skills/cw-fanout", REASON_ORPHAN_EDITED)],
        )

    def test_recorded_file_replaced_by_link_in_orphan_skill(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        doc = home / "skills/cw-fanout/SKILL.md"
        doc.rename(tmp_path / "SKILL.md")
        doc.symlink_to(tmp_path / "SKILL.md")

        _assert_preview_matches_install(
            home,
            _bundle(tmp_path / "data2", skills={}),
            [("skills/cw-fanout", REASON_ORPHAN_EDITED)],
        )

    def test_unmodified_orphans(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        cache = home / "skills/cw-fanout/scripts/__pycache__"
        cache.mkdir()
        (cache / "x.pyc").write_bytes(b"\0")
        (home / "skills/cw-fanout/empty").mkdir()
        smaller = _bundle(
            tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"}, skills={}
        )

        _assert_preview_matches_install(home, smaller, [])

    def test_absent_orphan(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "commands/review.md").unlink()
        smaller = _bundle(tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"})

        _assert_preview_matches_install(home, smaller, [])

    def test_edited_orphan_below_a_linked_directory(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        utils = home / "scripts/utils"
        utils.rename(tmp_path / "utils")
        (tmp_path / "utils/runtime_paths.py").write_text("# edited\n")
        utils.symlink_to(tmp_path / "utils")

        _assert_preview_matches_install(
            home, _bundle(tmp_path / "data2", scripts={}), []
        )

    @pytest.mark.parametrize(
        ("edited", "expected"),
        [
            (True, [("skills/cw-fanout/old.sh", REASON_ORPHAN_EDITED)]),
            (False, []),
        ],
    )
    def test_receipt_only_file_in_shipped_skill(
        self,
        home: Path,
        bundle: SkillsBundle,
        tmp_path: Path,
        edited: bool,
        expected: list[tuple[str, str]],
    ) -> None:
        older = _bundle(
            tmp_path / "data0",
            skills={"cw-fanout": {**_SKILLS["cw-fanout"], "old.sh": "# old\n"}},
        )
        _install(home, older)
        if edited:
            (home / "skills/cw-fanout/old.sh").write_text("# mine\n")

        _assert_preview_matches_install(home, bundle, expected)

    def test_receipt_only_file_replaced_by_empty_directory(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        older = _bundle(
            tmp_path / "data0",
            skills={"cw-fanout": {**_SKILLS["cw-fanout"], "old.sh": "# old\n"}},
        )
        _install(home, older)
        (home / "skills/cw-fanout/old.sh").unlink()
        (home / "skills/cw-fanout/old.sh").mkdir()

        _assert_preview_matches_install(
            home, bundle, [("skills/cw-fanout/old.sh", REASON_ORPHAN_EDITED)]
        )

    @pytest.mark.parametrize(
        ("edited", "expected"),
        [(True, [("commands/old.md", REASON_ORPHAN_EDITED)]), (False, [])],
    )
    def test_receipt_only_command_without_manifest(
        self,
        home: Path,
        bundle: SkillsBundle,
        tmp_path: Path,
        edited: bool,
        expected: list[tuple[str, str]],
    ) -> None:
        _install(
            home, _bundle(tmp_path / "data0", commands={**_COMMANDS, "old.md": "old\n"})
        )
        (home / ".cw-skills-manifest").unlink()
        if edited:
            (home / "commands/old.md").write_text("# mine\n")

        _assert_preview_matches_install(home, bundle, expected)

    def test_agent_matching_only_the_baseline(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / ".cw-skills-receipt.json").unlink()
        newer = _bundle(tmp_path / "data2", agents={"code-reviewer.md": "# v2\n"})

        _assert_preview_matches_install(home, newer, [])


class TestForeignSurvive:
    def test_foreign_skills_survive_install_and_prune(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        foreign = {
            "skills/peon-ping-x/SKILL.md": "# peon\n",
            "skills/wiki-y/SKILL.md": "# wiki\n",
            "skills/superpowers/z/SKILL.md": "# z\n",
            "agents/foreign.md": "# agent\n",
            "scripts/foreign.py": "# script\n",
        }
        for rel, text in foreign.items():
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(text)

        _install(home, bundle)
        _install(home, _bundle(tmp_path / "empty", commands={}, agents={}, skills={}))

        for rel, text in foreign.items():
            assert (home / rel).read_text() == text


class TestCheckoutLinks:
    def test_owned_file_links_become_copies(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        (checkout / ".claude/commands").mkdir(parents=True)
        (checkout / ".claude/commands/auto-dev.md").write_text("# old\n")
        make_checkout_install(
            home, checkout, ("commands/auto-dev.md", "commands/review.md")
        )

        report = _install(home, bundle)

        replaced = [a for a in report.actions if a.kind is ActionKind.REPLACED_LINK]
        assert sorted((a.path, a.link_target) for a in replaced) == [
            (
                "commands/auto-dev.md",
                str(checkout / ".claude/commands/auto-dev.md"),
            ),
            (
                "commands/review.md",
                str(checkout / ".claude/commands/review.md"),
            ),
        ]
        for name in ("auto-dev.md", "review.md"):
            assert not (home / "commands" / name).is_symlink()
        assert (checkout / ".claude/commands/auto-dev.md").read_text() == "# old\n"

    def test_owned_skill_dir_link_replaced_and_checkout_untouched(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        skill = checkout / ".claude/skills/cw-fanout"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# checkout fanout\n")
        (skill / "local.md").write_text("# local\n")
        make_checkout_install(home, checkout, ("skills/cw-fanout",))
        before = snapshot_tree(checkout)

        report = _install(home, bundle)

        assert snapshot_tree(checkout) == before
        dest = home / "skills/cw-fanout"
        assert dest.is_dir()
        assert not dest.is_symlink()
        assert (dest / "SKILL.md").read_text() == "# fanout\n"
        replaced = [a for a in report.actions if a.kind is ActionKind.REPLACED_LINK]
        assert [(a.path, a.link_target) for a in replaced] == [
            ("skills/cw-fanout", str(skill))
        ]
        assert not list((home / "skills").glob(".*cw-tmp*"))

    def test_skill_swap_preserves_existing_scratch_name(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        make_checkout_install(home, checkout, ("skills/cw-fanout",))
        collision = home / f"skills/.cw-fanout.cw-tmp.{os.getpid()}"
        collision.mkdir()
        foreign = collision / "keep.txt"
        foreign.write_text("local data")

        _install(home, bundle)

        assert foreign.read_text() == "local data"
        assert (home / "skills/cw-fanout/SKILL.md").is_file()

    def test_owned_file_link_with_gone_checkout_becomes_copy(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        (checkout / ".claude/commands").mkdir(parents=True)
        (checkout / ".claude/commands/review.md").write_text("# old\n")
        make_checkout_install(home, checkout, ("commands/review.md",))
        shutil.rmtree(checkout)
        link = home / "commands/review.md"
        assert link.is_symlink()
        assert not link.exists()

        report = _install(home, bundle)

        assert [
            (a.path, a.link_target)
            for a in report.actions
            if a.kind is ActionKind.REPLACED_LINK
        ] == [("commands/review.md", str(checkout / ".claude/commands/review.md"))]
        assert report.count(ActionKind.REFUSED) == 0
        assert not link.is_symlink()
        assert link.read_text() == "# review\n"
        assert not checkout.exists()

    def test_owned_skill_dir_link_with_gone_checkout_becomes_directory(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        (checkout / ".claude/skills/cw-fanout").mkdir(parents=True)
        make_checkout_install(home, checkout, ("skills/cw-fanout",))
        shutil.rmtree(checkout)
        dest = home / "skills/cw-fanout"
        assert dest.is_symlink()
        assert not dest.exists()

        report = _install(home, bundle)

        assert [
            (a.path, a.link_target)
            for a in report.actions
            if a.kind is ActionKind.REPLACED_LINK
        ] == [("skills/cw-fanout", str(checkout / ".claude/skills/cw-fanout"))]
        assert report.count(ActionKind.REFUSED) == 0
        assert dest.is_dir()
        assert not dest.is_symlink()
        assert (dest / "SKILL.md").read_text() == "# fanout\n"
        assert (dest / "scripts/run.sh").read_text() == "#!/bin/sh\necho\n"
        assert not checkout.exists()
        assert not list((home / "skills").glob(".*cw-tmp*"))


class TestPrune:
    def test_removed_command_and_skill_are_pruned(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "skills/cw-fanout/__pycache__").mkdir()
        (home / "skills/cw-fanout/__pycache__/x.pyc").write_bytes(b"\0")
        smaller = _bundle(
            tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"}, skills={}
        )

        report = _install(home, smaller)

        assert sorted(_paths(report, ActionKind.PRUNED)) == [
            "commands/review.md",
            "skills/cw-fanout",
        ]
        assert not (home / "commands/review.md").exists()
        assert not (home / "skills/cw-fanout").exists()
        assert "skills/cw-fanout" not in _manifest(home)
        receipt = read_receipt(home)
        assert receipt is not None
        assert not [k for k in receipt.files if k.startswith("skills/")]

    def test_removed_file_inside_shipped_skill_is_pruned(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        smaller = _bundle(
            tmp_path / "data2", skills={"cw-fanout": {"SKILL.md": "# fanout\n"}}
        )

        report = _install(home, smaller)

        assert _paths(report, ActionKind.PRUNED) == ["skills/cw-fanout/scripts/run.sh"]
        assert not (home / "skills/cw-fanout/scripts").exists()
        assert (home / "skills/cw-fanout/SKILL.md").exists()

    def test_removed_agent_pruned_with_baseline(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)

        report = _install(home, _bundle(tmp_path / "data2", agents={}))

        assert _paths(report, ActionKind.PRUNED) == ["agents/code-reviewer.md"]
        assert not (home / ".cw-agents-baseline/code-reviewer.md").exists()

    def test_edited_orphans_refused_and_carried_forward_then_forced(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "commands/review.md").write_text("# edited\n")
        (home / "skills/cw-fanout/SKILL.md").write_text("# edited skill\n")
        smaller = _bundle(
            tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"}, skills={}
        )

        report = _install(home, smaller)

        refused = [a for a in report.actions if a.kind is ActionKind.REFUSED]
        assert sorted((a.path, a.reason) for a in refused) == [
            ("commands/review.md", REASON_ORPHAN_EDITED),
            ("skills/cw-fanout", REASON_ORPHAN_EDITED),
        ]
        assert (home / "commands/review.md").read_text() == "# edited\n"
        assert (home / "skills/cw-fanout/SKILL.md").read_text() == "# edited skill\n"
        assert not (home / "skills/cw-fanout/scripts").exists()
        assert "commands/review.md" in _manifest(home)
        assert "skills/cw-fanout" in _manifest(home)
        receipt = read_receipt(home)
        assert receipt is not None
        assert "commands/review.md" in receipt.files

        again = _install(home, smaller)
        assert again.count(ActionKind.REFUSED) == 2

        forced = _install(home, smaller, force=True)
        assert sorted(_paths(forced, ActionKind.PRUNED)) == [
            "commands/review.md",
            "skills/cw-fanout",
        ]
        backups = [a.backup for a in forced.actions if a.kind is ActionKind.BACKED_UP]
        saved = sorted(
            (home / b).read_bytes() if (home / b).is_file() else b"dir"
            for b in backups
            if b is not None
        )
        assert saved == [b"# edited\n", b"dir"]
        assert "commands/review.md" not in _manifest(home)

    def test_orphan_file_link_is_unlinked(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        (checkout / ".claude/commands").mkdir(parents=True)
        (checkout / ".claude/commands/gone.md").write_text("# gone\n")
        make_checkout_install(home, checkout, ("commands/gone.md",))

        report = _install(home, bundle)

        assert _paths(report, ActionKind.PRUNED) == ["commands/gone.md"]
        assert (checkout / ".claude/commands/gone.md").exists()

    def test_prune_never_deletes_through_a_symlinked_skill_dir(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        checkout_skill = tmp_path / "checkout/.claude/skills/cw-fanout"
        (checkout_skill / "scripts").mkdir(parents=True)
        (checkout_skill / "SKILL.md").write_text("# fanout\n")
        (checkout_skill / "scripts/run.sh").write_text("#!/bin/sh\necho\n")
        dest = home / "skills/cw-fanout"
        for path in sorted(dest.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        dest.rmdir()
        dest.symlink_to(checkout_skill)
        smaller = _bundle(
            tmp_path / "data2", skills={"cw-fanout": {"SKILL.md": "# fanout\n"}}
        )

        _install(home, smaller)

        assert (checkout_skill / "scripts/run.sh").exists()

    def test_orphan_skill_never_deletes_through_a_linked_subdirectory(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        elsewhere = tmp_path / "elsewhere-scripts"
        elsewhere.mkdir()
        (elsewhere / "run.sh").write_text("#!/bin/sh\necho\n")
        scripts = home / "skills/cw-fanout/scripts"
        (scripts / "run.sh").unlink()
        scripts.rmdir()
        scripts.symlink_to(elsewhere)

        report = _install(home, _bundle(tmp_path / "data2", skills={}))

        assert (elsewhere / "run.sh").exists()
        assert _paths(report, ActionKind.REFUSED) == ["skills/cw-fanout"]

    def test_nested_orphan_entry_cannot_prune_through_a_linked_parent(
        self, home: Path, tmp_path: Path
    ) -> None:
        linked = home / "skills/other"
        linked.parent.mkdir()
        outside = tmp_path / "other"
        nested = outside / "nested"
        nested.mkdir(parents=True)
        linked.symlink_to(outside)
        (home / ".cw-skills-manifest").write_text("skills/other/nested\n")

        _install(home, _bundle(tmp_path / "data", skills={}), force=True)

        assert nested.is_dir()

    def test_removed_skill_file_below_a_linked_subdirectory_survives(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        elsewhere = tmp_path / "elsewhere-scripts"
        elsewhere.mkdir()
        (elsewhere / "run.sh").write_text("#!/bin/sh\necho\n")
        scripts = home / "skills/cw-fanout/scripts"
        (scripts / "run.sh").unlink()
        scripts.rmdir()
        scripts.symlink_to(elsewhere)
        smaller = _bundle(
            tmp_path / "data2", skills={"cw-fanout": {"SKILL.md": "# fanout\n"}}
        )

        report = _install(home, smaller)

        assert (elsewhere / "run.sh").exists()
        assert report.count(ActionKind.PRUNED) == 0
        receipt = read_receipt(home)
        assert receipt is not None
        assert "skills/cw-fanout/scripts/run.sh" not in receipt.files

    def test_orphan_below_a_linked_directory_is_dropped(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        real_utils = tmp_path / "utils"
        real_utils.mkdir()
        (real_utils / "runtime_paths.py").write_text("# paths\n")
        utils = home / "scripts/utils"
        (utils / "runtime_paths.py").unlink()
        utils.rmdir()
        utils.symlink_to(real_utils)

        report = _install(home, _bundle(tmp_path / "data2", scripts={}))

        assert (real_utils / "runtime_paths.py").exists()
        assert "scripts/utils/runtime_paths.py" not in _manifest(home)
        assert "scripts/utils/runtime_paths.py" not in _paths(report, ActionKind.PRUNED)

    def test_orphans_pruned_through_a_symlinked_root(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        global_commands = tmp_path / "global-claude/commands"
        global_commands.mkdir(parents=True)
        (home / "commands").symlink_to(global_commands)
        _install(home, bundle)

        report = _install(
            home, _bundle(tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"})
        )

        assert _paths(report, ActionKind.PRUNED) == ["commands/review.md"]
        assert not (global_commands / "review.md").exists()

    def test_already_absent_orphan_dropped_silently(
        self, home: Path, bundle: SkillsBundle, tmp_path: Path
    ) -> None:
        _install(home, bundle)
        (home / "commands/review.md").unlink()

        report = _install(
            home, _bundle(tmp_path / "data2", commands={"auto-dev.md": "# auto-dev\n"})
        )

        assert report.count(ActionKind.PRUNED) == 0
        assert "commands/review.md" not in _manifest(home)


class TestStateFiles:
    def test_invalid_manifest_entries_ignored_and_targets_survive(
        self,
        home: Path,
        bundle: SkillsBundle,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        outside = tmp_path / "home" / "x"
        outside.write_text("keep\n")
        (home / "settings.json").write_text("{}\n")
        (home / ".cw-skills-manifest").write_text(
            f"../x\n{outside}\nsettings.json\ncommands\n"
        )

        with caplog.at_level(logging.WARNING, logger="cw.skills_install"):
            _install(home, bundle)

        assert outside.read_text() == "keep\n"
        assert (home / "settings.json").read_text() == "{}\n"
        assert "settings.json" not in _manifest(home)
        assert "invalid manifest entry" in caplog.text

    def test_invalid_receipt_entries_ignored(
        self, home: Path, bundle: SkillsBundle, caplog: pytest.LogCaptureFixture
    ) -> None:
        (home / "settings.json").write_text("{}\n")
        (home / ".cw-skills-receipt.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "cw_version": "1",
                    "files": {"settings.json": _sha(b"{}\n")},
                }
            )
        )

        with caplog.at_level(logging.WARNING, logger="cw.skills_install"):
            _install(home, bundle)

        assert (home / "settings.json").exists()
        assert "invalid receipt entry" in caplog.text

    def test_corrupt_receipt_warns_and_refuses_edits(
        self,
        home: Path,
        bundle: SkillsBundle,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _install(home, bundle)
        (home / ".cw-skills-receipt.json").write_text("{not json")
        newer = _bundle(
            tmp_path / "data2", commands={**_COMMANDS, "auto-dev.md": "# v2\n"}
        )

        with caplog.at_level(logging.WARNING, logger="cw.skills_install"):
            report = _install(home, newer)

        assert "corrupt" in caplog.text
        assert _paths(report, ActionKind.REFUSED) == ["commands/auto-dev.md"]
        # Refused but already owned: it stays on record with no receipt hash.
        assert "commands/auto-dev.md" in _manifest(home)

    def test_read_receipt_absent_and_unreadable(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert read_receipt(home) is None
        (home / ".cw-skills-receipt.json").write_bytes(b"\xff\xfe")
        with caplog.at_level(logging.WARNING, logger="cw.skills_install"):
            assert read_receipt(home) is None
        assert "unreadable" in caplog.text

    def test_non_utf8_manifest_raises_before_writing(
        self, home: Path, bundle: SkillsBundle
    ) -> None:
        (home / ".cw-skills-manifest").write_bytes(b"\xff\xfe\n")

        with pytest.raises(CwError, match="cannot read"):
            _install(home, bundle)

        assert not (home / "commands").exists()

    def test_oserror_becomes_cwerror(
        self, home: Path, bundle: SkillsBundle, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr(skills_install, "atomic_write_bytes", _boom)

        with pytest.raises(CwError, match="disk full"):
            _install(home, bundle)
