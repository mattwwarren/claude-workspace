"""Executed and doc tests for gate 3's ``tests.prepare`` step (#2179).

Gate 3 runs the project-declared prepare command in the clean gate worktree
before the claimed test command. Since #4268 that step is part of the one
Step 2.5 gate job body, which creates the gate worktree from
``origin/<branch-name>`` itself. Executed tests run that real body under real
``bash`` with the ``cw`` shim ``GateBed`` links, against a repo whose pushed
branch carries the config under test. Exit contract: 3 = prepare value could
not be read, 4 = prepare command failed. Both are ``impl_failed`` setup
failures, never a "claim did not reproduce" finding.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.git_repos import git_in
from tests._shared.step25_gates import GateBed, fill_gate_fence, impl_gate_job_body
from tests._tool_fakes import write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [
    pytest.mark.usefixtures("clean_gate_env"),
    pytest.mark.platform_sensitive,
]

_PREPARE_OK = "touch prepared"


# A host cw that predates `tests-prepare`: it fails that command, but must
# still answer `resolve-installed` (#3662) through the interpreter's own cw.
_TESTS_PREPARE_MISSING_CW = (
    "#!/bin/sh\n"
    'if [ "$1" = "resolve-installed" ]; then\n'
    f'  exec {sys.executable} -m cw "$@"\n'
    "fi\n"
    "exit 2\n"
)


def _prepare_yaml(command: str) -> str:
    return f"tests:\n  prepare: {json.dumps(command)}\n"


def _push(repo: Path) -> None:
    """Commit everything in *repo*'s checkout and push it to the branch."""
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-m", "gate 3 fixture")
    git_in(repo, "push", "origin", "HEAD")


def _gate3(
    bed: GateBed, repo: Path, test_command: str
) -> subprocess.CompletedProcess[str]:
    return bed.run(
        fill_gate_fence(impl_gate_job_body(), test_command=test_command), repo
    )


# --- Doc tests -------------------------------------------------------------


def test_cw_tests_prepare_precedes_test_command_in_the_fence() -> None:
    fence = impl_gate_job_body()
    assert "cw tests-prepare" in fence
    test_run = fence.index('cd "$TMPWT" && <test_command>')
    assert fence.index("cw tests-prepare") < test_run
    assert "PREPARE_RC" in fence


def test_prepare_failure_is_never_a_claim_finding() -> None:
    assert "did not reproduce" not in impl_gate_job_body()


# --- Executed tests --------------------------------------------------------


def test_absent_config_runs_test_command_only(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RAN" in result.stdout


def test_absent_key_unchanged(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(repo, "quality_gates: {}\n")
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RAN" in result.stdout
    assert "tests.prepare" not in result.stdout


def test_prepare_succeeds_then_test_runs(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(repo, _prepare_yaml(_PREPARE_OK))
    _push(repo)
    result = _gate3(bed, repo, "test -f prepared && printf OK")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_prepare_sees_gate_tmpdir_and_cwd(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, _ = bed.paths(repo)
    _write_project_config_yaml(
        repo, _prepare_yaml('printf "%s|%s" "$PWD" "$TMPDIR" > prepared.txt')
    )
    _push(repo)
    result = _gate3(bed, repo, 'printf "SEEN=%s\\n" "$(cat prepared.txt)"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"SEEN={tmpwt}|{tmpdir}" in result.stdout.splitlines()


def test_prepare_failure_blocks_with_exit_and_command(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    marker = tmp_path / "ran-test"
    _write_project_config_yaml(repo, _prepare_yaml("echo boom >&2; exit 7"))
    _push(repo)
    result = _gate3(bed, repo, f"touch {marker}")
    assert result.returncode == 4, result.stdout + result.stderr
    assert "tests.prepare" in result.stdout
    assert "exited 7" in result.stdout
    assert "did not reproduce" not in result.stdout
    assert not marker.exists()


@pytest.mark.parametrize(
    "prepare_yaml",
    ["tests:\n  prepare:\n    - a\n", "tests:\n  prepare: 7\n"],
    ids=["list", "int"],
)
def test_malformed_value_blocks_before_anything_runs(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    prepare_yaml: str,
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    marker = tmp_path / "ran-test"
    _write_project_config_yaml(repo, prepare_yaml)
    _push(repo)
    result = _gate3(bed, repo, f"touch {marker}")
    assert result.returncode == 3, result.stdout + result.stderr
    assert (
        "IMPL_FAILED: Step 2.5 gate 3: tests.prepare could not be read" in result.stdout
    )
    assert not marker.exists()


def test_config_path_that_is_a_directory_blocks(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    # A directory at the config path is an unreadable config: the fence must send
    # it to the typed reader, which fails closed (#2179). Git tracks no empty
    # directory, so the pushed one holds a file.
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    config_dir = repo / ".claude" / "project-config.yaml"
    config_dir.mkdir(parents=True)
    (config_dir / "keep").write_text("x\n", encoding="utf-8")
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


def test_non_directory_claude_path_blocks(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    # An executable regular file at .claude must not look like an absent config
    # to the filesystem probe.
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    claude = repo / ".claude"
    claude.write_text("not a directory\n", encoding="utf-8")
    claude.chmod(0o755)
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


def test_dangling_claude_path_blocks(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    (repo / ".claude").symlink_to("missing-claude")
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


def test_dangling_config_symlink_blocks(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    claude = repo / ".claude"
    claude.mkdir()
    (claude / "project-config.yaml").symlink_to("../missing-config.yaml")
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 files")
def test_unreadable_config_blocks(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    # An unreadable config is a declared-or-unknown key: it must block, never
    # read as "no prepare step" (#2179 operator resolution 8). Git keeps no
    # read bit, so a `git` shim makes the gate worktree's copy unreadable right
    # after gate 1's diff, the last git call that reads it before prepare.
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(repo, "quality_gates: {}\n")
    _push(repo)
    real_git = shutil.which("git")
    assert real_git, "git must be on PATH"
    (tmp_path / "stub").mkdir()
    stub_dir = write_bin_stub(
        tmp_path / "stub",
        "git",
        "#!/bin/sh\n"
        f'"{real_git}" "$@"; rc=$?\n'
        'if [ "$1" = -C ] && [ "$3" = diff ] && [ "$4" = --stat ]; then\n'
        '  chmod 000 "$2/.claude/project-config.yaml"\n'
        "fi\n"
        "exit $rc\n",
    )
    result = bed.run(
        fill_gate_fence(impl_gate_job_body(), test_command="printf RAN"),
        repo,
        {"PATH": f"{stub_dir}:{bed.bin_dir}:{os.environ.get('PATH', '')}"},
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


def test_blank_prepare_is_absent(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(repo, "tests:\n  prepare: '   '\n")
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RAN" in result.stdout


def test_cw_without_the_command_fails_closed(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(repo, _prepare_yaml("true"))
    _push(repo)
    write_bin_stub(bed.bin_dir.parent, "cw", _TESTS_PREPARE_MISSING_CW)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "could not be read" in result.stdout
    assert "RAN" not in result.stdout


def test_cw_without_the_command_is_harmless_without_a_config_file(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    # A repo with no project config runs no new code, even on a host whose
    # installed cw predates the command (R1). The fence skips the reader only
    # when the config file is absent.
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    write_bin_stub(bed.bin_dir.parent, "cw", _TESTS_PREPARE_MISSING_CW)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RAN" in result.stdout


def test_text_mentions_of_prepare_are_not_a_key(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    # Detection goes through the typed reader, so a comment or an unrelated
    # value that spells "prepare" declares nothing (#2179 operator resolution 9).
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _write_project_config_yaml(
        repo, 'tests:\n  other: "prepare"\n# prepare: nothing here\n'
    )
    _push(repo)
    result = _gate3(bed, repo, "printf RAN")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RAN" in result.stdout
    assert "tests.prepare" not in result.stdout


def test_a_failing_test_command_fails_the_job_and_cleans_up(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    """#4268: the test command's own status is the job's verdict, and the
    job's EXIT trap still removes the gate paths and releases the claim."""
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    result = _gate3(bed, repo, "bash -c 'exit 7'")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "IMPL_FAILED: Step 2.5 gate 3: test command exited 7" in result.stdout
    assert "commits since fork" not in result.stdout
    assert not tmpwt.exists()
    assert not tmpdir.exists()
    assert not owner.exists()


def test_more_gate_lines_run_after_the_test_command(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    """A deferred or gate 4 row runs in the job, in ``$TMPWT``, after gate 3."""
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    more = (
        'cd "$TMPWT" && printf "MORE=%s\\n" "$PWD"\n'
        "GATE_RC=$?\n"
        '[ "$GATE_RC" -eq 0 ] || { echo "IMPL_FAILED: gate 4"; exit 1; }'
    )
    body = fill_gate_fence(
        impl_gate_job_body(), test_command="echo RAN", more_gate_lines=more
    )
    result = bed.run(body, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    tmpwt = bed.paths(repo)[0]
    assert f"MORE={tmpwt}" in result.stdout.splitlines()
    assert result.stdout.index("RAN") < result.stdout.index("MORE=")
    assert "commits since fork: 1" in result.stdout
