"""Behaviour of `.claude/scripts/gate_job.py`: start-or-attach, poll by id, the
one DONE verdict, STALE, LOST and orphan handling. Platform-sensitive: it runs
real process groups and flocks.

Every job here goes through the ``gate_jobs`` fixture, which releases each gate
and fails the test if a job's process group outlives it.
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.gate_job_fixtures import (
    EXPIRED_GATE_EXIT,
    ORPHANED_GATE_EXIT,
    release_gate_command,
    run_count,
    wait_until,
)
from tests._shared.git_repos import git_in
from tests._shared.guard_fences import load_guard_script_module

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests._shared.gate_job_fixtures import GateJobs

pytestmark = pytest.mark.platform_sensitive

_SCRIPTS = Path(__file__).resolve().parents[1] / ".claude" / "scripts"
SCRIPT = _SCRIPTS / "gate_job.py"
_JOB_RE = re.compile(r"CW_GATE_JOB_STARTED job=([0-9a-f]{32})")
_EARLIER_BOOT = "proc:00000000-0000-0000-0000-000000000000:1"
_gj = load_guard_script_module(SCRIPT, "gate_job_under_test")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate_jobs: GateJobs) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git_in(root, "init", "-q", "-b", "main")
    git_in(root, "config", "user.email", "t@example.invalid")
    git_in(root, "config", "user.name", "t")
    (root / "seed.txt").write_text("seed\n")
    git_in(root, "add", "seed.txt")
    git_in(root, "commit", "-q", "-m", "seed")
    gate_jobs.track(root)
    gate_jobs.adopt(_gj)
    monkeypatch.chdir(root)
    return root


def _start(name: str, command: str, *, wait: str = "0.3") -> int:
    return _gj.main(
        ["run", "--name", name, "--command", command, "--wait-seconds", wait]
    )


def test_teardown_reaps_the_runner_of_each_module_instance(
    repo: Path, gate_jobs: GateJobs
) -> None:
    """Each module instance's runner Popen is waited at teardown, not left (#4350)."""
    gate_jobs.start(repo, "lint", gate_jobs.command("reap-fixture"))
    fixture_child = gate_jobs.module._CHILDREN[-1]
    _start("fmt", gate_jobs.command("reap-direct"))
    direct_child = _gj._CHILDREN[-1]
    gate_jobs.release("reap-fixture")
    gate_jobs.release("reap-direct")
    gate_jobs.cleanup()
    assert fixture_child.returncode is not None
    assert direct_child.returncode is not None


def _poll(job: str, *flags: str, wait: str = "10") -> int:
    return _gj.main(["run", "--job", job, *flags, "--wait-seconds", wait])


def _job_id(err: str) -> str:
    match = _JOB_RE.search(err)
    assert match is not None
    return match.group(1)


def _printed_args(err: str) -> list[str]:
    """The arguments of the next command a PENDING call printed."""
    [line] = [line for line in err.splitlines() if line.startswith("python3 ")]
    words = shlex.split(line)
    assert words[1] == str(SCRIPT)
    return words[2:]


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(f"{name}\n")
    git_in(repo, "add", name)
    git_in(repo, "commit", "-q", "-m", name)


def _run_script(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The script as a caller runs it, with both streams in one pipe."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=60,
    )


def _raising(*_: object, **__: object) -> str:
    msg = "injected fault"
    raise OSError(msg)


# --- Verdicts -------------------------------------------------------------------------


def test_pending_then_done_returns_the_gate_status(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    job = gate_jobs.start(repo, "lint", gate_jobs.command("done", code=3))
    err = capsys.readouterr().err
    assert "CW_GATE_JOB_PENDING" in err
    assert "gate_job.py" in err  # the next command is printed
    gate_jobs.release("done")
    assert _poll(job) == 3
    out = capsys.readouterr()
    assert out.err.count("CW_GATE_JOB_DONE") == 2  # before and after the replay
    assert "tree_changed=0" in out.err


def test_a_commands_own_75_is_reported_as_75(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _start("own", "exit 75", wait="10") == 75
    assert "CW_GATE_JOB_DONE" in (err := capsys.readouterr().err)
    assert "exit=75 " in err


def test_failure_that_changed_the_tree_is_still_done(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = f"echo artefact > {repo / 'out.txt'}; " + gate_jobs.command("d", code=2)
    job = gate_jobs.start(repo, "fmt", command)
    gate_jobs.release("d")
    assert _poll(job) == 2
    assert "tree_changed=1" in capsys.readouterr().err


def test_a_passing_gate_that_edits_a_tracked_file_is_stale(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = (
        f"echo gate-output-line; echo edited > {repo / 'seed.txt'}; "
        + gate_jobs.command("edit")
    )
    assert _start("fmt", command) == 75
    args = _printed_args(capsys.readouterr().err)
    gate_jobs.release("edit")

    assert _gj.main(args) == 75

    out = capsys.readouterr()
    assert "changed=tree exit=0 log=" in out.err
    assert "CW_GATE_JOB_DONE" not in out.err
    assert out.out == "gate-output-line\n"


def test_changed_head_while_running_reports_stale_not_done(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = "echo gate-output-line; " + gate_jobs.command("head")
    job = gate_jobs.start(repo, "types", command)
    capsys.readouterr()
    _commit(repo, "later.txt")
    gate_jobs.release("head")

    assert _poll(job) == 75

    out = capsys.readouterr()
    assert out.err.count("CW_GATE_JOB_STALE") == 2
    assert "changed=head exit=0 log=" in out.err
    assert "CW_GATE_JOB_DONE" not in out.err
    assert out.out == "gate-output-line\n"


def test_a_collected_job_answers_collected_on_repoll(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _start("once", "true", wait="10") == 0
    job = _job_id(capsys.readouterr().err)
    # The first call already collected; a poll by id gets COLLECTED.
    assert _poll(job, wait="1") == 75
    assert "CW_GATE_JOB_COLLECTED" in capsys.readouterr().err


def test_a_fault_while_collecting_leaves_the_verdict_for_the_next_poll(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    job = gate_jobs.start(repo, "fault", gate_jobs.command("f", code=4))
    gate_jobs.release("f")
    gate_jobs.wait_exited(repo, job)
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(_gj, "_tree_state", _raising)
        assert _poll(job) == 75
    assert f"reason=fault job={job}" in capsys.readouterr().err

    assert _poll(job) == 4
    assert "CW_GATE_JOB_DONE" in capsys.readouterr().err


def test_wait_only_reports_finished_and_leaves_the_result_for_a_poll(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    job = gate_jobs.start(repo, "wait", gate_jobs.command("w"))
    capsys.readouterr()
    assert _poll(job, "--wait-only", wait="0.2") == 75
    err = capsys.readouterr().err
    assert "CW_GATE_JOB_PENDING" in err
    assert _printed_args(err) == ["run", "--job", job, "--wait-only"]
    gate_jobs.release("w")
    assert _poll(job, "--wait-only") == 75
    assert "CW_GATE_JOB_FINISHED" in capsys.readouterr().err
    assert _poll(job) == 0


# --- Start-or-attach ------------------------------------------------------------------


def test_identical_start_attaches_and_runs_once(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "runs.txt"
    command = gate_jobs.command("attach", marker=marker)
    job = gate_jobs.start(repo, "unit", command)
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    capsys.readouterr()

    assert _start("unit", command) == 75

    err = capsys.readouterr().err
    assert "CW_GATE_JOB_STARTED" not in err
    assert _printed_args(err) == ["run", "--job", job]
    assert gate_jobs.job_dirs(repo) == [job]
    assert run_count(marker) == 1


def test_the_command_a_start_call_prints_collects_that_run(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "printed-runs.txt"
    command = gate_jobs.command("printed", code=5, marker=marker)
    assert _start("unit", command) == 75
    err = capsys.readouterr().err
    job = _job_id(err)
    gate_jobs.release("printed")
    gate_jobs.wait_exited(repo, job)

    assert _gj.main(_printed_args(err)) == 5

    assert f"CW_GATE_JOB_DONE job={job}" in capsys.readouterr().err
    assert run_count(marker) == 1
    assert gate_jobs.job_dirs(repo) == [job]


def test_changed_head_supersedes_then_runs_again_with_its_own_status(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "super-runs.txt"
    # Each run exits with its own ordinal.
    command = f"echo run >> {marker}; n=$(grep -c run {marker}); " + gate_jobs.command(
        "super"
    ).replace("exit 0", "exit $n")
    gate_jobs.start(repo, "super", command)
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    capsys.readouterr()
    _commit(repo, "next.txt")

    assert _start("super", command) == 75

    err = capsys.readouterr().err
    assert "superseded=1" in err
    assert _printed_args(err) == ["run", "--name", "super", "--command", command]
    assert run_count(marker) == 1

    gate_jobs.release("super")
    wait_until(
        lambda: all(
            (repo / ".cw" / "gate-jobs" / job / "exit.json").exists()
            for job in gate_jobs.job_dirs(repo)
        ),
        "the superseded job to exit",
    )
    assert _gj.main([*_printed_args(err), "--wait-seconds", "10"]) == 2
    assert "exit=2 " in capsys.readouterr().err
    assert run_count(marker) == 2


def test_a_different_command_under_one_name_waits_instead_of_running(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    job = gate_jobs.start(repo, "push", gate_jobs.command("first"))
    other = tmp_path / "other-runs.txt"
    capsys.readouterr()

    assert _start("push", f"echo run >> {other}") == 75

    assert "superseded=1" in capsys.readouterr().err
    assert gate_jobs.job_dirs(repo) == [job]
    assert run_count(other) == 0


@pytest.mark.parametrize("collected", [False, True])
def test_a_start_after_a_finished_job_runs_the_command_again(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
    collected: bool,
) -> None:
    marker = tmp_path / "again-runs.txt"
    command = gate_jobs.command("again", marker=marker)
    first = gate_jobs.start(repo, "unit", command)
    gate_jobs.release("again")
    gate_jobs.wait_exited(repo, first)
    if collected:
        assert _poll(first) == 0
    capsys.readouterr()

    assert _start("unit", command, wait="10") == 0

    err = capsys.readouterr().err
    second = _job_id(err)
    assert second != first
    assert f"CW_GATE_JOB_DONE job={second}" in err
    assert run_count(marker) == 2


def test_an_uncommitted_edit_supersedes_a_running_job(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "dirty-runs.txt"
    command = gate_jobs.command("dirty", marker=marker)
    job = gate_jobs.start(repo, "unit", command)
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    capsys.readouterr()
    (repo / "seed.txt").write_text("edited\n")

    assert _start("unit", command) == 75

    err = capsys.readouterr().err
    assert "superseded=1" in err
    assert _printed_args(err) == ["run", "--name", "unit", "--command", command]
    assert gate_jobs.job_dirs(repo) == [job]
    assert run_count(marker) == 1


def test_an_untracked_file_from_the_gate_is_stale_once_then_converges(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = f"echo artefact > {repo / 'out.txt'}; " + gate_jobs.command("art")
    job = gate_jobs.start(repo, "build", command)
    gate_jobs.release("art")
    assert _poll(job) == 75
    assert "changed=tree exit=0 " in capsys.readouterr().err

    assert _start("build", command, wait="10") == 0

    err = capsys.readouterr().err
    assert "CW_GATE_JOB_DONE" in err
    assert "CW_GATE_JOB_STALE" not in err


# --- Lost and orphaned ----------------------------------------------------------------


def _lose_by_poll(
    repo: Path, gate_jobs: GateJobs, tag: str, capsys: pytest.CaptureFixture[str]
) -> str:
    job = gate_jobs.start(repo, "lost", gate_jobs.command(tag))
    gate_jobs.kill_group(repo, job)
    capsys.readouterr()
    assert _poll(job) == 75
    return capsys.readouterr().err


def test_three_losses_by_poll_are_not_run_and_the_count_restarts(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "a", capsys)
    assert "lost=2/3" in _lose_by_poll(repo, gate_jobs, "b", capsys)
    third = _lose_by_poll(repo, gate_jobs, "c", capsys)
    assert "CW_GATE_JOB_NOT_RUN gate=lost lost=3" in third
    assert "CW_GATE_JOB_LOST" not in third
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "d", capsys)


def test_three_losses_seen_by_start_calls_are_not_run(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = gate_jobs.command("sel")
    for _ in range(3):
        # Each start after the first finds the previous job lost and counts it.
        job = gate_jobs.start(repo, "lost", command)
        gate_jobs.kill_group(repo, job)
    capsys.readouterr()

    assert _start("lost", command) == 75

    err = capsys.readouterr().err
    assert "CW_GATE_JOB_NOT_RUN gate=lost lost=3" in err
    assert "CW_GATE_JOB_STARTED" not in err
    assert len(gate_jobs.job_dirs(repo)) == 3
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "after", capsys)


def _record_done(
    repo: Path, gate_jobs: GateJobs, job: str, capsys: pytest.CaptureFixture[str]
) -> None:
    del repo, capsys
    gate_jobs.release("exit")
    assert _poll(job) == 0


def _record_stale(
    repo: Path, gate_jobs: GateJobs, job: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "moved.txt")
    gate_jobs.release("exit")
    assert _poll(job) == 75
    assert "CW_GATE_JOB_STALE" in capsys.readouterr().err


@pytest.mark.parametrize("record", [_record_done, _record_stale])
def test_any_recorded_exit_restarts_the_loss_count(
    repo: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
    record: Callable[..., None],
) -> None:
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "a", capsys)
    job = gate_jobs.start(repo, "lost", gate_jobs.command("exit"))
    record(repo, gate_jobs, job, capsys)
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "b", capsys)


def test_a_superseded_jobs_exit_restarts_the_loss_count(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "a", capsys)
    gate_jobs.start(repo, "lost", gate_jobs.command("old"))
    capsys.readouterr()
    # The superseded job ends inside the call's own wait window.
    monkeypatch.setattr(_gj, "_reap", lambda: gate_jobs.release("old"))
    assert _start("lost", gate_jobs.command("new"), wait="3") == 75
    job = _job_id(capsys.readouterr().err)
    monkeypatch.undo()
    monkeypatch.chdir(repo)
    gate_jobs.kill_group(repo, job)

    assert _poll(job) == 75
    assert "lost=1/3" in capsys.readouterr().err


def test_an_unwatched_exit_restarts_the_loss_count(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "a", capsys)
    assert "lost=2/3" in _lose_by_poll(repo, gate_jobs, "b", capsys)
    # A run that exits with no call polling it: nothing watches the exit.
    job = gate_jobs.start(repo, "lost", gate_jobs.command("exit"))
    _commit(repo, "moved.txt")
    gate_jobs.release("exit")
    gate_jobs.wait_exited(repo, job)

    assert "lost=1/3" in _lose_by_poll(repo, gate_jobs, "c", capsys)


def test_orphaned_group_waits_instead_of_losing(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "orphan-runs.txt"
    job = gate_jobs.start(repo, "orphan", gate_jobs.command("orphan", marker=marker))
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    gate_jobs.kill_runner(repo, job)
    capsys.readouterr()

    assert _poll(job, wait="0.2") == 75

    err = capsys.readouterr().err
    assert "CW_GATE_JOB_PENDING" in err
    assert "orphaned=1" in err
    assert "CW_GATE_JOB_LOST" not in err


def _fake_job(repo: Path, pid: int, token: str) -> str:
    """A job whose runner is gone and whose recorded group is *pid*'s."""
    job = "f" * 32
    directory = repo / ".cw" / "gate-jobs" / job
    directory.mkdir(parents=True)
    head = git_in(repo, "rev-parse", "HEAD").strip()
    (directory / "job.json").write_text(
        json.dumps(
            {
                "name": "reused",
                "command": "true",
                "head": head,
                "tree": "x",
                "started": 0,
            }
        )
    )
    (directory / "lock").write_text("")
    (directory / "process.json").write_text(
        json.dumps({"pid": pid, "pgid": pid, "token": token})
    )
    return job


def test_a_reused_process_group_reads_as_lost(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unrelated = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        real = _gj.gate_key.process_start_token(unrelated.pid, _gj.gate_key.Probe())
        assert real is not None
        wrong = (
            real.rsplit(":", 1)[0] + ":1"
            if real.startswith("proc:")
            else "ps:Thu Jan 1 00:00:00 1970"
        )
        job = _fake_job(repo, unrelated.pid, wrong)

        assert _poll(job, wait="0.2") == 75

        assert "CW_GATE_JOB_LOST" in capsys.readouterr().err
        assert unrelated.poll() is None  # nothing was signalled
    finally:
        unrelated.kill()
        unrelated.wait()


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_group_recorded_before_a_reboot_reads_as_lost(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The leader exits at once and leaves a member, so only the boot id differs.
    leader = subprocess.Popen(
        ["bash", "-c", "sleep 60 >/dev/null 2>&1 &"], start_new_session=True
    )
    leader.wait()
    try:
        job = _fake_job(repo, leader.pid, _EARLIER_BOOT)

        assert _poll(job, wait="0.2") == 75

        assert "CW_GATE_JOB_LOST" in capsys.readouterr().err
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)


def test_a_start_against_an_orphaned_job_runs_nothing_new(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "orphan-start-runs.txt"
    command = gate_jobs.command("orphan-start", marker=marker)
    job = gate_jobs.start(repo, "orphan", command)
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    gate_jobs.kill_runner(repo, job)
    capsys.readouterr()

    assert _start("orphan", command, wait="0.2") == 75

    err = capsys.readouterr().err
    assert "orphaned=1" in err
    assert "CW_GATE_JOB_STARTED" not in err
    assert gate_jobs.job_dirs(repo) == [job]
    assert run_count(marker) == 1


def _losses(repo: Path) -> dict[str, int]:
    path = repo / ".cw" / "gate-jobs" / "lost.json"
    if not path.exists():
        return {}
    data: dict[str, int] = json.loads(path.read_text())
    return data


def test_a_lost_job_under_wait_only_is_finished_and_not_counted(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    job = gate_jobs.start(repo, "lost", gate_jobs.command("waited"))
    gate_jobs.kill_group(repo, job)
    capsys.readouterr()

    assert _poll(job, "--wait-only") == 75

    err = capsys.readouterr().err
    assert f"CW_GATE_JOB_FINISHED job={job}" in err
    assert "CW_GATE_JOB_LOST" not in err
    assert _losses(repo) == {}
    assert not (repo / ".cw" / "gate-jobs" / job / "lost").exists()


def test_a_superseded_jobs_loss_is_recorded(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = gate_jobs.start(repo, "lost", gate_jobs.command("lost-old"))
    capsys.readouterr()
    killed: list[str] = []

    def kill_the_superseded_job() -> None:
        if not killed:
            killed.append(old)
            gate_jobs.kill_group(repo, old)

    # The superseded job dies inside the call's own wait window.
    monkeypatch.setattr(_gj, "_reap", kill_the_superseded_job)

    assert _start("lost", gate_jobs.command("lost-new"), wait="3") == 75

    assert killed == [old]
    assert "CW_GATE_JOB_STARTED" in capsys.readouterr().err
    assert (repo / ".cw" / "gate-jobs" / old / "lost").exists()
    assert _losses(repo) == {"lost": 1}


@pytest.mark.parametrize("orphaned", [False, True])
def test_pending_names_the_elapsed_time_and_process_group(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    capsys: pytest.CaptureFixture[str],
    orphaned: bool,
) -> None:
    marker = tmp_path / "pending-runs.txt"
    job = gate_jobs.start(repo, "slow", gate_jobs.command("slow", marker=marker))
    wait_until(lambda: run_count(marker) == 1, "the gate to start")
    pgid = gate_jobs.process(repo, job)["pgid"]
    if orphaned:
        gate_jobs.kill_runner(repo, job)
    capsys.readouterr()

    assert _poll(job, wait="0.2") == 75

    [line] = [
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("CW_GATE_JOB_PENDING")
    ]
    assert re.search(rf" elapsed_s=\d+ pgid={pgid}( |$)", line)
    assert ("orphaned=1" in line) is orphaned


# --- The detached runner --------------------------------------------------------------


def test_the_job_survives_its_launcher(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    command = gate_jobs.command("parent")
    launcher = _run_script(
        repo, "run", "--name", "parent", "--command", command, "--wait-seconds", "0.2"
    )
    assert launcher.returncode == 75
    job = _job_id(launcher.stdout)
    pid = int(str(gate_jobs.process(repo, job)["pid"]))
    assert os.getsid(pid) != os.getsid(0)

    gate_jobs.release("parent")
    assert _poll(job) == 0
    assert "CW_GATE_JOB_DONE" in capsys.readouterr().err


def test_real_runner_replays_both_streams_and_passes_the_environment(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "lock_fds.py"
    probe.write_text(
        "import os, pathlib\n"
        "locks = {(s.st_dev, s.st_ino) for s in\n"
        "    (p.stat() for p in pathlib.Path('.cw/gate-jobs').glob('*/lock'))}\n"
        "held = 0\n"
        "for fd in range(3, 256):\n"
        "    try:\n"
        "        s = os.fstat(fd)\n"
        "    except OSError:\n"
        "        continue\n"
        "    held += (s.st_dev, s.st_ino) in locks\n"
        "print(f'locks={len(locks)} held={held}')\n"
    )
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -o Marker=yes")
    command = (
        "echo out-line; echo err-line >&2; "
        'echo "ssh=$GIT_SSH_COMMAND"; '
        f"{shlex.quote(sys.executable)} {shlex.quote(str(probe))}"
    )

    result = _run_script(
        repo, "run", "--name", "replay", "--command", command, "--wait-seconds", "20"
    )

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    first, last = [i for i, line in enumerate(lines) if "CW_GATE_JOB_DONE" in line]
    assert lines[first + 1 : last] == [
        "out-line",
        "err-line",
        "ssh=ssh -o Marker=yes",
        "locks=1 held=0",
    ]


def _locked_job_dir(tmp_path: Path, name: str) -> tuple[Path, int]:
    directory = tmp_path / name
    directory.mkdir()
    lock_fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return directory, lock_fd


def test_runner_records_its_process_and_status_then_frees_the_lock(
    repo: Path, tmp_path: Path
) -> None:
    directory, lock_fd = _locked_job_dir(tmp_path, "job")
    (directory / "job.json").write_text(
        json.dumps({"name": "inproc", "command": "exit 4"})
    )

    assert _gj._runner(str(directory), str(lock_fd)) == 0

    process = json.loads((directory / "process.json").read_text())
    assert process["pid"] == os.getpid()
    assert process["pgid"] == os.getpgrp()
    assert process["token"]
    assert json.loads((directory / "exit.json").read_text()) == {"code": 4}
    assert not _gj._lock_held(directory)
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(lock_fd)


def test_runner_without_job_json_returns_1(tmp_path: Path) -> None:
    directory, lock_fd = _locked_job_dir(tmp_path, "empty")
    try:
        assert _gj._runner(str(directory), str(lock_fd)) == 1
        assert not (directory / "exit.json").exists()
    finally:
        os.close(lock_fd)


# --- Named gates and recording --------------------------------------------------------


def _declare_gate(repo: Path) -> None:
    (repo / "CLAUDE.md").write_text(
        "## Quality Gates\n\n- smoke: echo detected-gate-ran\n"
    )
    git_in(repo, "add", "CLAUDE.md")
    git_in(repo, "commit", "-q", "-m", "declare a gate")


def _prep_pr_state(repo: Path, *args: str) -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, str(_SCRIPTS / "prep_pr_state.py"), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    data: dict[str, object] = json.loads(result.stdout)
    return data


def test_a_named_gate_runs_the_detected_command(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    _declare_gate(repo)
    detected = _prep_pr_state(repo, "detect-gates")["gates"]
    assert isinstance(detected, list)
    [command] = [gate["command"] for gate in detected if gate["name"] == "smoke"]

    assert _gj.main(["run", "--name", "smoke", "--wait-seconds", "10"]) == 0

    assert capsys.readouterr().out == "detected-gate-ran\n"
    [job] = gate_jobs.job_dirs(repo)
    data = json.loads((repo / ".cw" / "gate-jobs" / job / "job.json").read_text())
    assert data["command"] == command


def test_a_done_pass_can_be_recorded(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _declare_gate(repo)
    assert _gj.main(["run", "--name", "smoke", "--wait-seconds", "10"]) == 0
    assert "CW_GATE_JOB_DONE" in capsys.readouterr().err

    assert _prep_pr_state(repo, "gate-pass", "record", "smoke")["recorded"] is True


# --- The test gate itself -------------------------------------------------------------


@pytest.mark.parametrize(
    ("directory", "max_polls", "code"),
    [("gone", 10_000, ORPHANED_GATE_EXIT), (".", 2, EXPIRED_GATE_EXIT)],
)
def test_an_unreleased_test_gate_ends_by_itself(
    tmp_path: Path, directory: str, max_polls: int, code: int
) -> None:
    command = release_gate_command(
        tmp_path / directory / "never-released", max_polls=max_polls
    )

    result = subprocess.run(["bash", "-c", command], check=False, timeout=30)

    assert result.returncode == code


# --- The caller's directory -----------------------------------------------------------


def _subdir(repo: Path) -> Path:
    directory = repo / "package"
    directory.mkdir()
    return directory


def test_the_command_runs_in_the_callers_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    package = _subdir(repo)
    monkeypatch.chdir(package)

    assert _start("where", "pwd -P", wait="10") == 0

    assert capsys.readouterr().out == f"{package}\n"
    [job] = (repo / ".cw" / "gate-jobs").glob("*/job.json")
    assert json.loads(job.read_text())["cwd"] == str(package)
    assert not (package / ".cw").exists()


def test_a_named_gate_is_detected_from_the_callers_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _declare_gate(repo)
    package = _subdir(repo)
    (package / "CLAUDE.md").write_text("## Quality Gates\n\n- smoke: echo package\n")
    monkeypatch.chdir(package)

    assert _gj.main(["run", "--name", "smoke", "--wait-seconds", "10"]) == 0

    assert capsys.readouterr().out == "package\n"


def test_a_job_from_another_directory_is_never_attached_or_offered(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = gate_jobs.command("cwd")
    job = gate_jobs.start(repo, "unit", command)
    monkeypatch.chdir(_subdir(repo))
    capsys.readouterr()

    assert _start("unit", command) == 75

    err = capsys.readouterr().err
    assert "superseded=1" in err
    assert "--job" not in err
    assert gate_jobs.job_dirs(repo) == [job]
    monkeypatch.setattr(_gj, "_tree_state", _raising)
    assert _start("unit", command) == 75
    assert "reason=fault job=unknown" in capsys.readouterr().err


# --- No clock on the gate -------------------------------------------------------------


def test_one_call_waits_less_than_the_tool_timeout() -> None:
    assert _gj.WAIT_SECONDS < 180
    assert _gj.WAIT_SECONDS * 1000 < 200_000


@pytest.mark.parametrize("script", ["gate_job.py", "gate_slot.py"])
def test_no_timeout_or_signal_reaches_the_gate(script: str) -> None:
    calls = [
        node
        for node in ast.walk(ast.parse((_SCRIPTS / script).read_text()))
        if isinstance(node, ast.Call)
    ]
    assert not [
        keyword
        for call in calls
        for keyword in call.keywords
        if keyword.arg == "timeout"
    ]
    methods = [
        (call.func.attr, call) for call in calls if isinstance(call.func, ast.Attribute)
    ]
    assert not [
        name for name, _ in methods if name in {"kill", "terminate", "send_signal"}
    ]
    # killpg is the liveness probe only: signal 0.
    assert all(
        ast.literal_eval(call.args[1]) == 0
        for name, call in methods
        if name == "killpg"
    )


# --- Errors ---------------------------------------------------------------------------


def test_usage_and_repo_errors_name_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _gj.main(["run", "--name", "x", "--command", "true"]) == 75
    assert "reason=not-a-git-repo job=none" in capsys.readouterr().err
    assert _gj.main(["run", "--wait-only"]) == 75
    assert "reason=usage job=none" in capsys.readouterr().err


def test_an_abbreviated_option_is_a_usage_error(
    repo: Path, gate_jobs: GateJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _gj.main(["run", "--name", "x", "--comm=true"]) == 75
    assert "CW_GATE_JOB_ERROR reason=usage" in capsys.readouterr().err
    assert gate_jobs.job_dirs(repo) == []


def test_bad_name_and_unknown_gate_are_errors(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _gj.main(["run", "--name", "bad name", "--command", "true"]) == 75
    assert "reason=bad-name job=none" in capsys.readouterr().err
    assert _gj.main(["run", "--name", "nope"]) == 75
    assert "reason=unknown-gate job=none" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name",
    [
        "./gradlew",
        "scripts/check.sh",
        ".venv/bin/pytest",
        "CI=1",
        "PYTHONPATH=src",
        "bin/rails",
        "g++:lint",
    ],
)
def test_every_name_detect_gates_can_print_starts_a_job(
    repo: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert _start(name, "true", wait="10") == 0
    err = capsys.readouterr().err
    assert f"gate={name}" in err
    assert "bad-name" not in err


@pytest.mark.parametrize("name", ["", "a\tb", "a\nb", "a\x07b", "a\u200bb", "x" * 257])
def test_a_name_with_spaces_controls_or_no_bound_is_refused(
    repo: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert _start(name, "true") == 75
    assert "reason=bad-name job=none" in capsys.readouterr().err


def test_a_fault_after_launch_names_the_job(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_gj, "_await", _raising)
    assert _start("boom", gate_jobs.command("boom")) == 75
    err = capsys.readouterr().err
    assert f"reason=fault job={_job_id(err)}" in err


def test_a_fault_while_attached_names_the_job(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = gate_jobs.command("att")
    job = gate_jobs.start(repo, "att", command)
    capsys.readouterr()
    monkeypatch.setattr(_gj, "_await", _raising)

    assert _start("att", command) == 75
    assert f"reason=fault job={job}" in capsys.readouterr().err


def test_a_fault_before_the_scan_names_only_a_job_of_the_same_command(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = gate_jobs.command("early")
    job = gate_jobs.start(repo, "early", command)
    capsys.readouterr()
    monkeypatch.setattr(_gj, "_tree_state", _raising)

    assert _start("early", command) == 75
    assert f"reason=fault job={job}" in capsys.readouterr().err
    # Another command under the same name: its id must not be offered.
    assert _start("early", "true") == 75
    assert "reason=fault job=unknown" in capsys.readouterr().err
    assert _start("other", "true") == 75
    assert "reason=fault job=none" in capsys.readouterr().err


def test_a_fault_on_a_superseded_wait_offers_no_job_id(
    repo: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gate_jobs.start(repo, "sup", gate_jobs.command("sup"))
    capsys.readouterr()
    monkeypatch.setattr(_gj, "_await", _raising)

    assert _start("sup", "true") == 75
    assert "reason=fault job=unknown" in capsys.readouterr().err


@pytest.mark.parametrize(("running", "field"), [(False, "none"), (True, "unknown")])
def test_a_failed_gate_detection_names_no_job_it_cannot_rule_out(
    repo: Path,
    tmp_path: Path,
    gate_jobs: GateJobs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    running: bool,
    field: str,
) -> None:
    if running:
        gate_jobs.start(repo, "smoke", gate_jobs.command("detect"))
        capsys.readouterr()
    scripts = tmp_path / "broken-scripts"
    scripts.mkdir()
    (scripts / "prep_pr_state.py").write_text("raise SystemExit(1)\n")
    monkeypatch.setattr(_gj, "SIBLING_DIR", scripts)

    assert _gj.main(["run", "--name", "smoke"]) == 75

    assert f"reason=detect-gates-failed job={field}" in capsys.readouterr().err


def test_a_failed_registry_scan_says_unknown(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _start("seed", "true", wait="10") == 0
    capsys.readouterr()
    monkeypatch.setattr(_gj, "_jobs", _raising)

    assert _start("seed", "true") == 75
    assert "reason=fault job=unknown" in capsys.readouterr().err


def test_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _gj.main(["run", "--help"])
    assert exc.value.code == 0
