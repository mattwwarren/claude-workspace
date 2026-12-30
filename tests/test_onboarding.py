"""Tests for cw.onboarding — agent-onboarding helpers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw import onboarding
from cw.onboarding import (
    _CLAUDE_MD_MARKER,
    _SESSIONSTART_COMMAND,
    CW_ALLOWLIST_ENTRY,
    MergeDefault,
    MergeOutcome,
    git_common_dir,
    inspect_merge_setting,
    install_claude_md_snippet,
    install_cw_allowlist,
    install_sessionstart_hook,
    main_checkout_root,
    merge_value,
    register_mcp_servers,
    write_merge_default,
)
from tests import _git_sandbox
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.git_repos import add_bare_origin, git_in
from tests.test_prep_pr_finalize import _mod, _python

if TYPE_CHECKING:
    from collections.abc import Callable


# ---------------------------------------------------------------------------
# register_mcp_servers
# ---------------------------------------------------------------------------


class TestRegisterMcpServers:
    def test_happy_path_creates_mcp_json(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()

        changed = register_mcp_servers(workspace, "my-client")

        assert changed is True
        mcp_path = workspace / ".mcp.json"
        assert mcp_path.exists()
        data = json.loads(mcp_path.read_text())
        servers = data["mcpServers"]
        assert "cw-queue-events" in servers
        assert "cw-pr-events" in servers

        q = servers["cw-queue-events"]
        assert q["command"] == "cw"
        assert "--client-id" in q["args"]
        assert "my-client" in q["args"]
        assert "CW_QUEUE_EVENTS_BASE_URL" in q["env"]

        p = servers["cw-pr-events"]
        assert p["command"] == "cw"
        assert "--client-id" in p["args"]
        assert "my-client" in p["args"]
        assert "CW_PR_EVENTS_BASE_URL" in p["env"]

    def test_idempotent_skip_if_present(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()

        # First call writes the entries.
        register_mcp_servers(workspace, "my-client")

        # Manually check initial content.
        mcp_path = workspace / ".mcp.json"
        first_content = mcp_path.read_text()

        # Second call must not change anything.
        changed = register_mcp_servers(workspace, "other-client")

        assert changed is False
        second_content = mcp_path.read_text()
        # Keys were not overwritten; client-id still points to first call's value.
        assert first_content == second_content

    def test_merges_into_existing_mcp_json(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        mcp_path = workspace / ".mcp.json"
        existing = {
            "mcpServers": {
                "other-server": {"command": "other", "args": [], "env": {}},
            }
        }
        mcp_path.write_text(json.dumps(existing))

        register_mcp_servers(workspace, "my-client")

        data = json.loads(mcp_path.read_text())
        assert "other-server" in data["mcpServers"]
        assert "cw-queue-events" in data["mcpServers"]
        assert "cw-pr-events" in data["mcpServers"]

    def test_absent_dir_still_creates_file(self, tmp_path: Path) -> None:
        # workspace itself doesn't need to exist for .mcp.json; but the parent
        # dir is created by register_mcp_servers when needed.  Here the
        # workspace dir exists (mkdir), so .mcp.json is created inside it.
        workspace = tmp_path / "deep" / "repo"
        workspace.mkdir(parents=True)

        register_mcp_servers(workspace, "x")

        assert (workspace / ".mcp.json").exists()

    def test_unparseable_mcp_json_refuses_with_manual_instruction(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Corrupt .mcp.json must not be overwritten; manual instruction emitted."""
        workspace = tmp_path / "repo"
        workspace.mkdir()
        mcp_path = workspace / ".mcp.json"
        corrupt = "{not valid json{{{"
        mcp_path.write_text(corrupt)

        changed = register_mcp_servers(workspace, "my-client")

        assert changed is False
        # File left untouched.
        assert mcp_path.read_text() == corrupt
        captured = capsys.readouterr()
        assert "left it unchanged" in captured.out
        assert "to mcpServers" in captured.out
        assert "manually" not in captured.out


# ---------------------------------------------------------------------------
# install_cw_allowlist
# ---------------------------------------------------------------------------


class TestInstallCwAllowlist:
    def test_happy_path_adds_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = tmp_path / "settings.json"
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        changed = install_cw_allowlist()

        assert changed is True
        data = json.loads(settings.read_text())
        assert CW_ALLOWLIST_ENTRY in data["permissions"]["allow"]

    def test_idempotent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = tmp_path / "settings.json"
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()
        changed = install_cw_allowlist()

        assert changed is False
        data = json.loads(settings.read_text())
        assert data["permissions"]["allow"].count(CW_ALLOWLIST_ENTRY) == 1

    def test_absent_file_creates_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = tmp_path / "subdir" / "settings.json"
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()

        assert settings.exists()
        data = json.loads(settings.read_text())
        assert CW_ALLOWLIST_ENTRY in data["permissions"]["allow"]

    def test_unparseable_json_echoes_manual_instruction_no_write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text("not-valid-json{{{")
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()

        # File must be unchanged (no write on parse failure).
        assert settings.read_text() == "not-valid-json{{{"
        captured = capsys.readouterr()
        assert "left it unchanged" in captured.out
        assert "permissions.allow" in captured.out
        assert "manually" not in captured.out

    def test_merges_into_existing_allow_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = tmp_path / "settings.json"
        existing = {"permissions": {"allow": ["Bash(git:*)", "Bash(gh:*)"]}}
        settings.write_text(json.dumps(existing))
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()

        data = json.loads(settings.read_text())
        allow = data["permissions"]["allow"]
        assert CW_ALLOWLIST_ENTRY in allow
        assert "Bash(git:*)" in allow
        assert "Bash(gh:*)" in allow


# ---------------------------------------------------------------------------
# install_sessionstart_hook
# ---------------------------------------------------------------------------


class TestInstallSessionstartHook:
    def test_happy_path_writes_hook(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()

        install_sessionstart_hook(workspace)

        settings_path = workspace / ".claude" / "settings.json"
        assert settings_path.exists()
        data = json.loads(settings_path.read_text())
        session_start = data["hooks"]["SessionStart"]
        commands = [
            h["command"] for item in session_start for h in item.get("hooks", [])
        ]
        assert _SESSIONSTART_COMMAND in commands

    def test_idempotent(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()

        install_sessionstart_hook(workspace)
        install_sessionstart_hook(workspace)

        settings_path = workspace / ".claude" / "settings.json"
        data = json.loads(settings_path.read_text())
        commands = [
            h["command"]
            for item in data["hooks"]["SessionStart"]
            for h in item.get("hooks", [])
        ]
        assert commands.count(_SESSIONSTART_COMMAND) == 1

    def test_existing_different_hooks_preserved(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_dir = workspace / ".claude"
        claude_dir.mkdir()
        settings_path = claude_dir / "settings.json"
        existing = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "",
                        "hooks": [{"type": "command", "command": "echo hello"}],
                    }
                ]
            }
        }
        settings_path.write_text(json.dumps(existing))

        install_sessionstart_hook(workspace)

        data = json.loads(settings_path.read_text())
        commands = [
            h["command"]
            for item in data["hooks"]["SessionStart"]
            for h in item.get("hooks", [])
        ]
        assert "echo hello" in commands
        assert _SESSIONSTART_COMMAND in commands

    def test_absent_dir_created(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        # .claude/ does NOT exist yet
        assert not (workspace / ".claude").exists()

        install_sessionstart_hook(workspace)

        assert (workspace / ".claude" / "settings.json").exists()


# ---------------------------------------------------------------------------
# install_claude_md_snippet
# ---------------------------------------------------------------------------


class TestInstallClaudeMdSnippet:
    def test_cw_schema_fails_writes_snippet_without_schema_lines(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Schema probe fails: snippet written, schema lines omitted, no warning."""
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_md = workspace / ".claude" / "CLAUDE.md"

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=1,
                stdout=b"",
                stderr=b"",
            )
            changed = install_claude_md_snippet(workspace)

        assert changed is True
        assert claude_md.exists()
        text = claude_md.read_text()
        assert _CLAUDE_MD_MARKER in text
        assert "cw Agent Integration" in text
        # Schema lines must NOT be present when probe failed.
        assert "cw schema" not in text
        # No warning emitted.
        captured = capsys.readouterr()
        assert captured.out == ""

    def test_cw_schema_succeeds_writes_snippet_with_schema_lines(
        self, tmp_path: Path
    ) -> None:
        """When cw schema list succeeds, snippet includes schema lines."""
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_md = workspace / ".claude" / "CLAUDE.md"

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=0,
                stdout=b"",
                stderr=b"",
            )
            changed = install_claude_md_snippet(workspace)

        assert changed is True
        assert claude_md.exists()
        text = claude_md.read_text()
        assert _CLAUDE_MD_MARKER in text
        assert "cw schema" in text
        assert "--json" in text

    def test_idempotent_marker_already_present(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_dir = workspace / ".claude"
        claude_dir.mkdir()
        claude_md = claude_dir / "CLAUDE.md"
        claude_md.write_text(f"# Existing\n\n{_CLAUDE_MD_MARKER}\nAlready here.\n")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=0,
                stdout=b"",
                stderr=b"",
            )
            changed = install_claude_md_snippet(workspace)

        assert changed is False
        # Content must be unchanged.
        assert claude_md.read_text().count(_CLAUDE_MD_MARKER) == 1

    def test_appends_marker_when_absent(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_dir = workspace / ".claude"
        claude_dir.mkdir()
        claude_md = claude_dir / "CLAUDE.md"
        claude_md.write_text("# My Project\n\nExisting content.\n")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=0,
                stdout=b"",
                stderr=b"",
            )
            install_claude_md_snippet(workspace)

        text = claude_md.read_text()
        assert _CLAUDE_MD_MARKER in text
        assert "cw Agent Integration" in text

    def test_creates_claude_md_when_absent(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=0,
                stdout=b"",
                stderr=b"",
            )
            install_claude_md_snippet(workspace)

        claude_md = workspace / ".claude" / "CLAUDE.md"
        assert claude_md.exists()
        assert _CLAUDE_MD_MARKER in claude_md.read_text()

    def test_creates_claude_dir_when_absent(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        assert not (workspace / ".claude").exists()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["cw", "schema", "list"],
                returncode=0,
                stdout=b"",
                stderr=b"",
            )
            install_claude_md_snippet(workspace)

        assert (workspace / ".claude" / "CLAUDE.md").exists()


class TestInstallSessionstartHookExtra:
    def test_corrupt_settings_file_preserved(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unreadable settings file must survive onboarding unchanged."""
        workspace = tmp_path / "repo"
        workspace.mkdir()
        claude_dir = workspace / ".claude"
        claude_dir.mkdir()
        settings_path = claude_dir / "settings.json"
        settings_path.write_text("{invalid json{{")

        # Must not raise
        install_sessionstart_hook(workspace)

        # Warning was emitted
        captured = capsys.readouterr()
        assert "left it unchanged" in captured.out
        assert settings_path.read_text() == "{invalid json{{"


# ---------------------------------------------------------------------------
# #2226 — cw init must never write a user-level Stop hook
# ---------------------------------------------------------------------------


class TestOnboardingNeverWritesUserLevelStopHook:
    """Regression guard: ``cw init`` touches ~/.claude/settings.json only for
    the ``Bash(cw:*)`` allowlist — never for hooks. The Stop hook is
    worktree-scoped (``<worktree>/.claude/settings.local.json``); a user-level
    copy costs an interpreter start on every turn of every Claude session.
    """

    def test_allowlist_on_fresh_settings_adds_no_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh settings.json gets permissions only, no hooks key."""
        settings = tmp_path / "settings.json"
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()

        data = json.loads(settings.read_text())
        assert "hooks" not in data

    def test_allowlist_on_existing_settings_adds_no_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Merging into an existing settings.json introduces no hooks key."""
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(gh:*)"]}}))
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", settings)

        install_cw_allowlist()

        data = json.loads(settings.read_text())
        assert "hooks" not in data

    def test_sessionstart_hook_never_touches_user_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """install_sessionstart_hook writes the workspace file, not ~/.claude."""
        user_settings = tmp_path / "user" / "settings.json"
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", user_settings)
        workspace = tmp_path / "repo"
        workspace.mkdir()

        install_sessionstart_hook(workspace)

        assert not user_settings.exists()
        data = json.loads((workspace / ".claude" / "settings.json").read_text())
        assert "Stop" not in data["hooks"]


def test_onboarding_preserves_invalid_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".claude/settings.json"
    path.parent.mkdir()
    monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", path)
    for payload in (
        b"\xff",
        b"[]",
        b'{"permissions":{"allow":false},"hooks":{"SessionStart":[null]}}',
    ):
        path.write_bytes(payload)
        assert not install_cw_allowlist()
        assert not install_sessionstart_hook(tmp_path)
        assert path.read_bytes() == payload


# ---------------------------------------------------------------------------
# on_write: the exact bytes, and silence when nothing changed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relpath", "helper"),
    [
        (".mcp.json", "register_mcp_servers"),
        ("home/settings.json", "install_cw_allowlist"),
        (".claude/settings.json", "install_sessionstart_hook"),
        (".claude/CLAUDE.md", "install_claude_md_snippet"),
    ],
)
def test_install_helpers_report_the_bytes_they_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relpath: str, helper: str
) -> None:
    monkeypatch.setattr(
        onboarding, "_CLAUDE_SETTINGS_PATH", tmp_path / "home" / "settings.json"
    )
    args = {
        "register_mcp_servers": (tmp_path, "my-client"),
        "install_cw_allowlist": (),
    }.get(helper, (tmp_path,))
    install = getattr(onboarding, helper)
    written: list[bytes] = []

    assert install(*args, on_write=written.append) is True
    assert written == [(tmp_path / relpath).read_bytes()]
    assert install(*args, on_write=written.append) is False
    assert len(written) == 1


# ---------------------------------------------------------------------------
# Merge default (ADR-0026)
# ---------------------------------------------------------------------------

CONFIG = ".claude/project-config.yaml"
FALSE = "pr:\n  auto_merge: false\n"
KEYLESS = "pr:\n  tool: gh\n"
#: Layouts whose common git dir is not ``<checkout>/.git``.
NO_MAIN_CHECKOUT = ["submodule", "separate-git-dir", "bare"]


def build_layout(layout: str, source: Path, tmp_path: Path) -> Path:
    """A path in a *layout* clone of *source* (which gets a bare origin)."""
    origin = add_bare_origin(source)
    if layout == "bare":
        path = tmp_path / "bare.git"
        _git_sandbox.run("clone", "--bare", str(origin), str(path), cwd=tmp_path)
        return path
    path = tmp_path / "work"
    if layout == "separate-git-dir":
        store = tmp_path / "store"
        store.mkdir()
        _git_sandbox.run(
            "clone",
            "--separate-git-dir",
            str(store / "repo.git"),
            str(origin),
            str(path),
            cwd=tmp_path,
        )
        return path
    assert layout == "submodule"
    parent = tmp_path / "super"
    parent.mkdir()
    git_in(parent, "init", "-b", "main")
    git_in(
        parent, "-c", "protocol.file.allow=always", "submodule", "add", str(origin), "s"
    )
    return parent / "s"


def _commit_config(repo: Path, content: str) -> None:
    _write_project_config_yaml(repo, content)
    git_in(repo, "add", CONFIG)
    git_in(repo, "commit", "-m", "merge setting")


def _inspect(path: Path, *, shared: bool = False, branch: str = "main") -> MergeDefault:
    return inspect_merge_setting(path, default_branch=branch, shared=shared)


class TestInspectMergeSetting:
    def test_fresh_repo_would_be_written(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        found = _inspect(repo)
        assert found.outcome is MergeOutcome.WRITTEN
        assert found.path == repo.resolve() / CONFIG
        assert not (repo / ".claude").exists()

    def test_shared_repo_is_existing(self, make_git_repo: Callable[..., Path]) -> None:
        found = _inspect(make_git_repo("repo"), shared=True)
        assert (found.outcome, found.value) == (MergeOutcome.EXISTING, "unset")

    @pytest.mark.parametrize("where", ["root", "linked-worktree"])
    def test_onboarding_marker_is_existing(
        self, make_git_repo: Callable[..., Path], where: str
    ) -> None:
        repo = make_git_repo("repo")
        path = repo
        if where == "linked-worktree":
            path = repo.parent / "wt"
            git_in(repo, "worktree", "add", "-b", "x", str(path))
        (path / ".claude").mkdir()
        (path / ".claude" / "CLAUDE.md").write_text(_CLAUDE_MD_MARKER)
        assert _inspect(path).outcome is MergeOutcome.EXISTING

    @pytest.mark.parametrize(
        ("content", "value"),
        [
            (FALSE, "false"),
            ("pr:\n  auto_merge: true\n", "true"),
            (KEYLESS, "unset"),
            ("", "unset"),
            ("pr: [x\n", "unreadable"),
            ("- a\n", "unreadable"),
            ("pr: text\n", "unreadable"),
            ("pr:\n  auto_merge: maybe\n", "unreadable"),
        ],
    )
    def test_config_file_is_existing_whatever_it_holds(
        self, make_git_repo: Callable[..., Path], content: str, value: str
    ) -> None:
        repo = make_git_repo("repo")
        _write_project_config_yaml(repo, content)
        found = _inspect(repo)
        assert (found.outcome, found.value) == (MergeOutcome.EXISTING, value)

    def test_undecodable_config_file_is_existing_and_unreadable(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        _write_project_config_yaml(repo, b"\xff\xfe")
        assert _inspect(repo).value == "unreadable"

    @pytest.mark.parametrize("via", ["origin-head", "named-branch", "no-origin"])
    def test_committed_config_is_existing(
        self, make_git_repo: Callable[..., Path], via: str
    ) -> None:
        repo = make_git_repo("repo")
        git_in(repo, "checkout", "-b", "develop")
        _commit_config(repo, FALSE)
        branch = "develop"
        if via != "no-origin":
            add_bare_origin(repo)
            # Only the tracking ref carries it from here on.
            git_in(repo, "reset", "--hard", "HEAD~1")
        if via == "origin-head":
            git_in(repo, "remote", "set-head", "origin", "develop")
            branch = "main"
        git_in(repo, "checkout", "main")
        found = _inspect(repo, branch=branch)
        assert (found.outcome, found.value) == (MergeOutcome.EXISTING, "false")

    @pytest.mark.parametrize("dangling", [False, True])
    def test_unset_or_dangling_origin_head_is_not_an_error(
        self, make_git_repo: Callable[..., Path], dangling: bool
    ) -> None:
        repo = make_git_repo("repo")
        add_bare_origin(repo)
        ref = "refs/remotes/origin/HEAD"
        git_in(repo, "symbolic-ref", ref, "refs/remotes/origin/gone")
        if not dangling:
            git_in(repo, "symbolic-ref", "--delete", ref)
        assert _inspect(repo).outcome is MergeOutcome.WRITTEN

    def test_unborn_branch_is_written(self, tmp_path: Path) -> None:
        repo = tmp_path / "unborn"
        repo.mkdir()
        git_in(repo, "init", "-b", "main")
        assert _inspect(repo).outcome is MergeOutcome.WRITTEN

    def test_dangling_symlink_fails(self, make_git_repo: Callable[..., Path]) -> None:
        repo = make_git_repo("repo")
        (repo / ".claude").mkdir()
        (repo / CONFIG).symlink_to("nowhere.yaml")
        found = _inspect(repo)
        assert found.outcome is MergeOutcome.FAILED
        assert "dangling symlink" in found.cause
        assert "Repair or remove" in found.fix

    def test_unreadable_marker_file_fails(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        (repo / ".claude" / "CLAUDE.md").mkdir(parents=True)
        found = _inspect(repo)
        assert found.outcome is MergeOutcome.FAILED
        assert "CLAUDE.md cannot be read" in found.cause

    def test_git_error_fails_with_gits_message(self, tmp_path: Path) -> None:
        found = _inspect(tmp_path)
        assert found.outcome is MergeOutcome.FAILED
        assert "not a git repository" in found.cause
        assert found.fix == "Repair the repository"
        assert main_checkout_root(tmp_path) is None
        assert git_common_dir(tmp_path) is None

    def test_git_that_does_not_run_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _absent(*_args: object, **_kwargs: object) -> object:
            raise FileNotFoundError

        monkeypatch.setattr(onboarding, "run_git", _absent)
        assert "did not run: FileNotFoundError" in _inspect(tmp_path).cause

    @pytest.mark.parametrize("layout", NO_MAIN_CHECKOUT)
    def test_layout_without_main_checkout_is_commit_first(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, layout: str
    ) -> None:
        source = make_git_repo("source")
        path = build_layout(layout, source, tmp_path)
        found = _inspect(path)
        assert found.outcome is MergeOutcome.COMMIT_FIRST
        assert "pr.auto_merge: false" in found.fix
        assert not list(tmp_path.rglob("project-config.yaml"))

        _commit_config(source, FALSE)
        git_in(source, "push", "origin", "main")
        refspec = "main:main" if layout == "bare" else "main"
        git_in(path, "fetch", "origin", refspec)
        assert _inspect(path).outcome is MergeOutcome.EXISTING

    def test_uncommitted_config_without_main_checkout_is_commit_first(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        path = build_layout("separate-git-dir", make_git_repo("source"), tmp_path)
        _write_project_config_yaml(path, FALSE)
        found = _inspect(path)
        assert found.outcome is MergeOutcome.COMMIT_FIRST
        assert str(path / CONFIG) in found.note
        assert "not read for the merge check" in found.note


@pytest.mark.parametrize("where", ["subdirectory", "linked-worktree"])
def test_write_root_is_main_checkout(
    make_git_repo: Callable[..., Path], where: str
) -> None:
    repo = make_git_repo("repo")
    path = repo / "src"
    if where == "subdirectory":
        path.mkdir()
    else:
        path = repo.parent / "wt"
        git_in(repo, "worktree", "add", "-b", "x", str(path))
    found = _inspect(path)
    assert found.path is not None
    write_merge_default(found.path, auto_merge=False)
    assert (repo / CONFIG).read_text() == FALSE

    fresh = repo.parent / "fresh"
    git_in(repo, "worktree", "add", "-b", "y", str(fresh))
    check = subprocess.run(
        [
            *_python(False),
            str(_mod.__file__),
            "check-merge-allowed",
            "--no-pr",
            "--repo-path",
            str(fresh),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (check.returncode, check.stdout) == (1, "false\n")


@pytest.mark.parametrize(
    "layout", ["plain", "subdirectory", "linked-worktree", *NO_MAIN_CHECKOUT]
)
def test_write_root_matches_merge_policy(
    make_git_repo: Callable[..., Path], tmp_path: Path, layout: str
) -> None:
    """cw writes where the gate reads; neither module can import the other."""
    repo = make_git_repo("repo")
    path = repo
    if layout == "subdirectory":
        path = repo / "src"
        path.mkdir()
    elif layout == "linked-worktree":
        path = repo.parent / "wt"
        git_in(repo, "worktree", "add", "-b", "x", str(path))
    elif layout != "plain":
        path = build_layout(layout, repo, tmp_path)
    merge_policy = sys.modules[_mod.merge_policy.__name__]
    source = merge_policy.main_checkout_config(path, _mod._bounded)

    root = main_checkout_root(path)

    if root is None:
        assert layout in NO_MAIN_CHECKOUT
        assert source.state == merge_policy.NOT_APPLICABLE
    else:
        assert source.state == merge_policy.ABSENT
        assert source.label == str(root / CONFIG)


def test_dot_git_repo_marked_bare_has_no_write_root(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = make_git_repo("repo")
    git_in(repo, "config", "core.bare", "true")
    assert main_checkout_root(repo) is None


@pytest.mark.parametrize("layout", ["separate-git-dir", "bare-dot-git"])
def test_linked_worktree_without_a_main_checkout_has_no_write_root(
    make_git_repo: Callable[..., Path], tmp_path: Path, layout: str
) -> None:
    repo = make_git_repo("repo")
    path = repo
    if layout == "separate-git-dir":
        path = build_layout(layout, repo, tmp_path)
    linked = tmp_path / "linked"
    git_in(path, "worktree", "add", "-b", "x", str(linked))
    if layout == "bare-dot-git":
        git_in(repo, "config", "core.bare", "true")
    assert main_checkout_root(linked) is None


def test_work_tree_away_from_its_git_dir_has_no_write_root(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    repo = make_git_repo("repo")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    git_in(repo, "config", "core.worktree", str(elsewhere))
    (elsewhere / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    assert main_checkout_root(elsewhere) is None


class TestWriteMergeDefault:
    @pytest.mark.parametrize("value", [True, False])
    def test_content_and_second_call(self, tmp_path: Path, value: bool) -> None:
        path = tmp_path / CONFIG
        first = write_merge_default(path, auto_merge=value)
        data = path.read_bytes()
        assert first.outcome is MergeOutcome.WRITTEN
        assert merge_value(data.decode()) == first.value == str(value).lower()
        second = write_merge_default(path, auto_merge=not value)
        assert (second.outcome, second.value) == (MergeOutcome.EXISTING, first.value)
        assert path.read_bytes() == data
