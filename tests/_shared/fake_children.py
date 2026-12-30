"""Scripted stand-ins for the child processes a cw supervisor runs.

``ChildScript`` says how one fake child behaves (when it exits, what each signal
does); ``FakeChild`` is the ``subprocess.Popen`` surface the supervisor uses,
driven by the shared ``_FakeClock`` so every exit, wait and kill is a pure
function of the script. Used by ``tests/test_dispatch_supervisor.py`` and
``tests/test_up.py``.
"""

from __future__ import annotations

import contextlib
import signal
import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cw.config import dispatch_loop_lock
from cw.dispatch_reexec import REEXEC_EXIT_CODE

if TYPE_CHECKING:
    from tests._shared.lock_helpers import _FakeClock


@dataclass
class ChildScript:
    """How one fake child behaves; times are seconds after its spawn."""

    exit_after: float | None = None
    code: int = 0
    on_sighup: int | None = REEXEC_EXIT_CODE
    hup_delay: float = 0.0
    on_sigint: int | None = 0
    hold_lock: bool = False


@dataclass
class FakeChild[ScriptT: ChildScript]:
    pid: int
    clock: _FakeClock
    script: ScriptT
    argv: list[str]
    env: dict[str, str]
    label: str | None = None
    spawned_at: float = 0.0
    exit_at: float | None = None
    exit_code: int = 0
    returncode: int | None = None
    signals: list[int] = field(default_factory=list)
    signal_times: list[float] = field(default_factory=list)
    killed: bool = False
    lock: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)

    def __post_init__(self) -> None:
        self.spawned_at = self.clock.now
        if self.script.exit_after is not None:
            self.exit_at = self.spawned_at + self.script.exit_after
            self.exit_code = self.script.code
        if self.script.hold_lock:
            self.lock.enter_context(dispatch_loop_lock())

    def _finish(self, code: int) -> int:
        self.returncode = code
        self.lock.close()
        return code

    def poll(self) -> int | None:
        due = self.exit_at is not None and self.clock.now >= self.exit_at
        if self.returncode is None and due:
            return self._finish(self.exit_code)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if self.exit_at is not None and (
            timeout is None or self.exit_at <= self.clock.now + timeout
        ):
            self.clock.now = max(self.clock.now, self.exit_at)
            return self._finish(self.exit_code)
        assert timeout is not None, "wait() without a timeout on a live child"
        self.clock.now += timeout
        raise subprocess.TimeoutExpired(cmd="fake-child", timeout=timeout)

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.signal_times.append(self.clock.now)
        exit_code = {
            signal.SIGHUP: self.script.on_sighup,
            signal.SIGINT: self.script.on_sigint,
        }.get(signal.Signals(sig))
        if exit_code is None:
            return
        delay = self.script.hup_delay if sig == signal.SIGHUP else 0.0
        at = self.clock.now + delay
        if self.exit_at is None or at < self.exit_at:
            self.exit_at = at
            self.exit_code = exit_code

    def kill(self) -> None:
        self.killed = True
        self._finish(-signal.SIGKILL)

    @property
    def alive(self) -> bool:
        return self.returncode is None
