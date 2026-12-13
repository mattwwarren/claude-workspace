"""Gate job fixtures (#4267): release-file gates and a cleaning ``gate_jobs``.

A test gate waits on a release file, so a test decides when its job ends and
never sleeps for long. The non-autouse ``gate_jobs`` fixture launches jobs
through the real ``.claude/scripts/gate_job.py`` (loaded in process), and its
teardown writes every release file, waits briefly for the runners, then signals
only the process groups that this test's own jobs recorded in ``process.json``,
after checking that the recorded leader still has its start token (or is gone).

Registered through ``pytest_plugins`` in ``tests/conftest.py``.
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.guard_fences import load_guard_script_module
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

GATE_JOB_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "gate_job.py"
GATE_JOBS_DIR = Path(".cw") / "gate-jobs"
PENDING_EXIT = 75
_START_WAIT_SECONDS = "0.2"
_SETTLE_SECONDS = 5.0
_SETTLE_POLL_SECONDS = 0.05


def load_gate_job_module() -> ModuleType:
    """``gate_job.py`` loaded in process, so its lines count toward coverage."""
    return load_guard_script_module(GATE_JOB_SCRIPT, "gate_job_fixture_module")


def release_gate_command(release: Path, code: int = 0) -> str:
    """A gate that waits for *release* to exist, then exits *code*."""
    return f"until [ -f {release} ]; do sleep 0.05; done; exit {code}"


class GateJobs:
    """Starts gate jobs in repos and remembers them for teardown."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self._repos: list[Path] = []
        self._releases: list[Path] = []
        self.module = load_gate_job_module()

    def release_file(self, tag: str) -> Path:
        return self._tmp_path / f"gate-release-{tag}"

    def command(self, tag: str, code: int = 0) -> str:
        release = self.release_file(tag)
        self._releases.append(release)
        return release_gate_command(release, code)

    def release(self, tag: str) -> None:
        self.release_file(tag).write_text("go\n")

    def start(self, repo: Path, name: str, command: str) -> str:
        """Start one job in *repo* and return its id; it must still be running."""
        if repo not in self._repos:
            self._repos.append(repo)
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
        deadline = time.monotonic() + _SETTLE_SECONDS
        while time.monotonic() < deadline:
            if (directory / "exit.json").exists() and not self.module._lock_held(
                directory
            ):
                return
            time.sleep(_SETTLE_POLL_SECONDS)
        msg = f"gate job {job_id} did not exit"
        raise AssertionError(msg)

    @staticmethod
    def _job_dirs(repo: Path) -> list[str]:
        state = repo / GATE_JOBS_DIR
        if not state.is_dir():
            return []
        return [entry.name for entry in state.iterdir() if entry.is_dir()]

    def cleanup(self) -> None:
        for release in self._releases:
            release.write_text("go\n")
        for repo in self._repos:
            for job_id in self._job_dirs(repo):
                self._settle_or_signal(repo / GATE_JOBS_DIR / job_id)

    def _settle_or_signal(self, directory: Path) -> None:
        deadline = time.monotonic() + _SETTLE_SECONDS
        while time.monotonic() < deadline:
            if (directory / "exit.json").exists():
                return
            time.sleep(_SETTLE_POLL_SECONDS)
        process = self.module._read_json(directory / "process.json")
        if process is None:
            return
        pid = int(str(process["pid"]))
        token = self.module.gate_key.process_start_token(
            pid, self.module.gate_key.Probe()
        )
        if token is not None and token != process.get("token"):
            return
        try:
            os.killpg(int(str(process["pgid"])), signal.SIGTERM)
        except ProcessLookupError:
            return


@pytest.fixture
def gate_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[GateJobs]:
    """Launch real gate jobs; teardown releases them and cleans up their groups."""
    jobs = GateJobs(tmp_path, monkeypatch)
    yield jobs
    jobs.cleanup()
