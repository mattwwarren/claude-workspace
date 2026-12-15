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
import multiprocessing
import os
import signal
import sys
import time
from typing import TYPE_CHECKING

import pytest

from cw import config
from cw.config import CMD_KEY, PID_KEY, dispatch_loop_lock, dispatch_loop_lock_file
from cw.exceptions import DispatchLoopLockedError

if TYPE_CHECKING:
    from multiprocessing.synchronize import Event as EventType
    from pathlib import Path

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


def _hold_lock_forever(ready: EventType, lock_path: Path) -> None:
    # Spawn imports cw.config afresh, without the parent's tmp_config_dir patches.
    config.STATE_DIR = lock_path.parent
    config.DISPATCH_LOOP_LOCK = lock_path
    with dispatch_loop_lock():
        ready.set()
        time.sleep(30)


def test_sigkill_leaves_no_stale_lock() -> None:
    """The kernel releases the holder's flock on SIGKILL, without Python cleanup."""
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_lock_forever, args=(ready, dispatch_loop_lock_file())
    )
    proc.start()
    try:
        assert ready.wait(timeout=10), "child never acquired the lock"
        with pytest.raises(DispatchLoopLockedError), dispatch_loop_lock():
            pass
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(timeout=10)
    assert proc.exitcode == -signal.SIGKILL
    with dispatch_loop_lock():
        pass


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
