"""Real-process tests for :mod:`cw.declared_command` (#2917, #4269)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cw.declared_command import CommandWatch, run_declared_command
from tests._shared.process_liveness import (
    DEATH_DEADLINE_SECONDS,
    DEATH_POLL_SECONDS,
    wait_dead,
)

pytestmark = pytest.mark.platform_sensitive

# A helper started without redirection keeps the inherited stdout open.
_HELPER_HOLDING_STDOUT = (
    "import subprocess, sys\n"
    "sleeper = [sys.executable, '-c', 'import time; time.sleep(60)']\n"
    "child = subprocess.Popen(sleeper)\n"
    "open({pid_file!r}, 'w').write(str(child.pid))\n"
    "print('leader done', flush=True)\n"
)


# Well under the 60 s sleepers: a missing group kill shows as a long wait.
_PROMPT_SECONDS = 30


def _sigkill_recorded(pid_file: Path) -> None:
    """Best-effort cleanup so a regression never leaks the 60 s sleeper."""
    if pid_file.exists():
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + DEATH_DEADLINE_SECONDS
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(DEATH_POLL_SECONDS)


def test_returns_at_exit_while_a_helper_holds_stdout_without_a_timeout(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "helper.pid"
    code = _HELPER_HOLDING_STDOUT.format(pid_file=str(pid_file))
    started = time.monotonic()
    try:
        outcome = run_declared_command(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=None,
        )
        elapsed = time.monotonic() - started
        helper = int(pid_file.read_text(encoding="utf-8"))
        died = wait_dead(helper)
    finally:
        _sigkill_recorded(pid_file)

    assert elapsed < 30
    assert outcome.returncode == 0
    assert outcome.timed_out is False
    assert "leader done" in outcome.tail
    assert died, f"helper {helper} survived the clean-exit group kill"


def test_on_start_gets_the_group_and_output_lands_in_the_file(tmp_path: Path) -> None:
    seen: list[tuple[int, str]] = []
    log = tmp_path / "command.log"
    code = "import os, sys\nprint(os.getpgid(0), flush=True)\nsys.exit(3)\n"

    outcome = run_declared_command(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout=None,
        watch=CommandWatch(
            output_path=log, on_start=lambda pgid, argv0: seen.append((pgid, argv0))
        ),
    )

    assert outcome.returncode == 3
    assert seen == [(int(log.read_text(encoding="utf-8").strip()), sys.executable)]
    assert outcome.tail.strip() == str(seen[0][0])


def test_on_start_failure_kills_the_group_and_reraises(tmp_path: Path) -> None:
    pid_file = tmp_path / "started.pid"
    code = f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
    code += "time.sleep(60)\n"

    def _boom(_pgid: int, _argv0: str) -> None:
        _wait_for(pid_file)
        message = "command.json unwritable"
        raise OSError(message)

    started = time.monotonic()
    try:
        with pytest.raises(OSError, match=r"command\.json"):
            run_declared_command(
                [sys.executable, "-c", code],
                cwd=tmp_path,
                env=dict(os.environ),
                timeout=None,
                watch=CommandWatch(on_start=_boom),
            )
        elapsed = time.monotonic() - started
        died = wait_dead(int(pid_file.read_text(encoding="utf-8")))
    finally:
        _sigkill_recorded(pid_file)

    # Without the group kill, leaving the ``Popen`` block waits out the sleep.
    assert elapsed < _PROMPT_SECONDS
    assert died


def test_timeout_kills_the_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        "sleeper = [sys.executable, '-c', 'import time; time.sleep(60)']\n"
        "child = subprocess.Popen(sleeper)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    try:
        outcome = run_declared_command(
            [sys.executable, "-c", code], cwd=tmp_path, env=dict(os.environ), timeout=2
        )
        elapsed = time.monotonic() - started
        died = wait_dead(int(pid_file.read_text(encoding="utf-8")))
    finally:
        _sigkill_recorded(pid_file)

    assert elapsed < 30
    assert outcome.timed_out is True
    assert outcome.returncode is None
    assert "started" in outcome.tail
    assert died


def test_interrupt_kills_the_group_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "interrupted.pid"
    code = (
        "import subprocess, sys, time\n"
        "sleeper = [sys.executable, '-c', 'import time; time.sleep(60)']\n"
        "child = subprocess.Popen(sleeper)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(15)\n"
    )
    real_wait = subprocess.Popen.wait
    interrupted: list[bool] = []

    def _interrupt_once(
        self: subprocess.Popen[bytes], *args: Any, **kwargs: Any
    ) -> Any:
        if interrupted:
            return real_wait(self, *args, **kwargs)
        _wait_for(pid_file)
        interrupted.append(True)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "wait", _interrupt_once)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_declared_command(
                [sys.executable, "-c", code],
                cwd=tmp_path,
                env=dict(os.environ),
                timeout=None,
            )
        died = wait_dead(int(pid_file.read_text(encoding="utf-8")))
    finally:
        _sigkill_recorded(pid_file)

    assert interrupted == [True]
    assert died


def test_a_descendant_that_escaped_the_group_does_not_delay_a_timeout(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "escaped.pid"
    code = (
        "import subprocess, sys, time\n"
        "escaped = [sys.executable, '-c', 'import time; time.sleep(120)']\n"
        "child = subprocess.Popen(escaped, start_new_session=True)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n"
    )
    started = time.monotonic()
    try:
        outcome = run_declared_command(
            [sys.executable, "-c", code], cwd=tmp_path, env=dict(os.environ), timeout=3
        )
        elapsed = time.monotonic() - started
    finally:
        _sigkill_recorded(pid_file)

    assert elapsed < 20
    assert outcome.timed_out is True
    assert "started" in outcome.tail


def test_tail_and_returncode(tmp_path: Path) -> None:
    code = "import sys\nprint('x' * 500)\nsys.stderr.write('err-tail')\nsys.exit(5)\n"

    outcome = run_declared_command(
        [sys.executable, "-c", code], cwd=tmp_path, env=dict(os.environ), timeout=30
    )

    assert outcome.returncode == 5
    assert outcome.timed_out is False
    assert len(outcome.tail) == 300
    assert outcome.tail.endswith("err-tail")


def test_launch_failure_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run_declared_command(
            [str(tmp_path / "missing")], cwd=tmp_path, env={}, timeout=None
        )
