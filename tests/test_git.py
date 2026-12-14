"""Tests for cw._git: the shared git-subprocess primitives (#2232, #2264)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import pytest

from cw._git import (
    FULL_COMMIT_ID_RE,
    MISSING_REMOTE_REF_MARKER,
    capture_head_sha,
    git_clean_env,
    git_hooks_dir,
    git_output,
    run_git,
    run_git_unbounded,
)
from tests._shared.git_repos import (
    NON_UTF8_NAME_BYTES,
    commit_tracked_file,
    git_in,
    hostile_git_env,
    write_non_utf8_named_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class TestFullCommitIdRe:
    @pytest.mark.parametrize("length", [40, 64])
    def test_it_matches_a_sha1_or_sha256_object_id(self, length: int) -> None:
        assert FULL_COMMIT_ID_RE.fullmatch("a1" * (length // 2))

    @pytest.mark.parametrize(
        "text",
        ["a" * 41, "a" * 63, "a" * 39, "A" * 40, "abc1234", "main", ""],
    )
    def test_it_rejects_anything_else(self, text: str) -> None:
        assert FULL_COMMIT_ID_RE.fullmatch(text) is None


class TestGitCleanEnv:
    def test_every_git_variable_is_stripped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", "/somewhere/else/.git")
        monkeypatch.setenv("GIT_WORK_TREE", "/somewhere/else")
        monkeypatch.setenv("GIT_INDEX_FILE", "/somewhere/else/.git/index")

        env = git_clean_env()

        assert not [k for k in env if k.startswith("GIT_")]

    def test_non_git_variables_survive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stripped env is still a usable one — PATH must reach git."""
        monkeypatch.setenv("GIT_DIR", "/somewhere/else/.git")
        monkeypatch.setenv("CW_TEST_MARKER", "kept")

        env = git_clean_env()

        assert env["CW_TEST_MARKER"] == "kept"
        assert "PATH" in env


class TestCaptureHeadSha:
    def test_it_reads_the_worktree_it_was_given(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("head-sha-plain")

        assert capture_head_sha(repo) == git_in(repo, "rev-parse", "HEAD")

    def test_ref_parameter_reads_an_arbitrary_ref(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """``ref`` names what to resolve (#2285); omitting it still means HEAD."""
        repo = make_git_repo("head-sha-ref")
        git_in(repo, "branch", "side")
        commit_tracked_file(repo, "moved.py")

        side_sha = capture_head_sha(repo, ref="side")

        assert side_sha == git_in(repo, "rev-parse", "side")
        assert side_sha != git_in(repo, "rev-parse", "HEAD")
        assert capture_head_sha(repo, ref="main") == git_in(repo, "rev-parse", "main")
        assert capture_head_sha(repo) == git_in(repo, "rev-parse", "HEAD")

    @pytest.mark.parametrize("strict", [True, False])
    def test_an_inherited_git_dir_cannot_redirect_it(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        *,
        strict: bool,
    ) -> None:
        """The hook hazard, in both error policies (#2232 MUST_FIX 1).

        ``cw`` can run inside a git hook, whose ``GIT_DIR`` points at the
        hook's own repository. An unsanitized ``git rev-parse HEAD`` with
        ``cwd=<worktree>`` then answers for the DECOY — silently, with a
        perfectly well-formed sha — and that answer decides whether a settled
        finding stays suppressed.
        """
        repo = make_git_repo("head-sha-target")
        decoy = make_git_repo("head-sha-decoy")
        # make_git_repo's base commit is byte-identical in every repo it
        # builds, so the decoy needs a commit of its own to have a head the
        # assertion below can actually distinguish.
        commit_tracked_file(decoy, "decoy.py", "decoy = True\n")
        monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
        expected = git_in(repo, "rev-parse", "HEAD")

        assert capture_head_sha(repo, strict=strict) == expected
        assert expected != git_in(decoy, "rev-parse", "HEAD")

    def test_strict_raises_on_a_directory_that_is_not_a_repo(
        self, tmp_path: Path
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()

        with pytest.raises(subprocess.CalledProcessError):
            capture_head_sha(plain, strict=True)

    def test_best_effort_returns_blank_on_a_directory_that_is_not_a_repo(
        self, tmp_path: Path
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()

        assert capture_head_sha(plain, strict=False) == ""

    def test_best_effort_returns_blank_when_git_cannot_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise(*_args: object, **_kwargs: object) -> None:
            msg = "git is gone"
            raise OSError(msg)

        monkeypatch.setattr("cw._git.subprocess.run", _raise)

        assert capture_head_sha(tmp_path, strict=False) == ""

    def test_strict_propagates_when_git_cannot_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise(*_args: object, **_kwargs: object) -> None:
            msg = "git is gone"
            raise OSError(msg)

        monkeypatch.setattr("cw._git.subprocess.run", _raise)

        with pytest.raises(OSError, match="git is gone"):
            capture_head_sha(tmp_path, strict=True)

    def test_timeout_is_forwarded_and_defaults_to_unbounded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[object] = []

        def _record(
            *_args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            seen.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="abc\n")

        monkeypatch.setattr("cw._git.subprocess.run", _record)

        assert capture_head_sha(tmp_path, timeout=2.5) == "abc"
        assert capture_head_sha(tmp_path) == "abc"
        assert seen == [2.5, None]

    def test_best_effort_returns_blank_when_git_hangs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A timeout is a failure like any other: blank under strict=False."""

        def _hang(*_args: object, **_kwargs: object) -> None:
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)

        monkeypatch.setattr("cw._git.subprocess.run", _hang)

        assert capture_head_sha(tmp_path, strict=False, timeout=1) == ""

    def test_strict_propagates_when_git_hangs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _hang(*_args: object, **_kwargs: object) -> None:
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)

        monkeypatch.setattr("cw._git.subprocess.run", _hang)

        with pytest.raises(subprocess.TimeoutExpired):
            capture_head_sha(tmp_path, strict=True, timeout=1)


_RUN_TIMEOUT = 4.0
# The background helper sleeps 60 s; a pipe-capture regression waits for it.
_UNBOUNDED_RETURN_SECONDS = 30


class TestRunGit:
    def test_it_runs_git_in_the_cwd_it_was_given(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("run-git-plain")

        completed = run_git(
            ["rev-parse", "HEAD"], cwd=repo, capture_output=True, check=True
        )

        assert completed.stdout.strip() == git_in(repo, "rev-parse", "HEAD")

    def test_an_inherited_git_dir_cannot_redirect_it(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, decoy = hostile_git_env(make_git_repo, monkeypatch, "run-git")
        expected = git_in(repo, "rev-parse", "HEAD")

        via_cwd = run_git(["rev-parse", "HEAD"], cwd=repo, capture_output=True)
        via_dash_c = run_git(
            ["-C", str(repo), "rev-parse", "HEAD"], capture_output=True
        )

        assert via_cwd.stdout.strip() == expected
        assert via_dash_c.stdout.strip() == expected
        assert expected != git_in(decoy, "rev-parse", "HEAD")

    def test_an_env_kwarg_is_a_type_error(self, tmp_path: Path) -> None:
        """The seam's whole point: no caller can hand git its own env."""
        bad_kwargs: dict[str, object] = {"env": {}}

        with pytest.raises(TypeError, match="env"):
            run_git(["status"], cwd=tmp_path, **bad_kwargs)

    def test_kwargs_are_forwarded_with_a_clean_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", "/somewhere/else/.git")
        seen: list[tuple[object, dict[str, object]]] = []

        def _record(args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append((args, kwargs))
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="")

        monkeypatch.setattr("cw._git.subprocess.run", _record)

        run_git(
            ["status"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=False,
            timeout=_RUN_TIMEOUT,
        )
        run_git(["status"])

        (argv, kwargs), (_, defaults) = seen
        assert argv == ["git", "status"]
        assert kwargs["cwd"] == tmp_path
        assert kwargs["check"] is True
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is False
        assert kwargs["timeout"] == _RUN_TIMEOUT
        env = kwargs["env"]
        assert isinstance(env, dict)
        assert not [k for k in env if k.startswith("GIT_")]
        assert defaults["cwd"] is None
        assert defaults["check"] is False
        assert defaults["capture_output"] is False
        assert defaults["text"] is True
        assert defaults["timeout"] is None
        assert defaults["input"] is None

    def test_run_git_forwards_stdin_as_input(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("run-git-stdin")
        tree = git_in(repo, "rev-parse", "HEAD^{tree}")

        completed = run_git(
            ["commit-tree", tree, "-F", "-"],
            cwd=repo,
            check=True,
            capture_output=True,
            stdin="message from stdin\n",
        )

        sha = completed.stdout.strip()
        assert git_in(repo, "log", "-1", "--format=%B", sha) == "message from stdin"


class TestGitOutput:
    def test_it_returns_decoded_stdout_from_the_cwd_it_was_given(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("git-output-plain")

        out = git_output(["rev-parse", "HEAD"], cwd=repo)

        assert isinstance(out, str)
        assert out.strip() == git_in(repo, "rev-parse", "HEAD")

    def test_an_inherited_git_dir_cannot_redirect_it(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, decoy = hostile_git_env(make_git_repo, monkeypatch, "git-output")
        expected = git_in(repo, "rev-parse", "HEAD")

        assert git_output(["rev-parse", "HEAD"], cwd=repo).strip() == expected
        assert git_output(["-C", str(repo), "rev-parse", "HEAD"]).strip() == expected
        assert expected != git_in(decoy, "rev-parse", "HEAD")

    def test_a_failing_command_raises_called_process_error(
        self, tmp_path: Path
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()

        with pytest.raises(subprocess.CalledProcessError):
            git_output(["rev-parse", "HEAD"], cwd=plain)

    def test_an_env_kwarg_is_a_type_error(self, tmp_path: Path) -> None:
        bad_kwargs: dict[str, object] = {"env": {}}

        with pytest.raises(TypeError, match="env"):
            git_output(["status"], cwd=tmp_path, **bad_kwargs)

    def test_kwargs_are_forwarded_with_a_clean_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", "/somewhere/else/.git")
        seen: list[tuple[object, dict[str, object]]] = []

        def _record(args: object, **kwargs: object) -> str:
            seen.append((args, kwargs))
            return "out\n"

        monkeypatch.setattr("cw._git.subprocess.check_output", _record)

        assert git_output(["status"], cwd=tmp_path, timeout=_RUN_TIMEOUT) == "out\n"
        assert git_output(["status"]) == "out\n"

        (argv, kwargs), (_, defaults) = seen
        assert argv == ["git", "status"]
        assert kwargs["cwd"] == tmp_path
        assert kwargs["timeout"] == _RUN_TIMEOUT
        assert kwargs["text"] is True
        env = kwargs["env"]
        assert isinstance(env, dict)
        assert not [k for k in env if k.startswith("GIT_")]
        assert defaults["cwd"] is None
        assert defaults["timeout"] is None

    def test_a_non_utf8_name_fails_the_default_strict_decode(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("git-output-strict")
        write_non_utf8_named_file(repo)

        with pytest.raises(UnicodeDecodeError):
            git_output(["ls-files", "-z", "--others"], cwd=repo)

    def test_surrogateescape_round_trips_a_non_utf8_name(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """The decode inverts ``os.fsencode``, the argv re-encoding (#3419)."""
        repo = make_git_repo("git-output-surrogate")
        name = write_non_utf8_named_file(repo)

        out = git_output(
            ["ls-files", "-z", "--others"], cwd=repo, errors="surrogateescape"
        )

        names = [line for line in out.split("\0") if line]
        assert names == [name]
        assert names[0] == os.fsdecode(NON_UTF8_NAME_BYTES)
        assert os.fsencode(names[0]) == NON_UTF8_NAME_BYTES

    def test_an_explicit_strict_matches_the_default(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("git-output-explicit-strict")

        default = git_output(["rev-parse", "HEAD"], cwd=repo)

        assert git_output(["rev-parse", "HEAD"], cwd=repo, errors="strict") == default
        assert default.strip() == git_in(repo, "rev-parse", "HEAD")

    def test_the_default_call_forwards_no_explicit_encoding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, object]] = []

        def _record(_args: object, **kwargs: object) -> str:
            seen.append(kwargs)
            return ""

        monkeypatch.setattr("cw._git.subprocess.check_output", _record)

        git_output(["status"], cwd=tmp_path)
        git_output(["status"], cwd=tmp_path, errors="surrogateescape")

        default, escaped = seen
        assert default["encoding"] is None
        assert default["errors"] == "strict"
        assert escaped["encoding"] == sys.getfilesystemencoding()
        assert escaped["errors"] == "surrogateescape"


class TestRunGitUnbounded:
    """``run_git_unbounded`` (#4269): file capture, no timeout, clean env."""

    def test_an_inherited_git_dir_cannot_redirect_it(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, decoy = hostile_git_env(make_git_repo, monkeypatch, "unbounded")
        expected = git_in(repo, "rev-parse", "HEAD")

        completed = run_git_unbounded(["rev-parse", "HEAD"], cwd=repo)

        assert completed.returncode == 0
        assert completed.stdout.strip() == expected
        assert expected != git_in(decoy, "rev-parse", "HEAD")

    def test_stdout_and_stderr_are_kept_apart(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("unbounded-streams")

        completed = run_git_unbounded(
            ["-c", "alias.both=!echo to-out; echo to-err >&2; exit 4", "both"],
            cwd=repo,
        )

        assert completed.returncode == 4
        assert completed.stdout == "to-out\n"
        assert completed.stderr == "to-err\n"
        assert completed.args[:1] == ["git"]

    def test_it_returns_while_a_background_child_holds_the_output(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = make_git_repo("unbounded-background")
        pid_file = tmp_path / "helper.pid"
        alias = f"alias.bg=!sleep 60 & echo $! > {pid_file}; echo done"
        started = time.monotonic()
        try:
            completed = run_git_unbounded(["-c", alias, "bg"], cwd=repo)
            elapsed = time.monotonic() - started
        finally:
            if pid_file.exists():
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)

        assert elapsed < _UNBOUNDED_RETURN_SECONDS
        assert completed.returncode == 0
        assert completed.stdout == "done\n"


class TestGitHooksDir:
    def test_default_resolves_under_repo(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("hooks-dir-default")

        assert git_hooks_dir(repo).resolve() == (repo / ".git" / "hooks").resolve()

    def test_relative_hooks_path_resolves_against_repo(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("hooks-dir-relative")
        git_in(repo, "config", "core.hooksPath", "hk")

        assert git_hooks_dir(repo) == repo / "hk"

    def test_absolute_hooks_path_is_returned_as_is(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = make_git_repo("hooks-dir-absolute")
        elsewhere = tmp_path / "elsewhere-hooks"
        git_in(repo, "config", "core.hooksPath", str(elsewhere))

        assert git_hooks_dir(repo) == elsewhere

    def test_non_repo_raises_called_process_error(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain-hooks-dir"
        plain.mkdir()

        with pytest.raises(subprocess.CalledProcessError):
            git_hooks_dir(plain)

    def test_timeout_and_capture_are_forwarded_to_run_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, object]] = []

        def _record(argv: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append({"argv": argv, **kwargs})
            return subprocess.CompletedProcess(["git"], 0, stdout=".git/hooks\n")

        monkeypatch.setattr("cw._git.run_git", _record)

        assert git_hooks_dir(tmp_path, timeout=_RUN_TIMEOUT) == (
            tmp_path / ".git" / "hooks"
        )
        assert seen == [
            {
                "argv": ["rev-parse", "--git-path", "hooks"],
                "cwd": tmp_path,
                "timeout": _RUN_TIMEOUT,
                "check": True,
                "capture_output": True,
            }
        ]


def test_missing_remote_ref_marker_is_gits_never_pushed_wording() -> None:
    """One definition, in the leaf module both cw.worktree and cw.cli read (#2910)."""
    assert MISSING_REMOTE_REF_MARKER == "couldn't find remote ref"
