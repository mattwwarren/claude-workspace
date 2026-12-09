"""Tests for cw.native_daemon."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw.exceptions import ClaudeBinaryNotFoundError, CwError
from cw.native_daemon import (
    FakeNativeDaemonClient,
    RealNativeDaemonClient,
    WorkerHome,
    _is_native_surface_ref,
    daemon_worker_tmpdir_env,
    get_native_daemon_client,
    read_supervisor_needs,
    read_supervisor_resume_session_id,
    resolve_permission_mode,
    wait_for_roster_presence,
)
from cw.worktree import resolve_worker_tmpdir
from tests._git_sandbox import git
from tests._shared.claude_home_files import write_job_state
from tests._tool_fakes import (
    GhReply,
    fake_claude_cli,
    path_with_stub,
    prepend_to_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from tests._tool_fakes import RecordingShim

# Fixed-offset aware clock the ``_local_now`` seam is pinned to (#1409).
# Deliberately NOT ``freeze_time``: under freezegun
# ``datetime.now(UTC).astimezone()`` still resolves the HOST zone, so a
# freeze-only assertion would name a different UTC instant on a dev box than
# on a UTC CI runner (the #671/#1727 green-locally/red-in-CI class).
# 2026-09-20 is a Sunday, so ``resets Mon …`` lands on 2026-09-21.
_PINNED_LOCAL_NOW = datetime(2026, 9, 20, 10, 0, tzinfo=timezone(timedelta(hours=-4)))


class TestIsNativeSurfaceRef:
    def test_valid_8_char_hex(self) -> None:
        assert _is_native_surface_ref("abcd1234") is True
        assert _is_native_surface_ref("00000001") is True
        assert _is_native_surface_ref("deadbeef") is True

    def test_invalid_too_short(self) -> None:
        assert _is_native_surface_ref("abc1234") is False

    def test_invalid_too_long(self) -> None:
        assert _is_native_surface_ref("abcd12345") is False

    def test_invalid_non_hex_chars(self) -> None:
        assert _is_native_surface_ref("abcg1234") is False
        assert _is_native_surface_ref("impl-pane") is False

    def test_invalid_uppercase(self) -> None:
        assert _is_native_surface_ref("ABCD1234") is False


class _FakeCompleted:
    """Stand-in for subprocess.CompletedProcess used by patched subprocess.run."""

    def __init__(
        self, *, stdout: str = "", stderr: str = "", returncode: int = 0
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class TestRealNativeDaemonClientSpawnGitEnv:
    """spawn_bg must not leak GIT_* env vars into the worker subprocess."""

    def test_git_vars_stripped_from_subprocess_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GIT_DIR and GIT_INDEX_FILE must not appear in env passed to subprocess.run.

        Without the fix, spawn_bg passes no env= argument and the worker inherits
        the orchestrator's GIT_DIR / GIT_INDEX_FILE, misdirecting all git ops to
        the orchestrator's checkout (GitHub issue #766).
        """
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setenv("GIT_DIR", "/some/other/repo/.git")
        monkeypatch.setenv("GIT_INDEX_FILE", "/some/other/repo/.git/index")
        monkeypatch.setattr(subprocess, "run", fake_run)

        client = RealNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict), "spawn_bg must pass env= to subprocess.run"
        git_keys = [
            k for k in env if k.startswith("GIT_") and k != "GIT_TERMINAL_PROMPT"
        ]
        assert not git_keys, (
            f"unexpected GIT_* vars must be stripped; found: {git_keys}"
        )
        assert "PATH" in env, "non-GIT env vars must be preserved (PATH missing)"

    def test_gh_and_git_prompt_env_vars_injected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """spawn_bg must unconditionally set the four prompt-suppression vars.

        Without these, a dispatched worker's `gh`/`git` Bash calls can block on an
        interactive prompt (auth refresh, pager, update notifier) with no human to
        answer it — the worker hangs indefinitely inside the tool call (#979).
        """
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setattr(subprocess, "run", fake_run)

        client = RealNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict)
        assert env["GH_PROMPT_DISABLED"] == "1"
        assert env["GH_PAGER"] == "cat"
        assert env["GH_NO_UPDATE_NOTIFIER"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    def test_gh_prompt_env_vars_override_inherited_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The four vars must be unconditional overrides, not setdefault.

        A headless daemon worker must never inherit a value that could
        re-enable an interactive prompt.
        """
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setenv("GH_PROMPT_DISABLED", "0")
        monkeypatch.setenv("GH_PAGER", "less")
        monkeypatch.setenv("GH_NO_UPDATE_NOTIFIER", "0")
        monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
        monkeypatch.setattr(subprocess, "run", fake_run)

        client = RealNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict)
        assert env["GH_PROMPT_DISABLED"] == "1"
        assert env["GH_PAGER"] == "cat"
        assert env["GH_NO_UPDATE_NOTIFIER"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    def test_ci_env_var_not_injected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CI must NOT be set by spawn_bg — it can reshape other tools' behavior."""
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(subprocess, "run", fake_run)

        client = RealNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict)
        assert "CI" not in env, "CI must not be injected by spawn_bg"

    def test_pwd_overridden_with_worktree_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """env["PWD"] must equal str(cwd) passed to spawn_bg.

        subprocess.run(cwd=...) changes the child OS CWD but does NOT update
        $PWD.  Without the fix, $PWD still points to the orchestrator's main
        checkout; the Claude daemon uses $PWD as the project root, causing
        git ops to leak into the main checkout instead of the worker worktree
        (#766).
        """
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        worktree = tmp_path / "wt"
        worktree.mkdir()
        monkeypatch.setenv("PWD", "/some/other/checkout")
        monkeypatch.setattr(subprocess, "run", fake_run)

        client = RealNativeDaemonClient()
        client.spawn_bg(cwd=worktree, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict)
        assert env["PWD"] == str(worktree), (
            f"PWD must be overridden to str(cwd); got {env.get('PWD')!r}"
        )

    def test_supervisor_env_carries_no_worktree_scoped_tmpdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ``claude --bg`` env exports the neutral ``~/.cw/tmp`` (#2672).

        ``claude --bg`` does not forward the caller's env to the worker; the
        first spawn's env seeds the supervisor, and every later worker inherits
        it. A worktree-scoped value there leaks into every sibling worker, so
        the spawn env carries a worktree-independent dir instead -- and
        overrides an ambient sibling-worktree value, not ``setdefault``.
        """
        captured: dict[str, object] = {}

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            captured.update(kwargs)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        worktree = tmp_path / "wt"
        worktree.mkdir()
        sibling_scratch = str(tmp_path / "other-wt" / ".cw" / "tmp")
        for var in ("TMPDIR", "TMP", "TEMP"):
            monkeypatch.setenv(var, sibling_scratch)
        monkeypatch.setattr(subprocess, "run", fake_run)

        RealNativeDaemonClient().spawn_bg(cwd=worktree, prompt="x")

        env = captured.get("env")
        assert isinstance(env, dict)
        neutral = Path(env["TMPDIR"])
        assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == str(neutral)
        assert neutral == Path.home() / ".cw" / "tmp"
        for var in ("TMPDIR", "TMP", "TEMP"):
            assert not Path(env[var]).is_relative_to(worktree)
        assert neutral.is_dir()

    def test_live_roster_without_supervisor_pid_preserves_fallback_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A roster without supervisor identity cannot remove the fallback."""
        fallback = Path.home() / ".cw" / "tmp"
        fallback.mkdir(parents=True)
        marker = fallback / "active-worker-scratch"
        marker.write_text("keep", encoding="utf-8")
        roster = tmp_path / "roster.json"
        roster.write_text(
            json.dumps({"workers": {"worker": {"cwd": str(tmp_path / "wt")}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr("cw.native_daemon._ROSTER_PATH", roster)

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setattr(subprocess, "run", fake_run)
        RealNativeDaemonClient().spawn_bg(cwd=tmp_path / "wt", prompt="x")

        assert marker.read_text(encoding="utf-8") == "keep"

    def test_worker_scratch_dir_is_still_created_at_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``<cwd>/.cw/tmp`` exists after every spawn (#2672, #4154).

        The ``--settings`` env block every ``spawn_bg`` passes names this dir,
        so building that argument creates it, resume spawns included.
        """

        def fake_run(args: object, **kwargs: object) -> _FakeCompleted:
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        worktree = tmp_path / "wt"
        worktree.mkdir()
        monkeypatch.setattr(subprocess, "run", fake_run)

        RealNativeDaemonClient().spawn_bg(cwd=worktree, prompt="x")

        assert (worktree / ".cw" / "tmp").is_dir()


class TestDaemonWorkerTmpdirEnv:
    """daemon_worker_tmpdir_env: the worker's own scratch dir as a settings env."""

    def test_returns_exactly_the_three_vars_at_the_worktree_scratch_dir(
        self, tmp_path: Path
    ) -> None:
        env = daemon_worker_tmpdir_env(tmp_path)
        value = str(resolve_worker_tmpdir(tmp_path))
        assert env == {"TMPDIR": value, "TMP": value, "TEMP": value}

    def test_creates_the_dir(self, tmp_path: Path) -> None:
        daemon_worker_tmpdir_env(tmp_path)
        assert resolve_worker_tmpdir(tmp_path).is_dir()

    def test_is_idempotent(self, tmp_path: Path) -> None:
        first = daemon_worker_tmpdir_env(tmp_path)
        second = daemon_worker_tmpdir_env(tmp_path)
        assert first == second
        assert resolve_worker_tmpdir(tmp_path).is_dir()


def _claude_bg_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingShim:
    """The shared ``claude`` shim, answering ``--bg`` with a short id, on PATH."""
    shim = fake_claude_cli(
        tmp_path, default=GhReply(stdout="backgrounded · a1b2c3d4\n")
    )
    prepend_to_path(monkeypatch, shim.bin_dir)
    return shim


def _settings_env(argv: list[str]) -> dict[str, object]:
    """The ``env`` object of the ``--settings`` JSON in a recorded argv."""
    index = argv.index("--settings")
    settings: object = json.loads(argv[index + 1])
    assert isinstance(settings, dict)
    env: object = settings["env"]
    assert isinstance(env, dict)
    return env


class TestSpawnBgWorkerSettings:
    """#4154: every ``claude --bg`` carries the worker's TMPDIR as ``--settings``.

    Claude Code ignores TMPDIR/TMP/TEMP in a project settings file's ``env``
    block, so the value travels as an inline ``--settings`` JSON argument.
    """

    def test_settings_env_names_the_cwd_scratch_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shim = _claude_bg_shim(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        worktree.mkdir()

        assert RealNativeDaemonClient().spawn_bg(cwd=worktree, prompt="go") == (
            "a1b2c3d4"
        )

        (argv,) = shim.calls
        value = str(resolve_worker_tmpdir(worktree.resolve()))
        assert _settings_env(argv) == {"TMPDIR": value, "TMP": value, "TEMP": value}
        assert Path(value).is_dir()

    def test_two_cwds_get_two_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shim = _claude_bg_shim(tmp_path, monkeypatch)
        wt_a = tmp_path / "wt-a"
        wt_b = tmp_path / "wt-b"
        wt_a.mkdir()
        wt_b.mkdir()
        client = RealNativeDaemonClient()

        client.spawn_bg(cwd=wt_a, prompt="a")
        client.spawn_bg(cwd=wt_b, prompt="b")

        first, second = shim.calls
        assert _settings_env(first)["TMPDIR"] == str(wt_a.resolve() / ".cw" / "tmp")
        assert _settings_env(second)["TMPDIR"] == str(wt_b.resolve() / ".cw" / "tmp")

    def test_symlinked_cwd_is_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shim = _claude_bg_shim(tmp_path, monkeypatch)
        real = tmp_path / "wt-real"
        real.mkdir()
        link = tmp_path / "wt-link"
        link.symlink_to(real, target_is_directory=True)

        RealNativeDaemonClient().spawn_bg(cwd=link, prompt="go")

        (argv,) = shim.calls
        assert _settings_env(argv)["TMPDIR"] == str(real.resolve() / ".cw" / "tmp")

    def test_extra_args_follow_the_settings_pair_and_prompt_stays_last(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shim = _claude_bg_shim(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        worktree.mkdir()

        RealNativeDaemonClient().spawn_bg(
            cwd=worktree,
            prompt="the prompt",
            extra_args=["--disallowed-tools", "Bash(git push:*)", "WebFetch"],
        )

        (argv,) = shim.calls
        assert argv[:4] == ["--bg", "--permission-mode", "auto", "--settings"]
        assert "TMPDIR" in _settings_env(argv)
        assert argv[5:] == [
            "--disallowed-tools",
            "Bash(git push:*)",
            "WebFetch",
            "the prompt",
        ]

    def test_empty_prompt_leaves_settings_json_last(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shim = _claude_bg_shim(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        worktree.mkdir()

        RealNativeDaemonClient().spawn_bg(cwd=worktree, prompt="")

        (argv,) = shim.calls
        assert argv[-2] == "--settings"
        assert _settings_env(argv)["TMPDIR"] == str(worktree.resolve() / ".cw" / "tmp")

    def test_scratch_files_stay_out_of_a_checkout_with_no_cw_ignore_rule(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """A clone cw never made a worktree in has no ``.cw/`` exclude entry."""
        _claude_bg_shim(tmp_path, monkeypatch)
        repo = make_git_repo("client")
        client = RealNativeDaemonClient()

        client.spawn_bg(cwd=repo, prompt="go")
        client.spawn_bg(cwd=repo, prompt="again")
        (resolve_worker_tmpdir(repo) / "dump.log").write_text("x", encoding="utf-8")

        assert git(repo, "status", "--porcelain") == ""


@pytest.fixture
def pinned_local_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Pin ``cw.native_daemon._local_now`` to a fixed-offset aware instant.

    ``_usage_limit_error`` must call ``_local_now()`` as a module global for
    this patch to reach it. Single-file use, so it lives here rather than in
    ``conftest.py``.
    """
    monkeypatch.setattr("cw.native_daemon._local_now", lambda: _PINNED_LOCAL_NOW)
    return _PINNED_LOCAL_NOW


class TestRealNativeDaemonClientSpawn:
    """spawn_bg shells out to claude --bg and parses the short id."""

    def test_parses_short_id_from_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, object] = {}

        def fake_run(args: Sequence[str], **kwargs: object) -> _FakeCompleted:
            captured["args"] = list(args)
            captured["cwd"] = kwargs.get("cwd")
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        worktree = tmp_path / "wt"
        worktree.mkdir()

        short_id = client.spawn_bg(cwd=worktree, prompt="do it")

        assert short_id == "a1b2c3d4"
        args = captured["args"]
        assert isinstance(args, list)
        assert args[:4] == ["claude", "--bg", "--permission-mode", "auto"]
        assert args[4] == "--settings"
        assert args[6] == "do it"
        assert captured["cwd"] == worktree

    def test_parses_short_id_from_ansi_coded_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression #203: Claude Code 2.1.150 wraps the short id in CSI SGR.

        Real captured output from claude --bg on 2026-05-23::

            'backgrounded \xc2\xb7 \\x1b[36m7719118f\\x1b[39m\\n'
            '\\x1b[2m  claude agents    list sessions\\x1b[22m\\n'
            ...

        The parser must strip ANSI escapes before searching, otherwise the
        ``\\x1b[36m`` between ``\xc2\xb7`` and the hex id breaks the match.
        """
        ansi_stdout = (
            "backgrounded · \x1b[36m7719118f\x1b[39m\n"
            "\x1b[2m  claude agents             list sessions\x1b[22m\n"
            "\x1b[2m  claude attach 7719118f    open in this terminal\x1b[22m\n"
            "\x1b[2m  claude logs 7719118f      show recent output\x1b[22m\n"
            "\x1b[2m  claude stop 7719118f      stop this session\x1b[22m\n"
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_, **__: _FakeCompleted(stdout=ansi_stdout),
        )
        client = RealNativeDaemonClient()

        assert client.spawn_bg(cwd=tmp_path, prompt="x") == "7719118f"

    def test_missing_short_id_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_, **__: _FakeCompleted(stdout="unexpected output"),
        )
        client = RealNativeDaemonClient()
        with pytest.raises(CwError, match="recognizable session id"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_missing_binary_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            msg = "no claude"
            raise FileNotFoundError(msg)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(
            ClaudeBinaryNotFoundError, match="claude binary not on PATH"
        ) as excinfo:
            client.spawn_bg(cwd=tmp_path, prompt="x")
        assert isinstance(excinfo.value, CwError)
        assert isinstance(excinfo.value.__cause__, FileNotFoundError)

    def test_missing_executable_filename_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A FileNotFoundError naming the executable is the missing-binary case."""

        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise FileNotFoundError(2, "No such file or directory", "claude")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(
            ClaudeBinaryNotFoundError, match="claude binary not on PATH"
        ):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_missing_cwd_raises_plain_cwerror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A vanished worktree is a per-ticket fault: plain, charged CwError (#2722)."""
        missing = tmp_path / "gone"

        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise FileNotFoundError(2, "No such file or directory", str(missing))

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(CwError, match="working directory missing") as excinfo:
            client.spawn_bg(cwd=missing, prompt="x")
        assert type(excinfo.value) is CwError
        assert isinstance(excinfo.value.__cause__, FileNotFoundError)

    def test_missing_cwd_against_real_subprocess_is_not_typed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real ``subprocess.run`` reports a missing cwd as the filename.

        A stub ``claude`` on PATH makes the executable resolve, so the cwd is
        the only possible ENOENT. Without it, a host with no ``claude`` (CI)
        raises the typed missing-binary error instead (#2722).
        """
        path_with_stub(
            monkeypatch, tmp_path, "claude", "#!/bin/sh\nexit 0\n", keep_existing=False
        )
        client = RealNativeDaemonClient()
        with pytest.raises(CwError) as excinfo:
            client.spawn_bg(cwd=tmp_path / "does-not-exist", prompt="x")
        assert type(excinfo.value) is CwError

    def test_missing_binary_with_valid_cwd_is_typed_against_real_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No ``claude`` on PATH and a real cwd: the typed missing-binary error.

        An empty PATH makes the executable the only possible ENOENT, so this
        pins the converse case independent of the host (#2722).
        """
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        monkeypatch.setenv("PATH", str(empty_dir))
        client = RealNativeDaemonClient()
        with pytest.raises(ClaudeBinaryNotFoundError):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_nonzero_exit_and_unparseable_stdout_stay_plain_cwerror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Guards against over-typing: only the missing binary is typed (#2722)."""

        def nonzero(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(2, ["claude"], output="", stderr="boom")

        client = RealNativeDaemonClient()
        monkeypatch.setattr(subprocess, "run", nonzero)
        with pytest.raises(CwError) as nonzero_exc:
            client.spawn_bg(cwd=tmp_path, prompt="x")
        assert type(nonzero_exc.value) is CwError

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_, **__: _FakeCompleted(stdout="unexpected output"),
        )
        with pytest.raises(CwError) as unparseable_exc:
            client.spawn_bg(cwd=tmp_path, prompt="x")
        assert type(unparseable_exc.value) is CwError

    def test_nonzero_exit_raises_cwerror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                returncode=2,
                cmd=["claude"],
                output="",
                stderr="boom",
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(CwError, match="claude --bg exited 2"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_usage_limit_calledprocesserror_raises_usage_limit_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CalledProcessError with usage-limit stderr raises UsageLimitError."""
        from cw.exceptions import UsageLimitError

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                1,
                ["claude"],
                output="",
                stderr="You've hit your session limit · resets 3:45pm",
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(UsageLimitError, match="usage limit"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_usage_limit_in_stdout_raises_usage_limit_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exits 0 but stdout contains usage-limit text instead of session id."""
        from cw.exceptions import UsageLimitError

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_, **__: _FakeCompleted(
                stdout="You've hit your weekly limit · resets Mon 12:00am"
            ),
        )
        client = RealNativeDaemonClient()
        with pytest.raises(UsageLimitError, match="usage limit"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    # #2220: usage-limit wordings that do not contain "hit". Derived from
    # strings in the installed claude binary, not from a captured spawn.
    @pytest.mark.parametrize(
        "raw",
        [
            "Usage limit reached",
            "Usage limit reached \u00b7 limit resets 3:45pm",
            "usage limit; resets 3:45pm, too far out to wait for",
        ],
    )
    def test_non_hit_usage_limit_variants_raise_usage_limit_error_from_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from cw.exceptions import UsageLimitError

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(UsageLimitError, match="usage limit"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_non_hit_usage_limit_variant_in_stdout_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.exceptions import UsageLimitError

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_a, **_kw: _FakeCompleted(
                stdout="usage limit; resets 3:45pm, too far out to wait for"
            ),
        )
        client = RealNativeDaemonClient()
        with pytest.raises(UsageLimitError, match="usage limit"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_non_hit_variant_carries_parsed_reset_at(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        from cw.exceptions import UsageLimitError

        raw = "Usage limit reached \u00b7 limit resets 3:45pm"

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == pinned_local_now.replace(hour=15, minute=45)

    def test_rate_limit_stderr_is_not_a_usage_limit_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.exceptions import UsageLimitError

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                1, ["claude"], output="", stderr="rate limit exceeded"
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(CwError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert not isinstance(exc_info.value, UsageLimitError)

    def test_disclaimer_not_accepted_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Uses FULL verified stderr from claude binary 2.1.150."""
        from cw.exceptions import DisclaimerNotAcceptedError

        full_stderr = (
            "--bg with bypassPermissions requires accepting the disclaimer first. "
            "Run `claude --dangerously-skip-permissions` once interactively."
        )

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                1, ["claude"], output="", stderr=full_stderr
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        with pytest.raises(DisclaimerNotAcceptedError, match="disclaimer"):
            client.spawn_bg(cwd=tmp_path, prompt="x")

    def test_disclaimer_error_message_contains_verbatim_ac_substring(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: error message must contain verbatim AC2 lowercase-r substring."""
        from cw.exceptions import DisclaimerNotAcceptedError

        full_stderr = (
            "--bg with bypassPermissions requires accepting the disclaimer first. "
            "Run `claude --dangerously-skip-permissions` once interactively."
        )

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                1, ["claude"], output="", stderr=full_stderr
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()
        exc_info: pytest.ExceptionInfo[DisclaimerNotAcceptedError]
        with pytest.raises(DisclaimerNotAcceptedError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")
        # Verbatim AC2 substring (lowercase 'r') must appear in the message.
        assert "run `claude --dangerously-skip-permissions` once" in str(exc_info.value)

    def test_spawn_bg_permission_mode_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """permission_mode override replaces _DEFAULT_PERMISSION_MODE in cmd."""
        captured: dict[str, object] = {}

        def fake_run(args: Sequence[str], **kwargs: object) -> _FakeCompleted:
            captured["args"] = list(args)
            return _FakeCompleted(stdout="backgrounded · a1b2c3d4\n")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        client.spawn_bg(
            cwd=tmp_path, prompt="do it", permission_mode="bypassPermissions"
        )

        args = captured["args"]
        assert isinstance(args, list)
        assert args[:4] == ["claude", "--bg", "--permission-mode", "bypassPermissions"]
        assert args[4] == "--settings"
        assert args[6] == "do it"

    # --- #1409: the raised UsageLimitError carries the parsed reset instant ---
    #
    # The usage-limit strings below derive from INTERACTIVE Claude transcript
    # wording, not from a captured ``claude --bg`` spawn-time message (plan
    # decision P1). The ANSI-wrapped variants are synthetic robustness cases,
    # labelled as such — not observations.

    def test_stderr_usage_limit_carries_parsed_reset_at(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        from cw.exceptions import UsageLimitError

        raw = "You've hit your session limit · resets 3:45pm"

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == pinned_local_now.replace(hour=15, minute=45)
        assert "usage limit" in str(exc_info.value)
        assert raw in str(exc_info.value)

    def test_stdout_usage_limit_carries_parsed_reset_at(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        from cw.exceptions import UsageLimitError

        raw = "You've hit your weekly limit · resets Mon 12:00am"
        monkeypatch.setattr(
            subprocess, "run", lambda *_a, **_kw: _FakeCompleted(stdout=raw)
        )
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == (
            pinned_local_now.replace(hour=0, minute=0) + timedelta(days=1)
        )
        # The `{proc.stdout!r}` message embedding is unchanged.
        assert repr(raw) in str(exc_info.value)

    def test_ansi_wrapped_stderr_still_parses(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        """Synthetic robustness case: the stderr branch does not pre-strip ANSI."""
        from cw.exceptions import UsageLimitError

        raw = "\x1b[31mYou've hit your session limit\x1b[39m · resets \x1b[36m3:45pm"

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == pinned_local_now.replace(hour=15, minute=45)

    def test_ansi_wrapped_stdout_still_parses(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        """Synthetic robustness case: same strip applied on the stdout branch."""
        from cw.exceptions import UsageLimitError

        raw = "\x1b[31mYou've hit your weekly limit\x1b[39m · resets \x1b[36m11pm"
        monkeypatch.setattr(
            subprocess, "run", lambda *_a, **_kw: _FakeCompleted(stdout=raw)
        )
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == pinned_local_now.replace(hour=23, minute=0)

    def test_unparseable_usage_limit_text_leaves_reset_at_none(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pinned_local_now: datetime,
    ) -> None:
        from cw.exceptions import UsageLimitError

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(
                1, ["claude"], output="", stderr="You've hit your 5-hour limit"
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at is None

    @pytest.mark.parametrize(
        ("branch", "raw"),
        [
            pytest.param(
                "stderr",
                "You've hit your session limit · resets 3:45pm",
                id="stderr-parsed",
            ),
            pytest.param(
                "stderr", "You've hit your 5-hour limit", id="stderr-unparsed"
            ),
            pytest.param(
                "stdout",
                "\x1b[36mYou've hit your weekly limit · resets Mon 12:00am",
                id="stdout-parsed-with-ansi",
            ),
            pytest.param(
                "stdout", "You've hit your 5-hour limit", id="stdout-unparsed"
            ),
        ],
    )
    def test_raw_spawn_message_logged_exactly_once_at_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        pinned_local_now: datetime,
        branch: str,
        raw: str,
    ) -> None:
        """P1 binding: one WARNING record per raise, raw text verbatim as ``%r``.

        The record carries the PRE-ANSI-strip subprocess text, so an escape
        sequence sitting between ``resets`` and the time is visible in the
        sample. ``%r`` renders ESC as the four characters ``\\x1b``, hence the
        ``repr(raw) in ...`` assertion rather than a ``"\\x1b" in caplog.text``.
        """
        from cw.exceptions import UsageLimitError

        if branch == "stderr":

            def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
                raise subprocess.CalledProcessError(
                    1, ["claude"], output="", stderr=raw
                )

            monkeypatch.setattr(subprocess, "run", fake_run)
        else:
            monkeypatch.setattr(
                subprocess, "run", lambda *_a, **_kw: _FakeCompleted(stdout=raw)
            )

        client = RealNativeDaemonClient()
        with (
            caplog.at_level(logging.WARNING, logger="cw.native_daemon"),
            pytest.raises(UsageLimitError),
        ):
            client.spawn_bg(cwd=tmp_path, prompt="x")

        records = [
            r
            for r in caplog.records
            if r.name == "cw.native_daemon" and r.levelno == logging.WARNING
        ]
        assert len(records) == 1
        assert repr(raw) in records[0].getMessage()

    def test_local_now_is_timezone_aware(self) -> None:
        """R1 contract: the host-local clock seam never yields a naive instant."""
        from cw.native_daemon import _local_now

        assert _local_now().utcoffset() is not None

    def test_raw_spawn_message_log_is_bounded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        pinned_local_now: datetime,
    ) -> None:
        """Review round 1: `exc.stderr` has no size bound; the log line does.

        Reuses ``cw._text._bounded`` (tail-kept, 4000 chars), the same
        convention ``codex_runner`` logs excerpts under.
        """
        from cw.exceptions import UsageLimitError
        from cw.executor_diagnostics import _EXCERPT_LIMIT

        raw = "x" * (_EXCERPT_LIMIT * 3) + "You've hit your session limit"

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        with (
            caplog.at_level(logging.WARNING, logger="cw.native_daemon"),
            pytest.raises(UsageLimitError),
        ):
            client.spawn_bg(cwd=tmp_path, prompt="x")

        message = caplog.records[0].getMessage()
        assert len(message) < len(raw)
        assert "chars omitted" in message
        # The tail is what carries the limit phrasing this log exists to sample.
        assert "You've hit your session limit" in message

    def test_raw_spawn_message_log_is_redacted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        pinned_local_now: datetime,
    ) -> None:
        """Captured subprocess output may carry a token; the log must not."""
        from cw.exceptions import UsageLimitError

        secret = "ghp_" + "a" * 36
        raw = f"Authorization: Bearer {secret}\nYou've hit your session limit"

        def fake_run(*_a: object, **_kw: object) -> _FakeCompleted:
            raise subprocess.CalledProcessError(1, ["claude"], output="", stderr=raw)

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = RealNativeDaemonClient()

        with (
            caplog.at_level(logging.WARNING, logger="cw.native_daemon"),
            pytest.raises(UsageLimitError),
        ):
            client.spawn_bg(cwd=tmp_path, prompt="x")

        message = caplog.records[0].getMessage()
        assert secret not in message
        assert "<redacted>" in message
        assert "You've hit your session limit" in message


class TestHostTimezoneDst:
    """#1409 review round 1: resolve the offset at the RESET's date, not now's.

    ``datetime.now(UTC).astimezone()`` flattens the host zone to whatever fixed
    offset is in effect at this instant. Applying that frozen offset to a wall
    clock on the far side of a DST transition lands an hour off — and for a
    spring-forward it lands an hour LATE, which lengthens the back-off window
    (the unsafe direction: dispatch stays parked past the real reset).

    Every case here sets ``TZ`` explicitly and reads it back through
    :func:`cw.native_daemon._host_timezone`, which consults the environment
    variable itself rather than libc. No ``tzset`` and no host-zone dependency:
    the assertions hold identically on a UTC CI runner and on a dev box in any
    zone. US DST transitions used: 2026-03-08 (spring forward) and 2026-11-01
    (fall back); 2026-03-07 and 2026-10-31 are both Saturdays.
    """

    def test_host_timezone_keeps_dst_rules(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.native_daemon import _host_timezone

        monkeypatch.setenv("TZ", "America/New_York")
        tz = _host_timezone()

        assert datetime(2026, 1, 15, 12, tzinfo=tz).utcoffset() == timedelta(hours=-5)
        assert datetime(2026, 7, 15, 12, tzinfo=tz).utcoffset() == timedelta(hours=-4)

    def test_host_timezone_falls_back_for_a_non_iana_tz_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A POSIX-style or bogus ``TZ`` degrades, it never raises."""
        from cw.native_daemon import _host_timezone

        monkeypatch.setenv("TZ", "Not/AZone")

        resolved = datetime(2026, 7, 15, 12, tzinfo=_host_timezone())

        assert resolved.utcoffset() is not None

    def test_host_timezone_falls_back_to_the_flat_offset_as_a_last_resort(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No usable TZ and no readable tz database still yields a zone.

        The last resort is the pre-#1409 flattened offset — worse for a
        DST-crossing reset, but never a crash and never a naive instant.
        """
        import cw.native_daemon

        monkeypatch.delenv("TZ", raising=False)
        monkeypatch.setattr(
            cw.native_daemon, "_LOCALTIME_PATH", tmp_path / "absent-localtime"
        )

        resolved = datetime(2026, 7, 15, 12, tzinfo=cw.native_daemon._host_timezone())

        assert resolved.utcoffset() is not None

    def test_local_now_resolves_through_the_host_zone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from freezegun import freeze_time

        from cw.native_daemon import _local_now

        monkeypatch.setenv("TZ", "America/New_York")
        with freeze_time("2026-03-07 15:00:00"):
            now = _local_now()

        assert now.utcoffset() == timedelta(hours=-5)
        assert (now.hour, now.minute) == (10, 0)

    def test_spring_forward_reset_resolves_at_the_target_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Sunday reset read on Saturday uses EDT (-04:00), not Saturday's EST.

        The flattened-offset version of this produced 15:00Z — one hour later
        than the real reset, so dispatch would stay parked an extra hour.
        """
        from freezegun import freeze_time

        from cw.native_daemon import _usage_limit_error

        monkeypatch.setenv("TZ", "America/New_York")
        raw = "You've hit your weekly limit · resets Sun 10:00am"

        with freeze_time("2026-03-07 15:00:00"):  # 10:00 Saturday, EST
            err = _usage_limit_error("usage limit", raw)

        assert err.reset_at == datetime(2026, 3, 8, 14, 0, tzinfo=UTC)

    def test_fall_back_ambiguous_hour_takes_the_later_instant(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """01:30 happens twice on 2026-11-01; the second one is the safe pick.

        Picking the first (EDT, 05:30Z) would reopen the spawn gate an hour
        before the limit actually lifts, and the re-hit costs a real attempt.
        """
        from freezegun import freeze_time

        from cw.native_daemon import _usage_limit_error

        monkeypatch.setenv("TZ", "America/New_York")
        raw = "You've hit your weekly limit · resets Sun 1:30am"

        with freeze_time("2026-10-31 14:00:00"):  # 10:00 Saturday, EDT
            err = _usage_limit_error("usage limit", raw)

        assert err.reset_at == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)


class TestRealNativeDaemonClientRoster:
    """list_live_session_short_ids reads roster.json."""

    def test_returns_worker_keys(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(
            json.dumps(
                {
                    "workers": {
                        "aaaa1111": {"pid": 1},
                        "bbbb2222": {"pid": 2},
                    }
                }
            )
        )
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == {"aaaa1111", "bbbb2222"}

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        client = RealNativeDaemonClient(roster_path=tmp_path / "nope.json")
        assert client.list_live_session_short_ids() == set()

    def test_malformed_json_returns_empty(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text("{not json")
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == set()

    def test_workers_not_a_dict_returns_empty(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": ["a", "b"]}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == set()


class TestRealNativeDaemonClientWorkerCwds:
    """list_live_worker_cwds: which worktrees live daemon workers are homed on.

    Unlike ``list_live_session_short_ids`` (fail-open: unreadable -> empty), this
    is consumed by a mutation guard, so it fails closed: ``None`` means "could
    not tell", and only an absent roster (no daemon ever ran) is an empty set.
    """

    def test_returns_worker_cwds(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(
            json.dumps(
                {
                    "workers": {
                        "aaaa1111": {"pid": 1, "cwd": "/wt/one"},
                        "bbbb2222": {"pid": 2, "cwd": "/wt/two"},
                        "cccc3333": {"pid": 3, "cwd": "/wt/one"},
                    }
                }
            )
        )
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_cwds() == frozenset(
            {Path("/wt/one"), Path("/wt/two")}
        )

    def test_empty_workers_returns_empty_set(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_cwds() == frozenset()

    def test_absent_roster_returns_empty_set(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = RealNativeDaemonClient(roster_path=tmp_path / "nope.json")
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_cwds() == frozenset()
        assert caplog.records == []

    def test_invalid_json_returns_none_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text("{not json")
        client = RealNativeDaemonClient(roster_path=roster)
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_cwds() is None
        assert any("not valid JSON" in r.getMessage() for r in caplog.records)

    def test_invalid_utf8_returns_none_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # ``read_text(encoding="utf-8")`` raises UnicodeDecodeError -- a
        # ValueError, NOT an OSError or JSONDecodeError -- on invalid bytes. It
        # must read as "cannot determine" (None), never escape the reader (#2213).
        roster = tmp_path / "roster.json"
        roster.write_bytes(b'{"workers": {"aaaa1111": {"cwd": "/wt/\xff\xfe"}}}')
        client = RealNativeDaemonClient(roster_path=roster)
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_cwds() is None
        assert any("unreadable" in r.getMessage() for r in caplog.records)

    def test_short_ids_fail_open_on_invalid_utf8(self, tmp_path: Path) -> None:
        """The same shared parser: the liveness view stays fail-open."""
        roster = tmp_path / "roster.json"
        roster.write_bytes(b"\xff\xfe\x00 not utf-8")
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == set()

    def test_non_enoent_oserror_returns_none_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A directory at the roster path: read_text raises IsADirectoryError, an
        # OSError that is NOT FileNotFoundError.
        roster = tmp_path / "roster.json"
        roster.mkdir()
        client = RealNativeDaemonClient(roster_path=roster)
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_cwds() is None
        assert any("unreadable" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"workers": ["a", "b"]}, id="workers-list"),
            pytest.param({"proto": 1}, id="workers-missing"),
            pytest.param(["not", "a", "dict"], id="top-level-list"),
            pytest.param({"workers": {"aaaa1111": "not-a-dict"}}, id="entry-not-dict"),
            pytest.param({"workers": {"aaaa1111": {"pid": 1}}}, id="entry-no-cwd"),
            pytest.param({"workers": {"aaaa1111": {"cwd": ""}}}, id="entry-empty-cwd"),
            pytest.param({"workers": {"aaaa1111": {"cwd": 7}}}, id="entry-int-cwd"),
            pytest.param(
                {"workers": {"aaaa1111": {"cwd": "/wt/ok"}, "bbbb2222": {"pid": 2}}},
                id="one-good-one-bad",
            ),
        ],
    )
    def test_malformed_shape_returns_none(
        self, tmp_path: Path, payload: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps(payload))
        client = RealNativeDaemonClient(roster_path=roster)
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_cwds() is None
        assert caplog.records  # the failure is not silent

    def test_short_ids_and_cwds_share_one_parser(self, tmp_path: Path) -> None:
        """Both views read the same file through the same loader, so they can
        never disagree about what the roster says."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"aaaa1111": {"cwd": "/wt/one"}}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == {"aaaa1111"}
        assert client.list_live_worker_cwds() == frozenset({Path("/wt/one")})

    def test_short_ids_still_fail_open_on_unreadable_roster(
        self, tmp_path: Path
    ) -> None:
        roster = tmp_path / "roster.json"
        roster.mkdir()
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == set()

    def test_short_ids_tolerate_entries_without_cwd(self, tmp_path: Path) -> None:
        """The liveness view only needs the keys: a cwd-less entry is a live
        worker for reconcile even though it makes the cwd view fail closed."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"aaaa1111": {"pid": 1}}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids() == {"aaaa1111"}
        assert client.list_live_worker_cwds() is None


def _observed_worker() -> dict[str, object]:
    """One roster worker entry, copied from a live ``roster.json`` and redacted.

    The shape (keys, nesting, value types, ``dispatch.env == {}``) is observed
    from claude 2.1.296's roster, not authored; ``rvAuth``/``ptyAuth`` are
    dummy values, ids/paths/sockets are placeholders. ``procStart`` is field
    22 (starttime) of ``/proc/<pid>/stat``, hence a string of digits (#2672).

    The ``"--settings"`` flag followed by its inline JSON string in
    ``dispatch.respawnFlags`` was observed on claude 2.1.340 (the rest of the
    entry is from 2.1.296), with values redacted (#4154). Its position within
    the list is not asserted.
    """
    settings_tmpdir = "/wt/dev-0000/.cw/tmp"
    settings_json = json.dumps(
        {
            "env": {
                "TMPDIR": settings_tmpdir,
                "TMP": settings_tmpdir,
                "TEMP": settings_tmpdir,
            }
        }
    )
    return {
        "pid": 3894201,
        "procStart": "77143177",
        "sessionId": "00000000-0000-4000-8000-000000000000",
        "rendezvousSock": "/run/redacted/rv/44ab3d1b.sock",
        "ptySock": "/run/redacted/pty/00000000.pty.sock",
        "cliVersion": "2.1.296",
        "startedAt": 1760000000000,
        "attempt": 1,
        "cwd": "/wt/dev-0000",
        "dispatch": {
            "proto": 1,
            "short": "44ab3d1b",
            "nonce": "redacted",
            "sessionId": "00000000-0000-4000-8000-000000000000",
            "createdAt": 1760000000000,
            "source": "shell",
            "cwd": "/wt/dev-0000",
            "launch": {
                "mode": "prompt",
                "args": ["--session-id", "00000000-0000-4000-8000-000000000000"],
                "restoresTranscript": False,
            },
            "env": {},
            "isolation": "none",
            "respawnFlags": [
                "--permission-mode",
                "auto",
                "--settings",
                settings_json,
            ],
            "seed": {"intent": "/auto-dev-impl 0000 --headless"},
        },
        "decModes": [2004, 2031, 1004, 1000, 1002, 1003, 1006],
        "rvAuth": "dummy-rv-auth",
        "ptyAuth": "dummy-pty-auth",
        "replPid": 3894202,
        "replProcStart": "77143180",
    }


class TestRealNativeDaemonClientWorkerHomes:
    """list_live_worker_homes: (short id, cwd) pairs for #2480's surface_ref match."""

    def test_returns_short_id_and_cwd_pairs(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(
            json.dumps(
                {
                    "workers": {
                        "aaaa1111": {"pid": 1, "cwd": "/wt/one"},
                        "bbbb2222": {"pid": 2, "cwd": "/wt/two"},
                    }
                }
            )
        )
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_homes() == frozenset(
            {
                WorkerHome("aaaa1111", Path("/wt/one"), 1, None),
                WorkerHome("bbbb2222", Path("/wt/two"), 2, None),
            }
        )

    def test_populates_pid_and_proc_start_from_observed_entry(
        self, tmp_path: Path
    ) -> None:
        """``pid``/``procStart`` ride along for the worker-tmpdir-scope check."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": _observed_worker()}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_homes() == frozenset(
            {
                WorkerHome(
                    "44ab3d1b",
                    Path("/wt/dev-0000"),
                    3894201,
                    "77143177",
                    1760000000000,
                    "/wt/dev-0000/.cw/tmp",
                )
            }
        )

    def test_pid_and_proc_start_none_when_absent(self, tmp_path: Path) -> None:
        entry = _observed_worker()
        del entry["pid"]
        del entry["procStart"]
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": entry}}))
        (home,) = RealNativeDaemonClient(roster_path=roster).list_live_worker_homes()
        assert home.pid is None
        assert home.proc_start is None

    @pytest.mark.parametrize(
        ("pid", "proc_start"),
        [
            pytest.param(True, 77143177, id="bool-pid-int-procstart"),
            pytest.param("3894201", None, id="str-pid-null-procstart"),
            pytest.param(3894201.0, ["77143177"], id="float-pid-list-procstart"),
        ],
    )
    def test_invalid_pid_or_proc_start_yields_none(
        self, tmp_path: Path, pid: object, proc_start: object
    ) -> None:
        """A wrong-typed value degrades to None; the cwd view does not fail."""
        entry = _observed_worker()
        entry["pid"] = pid
        entry["procStart"] = proc_start
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": entry}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_homes() == frozenset(
            {
                WorkerHome(
                    "44ab3d1b",
                    Path("/wt/dev-0000"),
                    None,
                    None,
                    1760000000000,
                    "/wt/dev-0000/.cw/tmp",
                )
            }
        )

    def test_started_at_ms_none_when_absent(self, tmp_path: Path) -> None:
        """#2670: an entry with no ``startedAt`` yields None, not a failed read."""
        entry = _observed_worker()
        del entry["startedAt"]
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": entry}}))
        client = RealNativeDaemonClient(roster_path=roster)
        homes = client.list_live_worker_homes()
        assert homes is not None
        assert [h.started_at_ms for h in homes] == [None]

    @pytest.mark.parametrize(
        "started",
        [True, "1760000000000", 1760000000000.0, 0, -5, None, [1]],
        ids=["bool", "str", "float", "zero", "negative", "null", "list"],
    )
    def test_invalid_started_at_yields_none(
        self, tmp_path: Path, started: object
    ) -> None:
        """#2670: a wrong-typed or non-positive ``startedAt`` degrades to None
        and does not fail the roster read."""
        entry = _observed_worker()
        entry["startedAt"] = started
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": entry}}))
        client = RealNativeDaemonClient(roster_path=roster)
        homes = client.list_live_worker_homes()
        assert homes is not None
        assert [h.started_at_ms for h in homes] == [None]
        assert client.list_live_worker_cwds() == frozenset({Path("/wt/dev-0000")})

    def test_absent_roster_returns_empty_set(self, tmp_path: Path) -> None:
        client = RealNativeDaemonClient(roster_path=tmp_path / "nope.json")
        assert client.list_live_worker_homes() == frozenset()

    def test_settings_tmpdir_read_from_observed_respawn_flags(
        self, tmp_path: Path
    ) -> None:
        """#4154: the ``--settings`` env TMPDIR rides along for the doctor check."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": _observed_worker()}}))
        (home,) = RealNativeDaemonClient(roster_path=roster).list_live_worker_homes()
        assert home.settings_tmpdir == "/wt/dev-0000/.cw/tmp"

    @staticmethod
    def _settings_tmpdirs(tmp_path: Path, entry: dict[str, object]) -> list[str | None]:
        """Parse a one-entry roster; the read must not fail closed."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"44ab3d1b": entry}}))
        homes = RealNativeDaemonClient(roster_path=roster).list_live_worker_homes()
        assert homes is not None
        assert [h.cwd for h in homes] == [Path("/wt/dev-0000")]
        return [h.settings_tmpdir for h in homes]

    @pytest.mark.parametrize(
        "dispatch",
        [
            pytest.param(None, id="no-dispatch"),
            pytest.param(["--settings", "{}"], id="dispatch-not-object"),
        ],
    )
    def test_unusable_dispatch_yields_none(
        self, tmp_path: Path, dispatch: object
    ) -> None:
        entry = _observed_worker()
        if dispatch is None:
            del entry["dispatch"]
        else:
            entry["dispatch"] = dispatch
        assert self._settings_tmpdirs(tmp_path, entry) == [None]

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param("--settings {}", id="flags-not-list"),
            pytest.param(["--permission-mode", "auto"], id="no-settings"),
            pytest.param(["--permission-mode", "--settings"], id="trailing-settings"),
            pytest.param(["--settings", {"env": {"TMPDIR": "/x"}}], id="non-string"),
            pytest.param(["--settings", "{not json"], id="invalid-json"),
            pytest.param(["--settings", json.dumps(["env"])], id="non-object"),
            pytest.param(
                ["--settings", json.dumps({"env": ["TMPDIR"]})], id="env-not-object"
            ),
            pytest.param(
                ["--settings", json.dumps({"env": {"TMPDIR": 7}})],
                id="tmpdir-not-string",
            ),
        ],
    )
    def test_unusable_respawn_flags_yield_none(
        self, tmp_path: Path, flags: object
    ) -> None:
        entry = _observed_worker()
        dispatch = entry["dispatch"]
        assert isinstance(dispatch, dict)
        dispatch["respawnFlags"] = flags
        assert self._settings_tmpdirs(tmp_path, entry) == [None]

    def test_malformed_entry_returns_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"aaaa1111": {"pid": 1}}}))
        client = RealNativeDaemonClient(roster_path=roster)
        with caplog.at_level("WARNING", logger="cw.native_daemon"):
            assert client.list_live_worker_homes() is None
        assert any("no usable cwd" in r.getMessage() for r in caplog.records)

    def test_cwds_view_is_a_projection_of_homes(self, tmp_path: Path) -> None:
        """list_live_worker_cwds and list_live_worker_homes share one parser
        (#2480), so they can never disagree about what the roster says."""
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"aaaa1111": {"cwd": "/wt/one"}}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_worker_cwds() == frozenset({Path("/wt/one")})
        assert client.list_live_worker_homes() == frozenset(
            {WorkerHome("aaaa1111", Path("/wt/one"))}
        )


class TestRealNativeDaemonClientShortIdsFailClosed:
    """list_live_session_short_ids_fail_closed: the requeue guard's view (#2275).

    Same split as ``list_live_worker_cwds`` (#2213): an absent roster is an
    empty set (no daemon, so no live sessions); an unreadable or malformed one
    is ``None`` ("cannot rule out a live session").
    """

    def test_returns_worker_keys(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.write_text(json.dumps({"workers": {"aaaa1111": {"pid": 1}}}))
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids_fail_closed() == {"aaaa1111"}

    def test_absent_roster_returns_empty_set(self, tmp_path: Path) -> None:
        client = RealNativeDaemonClient(roster_path=tmp_path / "nope.json")
        assert client.list_live_session_short_ids_fail_closed() == set()

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(b"{not json", id="invalid-json"),
            pytest.param(b"\xff\xfe\x00 not utf-8", id="invalid-utf8"),
            pytest.param(json.dumps({"workers": ["a"]}).encode(), id="workers-list"),
            pytest.param(json.dumps(["x"]).encode(), id="top-level-list"),
        ],
    )
    def test_malformed_roster_returns_none(self, tmp_path: Path, raw: bytes) -> None:
        roster = tmp_path / "roster.json"
        roster.write_bytes(raw)
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids_fail_closed() is None
        # The fail-open view over the same file is unchanged.
        assert client.list_live_session_short_ids() == set()

    def test_unreadable_roster_returns_none(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        roster.mkdir()
        client = RealNativeDaemonClient(roster_path=roster)
        assert client.list_live_session_short_ids_fail_closed() is None

    def test_roster_path_is_exposed(self, tmp_path: Path) -> None:
        roster = tmp_path / "roster.json"
        assert RealNativeDaemonClient(roster_path=roster).roster_path == roster


class TestRealNativeDaemonClientStop:
    """stop is best-effort and swallows expected failure modes."""

    def test_invokes_claude_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_run(args: Sequence[str], **kwargs: object) -> _FakeCompleted:
            captured["args"] = list(args)
            return _FakeCompleted()

        monkeypatch.setattr(subprocess, "run", fake_run)
        RealNativeDaemonClient().stop("deadbeef")
        assert captured["args"] == ["claude", "stop", "deadbeef"]

    def test_missing_binary_is_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise FileNotFoundError

        monkeypatch.setattr(subprocess, "run", fake_run)
        # Must not raise — best-effort cleanup.
        RealNativeDaemonClient().stop("deadbeef")

    def test_timeout_is_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(*_args: object, **_kwargs: object) -> _FakeCompleted:
            raise subprocess.TimeoutExpired(cmd=["claude"], timeout=10)

        monkeypatch.setattr(subprocess, "run", fake_run)
        RealNativeDaemonClient().stop("deadbeef")


class TestFakeNativeDaemonClient:
    """FakeNativeDaemonClient records calls and maintains a live set."""

    def test_spawn_records_and_returns_short_id(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        first = client.spawn_bg(cwd=tmp_path, prompt="a")
        second = client.spawn_bg(cwd=tmp_path, prompt="b")

        assert first != second
        assert len(first) == 8
        assert client.spawn_calls == [(tmp_path, "a"), (tmp_path, "b")]
        assert client.list_live_session_short_ids() == {first, second}

    def test_stop_drops_from_live_set(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        short_id = client.spawn_bg(cwd=tmp_path, prompt="x")
        client.stop(short_id)
        assert client.stop_calls == [short_id]
        assert client.list_live_session_short_ids() == set()

    def test_worker_cwds_track_live_spawns(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        first = client.spawn_bg(cwd=tmp_path / "one", prompt="a")
        client.spawn_bg(cwd=tmp_path / "two", prompt="b")
        assert client.list_live_worker_cwds() == frozenset(
            {tmp_path / "one", tmp_path / "two"}
        )
        client.stop(first)
        assert client.list_live_worker_cwds() == frozenset({tmp_path / "two"})

    def test_worker_cwds_exclude_unregistered_spawn(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        client.raise_unregistered = True
        client.spawn_bg(cwd=tmp_path, prompt="x")
        assert client.list_live_worker_cwds() == frozenset()

    def test_worker_cwds_none_when_roster_unreadable(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")
        client.roster_unreadable = True
        assert client.list_live_worker_cwds() is None

    def test_worker_homes_track_live_spawns(self, tmp_path: Path) -> None:
        from freezegun import freeze_time

        client = FakeNativeDaemonClient()
        spawned = datetime(2026, 3, 7, 15, tzinfo=UTC)
        stamp = int(spawned.timestamp() * 1000)
        with freeze_time(spawned):
            first = client.spawn_bg(cwd=tmp_path / "one", prompt="a")
            second = client.spawn_bg(cwd=tmp_path / "two", prompt="b")
        assert client.list_live_worker_homes() == frozenset(
            {
                WorkerHome(first, tmp_path / "one", None, None, stamp),
                WorkerHome(second, tmp_path / "two", None, None, stamp),
            }
        )
        client.stop(first)
        assert client.list_live_worker_homes() == frozenset(
            {WorkerHome(second, tmp_path / "two", None, None, stamp)}
        )

    def test_spawn_bg_stamps_started_at_and_seed_surfaces_it(
        self, tmp_path: Path
    ) -> None:
        """#2670: spawn_bg stamps the spawn instant (freezegun-controlled); a
        seeded worker surfaces the value it was given, and None by default."""
        from freezegun import freeze_time

        client = FakeNativeDaemonClient()
        spawned = datetime(2026, 3, 7, 15, tzinfo=UTC)
        with freeze_time(spawned):
            spawned_id = client.spawn_bg(cwd=tmp_path / "s", prompt="a")
        seeded_id = client.seed_live_worker(tmp_path / "x", started_at_ms=123)
        bare_id = client.seed_live_worker(tmp_path / "y")
        homes = client.list_live_worker_homes()
        assert homes is not None
        by_id = {h.short_id: h.started_at_ms for h in homes}
        assert by_id == {
            spawned_id: int(spawned.timestamp() * 1000),
            seeded_id: 123,
            bare_id: None,
        }

    def test_worker_homes_none_when_roster_unreadable(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        client.spawn_bg(cwd=tmp_path, prompt="x")
        client.roster_unreadable = True
        assert client.list_live_worker_homes() is None

    def test_seed_live_worker_surfaces_pid_and_proc_start(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        seeded = client.seed_live_worker(tmp_path / "one", pid=42, proc_start="777")
        bare = client.seed_live_worker(tmp_path / "two")
        assert client.list_live_worker_homes() == frozenset(
            {
                WorkerHome(seeded, tmp_path / "one", 42, "777"),
                WorkerHome(bare, tmp_path / "two", None, None),
            }
        )

    def test_seed_live_worker_surfaces_settings_tmpdir(self, tmp_path: Path) -> None:
        """#4154: a seeded ``--settings`` TMPDIR reaches the worker's home."""
        client = FakeNativeDaemonClient()
        seeded = client.seed_live_worker(tmp_path / "one", settings_tmpdir="/own/tmp")
        bare = client.seed_live_worker(tmp_path / "two")
        by_id = {home.short_id: home for home in client.list_live_worker_homes() or ()}
        assert by_id[seeded].settings_tmpdir == "/own/tmp"
        assert by_id[bare].settings_tmpdir is None

    def test_short_ids_fail_closed_none_when_roster_unreadable(
        self, tmp_path: Path
    ) -> None:
        """#2275: one flag drives every fail-closed roster view."""
        client = FakeNativeDaemonClient()
        short_id = client.spawn_bg(cwd=tmp_path, prompt="x")
        assert client.list_live_session_short_ids_fail_closed() == {short_id}
        client.roster_unreadable = True
        assert client.list_live_session_short_ids_fail_closed() is None
        assert isinstance(client.roster_path, Path)

    def test_raise_usage_limit_raises_before_counter(self, tmp_path: Path) -> None:
        """raise_usage_limit=True raises UsageLimitError before incrementing counter."""
        from cw.exceptions import UsageLimitError

        client = FakeNativeDaemonClient()
        client.raise_usage_limit = True
        with pytest.raises(UsageLimitError):
            client.spawn_bg(cwd=tmp_path, prompt="x")
        # Counter should not have been incremented — no slot consumed.
        assert client.spawn_calls == []
        assert client.list_live_session_short_ids() == set()

    def test_raise_usage_limit_false_by_default(self, tmp_path: Path) -> None:
        """raise_usage_limit defaults to False — normal spawn behavior."""
        client = FakeNativeDaemonClient()
        assert client.raise_usage_limit is False
        short_id = client.spawn_bg(cwd=tmp_path, prompt="x")
        assert len(short_id) == 8

    def test_usage_limit_reset_at_defaults_to_none(self, tmp_path: Path) -> None:
        """#1409: the injected reset instant is opt-in."""
        from cw.exceptions import UsageLimitError

        client = FakeNativeDaemonClient()
        client.raise_usage_limit = True

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert client.usage_limit_reset_at is None
        assert exc_info.value.reset_at is None
        assert str(exc_info.value) == "fake: usage limit"

    def test_usage_limit_reset_at_propagates_to_exception(self, tmp_path: Path) -> None:
        """#1409: tests inject reset_at directly, no message crafting needed."""
        from cw.exceptions import UsageLimitError

        reset_at = datetime(2026, 9, 20, 19, 45, tzinfo=timezone(timedelta(0)))
        client = FakeNativeDaemonClient()
        client.raise_usage_limit = True
        client.usage_limit_reset_at = reset_at

        exc_info: pytest.ExceptionInfo[UsageLimitError]
        with pytest.raises(UsageLimitError) as exc_info:
            client.spawn_bg(cwd=tmp_path, prompt="x")

        assert exc_info.value.reset_at == reset_at
        assert str(exc_info.value) == "fake: usage limit"


def test_get_native_daemon_client_returns_real_instance() -> None:
    assert isinstance(get_native_daemon_client(), RealNativeDaemonClient)


class TestWaitForRosterPresence:
    """The one bounded roster poller: spawn registration and stop confirmation."""

    def test_present_true_once_the_worker_is_live(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        short_id = client.seed_live_worker(tmp_path)

        assert wait_for_roster_presence(
            client, short_id, present=True, timeout=0.0, interval=0.0
        )

    def test_present_false_when_never_registered(self) -> None:
        client = FakeNativeDaemonClient()

        assert not wait_for_roster_presence(
            client, "deadbeef", present=True, timeout=0.0, interval=0.0
        )

    def test_absent_true_once_the_worker_is_stopped(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        short_id = client.seed_live_worker(tmp_path)
        client.stop(short_id)

        assert wait_for_roster_presence(
            client, short_id, present=False, timeout=0.0, interval=0.0
        )

    def test_absent_false_while_the_worker_is_still_live(self, tmp_path: Path) -> None:
        client = FakeNativeDaemonClient()
        short_id = client.seed_live_worker(tmp_path)

        assert not wait_for_roster_presence(
            client, short_id, present=False, timeout=0.0, interval=0.0
        )

    def test_absent_fails_closed_on_an_unreadable_roster(self) -> None:
        """An unreadable roster never confirms a worker is gone."""
        client = FakeNativeDaemonClient()
        client.roster_unreadable = True

        assert not wait_for_roster_presence(
            client, "deadbeef", present=False, timeout=0.0, interval=0.0
        )

    def test_polls_until_the_roster_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It sleeps between reads and returns once the roster catches up."""
        client = FakeNativeDaemonClient()
        short_id = client.seed_live_worker(tmp_path)
        sleeps: list[float] = []

        def _sleep_then_stop(seconds: float) -> None:
            sleeps.append(seconds)
            client.stop(short_id)

        monkeypatch.setattr("cw.native_daemon.time.sleep", _sleep_then_stop)

        assert wait_for_roster_presence(
            client, short_id, present=False, timeout=60.0, interval=0.25
        )
        assert sleeps == [0.25]


class TestResolvePermissionModeDefault:
    """Every worker_model defaults to auto; no per-model bypass fallback (#3626)."""

    @pytest.mark.parametrize(
        "model",
        [
            None,
            "",
            "claude-opus-5-5",
            "claude-opus-5-5-20260101",
            "claude-sonnet-5-6",
            "claude-fable-5",
            "claude-mythos-5",
            "claude-haiku-4-5-20251001",
            "claude-sonnet-4-6-20251015",
            "us.anthropic.claude-opus-5-5",
            "opus",
            "some-unseen-model-id",
        ],
    )
    def test_every_model_resolves_to_default(self, model: str | None) -> None:
        assert resolve_permission_mode(model) is None

    def test_explicit_bypass_wins_over_default(self) -> None:
        """A caller-supplied permission_mode is the per-call bypass path."""
        assert (
            resolve_permission_mode("claude-opus-5-5", explicit="bypassPermissions")
            == "bypassPermissions"
        )

    def test_explicit_wins_over_any_model(self) -> None:
        assert (
            resolve_permission_mode("claude-haiku-4-5-20251001", explicit="acceptEdits")
            == "acceptEdits"
        )

    def test_no_warning_logged_for_any_model(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        with caplog.at_level(logging.WARNING):
            resolve_permission_mode("claude-haiku-4-5-20251001")
            resolve_permission_mode("some-unseen-model-id")

        assert caplog.records == []


class TestReadSupervisorResumeSessionId:
    """read_supervisor_resume_session_id reads ~/.claude/jobs/<id>/state.json."""

    def test_returns_resume_session_id(self, tmp_path: Path) -> None:
        short_id = "a1b2c3d4"
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        full_uuid = "a1b2c3d4-0000-0000-0000-000000000001"
        (state_dir / "state.json").write_text(
            json.dumps({"resumeSessionId": full_uuid, "sessionId": full_uuid}),
            encoding="utf-8",
        )
        assert (
            read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) == full_uuid
        )

    def test_missing_directory_returns_none(self, tmp_path: Path) -> None:
        assert read_supervisor_resume_session_id("deadbeef", jobs_path=tmp_path) is None

    def test_missing_state_file_returns_none(self, tmp_path: Path) -> None:
        short_id = "deadbeef"
        (tmp_path / short_id).mkdir()
        assert read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) is None

    def test_malformed_json_returns_none(self, tmp_path: Path) -> None:
        short_id = "deadbeef"
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        (state_dir / "state.json").write_text("{not json", encoding="utf-8")
        assert read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) is None

    def test_missing_key_returns_none(self, tmp_path: Path) -> None:
        short_id = "deadbeef"
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        (state_dir / "state.json").write_text(
            json.dumps({"sessionId": "abc"}), encoding="utf-8"
        )
        assert read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) is None

    def test_non_string_value_returns_none(self, tmp_path: Path) -> None:
        short_id = "deadbeef"
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        (state_dir / "state.json").write_text(
            json.dumps({"resumeSessionId": 42}), encoding="utf-8"
        )
        assert read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) is None

    def test_non_dict_json_returns_none(self, tmp_path: Path) -> None:
        short_id = "deadbeef"
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        (state_dir / "state.json").write_text(
            json.dumps(["not", "a", "dict"]), encoding="utf-8"
        )
        assert read_supervisor_resume_session_id(short_id, jobs_path=tmp_path) is None


class TestReadSupervisorNeeds:
    """``read_supervisor_needs`` shares the job-state reader (#3957)."""

    @staticmethod
    def _write(tmp_path: Path, short_id: str, raw: bytes) -> None:
        state_dir = tmp_path / short_id
        state_dir.mkdir()
        (state_dir / "state.json").write_bytes(raw)

    def test_reads_the_captured_reported_shape(self, tmp_path: Path) -> None:
        fixture = (
            Path(__file__).parent / "fixtures" / "claude_job_state_blocked_needs.json"
        )
        write_job_state(
            tmp_path, "abcdef12", json.loads(fixture.read_text(encoding="utf-8"))
        )
        assert (
            read_supervisor_needs("abcdef12", jobs_path=tmp_path)
            == "approve Entering worktree"
        )

    def test_missing_file_is_none(self, tmp_path: Path) -> None:
        assert read_supervisor_needs("nope0000", jobs_path=tmp_path) is None

    def test_missing_key_is_none(self, tmp_path: Path) -> None:
        write_job_state(tmp_path, "abcdef12", {"state": "blocked"})
        assert read_supervisor_needs("abcdef12", jobs_path=tmp_path) is None

    @pytest.mark.parametrize("value", [None, 7, ["approve"]])
    def test_non_string_needs_is_none(self, tmp_path: Path, value: object) -> None:
        write_job_state(tmp_path, "abcdef12", {"needs": value})
        assert read_supervisor_needs("abcdef12", jobs_path=tmp_path) is None

    def test_malformed_json_is_none(self, tmp_path: Path) -> None:
        self._write(tmp_path, "abcdef12", b'{"needs": ')
        assert read_supervisor_needs("abcdef12", jobs_path=tmp_path) is None

    def test_undecodable_bytes_are_none_not_an_error(self, tmp_path: Path) -> None:
        self._write(tmp_path, "abcdef12", b'{"needs": "\xff\xfe"}')
        assert read_supervisor_needs("abcdef12", jobs_path=tmp_path) is None

    def test_non_dict_payload_is_none(self, tmp_path: Path) -> None:
        self._write(tmp_path, "abcdef12", b'["needs"]')
        assert read_supervisor_needs("abcdef12", jobs_path=tmp_path) is None
