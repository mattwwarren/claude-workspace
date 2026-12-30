"""Gate job fixtures (#4267): release-file gates and a cleaning ``gate_jobs``.

A test gate waits on a release file, so a test decides when its job ends and
never sleeps for long. It also ends by itself, because a killed pytest leaves
the detached job behind: when the release file's directory is gone, or after a
fixed number of polls. The non-autouse ``gate_jobs`` fixture launches jobs
through the real ``.claude/scripts/gate_job.py`` (loaded in process). Its
teardown writes every release file it handed out, waits for the runners, then
signals only the process groups that this test's own repos recorded in
``process.json``, after checking that the recorded leader still has its start
token (or is gone). A group that survives that fails the test.

Registered through ``pytest_plugins`` in ``tests/conftest.py``.
"""

from __future__ import annotations

import contextlib
import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.guard_fences import load_guard_script_module
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

GATE_JOB_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "gate_job.py"
GATE_JOBS_DIR = Path(".cw") / "gate-jobs"
PENDING_EXIT = 75
_START_WAIT_SECONDS = "0.2"
_SETTLE_SECONDS = 5.0
_SETTLE_POLL_SECONDS = 0.05
# Bounds the teardown wait on a runner Popen; a timeout means a runner in a repo
# the fixture does not track, and should fail loudly (#4350).
_REAP_TIMEOUT_S = 5.0
# A test gate nobody releases: at 0.05s a poll, at least two minutes.
_MAX_GATE_POLLS = 2400
ORPHANED_GATE_EXIT = 97
EXPIRED_GATE_EXIT = 98


def load_gate_job_module() -> ModuleType:
    """``gate_job.py`` loaded in process, so its lines count toward coverage."""
    return load_guard_script_module(GATE_JOB_SCRIPT, "gate_job_fixture_module")


def release_gate_command(
    release: Path,
    code: int = 0,
    marker: Path | None = None,
    max_polls: int = _MAX_GATE_POLLS,
) -> str:
    """A gate that waits for *release* to exist, then exits *code*.

    With *marker*, each run first appends one line to it. It exits
    ``ORPHANED_GATE_EXIT`` once *release*'s directory is gone and
    ``EXPIRED_GATE_EXIT`` after *max_polls* polls.
    """
    count = f"echo run >> {marker}; " if marker is not None else ""
    return (
        f"{count}polls=0; while [ ! -f {release} ]; do "
        f"[ -d {release.parent} ] || exit {ORPHANED_GATE_EXIT}; "
        f"polls=$((polls+1)); [ $polls -le {max_polls} ] || exit {EXPIRED_GATE_EXIT}; "
        f"sleep 0.05; done; exit {code}"
    )


def wait_until(predicate: Callable[[], bool], what: str) -> None:
    """Poll *predicate* with a deadline; a miss fails the test."""
    deadline = time.monotonic() + _SETTLE_SECONDS
    while not predicate():
        if time.monotonic() >= deadline:
            msg = f"timed out waiting for {what}"
            raise AssertionError(msg)
        time.sleep(_SETTLE_POLL_SECONDS)


def run_count(marker: Path) -> int:
    """How many times a marker-counting gate has started."""
    return len(marker.read_text().splitlines()) if marker.exists() else 0


class GateJobs:
    """Starts gate jobs in repos and remembers them for teardown."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self._repos: list[Path] = []
        self._releases: list[Path] = []
        self.module = load_gate_job_module()
        self._modules: list[ModuleType] = [self.module]

    def adopt(self, module: ModuleType) -> None:
        """Register another loaded ``gate_job`` instance for the teardown reap.

        Each instance keeps its own ``_CHILDREN``; a runner launched through an
        instance this object does not know would never be waited (#4350).
        """
        self._modules.append(module)

    def release_file(self, tag: str) -> Path:
        return self._tmp_path / f"gate-release-{tag}"

    def command(self, tag: str, code: int = 0, marker: Path | None = None) -> str:
        release = self.release_file(tag)
        self._releases.append(release)
        return release_gate_command(release, code, marker)

    def release(self, tag: str) -> None:
        self.release_file(tag).write_text("go\n")

    def track(self, repo: Path) -> None:
        """Clean up whatever jobs *repo* ends up holding."""
        if repo not in self._repos:
            self._repos.append(repo)

    def start(self, repo: Path, name: str, command: str) -> str:
        """Start one job in *repo* and return its id; it must still be running."""
        self.track(repo)
        before = set(self._job_dirs(repo))
        self._monkeypatch.chdir(repo)
        code = self.module.main(
            [
                "run",
                "--name",
                name,
                "--command",
                command,
                "--wait-seconds",
                _START_WAIT_SECONDS,
            ]
        )
        assert code == PENDING_EXIT
        [job_id] = set(self._job_dirs(repo)) - before
        return job_id

    def wait_exited(self, repo: Path, job_id: str) -> None:
        """Wait until the runner has written ``exit.json`` and dropped its lock."""
        directory = repo / GATE_JOBS_DIR / job_id
        wait_until(
            lambda: (
                (directory / "exit.json").exists()
                and not self.module._lock_held(directory)
            ),
            f"gate job {job_id} to exit",
        )

    def process(self, repo: Path, job_id: str) -> dict[str, object]:
        """The job's ``process.json``, once its runner has written it."""
        path = repo / GATE_JOBS_DIR / job_id / "process.json"
        wait_until(lambda: self.module._read_json(path) is not None, str(path))
        record: dict[str, object] = self.module._read_json(path)
        return record

    def kill_group(self, repo: Path, job_id: str) -> None:
        """SIGKILL the runner and its gate, and wait for the group to empty."""
        directory = repo / GATE_JOBS_DIR / job_id
        os.killpg(int(str(self.process(repo, job_id)["pgid"])), signal.SIGKILL)
        wait_until(lambda: self._group_gone(directory), f"group of {job_id} to die")

    def kill_runner(self, repo: Path, job_id: str) -> None:
        """SIGKILL the runner only, leaving its gate command running."""
        directory = repo / GATE_JOBS_DIR / job_id
        pid = int(str(self.process(repo, job_id)["pid"]))
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        wait_until(
            lambda: not self.module._lock_held(directory), f"lock of {job_id} to drop"
        )

    @staticmethod
    def _job_dirs(repo: Path) -> list[str]:
        state = repo / GATE_JOBS_DIR
        if not state.is_dir():
            return []
        return [entry.name for entry in state.iterdir() if entry.is_dir()]

    def job_dirs(self, repo: Path) -> list[str]:
        return self._job_dirs(repo)

    def cleanup(self) -> None:
        for release in self._releases:
            release.write_text("go\n")
        survivors = [
            job_id
            for repo in self._repos
            for job_id in self._job_dirs(repo)
            if not self._end_group(repo / GATE_JOBS_DIR / job_id)
        ]
        if survivors:
            msg = f"gate job process groups survived teardown: {survivors}"
            raise AssertionError(msg)
        # Reap every runner Popen the instances launched: _reap() drops only the
        # children whose returncode is already set, so an unwaited child would
        # warn "subprocess N is still running" at garbage collection (#4350).
        for module in self._modules:
            for child in module._CHILDREN:
                child.wait(timeout=_REAP_TIMEOUT_S)
            module._CHILDREN.clear()

    def _end_group(self, directory: Path) -> bool:
        """Let the job's group finish, else signal it; False if it survives."""
        with contextlib.suppress(AssertionError):
            wait_until(lambda: self._group_gone(directory), "the group to finish")
            return True
        process = self.module._read_json(directory / "process.json")
        if process is None:
            return False
        token = self.module.gate_key.process_start_token(
            int(str(process["pid"])), self.module.gate_key.Probe()
        )
        if token is not None and token != process.get("token"):
            return True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(int(str(process["pgid"])), signal.SIGTERM)
        with contextlib.suppress(AssertionError):
            wait_until(lambda: self._group_gone(directory), "the signalled group")
            return True
        return False

    def _group_gone(self, directory: Path) -> bool:
        process = self.module._read_json(directory / "process.json")
        if process is None:
            return not self.module._lock_held(directory)
        pgid = int(str(process["pgid"]))
        if pgid == os.getpgrp():
            # A runner driven in process, or one not detached: never signal
            # the test run's own group.
            return True
        with contextlib.suppress(ChildProcessError):
            os.waitpid(int(str(process["pid"])), os.WNOHANG)
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # macOS reports EPERM for signal 0 at a group whose members are
            # zombies awaiting reaping. Same reading as gate_job._group_alive:
            # still present, so keep waiting rather than fail the probe.
            return False
        return False


@pytest.fixture
def gate_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[GateJobs]:
    """Launch real gate jobs; teardown releases them and cleans up their groups."""
    jobs = GateJobs(tmp_path, monkeypatch)
    yield jobs
    jobs.cleanup()
