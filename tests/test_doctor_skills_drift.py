"""Tests for cw.doctor.skills_drift — repo-tracked skills/commands drift check.

Direct calls to ``_check_skills_commands_drift()``, monkeypatching module-level
seams (``_CLAUDE_HOME``, ``_resolve_cw_source_path``, ``_sp.run``) rather than
touching the real filesystem/environment (#1514).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cw.doctor import skills_drift
from cw.doctor._shared import CheckResult
from cw.doctor.skills_drift import _CHECK_NAME, _check_skills_commands_drift
from cw.skills_bundle import SkillsBundle, load_bundle
from cw.skills_install import install_skills
from tests._shared.cli_preflight import _patch_cw_dist, _patch_cw_dist_not_found
from tests._skills_bundle_helpers import make_checkout_install, make_data_dir


def _mk_proc(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=""
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_module_constant_is_patchable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_CLAUDE_HOME is a module-level Path, honored when monkeypatched."""
    from cw.doctor import skills_drift

    assert isinstance(skills_drift._CLAUDE_HOME, Path)

    fake_home = tmp_path / ".claude"
    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", fake_home)
    monkeypatch.setattr(
        "cw.doctor.skills_drift._resolve_cw_source_path", lambda: tmp_path / "repo"
    )
    # fake_home / "skills" does not exist -> early skip, proving the patch stuck.
    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is False
    assert str(fake_home) in result.detail


def test_no_drift_clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Identical byte-for-byte fixture files -> ok=True, warn=False, N/N match."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/foo/SKILL.md", "skill content")
    _write(repo / ".claude/commands/bar/cmd.md", "command content")
    _write(claude_home / "skills/foo/SKILL.md", "skill content")
    _write(claude_home / "commands/bar/cmd.md", "command content")

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = ".claude/skills/foo/SKILL.md\n.claude/commands/bar/cmd.md\n"
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is False
    assert "2/2" in result.detail


def test_missing_on_global_side(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Repo-tracked file with no counterpart under _CLAUDE_HOME -> warn=True."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/foo/SKILL.md", "skill content")
    (claude_home / "skills").mkdir(parents=True)

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = ".claude/skills/foo/SKILL.md\n"
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True
    assert "missing" in result.detail
    assert ".claude/skills/foo/SKILL.md" in result.detail


def test_content_differs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Counterpart exists but bytes differ -> warn=True, detail mentions 'differ'."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/foo/SKILL.md", "repo content")
    _write(claude_home / "skills/foo/SKILL.md", "stale global content")

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = ".claude/skills/foo/SKILL.md\n"
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True
    assert "differ" in result.detail
    assert ".claude/skills/foo/SKILL.md" in result.detail


def test_counterpart_is_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Counterpart leaf path is a symlink -> warn=True, detail mentions 'symlink'."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/foo/SKILL.md", "skill content")
    (claude_home / "skills/foo").mkdir(parents=True)
    link_target = tmp_path / "elsewhere.md"
    link_target.write_text("skill content", encoding="utf-8")
    (claude_home / "skills/foo/SKILL.md").symlink_to(link_target)

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = ".claude/skills/foo/SKILL.md\n"
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True
    assert "symlink" in result.detail
    assert ".claude/skills/foo/SKILL.md" in result.detail


def test_symlink_resolves_to_tracked_path_is_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Counterpart symlink resolving to the tracked repo path is NOT drift.

    This is the expected steady state under a symlink install (#1535) —
    the previous behavior flagged this as SYMLINK unconditionally, a false
    positive this test guards against regressing.
    """
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/foo/SKILL.md", "skill content")
    (claude_home / "skills/foo").mkdir(parents=True)
    (claude_home / "skills/foo/SKILL.md").symlink_to(
        repo / ".claude/skills/foo/SKILL.md"
    )

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = ".claude/skills/foo/SKILL.md\n"
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is False
    assert "match" in result.detail


def test_mixed_drift_aggregates_one_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Combining missing + differs + symlink still yields exactly one CheckResult."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"

    _write(repo / ".claude/skills/missing.md", "a")
    _write(repo / ".claude/skills/differs.md", "repo-side")
    _write(claude_home / "skills/differs.md", "global-side")
    _write(repo / ".claude/commands/linked.md", "b")
    (claude_home / "commands").mkdir(parents=True, exist_ok=True)
    link_target = tmp_path / "elsewhere2.md"
    link_target.write_text("b", encoding="utf-8")
    (claude_home / "commands/linked.md").symlink_to(link_target)

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    tracked = (
        ".claude/skills/missing.md\n"
        ".claude/skills/differs.md\n"
        ".claude/commands/linked.md\n"
    )
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True
    assert result.name == _CHECK_NAME
    assert "missing" in result.detail
    assert "differ" in result.detail
    assert "symlink" in result.detail
    # Not a list of one CheckResult per file — this is a single aggregated result.
    assert isinstance(result.detail, str)


def test_no_local_source_repo_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registry install (PackageNotFoundError) -> remapped skip CheckResult."""
    _patch_cw_dist_not_found(monkeypatch)
    result = _check_skills_commands_drift()
    assert result.name == _CHECK_NAME
    assert result.ok is True
    assert result.warn is False


def test_claude_home_skills_absent_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Local source repo resolves fine, but _CLAUDE_HOME/skills is absent -> skip."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"  # not created at all

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is False


def test_git_ls_files_failure_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """git binary missing (FileNotFoundError) -> ok=True, warn=True, no crash."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"
    (claude_home / "skills").mkdir(parents=True)

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)

    def _raise(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        msg = "git not found"
        raise FileNotFoundError(msg)

    monkeypatch.setattr("cw.doctor.skills_drift.run_git", _raise)

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True


def test_git_ls_files_nonzero_returncode_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """git ls-files exits non-zero -> ok=True, warn=True, no crash."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"
    (claude_home / "skills").mkdir(parents=True)

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git",
        lambda *_a, **_kw: _mk_proc("", returncode=128),
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True


def test_check_included_in_run_doctor(tmp_config_dir: Path) -> None:
    """_check_skills_commands_drift is wired into run_doctor output."""
    from cw.doctor import run_doctor

    report = run_doctor()
    check_names = [c.name for c in report.checks]
    assert _CHECK_NAME in check_names


def test_examples_bounded_not_all_39(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """More than _MAX_EXAMPLES drifting files -> detail doesn't enumerate all."""
    repo = tmp_path / "repo"
    claude_home = tmp_path / ".claude"
    (claude_home / "skills").mkdir(parents=True)

    tracked_lines = []
    for i in range(6):
        relpath = f".claude/skills/missing-{i}.md"
        _write(repo / relpath, "content")
        tracked_lines.append(relpath)
    tracked = "\n".join(tracked_lines) + "\n"

    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr("cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo)
    monkeypatch.setattr(
        "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
    )

    result = _check_skills_commands_drift()
    assert result.ok is True
    assert result.warn is True
    assert "6 missing" in result.detail
    present = sum(1 for i in range(6) if f"missing-{i}.md" in result.detail)
    assert present < 6


class TestExcludedCommands:
    """Project-scoped commands (frontmatter ``project-scope: true``) must not be
    reported drifting: they are never installed globally, so a git-tracked but
    absent-on-the-global-side entry for one of them is not drift.
    """

    @staticmethod
    def _wire(
        monkeypatch: pytest.MonkeyPatch, repo: Path, claude_home: Path, tracked: str
    ) -> None:
        (claude_home / "skills").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
        monkeypatch.setattr(
            "cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo
        )
        monkeypatch.setattr(
            "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
        )

    def test_scoped_command_not_reported_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(
            repo / ".claude/commands/ship-it.md",
            "---\nproject-scope: true\n---\n# ship-it\n",
        )
        self._wire(monkeypatch, repo, claude_home, ".claude/commands/ship-it.md\n")

        result = _check_skills_commands_drift()
        assert result.ok is True
        assert result.warn is False
        assert "ship-it.md" not in result.detail

    def test_unscoped_command_reported_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No frontmatter key: ship-it.md is not special and reports MISSING."""
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(repo / ".claude/commands/ship-it.md", "# ship-it\n")
        self._wire(monkeypatch, repo, claude_home, ".claude/commands/ship-it.md\n")

        result = _check_skills_commands_drift()
        assert result.ok is True
        assert result.warn is True
        assert "1 missing" in result.detail
        assert ".claude/commands/ship-it.md" in result.detail


class TestScriptsTracked:
    """`.claude/scripts` is a tracked root (#2090): the stale-installed-script
    drift that stripped /prep-pr's gate-timeout ladder must show up here.
    """

    @staticmethod
    def _wire(
        monkeypatch: pytest.MonkeyPatch, repo: Path, claude_home: Path, tracked: str
    ) -> None:
        (claude_home / "skills").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
        monkeypatch.setattr(
            "cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo
        )
        monkeypatch.setattr(
            "cw.doctor.skills_drift.run_git", lambda *_a, **_kw: _mk_proc(tracked)
        )

    def test_git_ls_files_is_scoped_to_scripts_too(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: list[list[str]] = []

        def _run(args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen.append(args)
            return _mk_proc("")

        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        (claude_home / "skills").mkdir(parents=True)
        monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
        monkeypatch.setattr(
            "cw.doctor.skills_drift._resolve_cw_source_path", lambda: repo
        )
        monkeypatch.setattr("cw.doctor.skills_drift.run_git", _run)

        _check_skills_commands_drift()
        assert seen[0][-3:] == [".claude/skills", ".claude/commands", ".claude/scripts"]

    def test_stale_installed_script_reports_differs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(repo / ".claude/scripts/prep_pr_state.py", "# gate-timeout\n")
        _write(claude_home / "scripts/prep_pr_state.py", "# three versions behind\n")
        self._wire(monkeypatch, repo, claude_home, ".claude/scripts/prep_pr_state.py\n")

        result = _check_skills_commands_drift()
        assert result.warn is True
        assert "1 differ" in result.detail
        assert ".claude/scripts/prep_pr_state.py" in result.detail

    def test_nested_script_maps_to_scripts_subtree(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(repo / ".claude/scripts/utils/runtime_paths.py", "# rp\n")
        _write(claude_home / "scripts/utils/runtime_paths.py", "# rp\n")
        self._wire(
            monkeypatch, repo, claude_home, ".claude/scripts/utils/runtime_paths.py\n"
        )

        result = _check_skills_commands_drift()
        assert result.warn is False
        assert result.detail == "1/1 match"

    def test_excluded_script_not_reported_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(repo / ".claude/scripts/check_imports.py", "# CI gate\n")
        _write(repo / ".claude/scripts/utils/local.py", "# local\n")
        _write(
            repo / "scripts/excluded-scripts.txt", "check_imports.py\nutils/local.py\n"
        )
        self._wire(
            monkeypatch,
            repo,
            claude_home,
            ".claude/scripts/check_imports.py\n.claude/scripts/utils/local.py\n",
        )

        result = _check_skills_commands_drift()
        assert result.warn is False
        assert "check_imports.py" not in result.detail

    def test_scripts_exclusion_does_not_leak_into_commands(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An excluded-scripts entry only exempts the scripts root."""
        repo = tmp_path / "repo"
        claude_home = tmp_path / ".claude"
        _write(repo / ".claude/commands/check_imports.py", "# odd but tracked\n")
        _write(repo / "scripts/excluded-scripts.txt", "check_imports.py\n")
        self._wire(
            monkeypatch, repo, claude_home, ".claude/commands/check_imports.py\n"
        )

        result = _check_skills_commands_drift()
        assert result.warn is True
        assert "1 missing" in result.detail


# ---------------------------------------------------------------------------
# Release installs (git / registry): every shipped file of the packaged bundle
# against ~/.claude, link versions and stale receipt files (#3579, #4111).
# Installed-version and install-kind come from the shared FakeCwDist helper;
# the bundle is the ``skills_drift.load_bundle`` seam.
# ---------------------------------------------------------------------------

_REPO_URL = "https://github.com/mattwwarren/claude-workspace.git"
_DOC_NAMES = (
    "auto-dev-finalize.md",
    "auto-dev-impl.md",
    "auto-dev-plan.md",
    "prep-pr.md",
)
_REMEDY = ". Run: cw skills install"
_FORCE_TAIL = (
    "--force overwrites or removes them after backing each current copy up. "
    "Run: cw skills install --force"
)
_PARENT_LINK = "parent directory is a symlink; remove the link and re-run"
_SKILL = {"SKILL.md": "SKILL x\n"}


def _git_payload(commit_id: str = "abc1234") -> str:
    return json.dumps(
        {"url": _REPO_URL, "vcs_info": {"vcs": "git", "commit_id": commit_id}}
    )


def _release_bundle(
    root: Path, names: tuple[str, ...] = _DOC_NAMES, *, skill: bool = False
) -> SkillsBundle:
    data = make_data_dir(
        root / "data",
        commands={name: f"DOC {name}\n" for name in names},
        agents={},
        skills={"x": _SKILL} if skill else {},
        scripts={},
    )
    bundle = load_bundle(data)
    assert bundle is not None
    return bundle


def _make_checkout(root: Path, version: str, name: str = "claude-workspace") -> Path:
    checkout = root / "checkout"
    (checkout / ".claude" / "commands").mkdir(parents=True)
    (checkout / ".claude" / "skills" / "x").mkdir(parents=True)
    (checkout / ".claude" / "skills" / "x" / "SKILL.md").write_text(
        _SKILL["SKILL.md"], encoding="utf-8"
    )
    (checkout / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8"
    )
    for doc in _DOC_NAMES:
        (checkout / ".claude" / "commands" / doc).write_text(
            f"DOC {doc}\n", encoding="utf-8"
        )
    return checkout


def _wire_release(
    monkeypatch: pytest.MonkeyPatch,
    claude_home: Path,
    bundle: SkillsBundle | None,
    *,
    direct_url_text: str | None = None,
    version: str = "1.97.0",
) -> None:
    monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", claude_home)
    monkeypatch.setattr(skills_drift, "load_bundle", lambda: bundle)
    _patch_cw_dist(
        monkeypatch,
        direct_url_text=_git_payload() if direct_url_text is None else direct_url_text,
        version=version,
    )


def _copy_docs(claude_home: Path, bundle: SkillsBundle) -> None:
    for asset in bundle.assets:
        dest = claude_home / asset.relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(asset.source.read_bytes())


def _link_docs(claude_home: Path, checkout: Path, names: tuple[str, ...]) -> None:
    (claude_home / "commands").mkdir(parents=True, exist_ok=True)
    for name in names:
        (claude_home / "commands" / name).symlink_to(
            checkout / ".claude" / "commands" / name
        )


class TestReleaseInstallSkills:
    def test_everything_missing_warns_verbatim(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        claude_home.mkdir()
        _wire_release(monkeypatch, claude_home, _release_bundle(tmp_path))

        result = _check_skills_commands_drift()

        assert result.name == _CHECK_NAME
        assert result.ok is True
        assert result.warn is True
        assert result.detail == (
            f"4 of 4 shipped files missing from {claude_home} "
            "(commands/auto-dev-finalize.md, commands/auto-dev-impl.md, "
            f"commands/auto-dev-plan.md, +1 more){_REMEDY}"
        )

    def test_regular_copies_equal_is_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path, skill=True)
        _copy_docs(claude_home, bundle)
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is False
        assert result.detail == "5 of 5 shipped files match installed cw 1.97.0"

    def test_links_into_same_version_checkout_are_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        checkout = _make_checkout(tmp_path, "1.97.0")
        _link_docs(claude_home, checkout, _DOC_NAMES)
        _wire_release(monkeypatch, claude_home, _release_bundle(tmp_path))

        result = _check_skills_commands_drift()

        assert result.warn is False
        assert result.detail == "4 of 4 shipped files match installed cw 1.97.0"

    def test_one_file_differs_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        _copy_docs(claude_home, bundle)
        (claude_home / "commands" / "auto-dev-plan.md").write_text(
            "STALE\n", encoding="utf-8"
        )
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.warn is True
        assert result.detail == (
            "1 of 4 shipped files differ from the copy in installed cw 1.97.0 "
            "(commands/auto-dev-plan.md). Plain cw skills install refuses 1 path(s) "
            f"(commands/auto-dev-plan.md: not installed by cw); {_FORCE_TAIL}"
        )

    def test_directory_at_shipped_path_warns_without_raising(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        _copy_docs(claude_home, bundle)
        blocked = claude_home / "commands" / "auto-dev-plan.md"
        blocked.unlink()
        blocked.mkdir()
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is True
        assert "commands/auto-dev-plan.md: a directory is in the way" in result.detail

    def test_unreadable_counterpart_warns_without_raising(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        _copy_docs(claude_home, bundle)
        unreadable = claude_home / "commands" / "auto-dev-plan.md"
        real_read_bytes = Path.read_bytes

        def _read_bytes(self: Path) -> bytes:
            if self == unreadable:
                raise PermissionError(13, "Permission denied", str(self))
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _read_bytes)
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is True
        assert "commands/auto-dev-plan.md" in result.detail

    def test_file_links_into_older_checkout_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        checkout = _make_checkout(tmp_path, "1.95.0")
        make_checkout_install(
            claude_home, checkout, tuple(f"commands/{name}" for name in _DOC_NAMES)
        )
        _wire_release(monkeypatch, claude_home, _release_bundle(tmp_path))

        result = _check_skills_commands_drift()

        assert result.warn is True
        assert result.detail == (
            "4 of 4 shipped files link into a checkout whose version differs "
            "from installed cw 1.97.0 (commands/auto-dev-finalize.md@1.95.0, "
            "commands/auto-dev-impl.md@1.95.0, "
            f"commands/auto-dev-plan.md@1.95.0, +1 more){_REMEDY}"
        )

    def test_unowned_link_into_older_checkout_names_force(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No manifest records the link, so a plain install refuses it."""
        claude_home = tmp_path / ".claude"
        _link_docs(claude_home, _make_checkout(tmp_path, "1.95.0"), ("prep-pr.md",))
        _wire_release(
            monkeypatch, claude_home, _release_bundle(tmp_path, ("prep-pr.md",))
        )

        result = _check_skills_commands_drift()

        assert "(commands/prep-pr.md@1.95.0)" in result.detail
        assert result.detail.endswith(
            f"(commands/prep-pr.md: symlink cw did not create); {_FORCE_TAIL}"
        )

    def test_skill_dir_link_into_older_checkout_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        checkout = _make_checkout(tmp_path, "1.95.0")
        make_checkout_install(claude_home, checkout, ("skills/x",))
        _wire_release(
            monkeypatch, claude_home, _release_bundle(tmp_path, (), skill=True)
        )

        result = _check_skills_commands_drift()

        assert result.detail == (
            "1 of 1 shipped files link into a checkout whose version differs "
            f"from installed cw 1.97.0 (skills/x/SKILL.md@1.95.0){_REMEDY}"
        )

    def test_dangling_link_counts_as_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        (claude_home / "commands").mkdir(parents=True)
        (claude_home / "commands" / "prep-pr.md").symlink_to(tmp_path / "gone.md")
        _wire_release(
            monkeypatch, claude_home, _release_bundle(tmp_path, ("prep-pr.md",))
        )

        result = _check_skills_commands_drift()

        assert result.detail == (
            f"1 of 1 shipped files missing from {claude_home} "
            "(commands/prep-pr.md). Plain cw skills install refuses 1 path(s) "
            f"(commands/prep-pr.md: symlink cw did not create); {_FORCE_TAIL}"
        )

    def test_stale_receipt_files_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path, ("prep-pr.md",))
        _copy_docs(claude_home, bundle)
        (claude_home / "commands" / "old.md").write_text("old\n", encoding="utf-8")
        (claude_home / ".cw-skills-receipt.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "cw_version": "1.90.0",
                    "files": {
                        "commands/prep-pr.md": "0" * 64,
                        "commands/old.md": "0" * 64,
                        "commands/gone.md": "0" * 64,
                    },
                }
            ),
            encoding="utf-8",
        )
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.warn is True
        assert result.detail == (
            "1 files from cw 1.90.0 are no longer shipped (commands/old.md). "
            "Plain cw skills install refuses 1 path(s) (commands/old.md: "
            f"no longer shipped but edited since cw wrote it); {_FORCE_TAIL}"
        )

    def test_manifestless_older_copies_name_force(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The v1.0.0 shape: differing copies and no manifest (#4564)."""
        claude_home = tmp_path / ".claude"
        for name in _DOC_NAMES:
            _write(claude_home / "commands" / name, "V1\n")
        _wire_release(monkeypatch, claude_home, _release_bundle(tmp_path))

        result = _check_skills_commands_drift()

        assert result.warn is True
        assert result.detail.endswith(
            "Plain cw skills install refuses 4 path(s) "
            "(commands/auto-dev-finalize.md: not installed by cw, "
            "commands/auto-dev-impl.md: not installed by cw, "
            f"commands/auto-dev-plan.md: not installed by cw, +1 more); {_FORCE_TAIL}"
        )

    def test_hand_edit_names_force(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        install_skills(claude_home, bundle, cw_version="1.97.0", force=False)
        _write(claude_home / "commands" / "prep-pr.md", "MINE\n")
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert "commands/prep-pr.md: edited since cw wrote it" in result.detail
        assert result.detail.endswith(_FORCE_TAIL)

    def test_unmodified_older_copy_keeps_plain_remedy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        older = _release_bundle(tmp_path / "older")
        install_skills(claude_home, older, cw_version="1.96.0", force=False)
        newer = _release_bundle(tmp_path / "newer")
        for asset in newer.assets:
            asset.source.write_text("NEW\n", encoding="utf-8")
        _wire_release(monkeypatch, claude_home, newer)

        result = _check_skills_commands_drift()

        assert "4 of 4 shipped files differ" in result.detail
        assert result.detail.endswith(_REMEDY)
        assert "refuses" not in result.detail

    def test_unowned_skill_directory_refusal_covers_its_files(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The installer refuses the entry; the drift names a file below it."""
        claude_home = tmp_path / ".claude"
        _write(claude_home / "skills/x/SKILL.md", "THEIRS\n")
        _wire_release(
            monkeypatch, claude_home, _release_bundle(tmp_path, (), skill=True)
        )

        result = _check_skills_commands_drift()

        assert "(skills/x: not installed by cw)" in result.detail
        assert result.detail.endswith(_FORCE_TAIL)

    @staticmethod
    def _parent_link_home(root: Path) -> tuple[Path, SkillsBundle]:
        """A home whose ``scripts/utils`` is a link, missing one shipped script."""
        data = make_data_dir(
            root / "data",
            commands={"prep-pr.md": "DOC\n"},
            agents={},
            skills={},
            scripts={"utils/paths.py": "# paths\n"},
        )
        bundle = load_bundle(data)
        assert bundle is not None
        claude_home = root / ".claude"
        _write(claude_home / "commands/prep-pr.md", "DOC\n")
        (root / "utils").mkdir()
        (claude_home / "scripts").mkdir()
        (claude_home / "scripts/utils").symlink_to(root / "utils")
        return claude_home, bundle

    def test_parent_link_refusal_does_not_offer_force(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home, bundle = self._parent_link_home(tmp_path)
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.detail.endswith(
            ". --force does not override 1 refusal(s) "
            f"(scripts/utils/paths.py: {_PARENT_LINK}){_REMEDY}"
        )

    def test_parent_link_and_foreign_refusals_are_both_named(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home, bundle = self._parent_link_home(tmp_path)
        _write(claude_home / "commands/prep-pr.md", "THEIRS\n")
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.detail.endswith(
            ". --force does not override 1 refusal(s) "
            f"(scripts/utils/paths.py: {_PARENT_LINK}). "
            "Plain cw skills install refuses 1 path(s) "
            f"(commands/prep-pr.md: not installed by cw); {_FORCE_TAIL}"
        )

    def test_refusal_on_a_path_that_does_not_drift_keeps_plain_remedy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        _copy_docs(claude_home, bundle)
        linked = claude_home / "commands" / "prep-pr.md"
        linked.rename(tmp_path / "prep-pr.md")
        linked.symlink_to(tmp_path / "prep-pr.md")
        (claude_home / "commands" / "auto-dev-plan.md").unlink()
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.detail == (
            f"1 of 4 shipped files missing from {claude_home} "
            f"(commands/auto-dev-plan.md){_REMEDY}"
        )

    def test_unreadable_manifest_falls_back_to_plain_remedy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        _write(claude_home / "commands" / "prep-pr.md", "THEIRS\n")
        (claude_home / ".cw-skills-manifest").write_bytes(b"\xff\xfe\n")
        _wire_release(
            monkeypatch, claude_home, _release_bundle(tmp_path, ("prep-pr.md",))
        )

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is True
        assert result.detail.endswith(f"(commands/prep-pr.md){_REMEDY}")

    def test_no_bundle_cannot_verify(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _wire_release(monkeypatch, tmp_path / ".claude", None)

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is True
        assert result.detail == (
            "cannot verify skills: installed cw 1.97.0 carries no packaged "
            "skills; reinstall cw"
        )

    def test_registry_install_is_checked(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path)
        _copy_docs(claude_home, bundle)
        _wire_release(monkeypatch, claude_home, bundle)
        # No direct_url.json at all: a registry install.
        _patch_cw_dist(monkeypatch, direct_url_text=None, version="1.97.0")

        result = _check_skills_commands_drift()

        assert result.warn is False
        assert result.detail == "4 of 4 shipped files match installed cw 1.97.0"

    def test_malformed_install_skips_with_legacy_text(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _wire_release(
            monkeypatch, tmp_path / ".claude", None, direct_url_text="{not json"
        )

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is False
        assert result.detail == "malformed direct_url.json; skipping source check"

    def test_no_package_metadata_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", tmp_path)
        _patch_cw_dist_not_found(monkeypatch)
        monkeypatch.setattr(
            skills_drift,
            "_resolve_cw_source_path",
            lambda: CheckResult(_CHECK_NAME, ok=True, detail="x"),
        )

        result = _check_skills_commands_drift()

        assert result.warn is False
        assert result.detail == "package metadata not found; skipping skills check"

    def test_detail_bounded_to_three_examples(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        claude_home = tmp_path / ".claude"
        claude_home.mkdir()
        _wire_release(monkeypatch, claude_home, _release_bundle(tmp_path))

        result = _check_skills_commands_drift()

        assert result.detail.count(".md") == 3
        assert ", +1 more" in result.detail

    def test_release_install_after_skills_install_is_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Acceptance 3: a release install checks clean after the installer."""
        claude_home = tmp_path / ".claude"
        bundle = _release_bundle(tmp_path, skill=True)
        install_skills(claude_home, bundle, cw_version="1.97.0", force=False)
        _wire_release(monkeypatch, claude_home, bundle)

        result = _check_skills_commands_drift()

        assert result.ok is True
        assert result.warn is False
        assert result.detail == "5 of 5 shipped files match installed cw 1.97.0"


class TestLinkedCheckoutVersion:
    @staticmethod
    def _link(tmp_path: Path, target: Path) -> Path:
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        link = home / "doc.md"
        link.symlink_to(target)
        return link

    def test_not_a_symlink_is_none(self, tmp_path: Path) -> None:
        plain = tmp_path / "doc.md"
        plain.write_text("x", encoding="utf-8")

        assert skills_drift._linked_checkout_version(plain) is None

    def test_no_pyproject_in_tree_is_none(self, tmp_path: Path) -> None:
        target = tmp_path / "solo" / "doc.md"
        target.parent.mkdir()
        target.write_text("x", encoding="utf-8")

        assert (
            skills_drift._linked_checkout_version(self._link(tmp_path, target)) is None
        )

    @pytest.mark.parametrize(
        "pyproject",
        [
            b"[project\n",
            b'[project]\nname = "other"\nversion = "1.0.0"\n',
            b'[project]\nname = "claude-workspace"\n',
            b'[project]\nname = "claude-workspace"\nversion = 1\n',
            b'project = "x"\n',
            b'project = ["x"]\n',
            b"\xff\xfe[project]\n",
        ],
        ids=[
            "malformed-toml",
            "other-name",
            "version-missing",
            "version-not-str",
            "project-str",
            "project-list",
            "non-utf8",
        ],
    )
    def test_unusable_pyproject_is_none(self, tmp_path: Path, pyproject: bytes) -> None:
        root = tmp_path / "root"
        target = root / "docs" / "doc.md"
        target.parent.mkdir(parents=True)
        target.write_text("x", encoding="utf-8")
        (root / "pyproject.toml").write_bytes(pyproject)

        assert (
            skills_drift._linked_checkout_version(self._link(tmp_path, target)) is None
        )

    def test_reads_version_from_checkout(self, tmp_path: Path) -> None:
        checkout = _make_checkout(tmp_path, "1.95.0")
        link = self._link(tmp_path, checkout / ".claude" / "commands" / "prep-pr.md")

        assert skills_drift._linked_checkout_version(link) == "1.95.0"

    def test_read_oserror_is_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        checkout = _make_checkout(tmp_path, "1.95.0")
        link = self._link(tmp_path, checkout / ".claude" / "commands" / "prep-pr.md")

        def _deny(_self: Path, encoding: str | None = None) -> str:
            denied = "denied"
            raise PermissionError(denied)

        monkeypatch.setattr(Path, "read_text", _deny)

        assert skills_drift._linked_checkout_version(link) is None

    def test_resolve_oserror_is_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        checkout = _make_checkout(tmp_path, "1.95.0")
        link = self._link(tmp_path, checkout / ".claude" / "commands" / "prep-pr.md")

        def _fail(_self: Path, strict: bool = False) -> Path:
            failed = "resolve failed"
            raise OSError(failed)

        monkeypatch.setattr(Path, "resolve", _fail)

        assert skills_drift._linked_checkout_version(link) is None

    def test_walk_stops_at_depth_bound(self, tmp_path: Path) -> None:
        """pyproject at parents[5] is reachable; parents[6] is beyond the bound."""
        inside_root = tmp_path / "inside"
        inside_target = inside_root / "a1" / "a2" / "a3" / "a4" / "a5" / "doc.md"
        inside_target.parent.mkdir(parents=True)
        inside_target.write_text("x", encoding="utf-8")
        (inside_root / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "3.0.0"\n',
            encoding="utf-8",
        )
        assert (
            skills_drift._linked_checkout_version(self._link(tmp_path, inside_target))
            == "3.0.0"
        )

        outside_root = tmp_path / "outside"
        outside_target = (
            outside_root / "b1" / "b2" / "b3" / "b4" / "b5" / "b6" / "doc.md"
        )
        outside_target.parent.mkdir(parents=True)
        outside_target.write_text("x", encoding="utf-8")
        (outside_root / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "3.0.0"\n',
            encoding="utf-8",
        )
        other_home = tmp_path / "home2"
        other_home.mkdir()
        link = other_home / "doc.md"
        link.symlink_to(outside_target)
        assert skills_drift._linked_checkout_version(link) is None
