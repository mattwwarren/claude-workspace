"""The autofix-only proof behind an autofix delta round (#3729).

:func:`cw.autofix_only.assess_autofix_round` accepts a move past the last
clean round only when HEAD's tree equals the default branch's own ruff
autofix output on the clean sha. Every test runs real git and real ruff
(through the injected ``[sys.executable, "-m", "ruff"]`` launcher) over the
shared fixture repo of :mod:`tests._shared.autofix_repo`; the default
``uv``-built tool env is tested on its own against a stub ``uv``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw import _git, autofix_only
from cw.autofix_only import (
    AUTOFIX_KIND,
    REFUSE_AUTOFIX_MISMATCH,
    REFUSE_AUTOFIX_UNAVAILABLE,
    REFUSE_CLEAN_NOT_ANCESTOR,
    REFUSE_EMPTY_AUTOFIX,
    REFUSE_GIT_UNREADABLE,
    REFUSE_LEDGER_NOT_CONFIRMABLE,
    REFUSE_MERGE_IN_SPAN,
    REFUSE_NO_AUTOFIX_COMMANDS,
    REFUSE_TOOL_ENV_UNAVAILABLE,
    REFUSE_TRUST_UNAVAILABLE,
    REFUSE_UNSUPPORTED_AUTOFIX_COMMAND,
    SHAPE_REFUSALS,
    assess_autofix_round,
    autofix_files,
    uv_locked_ruff,
)
from tests._codex_review_helpers import PrepPrStateStub
from tests._package_split_helpers import _run_cold
from tests._review_convergence_helpers import (
    TICKET_ID,
    fresh_ledger,
    resolution_ledger,
)
from tests._shared.autofix_repo import (
    AUTOFIXED_SOURCE,
    RUFF_ARGV,
    RUFF_PYPROJECT,
    SINGLE_QUOTE_PYPROJECT,
    SOURCE_PATH,
    UNSORTED_SOURCE,
    AutofixRepo,
    build_autofix_repo,
    commit_autofix_output,
    commit_edit,
    commit_on_default,
    remove_on_default,
)
from tests._shared.git_repos import git_in, tree_fingerprint
from tests._tool_fakes import write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.review_convergence import ConvergenceLedger, ResolutionAssessment

_CLIENT = "acme"
_SCRIPT = ".claude/scripts/prep_pr_state.py"


def _injected(_trust: Path, _worktree: Path) -> tuple[str, ...]:
    return RUFF_ARGV


def _assess(
    fixture: AutofixRepo,
    head: str,
    *,
    ledger: ConvergenceLedger | None = None,
    default_branch: str = "main",
    build_tool_env: Callable[[Path, Path], tuple[str, ...] | None] = _injected,
) -> ResolutionAssessment:
    return assess_autofix_round(
        ledger if ledger is not None else resolution_ledger(clean=fixture.clean_sha),
        fixture.repo,
        head_sha=head,
        default_branch=default_branch,
        ticket_id=TICKET_ID,
        client=_CLIENT,
        build_tool_env=build_tool_env,
    )


def _refusal(fixture: AutofixRepo, head: str, **kwargs: Any) -> str | None:
    assessment = _assess(fixture, head, **kwargs)
    assert assessment.plan is None
    return assessment.refusal


@pytest.fixture
def gate_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "gate-root"
    root.mkdir()
    monkeypatch.setenv("CW_GATE_ROOT", str(root))
    return root


@pytest.fixture
def fixture(make_git_repo: Callable[..., Path], gate_root: Path) -> AutofixRepo:
    del gate_root
    return build_autofix_repo(make_git_repo, "proof")


def _tree(repo: Path, sha: str) -> str:
    return git_in(repo, "rev-parse", f"{sha}^{{tree}}")


def _stub_on_default(
    fixture: AutofixRepo, tmp_path: Path, *gates: dict[str, str]
) -> PrepPrStateStub:
    """A ``PrepPrStateStub`` committed as the default branch's detector."""
    state = tmp_path / "stub-state"
    state.mkdir(exist_ok=True)
    stub = PrepPrStateStub(tmp_path / "stub-scripts", state)
    stub.set(gates=list(gates), ceilings={g["name"]: 10 for g in gates})
    commit_on_default(fixture.repo, _SCRIPT, stub.script.read_text(encoding="utf-8"))
    return stub


class TestPositive:
    def test_an_autofix_only_head_is_planned(self, fixture: AutofixRepo) -> None:
        head = commit_autofix_output(fixture.repo)

        assessment = _assess(fixture, head)

        assert assessment.refusal is None
        plan = assessment.plan
        assert plan is not None
        assert plan.merges == ()
        spec = plan.spec
        assert spec.kind == AUTOFIX_KIND
        assert spec.paths == (SOURCE_PATH,)
        assert spec.reviewed_sha == head
        assert spec.conflicted_tree == _tree(fixture.repo, fixture.clean_sha)
        assert spec.resolved_tree == _tree(fixture.repo, head)
        assert (spec.merge, spec.branch_base, spec.branch_tip) == ("", "", "")
        assert (fixture.repo / SOURCE_PATH).read_text(
            encoding="utf-8"
        ) == AUTOFIXED_SOURCE

    def test_several_commits_whose_net_tree_is_the_output(
        self, fixture: AutofixRepo
    ) -> None:
        commit_edit(fixture.repo, SOURCE_PATH, "import os\nimport sys\n")
        head = commit_edit(fixture.repo, SOURCE_PATH, AUTOFIXED_SOURCE)

        assessment = _assess(fixture, head)

        assert assessment.plan is not None
        assert assessment.plan.spec.paths == (SOURCE_PATH,)

    def test_the_default_branch_config_formats_whatever_the_branch_says(
        self, make_git_repo: Callable[..., Path], gate_root: Path
    ) -> None:
        del gate_root
        fixture = build_autofix_repo(
            make_git_repo, "branch-config", branch_pyproject=SINGLE_QUOTE_PYPROJECT
        )
        head = commit_autofix_output(fixture.repo, config=RUFF_PYPROJECT)

        assert _assess(fixture, head).plan is not None


class TestMismatch:
    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(AUTOFIXED_SOURCE.replace('"a"', '"b"'), id="one-byte"),
            pytest.param(AUTOFIXED_SOURCE + "\n", id="whitespace-only"),
        ],
    )
    def test_a_head_that_differs_is_a_mismatch(
        self, fixture: AutofixRepo, content: str
    ) -> None:
        head = commit_edit(fixture.repo, SOURCE_PATH, content)

        assert _refusal(fixture, head) == REFUSE_AUTOFIX_MISMATCH

    def test_an_extra_changed_file_is_a_mismatch(self, fixture: AutofixRepo) -> None:
        commit_autofix_output(fixture.repo)
        head = commit_edit(fixture.repo, "extra.py", "x = 1\n")

        assert _refusal(fixture, head) == REFUSE_AUTOFIX_MISMATCH

    def test_the_branch_config_is_not_the_judge(
        self, make_git_repo: Callable[..., Path], gate_root: Path
    ) -> None:
        del gate_root
        fixture = build_autofix_repo(
            make_git_repo, "own-config", branch_pyproject=SINGLE_QUOTE_PYPROJECT
        )
        head = commit_autofix_output(fixture.repo)
        assert "'a'" in (fixture.repo / SOURCE_PATH).read_text(encoding="utf-8")

        assert _refusal(fixture, head) == REFUSE_AUTOFIX_MISMATCH


class TestShape:
    def test_a_merge_in_the_span(self, fixture: AutofixRepo) -> None:
        commit_on_default(fixture.repo, "other.py", "y = 2\n")
        git_in(fixture.repo, "merge", "--no-edit", "main")
        head = git_in(fixture.repo, "rev-parse", "HEAD")

        assert _refusal(fixture, head) == REFUSE_MERGE_IN_SPAN

    def test_a_head_tree_equal_to_the_clean_tree(self, fixture: AutofixRepo) -> None:
        commit_edit(fixture.repo, SOURCE_PATH, "x = 1\n")
        head = commit_edit(fixture.repo, SOURCE_PATH, UNSORTED_SOURCE)

        assert _refusal(fixture, head) == REFUSE_EMPTY_AUTOFIX

    def test_a_clean_sha_off_the_branch(self, fixture: AutofixRepo) -> None:
        git_in(fixture.repo, "checkout", "-q", "-b", "side", "main")
        side = commit_edit(fixture.repo, "side.py", "z = 3\n")
        git_in(fixture.repo, "checkout", "-q", "feature")
        head = commit_autofix_output(fixture.repo)

        refusal = _refusal(fixture, head, ledger=resolution_ledger(clean=side))

        assert refusal == REFUSE_CLEAN_NOT_ANCESTOR

    def test_an_unknown_ancestry_is_refused(
        self, fixture: AutofixRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = commit_autofix_output(fixture.repo)
        monkeypatch.setattr(_git, "is_ancestor", lambda *_a, **_k: None)

        assert _refusal(fixture, head) == REFUSE_CLEAN_NOT_ANCESTOR

    @pytest.mark.parametrize(
        "ledger",
        [
            pytest.param(
                lambda _clean: fresh_ledger(confirm="codex"), id="not-converged"
            ),
            pytest.param(
                lambda clean: resolution_ledger(clean=clean, confirm="none"),
                id="no-independent-confirm",
            ),
        ],
    )
    def test_a_ledger_that_cannot_confirm(
        self, fixture: AutofixRepo, ledger: Callable[[str], ConvergenceLedger]
    ) -> None:
        head = commit_autofix_output(fixture.repo)

        refusal = _refusal(fixture, head, ledger=ledger(fixture.clean_sha))

        assert refusal == REFUSE_LEDGER_NOT_CONFIRMABLE

    def test_head_at_the_clean_sha(self, fixture: AutofixRepo) -> None:
        refusal = _refusal(fixture, fixture.clean_sha)

        assert refusal == REFUSE_LEDGER_NOT_CONFIRMABLE

    @pytest.mark.parametrize("failing", ["rev-list", "diff"])
    def test_an_unreadable_span(
        self, fixture: AutofixRepo, monkeypatch: pytest.MonkeyPatch, failing: str
    ) -> None:
        head = commit_autofix_output(fixture.repo)
        real = autofix_only.git_stdout_or_none

        def _fails(worktree: Path, argv: list[str]) -> str | None:
            return None if argv[0] == failing else real(worktree, argv)

        monkeypatch.setattr(autofix_only, "git_stdout_or_none", _fails)

        assert _refusal(fixture, head) == REFUSE_GIT_UNREADABLE

    def test_an_unreadable_tree(
        self, fixture: AutofixRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = commit_autofix_output(fixture.repo)
        monkeypatch.setattr(autofix_only, "rev_parse_or_none", lambda *_a: None)

        assert _refusal(fixture, head) == REFUSE_GIT_UNREADABLE

    def test_the_shape_refusals_are_the_ones_never_appended(self) -> None:
        assert (
            frozenset(
                {
                    REFUSE_LEDGER_NOT_CONFIRMABLE,
                    REFUSE_CLEAN_NOT_ANCESTOR,
                    REFUSE_GIT_UNREADABLE,
                    REFUSE_MERGE_IN_SPAN,
                }
            )
            == SHAPE_REFUSALS
        )


class TestAutofixFiles:
    def test_plain_commits_report_their_paths(self, fixture: AutofixRepo) -> None:
        commit_autofix_output(fixture.repo)
        head = commit_edit(fixture.repo, "b.py", "b = 1\n")

        files = autofix_files(
            resolution_ledger(clean=fixture.clean_sha), fixture.repo, head
        )

        assert files == ("b.py", SOURCE_PATH)

    def test_a_merge_reports_nothing(self, fixture: AutofixRepo) -> None:
        commit_on_default(fixture.repo, "other.py", "y = 2\n")
        git_in(fixture.repo, "merge", "--no-edit", "main")
        head = git_in(fixture.repo, "rev-parse", "HEAD")

        assert (
            autofix_files(
                resolution_ledger(clean=fixture.clean_sha), fixture.repo, head
            )
            is None
        )


class TestTrust:
    def test_the_heads_own_commands_never_run(
        self, fixture: AutofixRepo, tmp_path: Path
    ) -> None:
        markers = [tmp_path / "script-ran", tmp_path / "config-ran"]
        commit_autofix_output(fixture.repo)
        commit_edit(
            fixture.repo,
            _SCRIPT,
            f"open({str(markers[0])!r}, 'w').close()\nprint('gate-timeout')\n",
        )
        head = commit_edit(
            fixture.repo,
            ".claude/project-config.yaml",
            f"quality_gates:\n  autofix:\n    ruff: 'touch {markers[1]}'\n",
        )

        assert _refusal(fixture, head) == REFUSE_AUTOFIX_MISMATCH
        assert [marker.exists() for marker in markers] == [False, False]

    def test_an_unresolvable_default_branch(self, fixture: AutofixRepo) -> None:
        head = commit_autofix_output(fixture.repo)

        refusal = _refusal(fixture, head, default_branch="no-such-branch")

        assert refusal == REFUSE_TRUST_UNAVAILABLE

    def test_no_repo_script_on_the_default_branch(
        self, fixture: AutofixRepo, tmp_path: Path
    ) -> None:
        state = tmp_path / "home-state"
        state.mkdir()
        home = PrepPrStateStub(Path.home() / ".claude" / "scripts", state)
        home.set(
            gates=[{"name": "ruff", "command": "true", "autofix": "ruff format ."}],
            ceilings={"ruff": 10},
        )
        remove_on_default(fixture.repo, _SCRIPT)
        head = commit_autofix_output(fixture.repo)

        assert _refusal(fixture, head) == REFUSE_TRUST_UNAVAILABLE
        assert home.calls() == []

    def test_no_tool_config_on_the_default_branch(
        self, fixture: AutofixRepo, tmp_path: Path
    ) -> None:
        _stub_on_default(
            fixture,
            tmp_path,
            {"name": "fmt", "command": "true", "autofix": "ruff format ."},
        )
        remove_on_default(fixture.repo, "pyproject.toml")
        head = commit_autofix_output(fixture.repo)

        assert _refusal(fixture, head) == REFUSE_TRUST_UNAVAILABLE

    def test_a_non_ruff_command_runs_nothing(
        self, fixture: AutofixRepo, tmp_path: Path
    ) -> None:
        marker = tmp_path / "touched"
        _stub_on_default(
            fixture,
            tmp_path,
            {"name": "fmt", "command": "true", "autofix": f"touch {marker}"},
        )
        head = commit_autofix_output(fixture.repo)

        assert _refusal(fixture, head) == REFUSE_UNSUPPORTED_AUTOFIX_COMMAND
        assert not marker.exists()

    def test_no_autofix_on_the_default_branch(
        self, fixture: AutofixRepo, tmp_path: Path
    ) -> None:
        _stub_on_default(fixture, tmp_path, {"name": "lint", "command": "true"})
        head = commit_autofix_output(fixture.repo)

        assert _refusal(fixture, head) == REFUSE_NO_AUTOFIX_COMMANDS

    def test_a_failing_command_is_autofix_unavailable(
        self, fixture: AutofixRepo
    ) -> None:
        head = commit_autofix_output(fixture.repo)

        def _failing(_trust: Path, _worktree: Path) -> tuple[str, ...]:
            return (sys.executable, "-c", "raise SystemExit(2)")

        refusal = _refusal(fixture, head, build_tool_env=_failing)

        assert refusal == REFUSE_AUTOFIX_UNAVAILABLE

    def test_a_failed_scratch_add_is_trust_unavailable(
        self, fixture: AutofixRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = commit_autofix_output(fixture.repo)
        error = subprocess.CalledProcessError(128, ["git", "worktree", "add"])

        def _raise(*_a: object, **_k: object) -> None:
            raise error

        monkeypatch.setattr(autofix_only, "gate_worktree", _raise)

        assert _refusal(fixture, head) == REFUSE_TRUST_UNAVAILABLE

    def test_refuse_linked_trusted_config(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n")
        (tmp_path / ".ruff.toml").symlink_to(tmp_path / "pyproject.toml")
        assert autofix_only._trusted_config(tmp_path) is None

    def test_no_branch_config_writes_or_discovery(
        self, tmp_path: Path, gate_root: Path
    ) -> None:
        trust = tmp_path / "trust"
        trust.mkdir()
        config = trust / "ruff.toml"
        config.write_text("line-length = 90\n")
        tree = tmp_path / "tree"
        tree.mkdir()
        git_in(tree, "init", "-q")
        outside = tmp_path / "outside"
        outside.write_text("untouched")
        (tree / "ruff.toml").symlink_to(outside)
        nested = tree / "nested"
        nested.mkdir()
        (nested / "ruff.toml").write_text("invalid TOML")
        source = nested / "a.py"
        source.write_text("x=1\n")
        command = autofix_only.AutofixCommand("fmt", ("format", "."))
        assert autofix_only._autofixed_tree(tree, config, (command,), RUFF_ARGV)
        assert outside.read_text() == "untouched"
        assert source.read_text() == "x = 1\n"

    def test_an_unwritable_tree_is_autofix_unavailable(
        self, fixture: AutofixRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = commit_autofix_output(fixture.repo)
        real = autofix_only.git_stdout_or_none

        def _fails(worktree: Path, argv: list[str]) -> str | None:
            return None if argv[0] == "write-tree" else real(worktree, argv)

        monkeypatch.setattr(autofix_only, "git_stdout_or_none", _fails)

        assert _refusal(fixture, head) == REFUSE_AUTOFIX_UNAVAILABLE


class TestToolEnv:
    def test_no_tool_env_is_tool_env_unavailable(self, fixture: AutofixRepo) -> None:
        head = commit_autofix_output(fixture.repo)
        seen: list[tuple[str, Path]] = []

        def _none(trust: Path, worktree: Path) -> None:
            config = (trust / "pyproject.toml").read_text(encoding="utf-8")
            seen.append((config, worktree))

        refusal = _refusal(fixture, head, build_tool_env=_none)

        assert refusal == REFUSE_TOOL_ENV_UNAVAILABLE
        assert seen == [(RUFF_PYPROJECT, fixture.repo)]

    def test_a_worker_planted_ruff_never_runs(
        self, fixture: AutofixRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        marker = tmp_path / "planted-ran"
        bin_dir = fixture.repo / ".venv" / "bin"
        bin_dir.mkdir(parents=True)
        planted = bin_dir / "ruff"
        planted.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        planted.chmod(0o755)
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(fixture.repo / ".venv"))
        monkeypatch.setenv("VIRTUAL_ENV", str(fixture.repo / ".venv"))
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        head = commit_autofix_output(fixture.repo)

        assert _assess(fixture, head).plan is not None
        assert not marker.exists()


def _uv_stub(tmp_path: Path, *, code: int = 0, make_ruff: bool = True) -> Path:
    log = tmp_path / "uv-log"
    log.mkdir(exist_ok=True)
    ruff = (
        'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        'printf "#!/bin/sh\\n" > "$UV_PROJECT_ENVIRONMENT/bin/ruff"\n'
        'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/ruff"\n'
        if make_ruff
        else ""
    )
    body = (
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{log}/argv"\n'
        f'pwd > "{log}/cwd"\n'
        'printf "%s|%s|%s|%s|%s\\n" "${UV_PROJECT_ENVIRONMENT-unset}" '
        '"${VIRTUAL_ENV-unset}" "${UV_NO_SYNC-unset}" "${UV_FROZEN-unset}" '
        f'"${{TMPDIR-unset}}" > "{log}/env"\n'
        f"{ruff}"
        "echo 'some output' >&2\n"
        f"exit {code}\n"
    )
    (tmp_path / "uv-stub").mkdir(exist_ok=True)
    return write_bin_stub(tmp_path / "uv-stub", "uv", body)


class TestUvLockedRuff:
    @pytest.fixture
    def trees(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate_root: Path
    ) -> tuple[Path, Path]:
        del gate_root
        trust = tmp_path / "trust"
        trust.mkdir()
        (trust / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        worktree = tmp_path / "wt"
        planted = worktree / ".venv" / "bin"
        planted.mkdir(parents=True)
        (planted / "uv").write_text(
            f"#!/bin/sh\ntouch {tmp_path / 'planted-uv'}\n", encoding="utf-8"
        )
        (planted / "uv").chmod(0o755)
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(worktree / ".venv"))
        monkeypatch.setenv("VIRTUAL_ENV", str(worktree / ".venv"))
        monkeypatch.setenv("UV_NO_SYNC", "1")
        monkeypatch.setenv("UV_FROZEN", "1")
        monkeypatch.setenv("TMPDIR", str(worktree / ".cw" / "tmp"))
        return trust, worktree

    def _path(
        self, monkeypatch: pytest.MonkeyPatch, worktree: Path, stub: Path
    ) -> None:
        planted = worktree / ".venv" / "bin"
        # The stub's own mkdir/chmod need the system dirs after it.
        system = os.pathsep.join(("/usr/bin", "/bin"))
        monkeypatch.setenv("PATH", os.pathsep.join((str(planted), str(stub), system)))

    def test_a_locked_sync_in_the_trust_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        self._path(monkeypatch, worktree, _uv_stub(tmp_path))

        found = uv_locked_ruff(trust, worktree)

        assert found == (str(trust / ".venv" / "bin" / "ruff"),)
        log = tmp_path / "uv-log"
        argv = (log / "argv").read_text(encoding="utf-8").split()
        assert argv == ["sync", "--frozen", "--no-install-project"]
        assert Path((log / "cwd").read_text(encoding="utf-8").strip()) == trust
        venv, virtual, no_sync, frozen, tmpdir = (
            (log / "env").read_text(encoding="utf-8").strip().split("|")
        )
        assert venv == str(trust / ".venv")
        assert (virtual, no_sync, frozen) == ("unset", "unset", "unset")
        assert tmpdir != "unset"
        assert not tmpdir.startswith(str(worktree))
        assert not (tmp_path / "planted-uv").exists()

    def test_a_failing_sync_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        self._path(monkeypatch, worktree, _uv_stub(tmp_path, code=1))

        assert uv_locked_ruff(trust, worktree) is None

    def test_a_missing_ruff_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        self._path(monkeypatch, worktree, _uv_stub(tmp_path, make_ruff=False))

        assert uv_locked_ruff(trust, worktree) is None

    def test_no_uv_outside_the_worktree_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        monkeypatch.setenv("PATH", str(worktree / ".venv" / "bin"))

        assert uv_locked_ruff(trust, worktree) is None
        assert not (tmp_path / "planted-uv").exists()

    def test_no_lock_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        (trust / "uv.lock").unlink()
        self._path(monkeypatch, worktree, _uv_stub(tmp_path))

        assert uv_locked_ruff(trust, worktree) is None
        assert not (tmp_path / "uv-log" / "argv").exists()

    def test_an_unlaunchable_uv_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
    ) -> None:
        trust, worktree = trees
        self._path(monkeypatch, worktree, _uv_stub(tmp_path))

        def _oserror(*_a: object, **_k: object) -> None:
            msg = "exec format error"
            raise OSError(msg)

        monkeypatch.setattr(autofix_only.subprocess, "run", _oserror)

        assert uv_locked_ruff(trust, worktree) is None


def _git_argvs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    argvs: list[list[str]] = []
    real = subprocess.run

    def _record(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, list) and argv[:1] == ["git"]:
            argvs.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(_git.subprocess, "run", _record)
    return argvs


class TestIsolation:
    @pytest.mark.parametrize(
        "case",
        ["proved", "mismatch", "tool-env", "failing-command"],
    )
    def test_the_live_worktree_and_the_clone_are_untouched(
        self,
        fixture: AutofixRepo,
        gate_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
    ) -> None:
        venv = fixture.repo / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("x\n", encoding="utf-8")
        if case == "mismatch":
            head = commit_edit(fixture.repo, SOURCE_PATH, AUTOFIXED_SOURCE + "\n")
        else:
            head = commit_autofix_output(fixture.repo)
        builders: dict[str, Callable[[Path, Path], tuple[str, ...] | None]] = {
            "tool-env": lambda _t, _w: None,
            "failing-command": lambda _t, _w: (sys.executable, "-c", "exit(1)"),
        }
        before = tree_fingerprint(fixture.repo)
        listing = sorted(str(p) for p in venv.rglob("*"))
        worktrees = git_in(fixture.repo, "worktree", "list", "--porcelain")
        argvs = _git_argvs(monkeypatch)

        _assess(fixture, head, build_tool_env=builders.get(case, _injected))

        assert tree_fingerprint(fixture.repo) == before
        assert sorted(str(p) for p in venv.rglob("*")) == listing
        assert git_in(fixture.repo, "worktree", "list", "--porcelain") == worktrees
        assert list(gate_root.iterdir()) == []
        assert [argv for argv in argvs if "prune" in argv] == []
        assert [argv for argv in argvs if "add" in argv and "worktree" in argv]


def test_review_convergence_does_not_import_the_proof() -> None:
    _run_cold(
        "import sys, cw.review_convergence\n"
        "assert 'cw.autofix_only' not in sys.modules\n"
        "assert 'cw.autofix_commands' not in sys.modules\n"
    )
