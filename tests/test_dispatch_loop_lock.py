"""Tests for the dispatch-loop singleton lock (``cw.config.dispatch_loop_lock``).

Guards #1362: only one ``run_dispatch_loop`` may run at a time against a given
``STATE_DIR``. The lock is a process-lifetime, non-blocking, holder-identifying
``fcntl.flock`` over ``DISPATCH_LOOP_LOCK``. A second acquisition fails fast
with a :class:`~cw.exceptions.DispatchLoopLockedError` naming the holder's PID
and command.
"""

from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import textwrap

import pytest

from cw import config as cw_config
from cw.config import CMD_KEY, PID_KEY, dispatch_loop_lock, dispatch_loop_lock_file
from cw.exceptions import DispatchLoopLockedError
from tests._loop_identity_helpers import sighup_disposition
from tests._shared.workflow_text import _SRC_ROOT

pytestmark = pytest.mark.platform_sensitive


def test_second_acquisition_raises_when_held() -> None:
    """A second acquisition while the lock is held raises DispatchLoopLockedError."""
    with (
        dispatch_loop_lock(),
        pytest.raises(DispatchLoopLockedError),
        dispatch_loop_lock(),
    ):
        pass


def test_error_message_names_holder_pid_and_cmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The raised message names the holder's os.getpid() and normalized command."""
    monkeypatch.setattr(sys, "argv", ["cw", "dev-queue", "serve", "--quiet"])
    with (
        dispatch_loop_lock(),
        pytest.raises(DispatchLoopLockedError) as exc_info,
        dispatch_loop_lock(),
    ):
        pass
    message = str(exc_info.value)
    assert str(os.getpid()) in message
    assert "cw dev-queue serve --quiet" in message


def test_lock_releases_on_normal_exit_and_is_reacquirable() -> None:
    """Normal ``with`` exit releases the lock so it can be acquired again."""
    with dispatch_loop_lock():
        pass
    # Re-acquire — must not raise.
    with dispatch_loop_lock():
        pass


def test_lock_releases_on_exception_inside_with_block() -> None:
    """An exception inside the block propagates AND still releases the lock."""
    sentinel_msg = "boom"
    with pytest.raises(RuntimeError, match=sentinel_msg), dispatch_loop_lock():
        raise RuntimeError(sentinel_msg)
    # The lock must have been released despite the exception.
    with dispatch_loop_lock():
        pass


@pytest.mark.parametrize(
    "content",
    ["", "not-json {{{", "[1, 2, 3]", '{"pid": 123}'],
)
def test_malformed_or_empty_holder_content_falls_back_to_unknown(
    content: str,
) -> None:
    """Empty/garbage/incomplete holder JSON yields 'holder unknown', no crash.

    ``'{"pid": 123}'`` (valid JSON, missing "cmd") exercises the KeyError
    branch specifically -- the shape a partial/truncated write is most
    likely to produce, since the holder's own write is seek/truncate/write,
    not atomic.
    """
    lock_path = dispatch_loop_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(content)
    fd = lock_path.open("r+")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(DispatchLoopLockedError) as exc_info, dispatch_loop_lock():
            pass
        assert "holder unknown" in str(exc_info.value)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


# The holder runs in a fresh interpreter, not a fork: a forked child inherits the
# parent's threads and state, and the macOS CI job runs this file (#4350). The
# child points cw.config at the test's paths from argv, takes the lock, reports
# it on stdout and then sleeps until it is killed.
_HOLD_SCRIPT = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    import cw.config as config
    config.STATE_DIR = Path(sys.argv[1])
    config.DISPATCH_LOOP_LOCK = Path(sys.argv[2])
    with config.dispatch_loop_lock():
        print("locked", flush=True)
        time.sleep(30)
    """
)
_READY_TIMEOUT_S = 10


def _kill_holder_and_reacquire(signum: signal.Signals) -> None:
    """Start a lock holder, end it with *signum*, then take the lock freely.

    These tests genuinely need a second OS process: flock is released when a
    process's fd table is torn down, which a thread-based simulation cannot
    exercise. The holder is a ``subprocess`` child with ``PYTHONPATH`` set to
    this checkout's ``src/``, so it imports the same ``cw`` as the test.
    """
    lock_path = dispatch_loop_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONPATH": str(_SRC_ROOT)}
    # Pinned because a runner under nohup passes an ignored SIGHUP to the child.
    with sighup_disposition(signal.SIG_DFL):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _HOLD_SCRIPT,
                str(cw_config.STATE_DIR),
                str(lock_path),
            ],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )
    assert proc.stdout is not None
    try:
        readable, _, _ = select.select([proc.stdout], [], [], _READY_TIMEOUT_S)
        assert readable, "child never acquired the lock"
        assert proc.stdout.readline().strip() == "locked"
        # The child holds the lock; a same-process acquisition must be denied.
        with pytest.raises(DispatchLoopLockedError), dispatch_loop_lock():
            pass
        proc.send_signal(signum)
        returncode = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stdout.close()
    assert returncode == -signum
    # The kernel released the flock on the child's death — re-acquire freely.
    with dispatch_loop_lock():
        pass


def test_sigkill_leaves_no_stale_lock() -> None:
    """A SIGKILLed holder leaves no stale lock: the kernel releases flock on death."""
    _kill_holder_and_reacquire(signal.SIGKILL)


@pytest.mark.parametrize(
    "signum",
    [
        pytest.param(signal.SIGTERM, id="normal-exit-sigterm"),
        pytest.param(signal.SIGHUP, id="unexpected-exit-sighup"),
    ],
)
def test_operator_exit_signal_leaves_no_stale_lock(signum: signal.Signals) -> None:
    """#4421: the next operator can tick after the loop's session ends."""
    _kill_holder_and_reacquire(signum)


_IDENTITY: dict[str, object] = {
    "proc_start_ns": 42,
    "version": "1.85.1",
    "commit": "c" * 40,
}


def test_identity_keys_are_written_beside_pid_and_cmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2729: the loop's code identity is merged into the holder record."""
    monkeypatch.setattr(sys, "argv", ["cw", "dev-queue", "serve"])
    with dispatch_loop_lock(identity=_IDENTITY):
        record = json.loads(dispatch_loop_lock_file().read_text())
    assert record == {"pid": os.getpid(), "cmd": "cw dev-queue serve", **_IDENTITY}


def test_identity_cannot_override_the_holder_pid_and_cmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer's own ``pid``/``cmd`` win over a colliding identity key."""
    monkeypatch.setattr(sys, "argv", ["cw", "dev-queue", "serve"])
    with dispatch_loop_lock(identity={PID_KEY: 1, CMD_KEY: "forged", **_IDENTITY}):
        record = json.loads(dispatch_loop_lock_file().read_text())
    assert record == {PID_KEY: os.getpid(), CMD_KEY: "cw dev-queue serve", **_IDENTITY}


def test_default_record_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without *identity* the record stays the pre-#2729 ``{"pid", "cmd"}``."""
    monkeypatch.setattr(sys, "argv", ["cw", "dev-queue", "serve"])
    with dispatch_loop_lock():
        text = dispatch_loop_lock_file().read_text()
    assert text == json.dumps({"pid": os.getpid(), "cmd": "cw dev-queue serve"})


def test_losing_contender_names_holder_from_an_identity_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["cw", "dev-queue", "serve", "--quiet"])
    with (
        dispatch_loop_lock(identity=_IDENTITY),
        pytest.raises(DispatchLoopLockedError) as exc_info,
        dispatch_loop_lock(),
    ):
        pass
    message = str(exc_info.value)
    assert f"pid {os.getpid()}: cw dev-queue serve --quiet" in message


def test_current_command_str_normalizes_dunder_main_to_cw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3726: a ``python -m cw`` child records ``cw ...``, not ``__main__.py``."""
    from cw.config import _current_command_str

    monkeypatch.setattr(
        sys, "argv", ["/venv/lib/cw/__main__.py", "dev-queue", "serve", "--quiet"]
    )
    assert _current_command_str() == "cw dev-queue serve --quiet"
    monkeypatch.setattr(sys, "argv", ["/venv/bin/cw", "dev-queue", "serve"])
    assert _current_command_str() == "cw dev-queue serve"
