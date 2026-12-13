"""Behaviour of `.claude/scripts/gate_job.py`: start-or-attach, poll by id, the
one DONE verdict, STALE, LOST and orphan handling. Platform-sensitive: it runs
real process groups and flocks.
"""

from __future__ import annotations

import os
import re
import signal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.git_repos import git_in
from tests._shared.guard_fences import load_guard_script_module

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.platform_sensitive

SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "scripts" / "gate_job.py"
_JOB_RE = re.compile(r"CW_GATE_JOB_STARTED job=([0-9a-f]{32})")
_gj = load_guard_script_module(SCRIPT, "gate_job_under_test")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "repo"
    root.mkdir()
    git_in(root, "init", "-q", "-b", "main")
    git_in(root, "config", "user.email", "t@example.invalid")
    git_in(root, "config", "user.name", "t")
    (root / "seed.txt").write_text("seed\n")
    git_in(root, "add", "seed.txt")
    git_in(root, "commit", "-q", "-m", "seed")
    monkeypatch.chdir(root)
    yield root
    # Let every gate this test started finish: the release files are the only
    # thing a test-gate waits on.
    for release in tmp_path.glob("release-*"):
        release.write_text("go\n")


def _cmd(release: Path, code: int = 0, marker: Path | None = None) -> str:
    """A gate that counts its runs in *marker*, then waits for *release*."""
    count = f"echo run >> {marker}; " if marker is not None else ""
    return f"{count}until [ -f {release} ]; do sleep 0.05; done; exit {code}"


def _start(tmp_path: Path, name: str, command: str, *, wait: str = "0.3") -> int:
    return _gj.main(
        ["run", "--name", name, "--command", command, "--wait-seconds", wait]
    )


def _job_id(capsys: pytest.CaptureFixture[str]) -> str:
    match = _JOB_RE.search(capsys.readouterr().err)
    assert match is not None
    return match.group(1)


def _release(tmp_path: Path, tag: str) -> Path:
    return tmp_path / f"release-{tag}"


def test_pending_then_done_returns_the_gate_status(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "done")
    assert _start(tmp_path, "lint", _cmd(release, code=3)) == 75
    err = capsys.readouterr().err
    assert "CW_GATE_JOB_PENDING" in err
    assert "gate_job.py" in err  # the next command is printed
    job = _JOB_RE.search(err)
    assert job is not None
    release.write_text("go\n")
    assert _gj.main(["run", "--job", job.group(1), "--wait-seconds", "5"]) == 3
    out = capsys.readouterr()
    assert out.err.count("CW_GATE_JOB_DONE") == 2  # before and after the replay
    assert "tree_changed=0" in out.err


def test_identical_start_attaches_and_runs_once(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "attach")
    marker = tmp_path / "runs.txt"
    command = _cmd(release, marker=marker)
    assert _start(tmp_path, "unit", command) == 75
    capsys.readouterr()
    assert _start(tmp_path, "unit", command) == 75
    assert marker.read_text().count("run") == 1


def test_changed_head_while_running_reports_stale_not_done(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "head")
    _start(tmp_path, "types", _cmd(release))
    job = _job_id(capsys)
    (repo / "later.txt").write_text("later\n")
    git_in(repo, "add", "later.txt")
    git_in(repo, "commit", "-q", "-m", "later")
    release.write_text("go\n")
    assert _gj.main(["run", "--job", job, "--wait-seconds", "5"]) == 75
    err = capsys.readouterr().err
    assert "CW_GATE_JOB_STALE" in err
    assert "changed=head" in err
    assert "CW_GATE_JOB_DONE" not in err


def test_failure_that_changed_the_tree_is_still_done(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "dirty")
    command = f"echo artefact > {repo / 'out.txt'}; " + _cmd(release, code=2)
    _start(tmp_path, "fmt", command)
    job = _job_id(capsys)
    release.write_text("go\n")
    assert _gj.main(["run", "--job", job, "--wait-seconds", "5"]) == 2
    assert "tree_changed=1" in capsys.readouterr().err


def test_a_collected_job_answers_collected_on_repoll(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "once")
    release.write_text("go\n")
    _start(tmp_path, "once", _cmd(release), wait="5")
    job = _JOB_RE.search(capsys.readouterr().err)
    assert job is not None
    # The first call already collected; a poll by id gets COLLECTED.
    assert _gj.main(["run", "--job", job.group(1), "--wait-seconds", "1"]) == 75
    assert "CW_GATE_JOB_COLLECTED" in capsys.readouterr().err


def test_wait_only_reports_finished_and_leaves_the_result_for_a_poll(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "wait")
    _start(tmp_path, "wait", _cmd(release))
    job = _job_id(capsys)
    assert _gj.main(["run", "--job", job, "--wait-only", "--wait-seconds", "0.2"]) == 75
    assert "CW_GATE_JOB_PENDING" in capsys.readouterr().err
    release.write_text("go\n")
    assert _gj.main(["run", "--job", job, "--wait-only", "--wait-seconds", "5"]) == 75
    assert "CW_GATE_JOB_FINISHED" in capsys.readouterr().err
    assert _gj.main(["run", "--job", job, "--wait-seconds", "5"]) == 0


def test_changed_head_supersedes_and_starts_again(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "super")
    marker = tmp_path / "super-runs.txt"
    command = _cmd(release, marker=marker)
    _start(tmp_path, "super", command)
    capsys.readouterr()
    (repo / "next.txt").write_text("next\n")
    git_in(repo, "add", "next.txt")
    git_in(repo, "commit", "-q", "-m", "next")
    assert _start(tmp_path, "super", command) == 75
    err = capsys.readouterr().err
    assert "superseded=1" in err
    assert marker.read_text().count("run") == 1


def test_killed_group_is_lost_and_counts_toward_not_run(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "lost")
    _start(tmp_path, "lost", _cmd(release))
    job = _job_id(capsys)
    process = _gj._read_json(repo / ".cw" / "gate-jobs" / job / "process.json")
    assert process is not None
    os.killpg(int(str(process["pgid"])), signal.SIGKILL)
    assert _gj.main(["run", "--job", job, "--wait-seconds", "5"]) == 75
    assert "CW_GATE_JOB_LOST" in capsys.readouterr().err


def test_orphaned_group_waits_instead_of_losing(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _release(tmp_path, "orphan")
    _start(tmp_path, "orphan", _cmd(release))
    job = _job_id(capsys)
    process = _gj._read_json(repo / ".cw" / "gate-jobs" / job / "process.json")
    assert process is not None
    os.kill(int(str(process["pid"])), signal.SIGKILL)
    assert _gj.main(["run", "--job", job, "--wait-seconds", "0.2"]) == 75
    err = capsys.readouterr().err
    assert "CW_GATE_JOB_PENDING" in err
    assert "orphaned=1" in err
    assert "CW_GATE_JOB_LOST" not in err


def test_usage_and_repo_errors_name_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _gj.main(["run", "--name", "x", "--command", "true"]) == 75
    assert "reason=not-a-git-repo job=none" in capsys.readouterr().err
    assert _gj.main(["run", "--wait-only"]) == 75
    assert "reason=usage job=none" in capsys.readouterr().err


def test_bad_name_and_unknown_gate_are_errors(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _gj.main(["run", "--name", "bad name", "--command", "true"]) == 75
    assert "reason=bad-name" in capsys.readouterr().err
    assert _gj.main(["run", "--name", "nope"]) == 75
    assert "reason=unknown-gate" in capsys.readouterr().err


def test_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _gj.main(["run", "--help"])
    assert exc.value.code == 0
