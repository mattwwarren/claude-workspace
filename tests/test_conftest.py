"""Tests for the shared ``make_git_repo`` fixture factory (#1238).

The ``base=`` keyword is additive: the live codex contract suite must build
fixture repos under a home-tree base dir because snap-confined
codex cannot reach ``/tmp``. Every pre-existing positional caller
(``make_git_repo("name")``) must keep its exact ``tmp_path``-relative
behavior.

Also pins the suite-wide ``HOME`` redirect (#1756) owned by
``tests/_session_home.py`` and the autouse ``_isolate_home`` fixture.
"""

from __future__ import annotations

import contextlib
import errno
import inspect
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import psutil
import pytest
from click.testing import CliRunner
from pydantic import ValidationError

import cw.config
from cw import native_daemon, queue_peek
from cw.cli import _hook_io
from cw.cli import main as cw_main
from cw.cli._hook_io import find_cw_context
from cw.config import load_state
from cw.doctor import skills_drift, versions
from cw.models import (
    QueueItemStatus,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
)
from cw.opencode_runner import _supports_v1_flags
from tests import _git_sandbox
from tests import _real_cw_guard as real_cw_guard
from tests._cli_review_helpers import _write_session_context
from tests._cw_context_isolation import confine_context_discovery
from tests._doctor_helpers import make_client
from tests._host_probe_guard import REAL_WHICH, LaunchRecorder, ToolLaunchBlockedError
from tests._reconcile_helpers import _client_with_lane
from tests._session_home import REAL_HOME, SESSION_HOME, wants_real_home
from tests._shared.autouse_isolation import (
    _GUARDED_TOOLS,
    _OPTIONAL_BINARY_DENYLIST,
    _reset_opencode_flag_probe,
)
from tests._shared.default_paths import default_path
from tests._shared.session_guards import _guard_no_real_claude_projects_writes
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_daemon_session,
)
from tests._shared.workflow_text import _REPO_ROOT
from tests._tool_fakes import path_with_stub, write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable

# The redirect is decided once per process at import time (#1756): an
# opted-out run (CW_TEST_REAL_HOME / INTEGRATION_*) has no redirect at all, so
# every assertion about the redirect is skipped there rather than failing.
requires_home_redirect = pytest.mark.skipif(
    SESSION_HOME is None, reason="HOME redirect opted out"
)


# The body every denylisted-binary stub here carries: succeed, do nothing.
_NOOP_STUB = "#!/bin/sh\nexit 0\n"


def _head_ok(repo: Path) -> bool:
    """True when *repo* is a git repo with a resolvable HEAD commit."""
    proc = _git_sandbox.run("rev-parse", "HEAD", cwd=str(repo), check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


class TestMakeGitRepoBase:
    """The additive ``base=`` keyword-only argument on ``make_git_repo``."""

    def test_default_base_is_tmp_path(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """No ``base=`` → repo created under ``tmp_path`` (unchanged behavior)."""
        repo = make_git_repo("wt-x")
        assert repo == tmp_path / "wt-x"
        assert _head_ok(repo)

    def test_explicit_base_overrides_tmp_path(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """``base=`` → repo created under the given dir, not ``tmp_path``."""
        other = tmp_path / "elsewhere"
        other.mkdir()
        repo = make_git_repo("wt-y", base=other)
        assert repo == other / "wt-y"
        assert repo.parent == other
        assert _head_ok(repo)


class TestMakeDaemonSession:
    """The widened ``_make_daemon_session(**overrides)`` factory (#1308)."""

    def test_no_overrides_pins_baseline(self) -> None:
        """No overrides → exact baseline field values (regression pin)."""
        sess = _make_daemon_session()
        assert sess.id == "sess-1"
        assert sess.name == "client-a/auto-dev/T-1"
        assert sess.client == "client-a"
        assert sess.purpose is SessionPurpose.IMPL
        assert sess.origin is SessionOrigin.DAEMON
        assert sess.status is SessionStatus.ACTIVE
        assert sess.workspace_path == default_path("ws")
        assert sess.worktree_path == default_path("wt")
        assert sess.surface_ref == "live-ref"
        assert sess.claude_session_id is None
        assert sess.started_at == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    def test_overrides_touch_only_named_fields(self) -> None:
        """Overrides replace only the named fields; the rest stay at baseline."""
        sess = _make_daemon_session(status=SessionStatus.COMPLETED, client="acme")
        assert sess.status is SessionStatus.COMPLETED
        assert sess.client == "acme"
        # Unnamed fields keep their baseline values.
        assert sess.id == "sess-1"
        assert sess.purpose is SessionPurpose.IMPL
        assert sess.surface_ref == "live-ref"

    def test_legacy_keyword_overrides_still_apply(self) -> None:
        """The pre-widen ``claude_session_id`` / ``surface_ref`` kwargs still work."""
        sess = _make_daemon_session(claude_session_id="cs-99", surface_ref="ref-x")
        assert sess.claude_session_id == "cs-99"
        assert sess.surface_ref == "ref-x"

    def test_invalid_enum_value_still_raises(self) -> None:
        """model_validate keeps constructor-strict validation (fix didn't loosen)."""
        with pytest.raises(ValidationError):
            _make_daemon_session(status="not-a-real-status")


@requires_home_redirect
class TestDefaultPath:
    """``default_path`` stand-ins live under the per-test HOME, not ``/tmp`` (#4202)."""

    def test_is_under_the_test_tmp_path(self, tmp_path: Path) -> None:
        """The stand-in is built from ``tmp_path`` and is never created."""
        path = default_path("x")
        assert path == tmp_path / "_home" / "_cw_default_paths" / "x"
        assert not path.exists()

    def test_builders_default_under_the_test_tmp_path(self, tmp_path: Path) -> None:
        """Shared builders no longer default a config path to the host ``/tmp``."""
        assert make_client().workspace_path.is_relative_to(tmp_path)
        assert _client_with_lane("c", "l").workspace_path.is_relative_to(tmp_path)


class TestMakeTicketTask:
    """The new shared ``_make_ticket_task(**overrides)`` factory (#1308)."""

    def test_minimal_is_valid_pending(self) -> None:
        """No overrides → a valid PENDING task with defaulted ticket_id/client."""
        task = _make_ticket_task()
        assert task.ticket_id == "T-1"
        assert task.client == "test-client"
        assert task.status is QueueItemStatus.PENDING

    def test_overrides_apply(self) -> None:
        """Overrides replace only the named fields."""
        task = _make_ticket_task(status=QueueItemStatus.RUNNING, session_id="s1")
        assert task.status is QueueItemStatus.RUNNING
        assert task.session_id == "s1"
        # Defaulted required fields survive.
        assert task.ticket_id == "T-1"
        assert task.client == "test-client"

    def test_invalid_ticket_id_still_raises(self) -> None:
        """The ticket_id field validator still fires under model_validate."""
        with pytest.raises(ValidationError):
            _make_ticket_task(ticket_id="../escape")


class TestSeedDaemonSession:
    """The widened ``_seed_daemon_session(..., **overrides)`` helper (#1308)."""

    def test_persists_and_reflects_overrides(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Overrides land on the returned Session and the persisted state."""
        sess = _seed_daemon_session(
            tmp_path,
            tmp_config_dir,
            purpose=SessionPurpose.IDEA,
            worktree_path=Path("/tmp/seed-wt"),
        )
        assert sess.purpose is SessionPurpose.IDEA
        assert sess.worktree_path == Path("/tmp/seed-wt")
        # The session was saved to state.
        loaded = load_state()
        assert len(loaded.sessions) == 1
        assert loaded.sessions[0].id == sess.id
        assert loaded.sessions[0].purpose is SessionPurpose.IDEA


class TestOptionalBinaryAbsenceGuard:
    """The autouse ``_hide_optional_binaries`` fixture + ``binary_on_path`` (#1753).

    Regression coverage for the incident behind #1727/#1752: dispatch tests
    were only ever exercised on developer machines that happened to have the
    ``codex`` CLI installed, so ``CodexExecutor.spawn()``'s real
    ``shutil.which("codex")`` pre-flight (``src/cw/executor.py:884``) never
    ran its CODEX_NOT_FOUND branch locally — only in CI, where it shipped
    red. These tests prove the denylist genuinely masks a *present* binary
    (not just a naturally-absent one), that the escape hatch makes a binary
    look present without a real one on ``PATH``, that the denylist is scoped
    (not blanket), and that ``@pytest.mark.integration`` exempts the guard.
    """

    @pytest.mark.parametrize("binary", sorted(_OPTIONAL_BINARY_DENYLIST))
    def test_denylisted_binary_absent_by_default(
        self, binary: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A genuinely-present denylisted binary on PATH still resolves to None.

        Parametrized over the whole denylist so adding a third entry gets
        this coverage for free instead of a copy-pasted test method.
        """
        path_with_stub(monkeypatch, tmp_path, binary, _NOOP_STUB)

        assert shutil.which(binary) is None

    @pytest.mark.binary_on_path("codex")
    def test_binary_on_path_marker_forces_present(self) -> None:
        """The marker makes a denylisted binary look present with none on PATH."""
        result = shutil.which("codex")
        assert result is not None
        # Deterministic canned value, not a real resolution off a bare PATH.
        assert result == "/usr/bin/codex"

    def test_non_denylisted_binary_passes_through(self) -> None:
        """A non-denylisted binary (``git``) still resolves normally under the guard."""
        assert shutil.which("git") is not None

    @pytest.mark.integration
    def test_integration_marker_exempts_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``integration``-marked tests see the real, unguarded ``shutil.which``."""
        bin_dir = path_with_stub(monkeypatch, tmp_path, "codex", _NOOP_STUB)

        result = shutil.which("codex")
        assert result == str(bin_dir / "codex")

    @pytest.mark.tool_launch_expected
    @pytest.mark.parametrize("binary", sorted(_GUARDED_TOOLS))
    def test_guarded_launch_raises_filenotfound(
        self, binary: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A present guarded binary cannot be *launched* by bare name (#2664, #3078).

        ``shutil.which`` masking never reaches a probe that hands the bare
        name straight to ``subprocess`` (``opencode run --help``), so the real
        host binary answered. The ``Popen``-layer guard makes the launch fail
        the way it does on a CI runner without the binary. The stub lives
        outside the test root, where an installed tool would. ``Popen`` is
        used directly: the suite's ``subprocess.run`` defaults answer first.
        """
        with tempfile.TemporaryDirectory(prefix="cw-host-bin-") as raw:
            path_with_stub(monkeypatch, Path(raw), binary, _NOOP_STUB)

            with pytest.raises(ToolLaunchBlockedError) as excinfo:
                subprocess.Popen([binary, "--version"])

        assert excinfo.value.errno == errno.ENOENT
        assert excinfo.value.filename == binary
        assert f"launch of {binary!r} blocked in the unit tier" in str(excinfo.value)
        assert "tests/_tool_fakes.py" in str(excinfo.value)

    @pytest.mark.tool_launch_expected("gh")
    def test_a_swallowed_guarded_launch_is_recorded_for_teardown(
        self, launch_recorder: LaunchRecorder
    ) -> None:
        """The autouse recorder sees a block even when the OSError is caught."""
        with contextlib.suppress(OSError):
            subprocess.Popen(["gh", "auth", "status"])

        assert [v.name for v in launch_recorder.violations()] == ["gh"]

    @pytest.mark.parametrize("binary", ["gh", "uv", "claude", "pre-commit"])
    def test_guarded_but_present_on_ci_is_not_masked(self, binary: str) -> None:
        """Only codex/opencode are masked; gh/uv/claude still resolve (Decision 2)."""
        assert binary not in _OPTIONAL_BINARY_DENYLIST
        assert shutil.which(binary) == REAL_WHICH(binary)

    @pytest.mark.parametrize("binary", sorted(_OPTIONAL_BINARY_DENYLIST))
    def test_path_qualified_launch_is_not_blocked(
        self, binary: str, tmp_path: Path
    ) -> None:
        """A test's own stub launched by absolute path still runs."""
        bin_dir = write_bin_stub(tmp_path, binary, _NOOP_STUB)

        result = subprocess.run([str(bin_dir / binary)], check=False)

        assert result.returncode == 0

    def test_non_denylisted_launch_is_not_blocked(self) -> None:
        """Only denylisted names are refused; ordinary launches are untouched."""
        result = subprocess.run([sys.executable, "-c", "pass"], check=False)

        assert result.returncode == 0

    @pytest.mark.binary_on_path("opencode")
    def test_binary_on_path_marker_lets_the_launch_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A forced-present binary's stub under ``tmp_path`` runs by bare name.

        It runs because the stub is inside the test root, not because of the
        marker: ``binary_on_path`` forces ``shutil.which`` only.
        """
        path_with_stub(monkeypatch, tmp_path, "opencode", _NOOP_STUB)

        result = subprocess.run(["opencode", "--version"], check=False)

        assert result.returncode == 0

    @pytest.mark.integration
    def test_integration_marker_exempts_launch_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``integration``-marked tests launch the real binary by bare name."""
        path_with_stub(monkeypatch, tmp_path, "codex", _NOOP_STUB)

        result = subprocess.run(["codex", "--version"], check=False)

        assert result.returncode == 0


class TestSuiteWideRawGitGuard:
    """The autouse ``_raw_git_guard`` fixture is live for an unmarked test (#3078)."""

    def test_raw_git_launch_from_test_code_is_refused(
        self, launch_recorder: LaunchRecorder
    ) -> None:
        """No local install here: only the suite's own autouse guard can refuse."""
        argv = [shutil.which("git") or "git", "--version"]

        with pytest.raises(_git_sandbox.RawGitLaunchError):
            subprocess.run(argv, check=False, capture_output=True)

        # The refusal is also recorded; consume it so teardown does not fail.
        drained = launch_recorder.drain()
        assert len(drained) == 1
        assert drained[0].kind == "git"


class TestDispatchContextIsolation:
    """The autouse ``_dispatch_context_isolation`` fixture (#3952)."""

    def test_default_cwd_is_a_dispatch_worktree(self, tmp_path: Path) -> None:
        cwd = Path.cwd().resolve()
        assert cwd.is_relative_to(tmp_path.resolve())
        context = _hook_io.find_cw_context(cwd)
        assert context is not None
        assert context["headless"] is True

    def test_unchosen_cwd_refuses_approve_and_tmp_path_does_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert Path.cwd().resolve().is_relative_to(tmp_path.resolve())
        argv = ["dev-queue", "approve", "T-1", "--expected-head", "a" * 40]
        refused = CliRunner().invoke(cw_main, argv)
        assert refused.exit_code == 1
        assert "dispatch worker" in refused.output
        monkeypatch.chdir(tmp_path)
        allowed = CliRunner().invoke(cw_main, argv)
        assert allowed.exit_code == 2
        assert "require --scope-drift" in allowed.output

    def test_the_ceiling_is_installed(self) -> None:
        assert _hook_io.find_cw_context is not find_cw_context

    def test_context_above_the_ceiling_does_not_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wt = tmp_path / "wt"
        _write_session_context(wt, headless=True)
        base = wt / ".cw" / "tmp" / "base"
        monkeypatch.setenv("TMPDIR", str(wt / ".cw" / "tmp"))
        confine_context_discovery(monkeypatch, base)
        assert "TMPDIR" not in os.environ
        assert _hook_io.find_cw_context(base / "t") is None
        _write_session_context(base / "t", headless=False)
        found = _hook_io.find_cw_context(base / "t")
        assert found is not None
        assert found["headless"] is False
        outside = _hook_io.find_cw_context(wt)
        assert outside is not None
        assert outside["headless"] is True

    def test_a_non_dispatch_tmpdir_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setenv("TMPDIR", str(scratch))
        confine_context_discovery(monkeypatch, tmp_path)
        assert os.environ.get("TMPDIR") == str(scratch)

    @pytest.mark.integration
    def test_an_integration_test_keeps_its_cwd(self, tmp_path: Path) -> None:
        assert not Path.cwd().resolve().is_relative_to(tmp_path.resolve())


class TestSuiteWideRealCwGuard:
    """The autouse ``_real_cw_guard`` fixture arms for an unmarked test (#3113)."""

    def test_an_unmarked_test_is_armed_on_the_real_cw(self) -> None:
        assert real_cw_guard.is_armed()
        assert real_cw_guard.refuses(_REPO_ROOT / ".cw" / "x")

    @pytest.mark.integration
    def test_an_integration_test_is_exempt(self) -> None:
        assert not real_cw_guard.is_armed()

    @pytest.mark.real_cw_write_allowed
    def test_the_opt_out_marker_is_exempt(self) -> None:
        assert not real_cw_guard.is_armed()

    def test_the_basetemp_is_never_refused(self, tmp_path: Path) -> None:
        assert not real_cw_guard.refuses(tmp_path / "x")

    def test_a_dispatch_tmpdir_under_cw_is_allowed(self, tmp_path: Path) -> None:
        """A worker's ``TMPDIR`` is ``<wt>/.cw/tmp``: its basetemp must pass."""
        cw_dir = tmp_path / "wt" / ".cw"
        real_cw_guard.arm(cw_dir, (cw_dir / "tmp",), LaunchRecorder())
        assert not real_cw_guard.refuses(cw_dir / "tmp" / "pytest-of-u" / "f")
        assert real_cw_guard.refuses(cw_dir / "deferred-findings.md")


class TestHostProbeIsolation:
    """The autouse ``_isolate_process_table`` + ``_reset_opencode_flag_probe`` (#2664).

    Two host-state reads leaked into the unit suite: the ``opencode run
    --help`` probe (process-sticky ``lru_cache``) and the codex boot pass's
    ``psutil.process_iter`` scan, which any foreign zombie ``codex`` turns
    inconclusive. Both now default to the state a CI runner presents.
    """

    def test_process_table_is_empty_by_default(self) -> None:
        """No host process is visible unless a test builds its own table."""
        assert list(psutil.process_iter(["name", "cwd"])) == []

    @pytest.mark.integration
    def test_integration_marker_exempts_process_table(self) -> None:
        """``integration``-marked tests read the real process table."""
        assert os.getpid() in {process.pid for process in psutil.process_iter(["name"])}

    def test_flag_probe_cache_is_cleared_around_each_test(self) -> None:
        """The reset fixture empties the ``lru_cache`` before and after a test."""
        v1_help = subprocess.CompletedProcess([], 0, stdout="--pure --dir", stderr="")

        def _seed() -> None:
            with patch("cw.opencode_runner.subprocess.run", return_value=v1_help):
                assert _supports_v1_flags() is True
            assert _supports_v1_flags.cache_info().currsize == 1

        _seed()
        guard = inspect.unwrap(_reset_opencode_flag_probe)()

        next(guard)
        assert _supports_v1_flags.cache_info().currsize == 0

        _seed()
        with pytest.raises(StopIteration):
            next(guard)
        assert _supports_v1_flags.cache_info().currsize == 0


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git under the same ``GIT_*``-stripped env the git fixtures use."""
    return _git_sandbox.run(*args, cwd=cwd, check=False)


class TestHomeRedirectByConstruction:
    """The import-time + per-test ``HOME`` redirect (#1756).

    ``tests/_session_home.py`` points ``HOME`` at a throwaway directory before
    any ``cw`` module binds an import-time ``Path.home()`` constant, and the
    autouse ``_isolate_home`` fixture gives each test its own
    ``tmp_path / "_home"``. These pin that no test can reach the operator's
    real ``~/.cw`` or ``~/.claude`` (#1736, #2460).

    The real-home checks compare against the equivalent path under
    ``REAL_HOME`` rather than asserting ``REAL_HOME`` is not an ancestor: a
    dispatched worker's ``TMPDIR`` (and so ``tmp_path``) legitimately lives
    under the real ``~/.cw/wt/<worktree>/.cw/tmp``.
    """

    @requires_home_redirect
    def test_path_home_is_per_test_tmp_home(self, tmp_path: Path) -> None:
        """Each test sees ``tmp_path / "_home"`` as its home, never the real one."""
        home = Path.home()
        assert home == tmp_path / "_home"
        assert os.environ["HOME"] == str(home)
        assert home != REAL_HOME
        assert home / ".cw" != REAL_HOME / ".cw"
        assert home / ".claude" / "projects" != REAL_HOME / ".claude" / "projects"

    @requires_home_redirect
    @pytest.mark.parametrize(
        "constant",
        [
            pytest.param(lambda: cw.config._REAL_STATE_DIR, id="config-state"),
            pytest.param(lambda: cw.config._REAL_CONFIG_DIR, id="config-config"),
            pytest.param(lambda: queue_peek.locate.CLAUDE_PROJECTS, id="queue-peek"),
            pytest.param(lambda: native_daemon._JOBS_PATH, id="daemon-jobs"),
            pytest.param(lambda: versions._CLAUDE_SETTINGS_PATH, id="doctor-versions"),
            pytest.param(lambda: skills_drift._CLAUDE_HOME, id="doctor-skills"),
        ],
    )
    def test_import_time_constants_follow_session_home(
        self, constant: Callable[[], Path]
    ) -> None:
        """Import-time ``Path.home()`` constants resolved under the session home.

        Pins the import ordering in ``tests/conftest.py``: if
        ``tests._session_home`` stops running before the first ``cw`` import,
        these bind to the real home and fail here.
        """
        assert SESSION_HOME is not None
        path = constant()
        assert path.is_relative_to(SESSION_HOME)
        assert path != REAL_HOME / path.relative_to(SESSION_HOME)

    @requires_home_redirect
    def test_xdg_overrides_not_inherited(self) -> None:
        """Operator ``XDG_*`` overrides cannot steer ``cw.config`` to real dirs."""
        assert not os.environ.get("XDG_CONFIG_HOME")
        assert not os.environ.get("XDG_DATA_HOME")

    @requires_home_redirect
    def test_git_identity_from_redirected_home(self, tmp_path: Path) -> None:
        """Git identity comes from ``$HOME/.gitconfig`` and survives the GIT_* strip."""
        email = _git(tmp_path, "config", "--global", "user.email")
        assert email.stdout.strip() == "test@example.com"

        origin = _git(tmp_path, "config", "--global", "--show-origin", "user.email")
        assert origin.returncode == 0
        origin_path = Path(origin.stdout.split("\t", 1)[0].removeprefix("file:"))
        assert origin_path.is_relative_to(Path.home())

        repo = tmp_path / "bare-init"
        repo.mkdir()
        assert _git(repo, "init", "-q").returncode == 0
        commit = _git(repo, "commit", "--allow-empty", "-q", "-m", "identity")
        assert commit.returncode == 0, commit.stderr

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({}, False),
            ({"CW_TEST_REAL_HOME": "1"}, True),
            ({"INTEGRATION_CODEX_LIVE": "1"}, True),
            ({"INTEGRATION_OPENCODE_LIVE": "1"}, True),
            ({"INTEGRATION_REAL_API": "1"}, True),
            ({"CW_TEST_REAL_HOME": "0"}, False),
            ({"CW_TEST_REAL_HOME": ""}, False),
            ({"INTEGRATION_CODEX_LIVE": " 0 "}, False),
            ({"UNRELATED": "1"}, False),
        ],
    )
    def test_wants_real_home_predicate(
        self, environ: dict[str, str], expected: bool
    ) -> None:
        """Opt-out gate uses the live tests' ``.strip() not in ("", "0")`` rule."""
        assert wants_real_home(environ) is expected

    @requires_home_redirect
    def test_guard_uses_captured_real_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The leak guard watches the captured real home, not ``Path.home()``."""
        fake_real = tmp_path / "fake-real-home"
        real_projects = fake_real / ".claude" / "projects"
        real_projects.mkdir(parents=True)
        monkeypatch.setattr("tests._session_home.REAL_HOME", fake_real)
        guard = _guard_no_real_claude_projects_writes.__wrapped__

        # A signature-matching entry under the redirected home is invisible.
        quiet = guard()
        next(quiet)
        (Path.home() / ".claude" / "projects" / "pytest-of-x").mkdir(parents=True)
        with pytest.raises(StopIteration):
            next(quiet)

        # The same entry under the captured real home fails the suite.
        loud = guard()
        next(loud)
        (real_projects / "pytest-of-x").mkdir()
        with pytest.raises(AssertionError, match=re.escape(str(real_projects))):
            next(loud)

    @requires_home_redirect
    def test_unrelated_entry_is_a_notice_even_under_error_filter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unrelated new entry only warns, even when the suite filters to error."""
        import warnings

        fake_real = tmp_path / "fake-real-home"
        real_projects = fake_real / ".claude" / "projects"
        real_projects.mkdir(parents=True)
        monkeypatch.setattr("tests._session_home.REAL_HOME", fake_real)
        guard = _guard_no_real_claude_projects_writes.__wrapped__

        quiet = guard()
        next(quiet)
        (real_projects / "unrelated-session").mkdir()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("error")
            # The guard's own notice must not raise: only the generator's end does.
            with pytest.raises(StopIteration):
                next(quiet)
        assert any("unrelated-session" in str(w.message) for w in caught)


class TestAncestorFreeDir:
    """``ancestor_free_dir`` (#2598): a path whose ancestors hold no checkout."""

    def test_sits_directly_under_the_filesystem_root(
        self, ancestor_free_dir: Path
    ) -> None:
        assert ancestor_free_dir.parent == Path(ancestor_free_dir.anchor)

    def test_is_never_created(self, ancestor_free_dir: Path) -> None:
        assert not ancestor_free_dir.exists()


class TestSuiteWideCwLaunchGuard:
    """The autouse guard refuses a long-running ``cw`` launch by real argv (#3981)."""

    @pytest.mark.tool_launch_expected("cw")
    def test_serve_with_help_is_refused_before_it_can_run(self) -> None:
        """``--help`` makes a red run harmless: the refusal lands before any launch."""
        with pytest.raises(ToolLaunchBlockedError):
            subprocess.run(
                [sys.executable, "-m", "cw", "dev-queue", "serve", "--help"],
                capture_output=True,
                timeout=60,
                check=False,
            )
