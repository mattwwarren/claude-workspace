"""Tests for cw.dispatch_supervisor: the ``serve --supervised`` parent (#3726).

The child process, the import probe and the loop assessment are faked by the
shared ``FakeChild`` and the private ``_Harness`` below; the clock is the shared
``_FakeClock`` installed as ``cw.dispatch_supervisor.time``, so every poll,
backoff and stall window is a pure function of the scripted children. Tests
that raise a real signal or spawn a real process carry ``platform_sensitive``
and pin the SIGHUP disposition with ``sighup_disposition``.

Real-process tests are argv-checked, bounded and reaped (#3981): they spawn
only through ``_bounded_real_children``, which refuses any argv but the one the
test expects before it launches, bounds the supervisor loop by a real-time
deadline, and kills and waits on every child on exit.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import threading
import time as real_time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from cw import dispatch_supervisor as sup
from cw.config import dispatch_loop_lock, dispatch_loop_lock_file
from cw.dispatch_loop_identity import CodeIdentity, LoopAssessment, LoopStatus
from cw.dispatch_reexec import REEXEC_EXIT_CODE, SUPERVISOR_PID_ENV
from cw.dispatch_supervisor import (
    _SIGHUP_DEFAULT_TRAMPOLINE,
    ServeOptions,
    build_child_argv,
    probe_install,
    run_supervised_serve,
)
from cw.exceptions import DispatchServeError
from cw.models import OrchestratorEventType
from tests._loop_identity_helpers import (
    COMMIT_A,
    COMMIT_B,
    VERSION,
    patch_checkout_identity,
    sighup_disposition,
)
from tests._shared.fake_children import ChildScript, FakeChild
from tests._shared.lock_helpers import _FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_IDENT_A = CodeIdentity(VERSION, COMMIT_A)
_IDENT_B = CodeIdentity(VERSION, COMMIT_B)
_IDENT_C = CodeIdentity(VERSION, "c" * 40)
_LABEL_B = f"{VERSION} @ {COMMIT_B[:12]}"
_LIMIT_SECONDS = 20_000.0
_EXITED = OrchestratorEventType.DISPATCH_LOOP_EXITED
_STALLED = OrchestratorEventType.DISPATCH_RESTART_STALLED


@pytest.fixture(autouse=True)
def _no_supervisor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SUPERVISOR_PID_ENV, raising=False)


@dataclass
class _Script(ChildScript):
    """A dispatch child: adds what the loop assessment reads."""

    stale: bool = False
    current: CodeIdentity = _IDENT_B
    register_after: float = 0.0


class _Harness:
    """Fakes the child processes, the probe, the assessment and the events."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        scripts: list[_Script],
        *,
        probe_results: list[tuple[bool, str]] | None = None,
    ) -> None:
        self.scripts = scripts
        self.children: list[FakeChild[_Script]] = []
        self.probes: list[float] = []
        self.probe_results = list(probe_results or [])
        self.events: list[tuple[OrchestratorEventType, dict[str, object], float]] = []
        self.hooks: list[Callable[[_Harness], None]] = []
        self.current_override: CodeIdentity | None = None
        self.checkout_reads = 0
        self.clock = _FakeClock(on_sleep=self.on_tick)
        monkeypatch.setattr("cw.dispatch_supervisor.time", self.clock)
        monkeypatch.setattr("cw.dispatch_supervisor._spawn_child", self.spawn)
        monkeypatch.setattr("cw.dispatch_supervisor.probe_install", self.probe)
        monkeypatch.setattr("cw.dispatch_supervisor.assess_dispatch_loop", self.assess)
        monkeypatch.setattr("cw.dispatch_supervisor.record_event", self.record)
        monkeypatch.setattr(
            "cw.dispatch_supervisor.checkout_code_identity", self.checkout
        )

    def spawn(
        self, argv: list[str], env: dict[str, str], label: str | None = None
    ) -> FakeChild[_Script]:
        script = self.scripts[len(self.children)]
        pid = 1000 + len(self.children)
        child = FakeChild(pid, self.clock, script, argv, env, label=label)
        self.children.append(child)
        return child

    def probe(self, timeout: float) -> tuple[bool, str]:
        assert timeout == sup._PROBE_TIMEOUT_SECONDS
        self.probes.append(self.clock.now)
        return self.probe_results.pop(0) if self.probe_results else (True, "")

    def assess(self) -> LoopAssessment:
        child = self.children[-1]
        registered = (
            child.alive
            and self.clock.now >= child.spawned_at + child.script.register_after
        )
        if not registered:
            return LoopAssessment(LoopStatus.NO_LOOP, None, None, None)
        current = self.current_override or child.script.current
        status = LoopStatus.STALE if child.script.stale else LoopStatus.MATCH
        return LoopAssessment(status, child.pid, _IDENT_A, current)

    def checkout(self) -> CodeIdentity:
        """The checkout identity now: what `assess` reports as ``current``."""
        self.checkout_reads += 1
        return self.current_override or self.children[-1].script.current

    def record(
        self,
        etype: OrchestratorEventType,
        payload: dict[str, object] | None = None,
        **_kwargs: object,
    ) -> None:
        self.events.append((etype, dict(payload or {}), self.clock.now))

    def on_tick(self, _count: int) -> None:
        assert self.clock.now < _LIMIT_SECONDS, "supervisor never finished"
        for hook in list(self.hooks):
            hook(self)

    def run(self, disposition: int = signal.SIG_DFL, **extra: object) -> None:
        with sighup_disposition(disposition):
            run_supervised_serve(
                max_parallel=None,
                use_plan=False,
                parent=None,
                quiet=False,
                auto_ff=True,
                client=None,
                max_restarts=-1,
                **extra,
            )

    def other_sleeps(self) -> list[float]:
        return [s for s in self.clock.sleeps if s != sup._POLL_SECONDS]


def _stale_child(**overrides: object) -> _Script:
    return dataclasses.replace(_Script(stale=True), **overrides)


def _once_at(
    when: float, action: Callable[[_Harness], None]
) -> Callable[[_Harness], None]:
    fired: list[bool] = []

    def _hook(harness: _Harness) -> None:
        if not fired and harness.clock.now >= when:
            fired.append(True)
            action(harness)

    return _hook


def _raise(sig: signal.Signals) -> Callable[[_Harness], None]:
    def _action(_harness: _Harness) -> None:
        signal.raise_signal(sig)

    return _action


def _stderr_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if line]


# ---------------------------------------------------------------------------
# argv, env and the probe
# ---------------------------------------------------------------------------


def test_child_argv_forwards_every_option_and_drops_supervised() -> None:
    options = ServeOptions(
        max_parallel=3,
        use_plan=True,
        parent="sess-1",
        quiet=True,
        auto_ff=False,
        client="acme",
        max_restarts=2,
    )
    assert build_child_argv(options, reset_sighup=False) == [
        sys.executable,
        "-m",
        "cw",
        "dev-queue",
        "serve",
        "--max-parallel",
        "3",
        "--use-plan",
        "--parent",
        "sess-1",
        "--quiet",
        "--no-auto-ff",
        "--client",
        "acme",
        "--max-restarts",
        "2",
    ]
    defaults = ServeOptions(
        max_parallel=None,
        use_plan=False,
        parent=None,
        quiet=False,
        auto_ff=True,
        client=None,
        max_restarts=-1,
    )
    argv = build_child_argv(defaults, reset_sighup=False)
    assert argv[3:] == ["dev-queue", "serve", "--auto-ff", "--max-restarts", "-1"]
    assert "--supervised" not in argv
    assert "--force" not in argv


def test_spawn_env_carries_supervisor_pid_and_uses_sys_executable_dash_m_cw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=5)])
    harness.run()
    child = harness.children[0]
    assert child.env[SUPERVISOR_PID_ENV] == str(os.getpid())
    assert child.argv[:5] == [sys.executable, "-m", "cw", "dev-queue", "serve"]


@pytest.mark.platform_sensitive
def test_probe_install_passes_on_this_install() -> None:
    assert probe_install(120.0) == (True, "")


@pytest.mark.platform_sensitive
def test_probe_install_reports_the_last_stderr_line_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sup, "_PROBE_CODE", "import cw_no_such_module_3726")
    ok, detail = probe_install(120.0)
    assert ok is False
    assert detail.startswith("exit 1: ModuleNotFoundError:")
    assert "cw_no_such_module_3726" in detail


def test_probe_install_timeout_and_launch_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _timeout(*_args: object, **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="probe", timeout=120.0)

    monkeypatch.setattr("cw.dispatch_supervisor.subprocess.run", _timeout)
    assert probe_install(120.0) == (False, "timed out after 120s")

    def _missing(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr("cw.dispatch_supervisor.subprocess.run", _missing)
    assert probe_install(120.0) == (False, "could not start: FileNotFoundError")


# ---------------------------------------------------------------------------
# restart trigger
# ---------------------------------------------------------------------------


def test_clean_child_exit_returns_without_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=5)])
    harness.run()
    assert len(harness.children) == 1
    assert harness.probes == []
    assert harness.events == []


def test_stale_loop_probe_ok_sends_sighup_then_respawns_on_exit_75(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1: STALE -> probe -> SIGHUP -> exit 75 -> fresh child."""
    harness = _Harness(monkeypatch, [_stale_child(), _Script(exit_after=100)])
    harness.run()
    first, second = harness.children
    assert first.signals == [signal.SIGHUP]
    assert first.signal_times == [60.0]
    assert harness.probes == [60.0]
    assert first.returncode == REEXEC_EXIT_CODE
    assert second.argv == first.argv
    assert second.spawned_at == 61.0
    assert second.returncode == 0
    assert harness.events == []


def test_match_status_sends_no_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=300)])
    harness.run()
    assert harness.children[0].signals == []
    assert harness.probes == []


def test_sighup_deferred_until_child_registered_in_lock_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The automatic path waits for registration; an unregistered child reads
    NO_LOOP. ``test_operator_sighup_waits_for_child_registration`` pins the
    ``assessment.pid == child.pid`` guard itself, since the operator path
    forwards whatever the status."""
    harness = _Harness(
        monkeypatch, [_stale_child(register_after=125), _Script(exit_after=5)]
    )
    harness.run()
    assert harness.children[0].signal_times == [130.0]


def test_no_auto_restart_within_min_interval_of_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(exit_after=59)])
    harness.run()
    assert harness.children[0].signals == []
    assert harness.probes == []


# ---------------------------------------------------------------------------
# the import probe and its backoff
# ---------------------------------------------------------------------------


def test_probe_failure_keeps_old_child_and_warns_loudly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(
        monkeypatch,
        [_stale_child(exit_after=75)],
        probe_results=[(False, "exit 1: ImportError: boom")],
    )
    harness.run()
    assert harness.children[0].signals == []
    assert _stderr_lines(capsys) == [
        f"supervisor: not restarting the dispatch loop onto {_LABEL_B}: the new"
        " install failed its import check (exit 1: ImportError: boom); keeping the"
        " old loop (pid 1000) and re-checking in 30s"
    ]


def test_probe_failure_sets_no_memo_and_counts_no_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fast_fail = _Script(exit_after=2, code=1)
    harness = _Harness(
        monkeypatch,
        [_stale_child(), fast_fail, fast_fail, fast_fail],
        probe_results=[(False, "exit 1: ImportError: boom")],
    )
    with pytest.raises(DispatchServeError):
        harness.run()
    assert harness.probes == [60.0, 90.0]
    assert harness.children[0].signal_times == [90.0]
    assert harness.events[-1][1]["failed_starts"] == 3


def test_failed_probe_is_reprobed_after_backoff_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch,
        [_stale_child(), _Script(exit_after=5)],
        probe_results=[(False, "exit 1: ImportError: half-synced")],
    )
    harness.run()
    assert harness.probes == [60.0, 90.0]
    assert harness.children[0].signals == [signal.SIGHUP]
    assert len(harness.children) == 2


def test_probe_backoff_doubles_to_cap_and_resets_on_identity_change(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(
        monkeypatch,
        [_stale_child(exit_after=2210)],
        probe_results=[(False, "exit 1: ImportError: boom")] * 9,
    )

    def _move(h: _Harness) -> None:
        h.current_override = _IDENT_C

    harness.hooks.append(_once_at(2195, _move))
    harness.run()
    assert harness.probes == [60, 90, 150, 270, 510, 990, 1590, 2190, 2200]
    delays = [line.rsplit("re-checking in ", 1)[1] for line in _stderr_lines(capsys)]
    assert delays == [
        "30s",
        "60s",
        "120s",
        "240s",
        "480s",
        "600s",
        "600s",
        "600s",
        "30s",
    ]
    assert harness.children[0].signals == []


# ---------------------------------------------------------------------------
# one automatic restart per checkout identity; the operator override
# ---------------------------------------------------------------------------


def test_same_identity_second_auto_restart_suppressed_and_noted_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(), _stale_child(exit_after=300)])
    harness.run()
    assert harness.children[1].signals == []
    assert harness.probes == [60.0]
    assert _stderr_lines(capsys) == [
        "supervisor: the dispatch loop is still stale against"
        f" {_LABEL_B} after an automatic restart; not restarting again for this"
        f" checkout. Send SIGHUP to the supervisor (pid {os.getpid()}) to force one"
    ]


def test_new_identity_allows_another_auto_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch,
        [_stale_child(), _stale_child(current=_IDENT_C), _Script(exit_after=5)],
    )
    harness.run()
    assert len(harness.children) == 3
    assert harness.children[1].signal_times == [130.0]


@pytest.mark.platform_sensitive
def test_operator_sighup_overrides_identity_memo_and_min_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch, [_stale_child(), _stale_child(), _Script(exit_after=5)]
    )
    harness.hooks.append(_once_at(66, _raise(signal.SIGHUP)))
    harness.run()
    second = harness.children[1]
    assert second.spawned_at == 61.0
    assert second.signals == [signal.SIGHUP]
    assert second.signal_times[0] - second.spawned_at < 60
    assert len(harness.children) == 3
    # The operator's restart is a requested re-exec, not a failed start: the
    # replacement is spawned at once, with no back-off and no give-up event.
    assert harness.other_sleeps() == []
    assert harness.events == []


@pytest.mark.platform_sensitive
def test_repeated_operator_restarts_within_60s_never_give_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three operator SIGHUPs, each within 60s of the last re-exec, are no storm."""
    harness = _Harness(
        monkeypatch,
        [*(_stale_child() for _ in range(4)), _Script(exit_after=5)],
    )
    for when in (66, 75, 85):
        harness.hooks.append(_once_at(when, _raise(signal.SIGHUP)))
    harness.run()
    assert len(harness.children) == 5
    assert [c.signals for c in harness.children[1:4]] == [[signal.SIGHUP]] * 3
    assert harness.other_sleeps() == []
    assert harness.events == []


@pytest.mark.platform_sensitive
def test_operator_sighup_during_forwarded_restart_does_not_restart_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SIGHUP that lands while the restart is in flight is spent with it."""
    harness = _Harness(
        monkeypatch, [_stale_child(hup_delay=30), _Script(exit_after=300)]
    )
    harness.hooks.append(_once_at(70, _raise(signal.SIGHUP)))
    harness.run()
    assert harness.children[0].signal_times == [60.0]
    assert len(harness.children) == 2
    assert harness.children[1].signals == []
    assert harness.probes == [60.0]


@pytest.mark.platform_sensitive
def test_operator_sighup_with_failing_probe_still_refuses_loudly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(
        monkeypatch,
        [_Script(exit_after=100)],
        probe_results=[(False, "exit 1: ImportError: boom")],
    )
    harness.hooks.append(_once_at(5, _raise(signal.SIGHUP)))
    harness.run()
    assert harness.children[0].signals == []
    assert harness.probes == [5.0]
    lines = _stderr_lines(capsys)
    assert len(lines) == 1
    assert lines[0].startswith("supervisor: not restarting the dispatch loop onto")


@pytest.mark.platform_sensitive
def test_external_sighup_to_parent_probes_then_forwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=500), _Script(exit_after=5)])
    harness.hooks.append(_once_at(3, _raise(signal.SIGHUP)))
    harness.run()
    assert harness.probes == [3.0]
    assert harness.children[0].signal_times == [3.0]
    assert len(harness.children) == 2


@pytest.mark.platform_sensitive
def test_operator_sighup_waits_for_child_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch, [_Script(exit_after=500, register_after=20), _Script(exit_after=5)]
    )
    harness.hooks.append(_once_at(3, _raise(signal.SIGHUP)))
    harness.run()
    assert harness.probes == [20.0]
    assert harness.children[0].signal_times == [20.0]


# ---------------------------------------------------------------------------
# start-failure policy
# ---------------------------------------------------------------------------


def _gave_up_payload(returncode: int, failed_starts: int) -> dict[str, object]:
    return {
        "normal": False,
        "exception_type": None,
        "codex_threads_still_running": 0,
        "reason": "supervisor_gave_up",
        "child_returncode": returncode,
        "failed_starts": failed_starts,
    }


def test_failed_new_install_does_not_restart_loop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Acceptance 3: three fast failures after a re-exec stop the supervisor.

    The three children launched after the re-exec each exit 1 within 5s, so
    there are three post-re-exec spawns (four in all, counting the original).
    """
    fast_fail = _Script(exit_after=2, code=1)
    harness = _Harness(monkeypatch, [_stale_child(), fast_fail, fast_fail, fast_fail])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert len(harness.children[1:]) == 3
    assert harness.other_sleeps() == [5.0, 10.0]
    assert _stderr_lines(capsys) == [
        "supervisor: giving up after 3 consecutive failed starts of the dispatch"
        " loop (last exit status 1); the loop is NOT running. Fix the install,"
        " then start `cw dev-queue serve --supervised` again"
    ]
    assert [(etype, payload) for etype, payload, _ in harness.events] == [
        (_EXITED, _gave_up_payload(1, 3))
    ]


def test_reexec_storm_returning_75_repeatedly_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storm = _Script(exit_after=5, code=REEXEC_EXIT_CODE)
    harness = _Harness(monkeypatch, [_stale_child(), storm, storm, storm])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert len(harness.children) == 4
    assert harness.events[-1][1] == _gave_up_payload(REEXEC_EXIT_CODE, 3)


def test_healthy_run_resets_start_failure_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fast_fail = _Script(exit_after=2, code=1)
    healthy_reexec = _Script(exit_after=100, code=REEXEC_EXIT_CODE)
    harness = _Harness(
        monkeypatch,
        [
            _stale_child(),
            fast_fail,
            healthy_reexec,
            fast_fail,
            fast_fail,
            _Script(exit_after=5),
        ],
    )
    harness.run()
    assert len(harness.children) == 6
    assert harness.other_sleeps() == [5.0, 5.0, 10.0]
    assert harness.events == []


def test_first_child_fast_failure_stops_immediately_without_retry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=1, code=1)])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert len(harness.children) == 1
    assert harness.other_sleeps() == []
    assert _stderr_lines(capsys) == [
        "supervisor: dispatch loop (pid 1000) exited with status 1; not"
        " restarting. The loop is NOT running; restart `cw dev-queue serve"
        " --supervised` after fixing the cause"
    ]
    assert harness.events[0][1] == _gave_up_payload(1, 0)


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_stop_during_failed_start_backoff_spawns_no_new_child(
    monkeypatch: pytest.MonkeyPatch, stop_signal: signal.Signals
) -> None:
    """A stop requested while backing off from a failed start is honoured."""
    harness = _Harness(
        monkeypatch,
        [_stale_child(), _Script(exit_after=2, code=1), _Script(exit_after=5)],
    )
    harness.hooks.append(_once_at(64, _raise(stop_signal)))
    harness.run()
    assert len(harness.children) == 2
    assert harness.other_sleeps() == [5.0]
    assert harness.events == []


@pytest.mark.platform_sensitive
def test_operator_sighup_during_failed_start_backoff_does_not_restart_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SIGHUP that lands while no child runs must not hit the replacement."""
    harness = _Harness(
        monkeypatch,
        [_stale_child(), _Script(exit_after=2, code=1), _Script(exit_after=200)],
    )
    harness.hooks.append(_once_at(64, _raise(signal.SIGHUP)))
    harness.run()
    assert len(harness.children) == 3
    assert harness.other_sleeps() == [5.0]
    assert harness.children[2].signals == []
    assert harness.probes == [60.0]


def test_child_nonzero_after_healthy_run_is_not_restarted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(), _Script(exit_after=100, code=1)])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert len(harness.children) == 2
    assert harness.other_sleeps() == []


def test_first_child_exit_75_restarts_even_when_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first child's own 75 (version drift, a SIGHUP to the child) re-execs."""
    harness = _Harness(
        monkeypatch,
        [_Script(exit_after=3, code=REEXEC_EXIT_CODE), _Script(exit_after=5)],
    )
    harness.run()
    assert len(harness.children) == 2


def test_child_killed_by_signal_stops_loudly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=5, code=-signal.SIGKILL)])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert _stderr_lines(capsys) == [
        "supervisor: dispatch loop (pid 1000) was killed by SIGKILL; not"
        " restarting. The loop is NOT running; restart `cw dev-queue serve"
        " --supervised`"
    ]
    assert harness.events[0][1] == _gave_up_payload(-signal.SIGKILL, 0)


def test_child_killed_by_unknown_signal_number_is_named_by_number(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(monkeypatch, [_Script(exit_after=5, code=-250)])
    with pytest.raises(DispatchServeError):
        harness.run()
    assert "was killed by signal 250;" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# the 10-minute stall signal
# ---------------------------------------------------------------------------


def _stall_line(pid: int) -> str:
    return (
        f"supervisor: dispatch loop (pid {pid}) has not exited 10 minutes after"
        " the restart SIGHUP; a tick may be stuck on an external call. Not"
        f" forcing the exit (never mid-tick); inspect or stop pid {pid} yourself"
    )


def test_stalled_exit_signal_after_ten_minutes_emits_event_and_stderr_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(on_sighup=None, exit_after=1300)])
    harness.run()
    stalls = [
        (payload, at) for etype, payload, at in harness.events if etype is _STALLED
    ]
    assert stalls == [
        ({"child_pid": 1000, "stalled_seconds": 600.0, "checkout": _LABEL_B}, 660.0)
    ]
    assert _stderr_lines(capsys) == [_stall_line(1000)]


def test_stalled_child_is_never_signalled_again_or_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(on_sighup=None, exit_after=3700)])
    harness.run()
    child = harness.children[0]
    assert child.signals == [signal.SIGHUP]
    assert child.killed is False
    assert child.returncode == 0
    assert len(harness.children) == 1


def test_stall_clock_resets_when_child_exits_and_next_restart_can_stall_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch,
        [
            _stale_child(hup_delay=700),
            _stale_child(hup_delay=700, current=_IDENT_C),
            _Script(exit_after=5),
        ],
    )
    harness.run()
    stalls = [at for etype, _payload, at in harness.events if etype is _STALLED]
    assert stalls == [660.0, 1420.0]
    assert len(harness.children) == 3


# ---------------------------------------------------------------------------
# SIGTERM / SIGINT, the lock, and the SIGHUP disposition
# ---------------------------------------------------------------------------


@pytest.mark.platform_sensitive
def test_sigterm_sends_child_sigint_then_kill_after_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_Script(on_sigint=None)])
    harness.hooks.append(_once_at(5, _raise(signal.SIGTERM)))
    harness.run()
    child = harness.children[0]
    assert child.signals == [signal.SIGINT]
    assert child.killed is True
    assert harness.clock.now == 5.0 + sup._STOP_GRACE_SECONDS
    assert len(harness.children) == 1


@pytest.mark.platform_sensitive
def test_sigterm_child_that_stops_in_grace_is_not_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_stale_child()])
    harness.hooks.append(_once_at(5, _raise(signal.SIGTERM)))
    harness.run()
    child = harness.children[0]
    assert child.signals == [signal.SIGINT]
    assert child.killed is False
    assert harness.probes == []


@pytest.mark.platform_sensitive
def test_sigint_sets_stopping_without_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch, [_stale_child(exit_after=200, code=1)])
    harness.hooks.append(_once_at(5, _raise(signal.SIGINT)))
    harness.run()
    child = harness.children[0]
    assert child.signals == []
    assert harness.probes == []
    assert harness.events == []
    assert len(harness.children) == 1


def test_supervisor_never_holds_dispatch_loop_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(
        monkeypatch,
        [_stale_child(hold_lock=True), _Script(exit_after=5, hold_lock=True)],
    )
    harness.run()
    first, second = harness.children
    assert first.returncode == REEXEC_EXIT_CODE
    assert second.spawned_at > first.signal_times[0]
    with dispatch_loop_lock():
        pass


@pytest.mark.platform_sensitive
def test_parent_with_sighup_default_spawns_plain_dash_m_cw_and_installs_sighup_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []
    harness = _Harness(monkeypatch, [_Script(exit_after=3)])
    harness.hooks.append(lambda _h: seen.append(signal.getsignal(signal.SIGHUP)))
    harness.run(signal.SIG_DFL)
    assert harness.children[0].argv[:3] == [sys.executable, "-m", "cw"]
    assert seen
    assert all(callable(handler) for handler in seen)
    assert signal.SIG_DFL not in seen


@pytest.mark.platform_sensitive
def test_parent_with_sighup_ignored_skips_handler_and_spawns_through_default_trampoline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []
    harness = _Harness(monkeypatch, [_Script(exit_after=3)])
    harness.hooks.append(lambda _h: seen.append(signal.getsignal(signal.SIGHUP)))
    harness.run(signal.SIG_IGN)
    assert harness.children[0].argv[:6] == [
        sys.executable,
        "-c",
        _SIGHUP_DEFAULT_TRAMPOLINE,
        sys.executable,
        "-m",
        "cw",
    ]
    assert seen
    assert all(handler is signal.SIG_IGN for handler in seen)


# ---------------------------------------------------------------------------
# companion processes (``cw up``, #4358)
# ---------------------------------------------------------------------------


class _FakeCompanions:
    """Records each call with the harness state at that moment.

    A call is ``(name, dispatch children spawned so far)``.
    """

    def __init__(self, harness: _Harness) -> None:
        self.harness = harness
        self.calls: list[tuple[str, int]] = []
        self.tended_at: list[float] = []
        self.restarts: list[tuple[float, list[int]]] = []
        self.env: dict[str, str] = {}
        self.owned: list[FakeChild[ChildScript]] = []
        self.start_error: Exception | None = None
        self.restart_error: Exception | None = None
        self.restart_seconds = 0.0
        self.during_restart: Callable[[_Harness], None] | None = None
        # Per stop() call: was any dispatch child still running?
        self.dispatch_alive_at_stop: list[bool] = []

    def _note(self, name: str) -> None:
        self.calls.append((name, len(self.harness.children)))

    def start(self, _spawn: object, env: dict[str, str], now: float) -> None:
        self._note("start")
        assert now == self.harness.clock.now
        self.env = env
        self.owned.append(
            FakeChild(5000, self.harness.clock, ChildScript(), ["channel"], env)
        )
        if self.start_error is not None:
            raise self.start_error

    def tend(self, now: float) -> None:
        self._note("tend")
        self.tended_at.append(now)

    def restart(self, now: float) -> None:
        self._note("restart")
        self.restarts.append((now, list(self.harness.children[-1].signals)))
        self.harness.clock.now += self.restart_seconds
        if self.during_restart is not None:
            self.during_restart(self.harness)
        if self.restart_error is not None:
            raise self.restart_error

    def stop(self) -> None:
        self._note("stop")
        self.dispatch_alive_at_stop.append(any(c.alive for c in self.harness.children))
        for child in self.owned:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
                child.wait(timeout=1)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def _with_companions(
    monkeypatch: pytest.MonkeyPatch, scripts: list[_Script], **kwargs: object
) -> tuple[_Harness, _FakeCompanions]:
    harness = _Harness(monkeypatch, scripts, **kwargs)
    return harness, _FakeCompanions(harness)


def test_no_companions_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, [_stale_child(), _Script(exit_after=5)])
    harness.run()
    assert [child.label for child in harness.children] == [None, None]
    assert harness.children[0].signal_times == [60.0]


def test_no_companions_never_reads_the_checkout_for_a_bounce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`serve --supervised`: a forwarded restart, an unprompted exit 75 and a
    settled failed start all pass without one extra checkout read."""
    harness = _Harness(
        monkeypatch,
        [
            _stale_child(),
            _Script(exit_after=100, code=REEXEC_EXIT_CODE),
            _Script(exit_after=5, code=REEXEC_EXIT_CODE),
            _Script(exit_after=100),
        ],
    )
    harness.run()
    assert len(harness.children) == 4
    assert harness.other_sleeps() == [5.0]
    assert harness.checkout_reads == 0


def test_companions_started_before_child_and_stopped_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SUPERVISOR_PID_ENV, "77")
    monkeypatch.setenv("CW_TEST_4358", "kept")
    harness, companions = _with_companions(monkeypatch, [_Script(exit_after=3)])
    harness.run(companions=companions)
    assert companions.calls == [
        ("start", 0),
        ("tend", 1),
        ("tend", 1),
        ("tend", 1),
        ("stop", 1),
    ]
    assert companions.tended_at == [0.0, 1.0, 2.0]
    assert harness.children[0].returncode == 0
    assert SUPERVISOR_PID_ENV not in companions.env
    assert companions.env["CW_TEST_4358"] == "kept"


def test_companion_start_failure_stops_what_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(monkeypatch, [_Script(exit_after=3)])
    companions.start_error = OSError("no more processes")
    with pytest.raises(OSError, match="no more processes"):
        harness.run(companions=companions)
    assert companions.names() == ["start", "stop"]
    assert [child.returncode for child in companions.owned] == [0]
    assert harness.children == []


def test_dispatch_spawn_failure_stops_companions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(monkeypatch, [])

    def _refuse(*_args: object) -> object:
        raise OSError(_BOOM_MESSAGE)

    monkeypatch.setattr(sup, "_spawn_child", _refuse)
    with pytest.raises(OSError, match=_BOOM_MESSAGE):
        harness.run(companions=companions)
    assert companions.names() == ["start", "stop"]


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_tend_called_each_poll_and_not_while_stopping(
    monkeypatch: pytest.MonkeyPatch, stop_signal: signal.Signals
) -> None:
    harness, companions = _with_companions(monkeypatch, [_Script(exit_after=10)])
    harness.hooks.append(_once_at(3, _raise(stop_signal)))
    harness.run(companions=companions)
    assert companions.tended_at == [0.0, 1.0, 2.0]
    assert companions.names()[-1] == "stop"
    assert companions.names().count("stop") == 1


def test_dispatch_give_up_still_stops_companions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(monkeypatch, [_Script(exit_after=2, code=1)])
    with pytest.raises(DispatchServeError):
        harness.run(companions=companions)
    assert companions.names()[-1] == "stop"
    assert [child.returncode for child in companions.owned] == [0]


def test_probe_pass_bounces_companions_before_sighup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(), _Script(exit_after=5)]
    )
    harness.run(companions=companions)
    assert harness.probes == [60.0]
    # Channels first: the dispatch child had no signal yet at the bounce.
    assert companions.restarts == [(60.0, [])]
    assert harness.children[0].signals == [signal.SIGHUP]
    assert len(harness.children) == 2


def test_stall_clock_starts_when_the_sighup_is_sent_not_when_the_bounce_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow channel bounce must not be charged to the dispatch child."""
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(on_sighup=None, exit_after=1300)]
    )
    companions.restart_seconds = 100.0
    harness.run(companions=companions)
    assert harness.children[0].signal_times == [160.0]
    stalls = [at for etype, _payload, at in harness.events if etype is _STALLED]
    assert stalls == [760.0]


def test_probe_fail_does_not_bounce_companions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(
        monkeypatch,
        [_stale_child(exit_after=75)],
        probe_results=[(False, "exit 1: ImportError: boom")],
    )
    harness.run(companions=companions)
    assert harness.probes == [60.0]
    assert companions.restarts == []


@pytest.mark.parametrize("exit_after", [3, 100])
def test_unprompted_exit_75_bounces_companions_before_the_replacement(
    monkeypatch: pytest.MonkeyPatch, exit_after: int
) -> None:
    """Version drift: the child re-execs itself and no SIGHUP was forwarded."""
    harness, companions = _with_companions(
        monkeypatch,
        [_Script(exit_after=exit_after, code=REEXEC_EXIT_CODE), _Script(exit_after=5)],
    )
    harness.run(companions=companions)
    assert harness.children[0].signals == []
    assert len(harness.children) == 2
    assert companions.restarts == [(float(exit_after), [])]
    # One dispatch child had been spawned at the bounce: the replacement had not.
    assert [call for call in companions.calls if call[0] == "restart"] == [
        ("restart", 1)
    ]


def test_fast_exit_75_storm_bounces_companions_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement that exits 75 again at once is a failed start: the restart
    budget and back-off own it, and the channels are left alone."""
    storm = _Script(exit_after=5, code=REEXEC_EXIT_CODE)
    harness, companions = _with_companions(monkeypatch, [storm] * 4)
    with pytest.raises(DispatchServeError):
        harness.run(companions=companions)
    assert len(harness.children) == 4
    assert harness.other_sleeps() == [5.0, 10.0]
    assert companions.restarts == [(5.0, [])]


def test_healthy_replacement_exit_75_bounces_companions_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second drift after a healthy run is a new re-exec, not a storm."""
    drift = _Script(exit_after=100, code=REEXEC_EXIT_CODE)
    harness, companions = _with_companions(
        monkeypatch, [drift, drift, _Script(exit_after=5)]
    )
    harness.run(companions=companions)
    assert companions.restarts == [(100.0, []), (200.0, [])]


def _move_checkout(identity: CodeIdentity) -> Callable[[_Harness], None]:
    def _action(harness: _Harness) -> None:
        harness.current_override = identity

    return _action


def _restart_calls(companions: _FakeCompanions) -> list[tuple[str, int]]:
    return [call for call in companions.calls if call[0] == "restart"]


def test_checkout_moving_during_a_forwarded_restart_bounces_companions_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child takes 30s to finish its tick after the SIGHUP, and the checkout
    moves in that window: the replacement loads the newer code, so the channels,
    bounced for the older one, are bounced again before it starts."""
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(hup_delay=30), _Script(exit_after=5)]
    )
    harness.hooks.append(_once_at(70, _move_checkout(_IDENT_C)))
    harness.run(companions=companions)
    assert harness.children[0].signal_times == [60.0]
    assert companions.restarts == [(60.0, []), (90.0, [signal.SIGHUP])]
    # Both bounces precede the replacement's spawn.
    assert _restart_calls(companions) == [("restart", 1), ("restart", 1)]
    assert len(harness.children) == 2


def test_forwarded_restart_on_an_unmoved_checkout_bounces_companions_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(hup_delay=30), _Script(exit_after=5)]
    )
    harness.run(companions=companions)
    assert harness.children[0].returncode == REEXEC_EXIT_CODE
    assert companions.restarts == [(60.0, [])]
    assert len(harness.children) == 2


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_stop_during_the_second_bounce_of_a_forwarded_restart_spawns_no_new_child(
    monkeypatch: pytest.MonkeyPatch, stop_signal: signal.Signals
) -> None:
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(hup_delay=30), _Script(exit_after=5)]
    )

    def _stop_in_second(h: _Harness) -> None:
        if len(companions.restarts) == 2:
            signal.raise_signal(stop_signal)

    harness.hooks.append(_once_at(70, _move_checkout(_IDENT_C)))
    companions.during_restart = _stop_in_second
    harness.run(companions=companions)
    assert len(companions.restarts) == 2
    assert len(harness.children) == 1
    assert companions.names()[-2:] == ["restart", "stop"]


def test_second_drift_in_a_fast_loop_bounces_companions_once_it_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second install lands right after a re-exec: the replacement exits 75
    at 5s, a failed start that bounces nothing. Once the next child has run a
    healthy minute the channels are caught up, exactly once."""
    harness, companions = _with_companions(
        monkeypatch,
        [
            _Script(exit_after=100, code=REEXEC_EXIT_CODE),
            _Script(exit_after=5, code=REEXEC_EXIT_CODE),
            _Script(exit_after=400),
        ],
    )
    harness.hooks.append(_once_at(102, _move_checkout(_IDENT_C)))
    harness.run(companions=companions)
    assert [child.spawned_at for child in harness.children] == [0.0, 100.0, 110.0]
    assert harness.other_sleeps() == [5.0]
    first, second = companions.restarts
    assert first == (100.0, [])
    # Not during the fast loop: the third child had run its healthy minute.
    healthy_at = 110.0 + sup._SERVE_HEALTHY_RUN_SECONDS
    assert healthy_at <= second[0] < healthy_at + sup._DRIFT_POLL_SECONDS
    assert _restart_calls(companions) == [("restart", 1), ("restart", 3)]


def test_settled_fast_loop_on_an_unmoved_checkout_bounces_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(
        monkeypatch,
        [
            _Script(exit_after=100, code=REEXEC_EXIT_CODE),
            _Script(exit_after=5, code=REEXEC_EXIT_CODE),
            _Script(exit_after=400),
        ],
    )
    harness.run(companions=companions)
    assert len(harness.children) == 3
    assert companions.restarts == [(100.0, [])]


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_stop_during_unprompted_bounce_spawns_no_new_child(
    monkeypatch: pytest.MonkeyPatch, stop_signal: signal.Signals
) -> None:
    """A Ctrl-C during the bounce never reaches a child spawned after it."""
    harness, companions = _with_companions(
        monkeypatch,
        [_Script(exit_after=3, code=REEXEC_EXIT_CODE), _Script(exit_after=5)],
    )
    companions.during_restart = _raise(stop_signal)
    harness.run(companions=companions)
    assert len(harness.children) == 1
    assert companions.names()[-2:] == ["restart", "stop"]
    assert harness.events == []


@pytest.mark.platform_sensitive
def test_operator_sighup_to_supervisor_bounces_companions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, companions = _with_companions(
        monkeypatch, [_Script(exit_after=500), _Script(exit_after=5)]
    )
    harness.hooks.append(_once_at(3, _raise(signal.SIGHUP)))
    harness.run(companions=companions)
    assert companions.restarts == [(3.0, [])]
    assert harness.children[0].signal_times == [3.0]


def test_companion_restart_failure_still_forwards_sighup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness, companions = _with_companions(
        monkeypatch, [_stale_child(), _Script(exit_after=5)]
    )
    companions.restart_error = RuntimeError(_BOOM_MESSAGE)
    harness.run(companions=companions)
    assert (
        "supervisor: restarting the channel servers failed (RuntimeError: boom);"
        " continuing with the dispatch restart"
    ) in _stderr_lines(capsys)
    (record,) = [r for r in caplog.records if r.name == "cw.dispatch_supervisor"]
    assert record.exc_info is not None
    assert record.exc_info[1] is companions.restart_error
    assert harness.children[0].signals == [signal.SIGHUP]
    assert len(harness.children) == 2
    assert harness.events == []


@pytest.mark.platform_sensitive
def test_sigint_is_not_forwarded_with_companions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lone SIGINT to the supervisor stops no child by itself, as without
    companions; the terminal's process group is what reaches them."""
    harness, companions = _with_companions(monkeypatch, [_Script(exit_after=200)])
    harness.hooks.append(_once_at(5, _raise(signal.SIGINT)))
    harness.run(companions=companions)
    assert harness.children[0].signals == []
    assert harness.clock.now == 200.0
    assert companions.names()[-1] == "stop"


@pytest.mark.platform_sensitive
def test_terminal_ctrl_c_leaves_no_child(monkeypatch: pytest.MonkeyPatch) -> None:
    harness, companions = _with_companions(monkeypatch, [_Script()])

    def _ctrl_c(h: _Harness) -> None:
        for child in [*h.children, *companions.owned]:
            child.send_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGINT)

    harness.hooks.append(_once_at(5, _ctrl_c))
    harness.run(companions=companions)
    everyone = [*harness.children, *companions.owned]
    assert [child.returncode for child in everyone] == [0, 0]
    assert companions.names().count("stop") == 1


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("on_sigint", [0, None])
def test_sigterm_stops_dispatch_then_companions_leaves_no_child(
    monkeypatch: pytest.MonkeyPatch, on_sigint: int | None
) -> None:
    harness, companions = _with_companions(monkeypatch, [_Script(on_sigint=on_sigint)])
    harness.hooks.append(_once_at(5, _raise(signal.SIGTERM)))
    harness.run(companions=companions)
    dispatch = harness.children[0]
    (channel,) = companions.owned
    assert dispatch.signals == [signal.SIGINT]
    assert dispatch.killed is (on_sigint is None)
    assert dispatch.returncode is not None
    assert channel.returncode == 0
    # The fake clock can give both signals one timestamp, so order is read from
    # the dispatch child's state when the companions were told to stop.
    assert companions.dispatch_alive_at_stop == [False]
    assert companions.names()[-1] == "stop"


def test_label_passed_to_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, [_stale_child(), _Script(exit_after=5)])
    harness.run(label="dispatch")
    assert [child.label for child in harness.children] == ["dispatch", "dispatch"]


# ---------------------------------------------------------------------------
# real processes
# ---------------------------------------------------------------------------


@pytest.mark.platform_sensitive
def test_probe_modules_passes_and_fails_like_probe_install() -> None:
    assert sup.probe_modules(["json", "signal"], 120.0) == (True, "")
    ok, detail = sup.probe_modules(["json", "cw_no_such_module_4358"], 120.0)
    assert ok is False
    assert detail.startswith("exit 1: ModuleNotFoundError:")
    assert "cw_no_such_module_4358" in detail


def test_probe_modules_shares_the_runner_with_probe_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codes: list[str] = []

    def _timeout(argv: list[str], **_kwargs: object) -> object:
        codes.append(argv[-1])
        raise subprocess.TimeoutExpired(cmd="probe", timeout=7.0)

    monkeypatch.setattr("cw.dispatch_supervisor.subprocess.run", _timeout)
    monkeypatch.setattr(sup, "_PROBE_CODE", "import dispatch_only")
    assert probe_install(7.0) == (False, "timed out after 7s")
    assert sup.probe_modules(["a.b", "c"], 7.0) == (False, "timed out after 7s")
    assert codes == ["import dispatch_only", "import a.b, c"]


def test_spawn_child_without_label_is_plain_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []
    child = object()

    def _popen(*args: object, **kwargs: object) -> object:
        seen.append((args, kwargs))
        return child

    monkeypatch.setattr("cw.dispatch_supervisor.subprocess.Popen", _popen)
    env = {"A": "1"}
    assert sup._spawn_child(["prog"], env) is child
    assert seen == [((["prog"],), {"env": env})]


def _pump_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("pump-")]


_TALKER = """
import os, sys
print("hello", os.environ["PYTHONUNBUFFERED"])
print("oops", file=sys.stderr)
sys.stdout.write("no newline")
"""


@pytest.mark.platform_sensitive
@pytest.mark.parametrize(("preset", "seen"), [(None, "1"), ("yes", "yes")])
def test_spawn_labeled_prefixes_stdout_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preset: str | None,
    seen: str,
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    if preset is not None:
        env["PYTHONUNBUFFERED"] = preset
    argv = [sys.executable, "-c", _TALKER]
    with _bounded_real_children(monkeypatch, argv):
        child = sup._spawn_child(argv, env, "talker")
        names = {t.name for t in _pump_threads()}
        assert child.wait(timeout=60) == 0
        sup._join_pumps()
    assert names <= {"pump-talker-stdout", "pump-talker-stderr"}
    assert _pump_threads() == []
    captured = capsys.readouterr()
    assert captured.out == f"[talker] hello {seen}\n[talker] no newline\n"
    assert captured.err == "[talker] oops\n"


def test_join_pumps_waits_for_a_slow_pump_but_not_for_a_stuck_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    slow = threading.Thread(target=release.wait, args=(0.2,), name="pump-slow-stdout")
    slow.start()
    sup._join_pumps()
    assert not slow.is_alive()
    monkeypatch.setattr(sup, "_PUMP_JOIN_SECONDS", 0.01)
    stuck = threading.Thread(target=release.wait, args=(60,), name="pump-stuck-stdout")
    stuck.start()
    try:
        sup._join_pumps()
        assert stuck.is_alive()
    finally:
        release.set()
        stuck.join(10)


@pytest.mark.platform_sensitive
def test_supervised_run_prints_the_last_child_line_before_it_returns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dying child's output is drained, not lost with the daemon threads."""
    argv = [sys.executable, "-c", "print('last words')"]

    def _argv(_options: ServeOptions, *, reset_sighup: bool) -> list[str]:
        assert reset_sighup is False
        return argv

    joined: list[bool] = []
    real_join = sup._join_pumps

    def _join() -> None:
        real_join()
        joined.append(True)

    monkeypatch.setattr(sup, "build_child_argv", _argv)
    monkeypatch.setattr(sup, "_join_pumps", _join)
    patch_checkout_identity(monkeypatch)
    with sighup_disposition(signal.SIG_DFL), _bounded_real_children(monkeypatch, argv):
        run_supervised_serve(
            max_parallel=None,
            use_plan=False,
            parent=None,
            quiet=True,
            auto_ff=True,
            client=None,
            max_restarts=-1,
            label="dispatch",
        )
    assert joined == [True]
    assert capsys.readouterr().out == "[dispatch] last words\n"


@pytest.mark.platform_sensitive
def test_trampoline_restores_sighup_default_in_a_real_subprocess() -> None:
    show = "import signal; print(int(signal.getsignal(signal.SIGHUP)))"
    with sighup_disposition(signal.SIG_IGN):
        plain = subprocess.run(
            [sys.executable, "-c", show],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        tramp = subprocess.run(
            [
                sys.executable,
                "-c",
                _SIGHUP_DEFAULT_TRAMPOLINE,
                sys.executable,
                "-c",
                show,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    assert plain.stdout.strip() == str(int(signal.SIG_IGN))
    assert tramp.stdout.strip() == str(int(signal.SIG_DFL))


_REAL_CHILD = """
import json, os, signal, sys, time
from cw.process_start_time import read_process_start_time_ns
lock_path, flag_path, version, commit = sys.argv[1:5]
with open(flag_path + ".starts", "a") as starts:
    starts.write("start\\n")
if os.path.exists(flag_path):
    sys.exit(0)
open(flag_path, "w").close()
got = []
signal.signal(signal.SIGHUP, lambda signum, frame: got.append(signum))
record = {
    "pid": os.getpid(),
    "cmd": "cw dev-queue serve",
    "proc_start_ns": read_process_start_time_ns(os.getpid()),
    "version": version,
    "commit": commit,
}
with open(lock_path, "w") as fh:
    json.dump(record, fh)
deadline = time.monotonic() + 30
while not got and time.monotonic() < deadline:
    time.sleep(0.05)
sys.exit(75 if got else 3)
"""


@pytest.mark.platform_sensitive
def test_real_subprocess_sighup_roundtrip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lock_path = dispatch_loop_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flag = tmp_path / "first-child-ran"
    argv = [
        sys.executable,
        "-c",
        _REAL_CHILD,
        str(lock_path),
        str(flag),
        VERSION,
        COMMIT_A,
    ]

    def _argv(_options: ServeOptions, *, reset_sighup: bool) -> list[str]:
        assert reset_sighup is False
        return argv

    monkeypatch.setattr(sup, "build_child_argv", _argv)
    monkeypatch.setattr(sup, "probe_install", lambda _timeout: (True, ""))
    monkeypatch.setattr(sup, "_MIN_RESTART_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(sup, "_DRIFT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(sup, "_POLL_SECONDS", 0.05)
    patch_checkout_identity(monkeypatch, commit=COMMIT_B)
    with (
        sighup_disposition(signal.SIG_DFL),
        _bounded_real_children(monkeypatch, argv),
    ):
        run_supervised_serve(
            max_parallel=None,
            use_plan=False,
            parent=None,
            quiet=True,
            auto_ff=True,
            client=None,
            max_restarts=-1,
        )
    assert flag.exists()
    # The flag exists once the first child starts, before any SIGHUP: only a
    # second start proves the supervisor respawned after the child's exit 75.
    starts = (tmp_path / "first-child-ran.starts").read_text().splitlines()
    assert starts == ["start", "start"]


_SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
_BOOM_MESSAGE = "boom"


@contextlib.contextmanager
def _bounded_real_children(
    monkeypatch: pytest.MonkeyPatch,
    expected_argv: list[str],
    *,
    deadline_seconds: float = 60.0,
) -> Iterator[list[sup._Child]]:
    """Spawn real children only of *expected_argv*, under a real-time deadline.

    ``_spawn_child`` refuses any other argv before it launches anything. The
    supervisor's ``time`` is the fake clock, so each poll also checks the real
    monotonic clock and really sleeps; past *deadline_seconds* the block fails
    with ``supervisor never finished``. The 60s default exceeds the fake
    child's own 30s, so a child-side failure surfaces as itself. On exit every
    spawned child still alive is killed and waited on.
    """
    real_spawn = sup._spawn_child
    children: list[sup._Child] = []
    real_deadline = real_time.monotonic() + deadline_seconds

    def _checked_spawn(
        argv: list[str], env: dict[str, str], label: str | None = None
    ) -> sup._Child:
        if argv != expected_argv:
            msg = f"unexpected child argv: {argv!r}"
            raise AssertionError(msg)
        child = real_spawn(argv, env, label)
        children.append(child)
        return child

    def _tick(_count: int) -> None:
        if real_time.monotonic() > real_deadline:
            msg = "supervisor never finished"
            raise AssertionError(msg)
        real_time.sleep(0.05)

    monkeypatch.setattr(sup, "_spawn_child", _checked_spawn)
    monkeypatch.setattr(sup, "time", _FakeClock(on_sleep=_tick))
    try:
        yield children
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)


def test_bounded_children_rejects_an_unexpected_argv_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: list[list[str]] = []

    def _record(
        argv: list[str], env: dict[str, str], label: str | None = None
    ) -> sup._Child:
        launched.append(argv)
        msg = "the real spawn must not run"
        raise RuntimeError(msg)

    monkeypatch.setattr(sup, "_spawn_child", _record)
    with _bounded_real_children(monkeypatch, _SLEEPER), pytest.raises(AssertionError):
        sup._spawn_child(["cw", "dev-queue", "serve"], dict(os.environ))

    assert launched == []


def _spawn_then_raise(
    monkeypatch: pytest.MonkeyPatch, children_out: list[list[sup._Child]]
) -> None:
    with _bounded_real_children(monkeypatch, _SLEEPER) as children:
        children_out.append(children)
        sup._spawn_child(_SLEEPER, dict(os.environ))
        raise RuntimeError(_BOOM_MESSAGE)


def _assert_reaped(child: sup._Child) -> None:
    """The helper itself waited on *child*; ``poll()`` here would reap it."""
    assert isinstance(child, subprocess.Popen)
    assert child.returncode is not None


@pytest.mark.platform_sensitive
def test_bounded_children_reaps_a_live_child_when_the_block_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[sup._Child]] = []

    with pytest.raises(RuntimeError, match=_BOOM_MESSAGE):
        _spawn_then_raise(monkeypatch, seen)

    (children,) = seen
    assert len(children) == 1
    _assert_reaped(children[0])


def _sleeper_builder(_options: ServeOptions, *, reset_sighup: bool) -> list[str]:
    assert reset_sighup is False
    return _SLEEPER


@pytest.mark.platform_sensitive
def test_supervisor_with_a_child_that_never_registers_is_bounded_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The incident shape: a child that never registers is bounded and reaped."""
    monkeypatch.setattr(sup, "build_child_argv", _sleeper_builder)
    monkeypatch.setattr(sup, "probe_install", lambda _timeout: (True, ""))
    monkeypatch.setattr(sup, "_POLL_SECONDS", 0.05)
    patch_checkout_identity(monkeypatch)

    with (
        sighup_disposition(signal.SIG_DFL),
        _bounded_real_children(monkeypatch, _SLEEPER, deadline_seconds=1.0) as children,
        pytest.raises(AssertionError, match="supervisor never finished"),
    ):
        run_supervised_serve(
            max_parallel=None,
            use_plan=False,
            parent=None,
            quiet=True,
            auto_ff=True,
            client=None,
            max_restarts=-1,
        )

    assert children
    _assert_reaped(children[0])
