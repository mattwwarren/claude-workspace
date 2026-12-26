"""Tests for cw.up: the channel servers and pre-flight behind ``cw up`` (#4358).

Children are the shared scripted ``FakeChild``; the clock is the shared
``_FakeClock`` installed as ``cw.up.time``. Nothing here launches ``-m cw``.
"""

from __future__ import annotations

import errno
import os
import signal
import socket
import sys
from typing import TYPE_CHECKING

import pytest

from cw import up
from cw.cli.channels import pr_channel_serve, queue_channel_serve
from cw.dispatch_loop_identity import LoopAssessment, LoopStatus
from cw.dispatch_supervisor import _PROBE_TIMEOUT_SECONDS, ServeOptions
from cw.exceptions import DispatchServeError
from cw.models import OrchestratorEventType
from tests._shared.fake_children import ChildScript, FakeChild
from tests._shared.lock_helpers import _FakeClock

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable, Sequence

_ENV = {"PATH": "/usr/bin"}
_OPTIONS = ServeOptions(
    max_parallel=3,
    use_plan=True,
    parent="sess-1",
    quiet=True,
    auto_ff=False,
    client="acme",
    max_restarts=2,
)
_FAST_FAIL = ChildScript(exit_after=0, code=1)


class _Rig:
    """A ``Channels`` over scripted children, a fake probe and captured events.

    ``scripts[label]`` is consumed one entry per spawn; an exception entry is
    raised by that spawn. A label with no entries left gets a long-lived child.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        queue: list[ChildScript | OSError] | None = None,
        pr: list[ChildScript | OSError] | None = None,
    ) -> None:
        self.clock = _FakeClock()
        self.scripts = {
            "queue-channel": list(queue or []),
            "pr-channel": list(pr or []),
        }
        self.children: list[FakeChild[ChildScript]] = []
        self.events: list[tuple[OrchestratorEventType, dict[str, object]]] = []
        self.probes: list[tuple[list[str], float]] = []
        self.probe_result = (True, "")
        self.probe_seconds = 0.0
        monkeypatch.setattr("cw.up.time", self.clock)
        monkeypatch.setattr("cw.up.record_event", self.record)
        self.channels = up.Channels(up.channel_specs(), probe=self.probe)

    def record(self, etype: OrchestratorEventType, payload: dict[str, object]) -> None:
        self.events.append((etype, payload))

    def probe(self, modules: Sequence[str], timeout: float) -> tuple[bool, str]:
        self.probes.append((list(modules), timeout))
        self.clock.now += self.probe_seconds
        return self.probe_result

    def spawn(
        self, argv: list[str], env: dict[str, str], label: str | None = None
    ) -> FakeChild[ChildScript]:
        assert label is not None
        pending = self.scripts[label.strip()]
        script = pending.pop(0) if pending else ChildScript()
        if isinstance(script, OSError):
            raise script
        pid = 1000 + len(self.children)
        child = FakeChild(pid, self.clock, script, argv, env, label=label)
        self.children.append(child)
        return child

    def start(self) -> None:
        self.channels.start(self.spawn, _ENV, self.clock.now)

    def tend_for(self, seconds: float) -> None:
        """Poll once a second, as the supervisor does."""
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.clock.now += 1.0
            self.channels.tend(self.clock.now)

    def of(self, label: str) -> list[FakeChild[ChildScript]]:
        return [c for c in self.children if c.label and c.label.strip() == label]


def _stderr_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if line]


def _down_payload(channel: str, **overrides: object) -> dict[str, object]:
    return {
        "channel": channel,
        "child_returncode": 1,
        "failed_starts": 3,
        "reason": "restart_budget_exhausted",
        **overrides,
    }


# ---------------------------------------------------------------------------
# specs and start
# ---------------------------------------------------------------------------


def test_channel_specs_argv_modules_and_defaults() -> None:
    queue, pr = up.channel_specs()
    assert queue.argv == (sys.executable, "-m", "cw", "queue-channel", "serve")
    assert pr.argv == (sys.executable, "-m", "cw", "pr-channel", "serve")
    assert (queue.host, queue.port) == ("127.0.0.1", 8789)
    assert (pr.host, pr.port) == ("127.0.0.1", 8788)
    assert queue.module == "cw.cw_queue_events_server"
    assert pr.module == "cw.cw_pr_events_server"


def test_channel_specs_follow_the_serve_command_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for command, port in ((queue_channel_serve, 9001), (pr_channel_serve, 9002)):
        (param,) = [p for p in command.params if p.name == "port"]
        monkeypatch.setattr(param, "default", port)
    assert [spec.port for spec in up.channel_specs()] == [9001, 9002]


def test_start_spawns_each_channel_with_label_and_prints_pids(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(monkeypatch)
    rig.start()
    assert [(tuple(c.argv), c.env, c.label) for c in rig.children] == [
        (spec.argv, _ENV, label)
        for spec, label in zip(
            up.channel_specs(), ["queue-channel", "pr-channel   "], strict=True
        )
    ]
    assert _stderr_lines(capsys) == [
        "cw up: queue-channel started (pid 1000, 127.0.0.1:8789)",
        "cw up: pr-channel started (pid 1001, 127.0.0.1:8788)",
    ]


def test_start_partial_failure_leaves_no_child(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(monkeypatch, pr=[FileNotFoundError(2, "gone")])
    rig.start()
    assert rig.events == [
        (
            OrchestratorEventType.DISPATCH_CHANNEL_DOWN,
            _down_payload(
                "pr-channel",
                child_returncode=None,
                failed_starts=1,
                reason="spawn_failed",
            ),
        )
    ]
    assert (
        "cw up: pr-channel is NOT running: it could not be started"
        " (FileNotFoundError);" in capsys.readouterr().err
    )
    rig.tend_for(1000)
    assert rig.of("pr-channel") == []
    rig.channels.stop()
    assert [child.returncode for child in rig.children] == [0]


# ---------------------------------------------------------------------------
# tend
# ---------------------------------------------------------------------------


def test_exited_channel_is_restarted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(
        monkeypatch,
        queue=[
            ChildScript(exit_after=60, code=3),
            _FAST_FAIL,
            _FAST_FAIL,
            ChildScript(exit_after=60, code=3),
            _FAST_FAIL,
        ],
    )
    rig.start()
    rig.tend_for(300)
    spawns = rig.of("queue-channel")
    # Healthy run: at once. Fast exits (seen one poll later): 5s, then 10s.
    # The second healthy run resets the count, so the next delay is 5s again.
    assert [c.spawned_at for c in spawns] == [0, 60, 66, 77, 137, 143]
    assert {tuple(c.argv) for c in spawns} == {up.channel_specs()[0].argv}
    assert len(rig.of("pr-channel")) == 1
    assert rig.events == []
    assert (
        "cw up: queue-channel (pid 1000) exited with status 3; restarting"
        in _stderr_lines(capsys)
    )


def test_channel_that_exhausts_budget_is_reported_and_left_stopped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(
        monkeypatch,
        queue=[_FAST_FAIL] * 3,
        pr=[ChildScript(exit_after=500)],
    )
    rig.start()
    rig.tend_for(1500)
    assert len(rig.of("queue-channel")) == 3
    assert rig.events == [
        (
            OrchestratorEventType.DISPATCH_CHANNEL_DOWN,
            _down_payload("queue-channel"),
        )
    ]
    lines = _stderr_lines(capsys)
    # Two retries were announced; the third exit announces none.
    queue_exits = [ln for ln in lines if "queue-channel" in ln and "exited" in ln]
    assert len(queue_exits) == 2
    assert [line for line in lines if "NOT running" in line] == [
        "cw up: queue-channel is NOT running: it failed to stay up (last exit"
        " status 1); not restarting it. Dispatch keeps running. It is tried again"
        " on the next code-change restart whose channel import check passes, or"
        f" after kill -HUP {os.getpid()}; or restart cw up"
    ]
    # The other channel is still tended.
    assert len(rig.of("pr-channel")) == 2


def test_event_failure_does_not_escape_the_give_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(monkeypatch, queue=[_FAST_FAIL] * 3)

    def _broken(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr("cw.up.record_event", _broken)
    rig.start()
    rig.tend_for(60)
    assert "queue-channel is NOT running" in capsys.readouterr().err


def test_tend_never_raises_dispatch_serve_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both channels crash-loop, one of them on the spawn itself."""
    refused = PermissionError(13, "no")
    rig = _Rig(
        monkeypatch,
        queue=[_FAST_FAIL] * 3,
        pr=[_FAST_FAIL, refused, refused],
    )
    rig.start()
    rig.tend_for(1000)
    # The refused spawn is seen in the poll that tried it, so pr gives up first.
    assert [payload for _, payload in rig.events] == [
        _down_payload("pr-channel", child_returncode=None),
        _down_payload("queue-channel"),
    ]


def test_spawn_failure_while_tending_backs_off_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch, queue=[_FAST_FAIL, PermissionError(13, "no")])
    rig.start()
    rig.tend_for(100)
    # Exit seen at 1, refused spawn at 6, next try 10s later.
    assert [c.spawned_at for c in rig.of("queue-channel")] == [0, 16]
    assert rig.events == []


def test_host_without_mcp_extra_reports_both_channels_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(monkeypatch, queue=[_FAST_FAIL] * 3, pr=[_FAST_FAIL] * 3)
    rig.start()
    rig.tend_for(20)
    assert [payload for _, payload in rig.events] == [
        _down_payload("queue-channel"),
        _down_payload("pr-channel"),
    ]
    rig.tend_for(1000)
    assert len(rig.events) == 2
    assert capsys.readouterr().err.count("is NOT running") == 2


# ---------------------------------------------------------------------------
# restart (the bounce)
# ---------------------------------------------------------------------------


def test_restart_bounces_live_children_and_retries_given_up_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(
        monkeypatch,
        queue=[*[_FAST_FAIL] * 3, *[_FAST_FAIL] * 2],
        pr=[ChildScript(on_sigint=None)],
    )
    rig.start()
    rig.tend_for(100)
    assert len(rig.events) == 1
    rig.channels.restart(rig.clock.now)
    assert rig.probes == [
        (
            ["cw.cw_queue_events_server", "cw.cw_pr_events_server"],
            _PROBE_TIMEOUT_SECONDS,
        )
    ]
    old_pr, new_pr = rig.of("pr-channel")
    assert old_pr.signals == [signal.SIGINT]
    assert old_pr.killed is True
    assert new_pr.spawned_at == 115.0
    assert new_pr.alive
    # The given-up channel is back with a fresh budget: two more fast failures
    # do not exhaust it.
    rig.tend_for(100)
    assert len(rig.of("queue-channel")) == 6
    assert rig.of("queue-channel")[-1].alive
    assert len(rig.events) == 1


def test_restart_cancels_a_pending_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, queue=[_FAST_FAIL])
    rig.start()
    rig.tend_for(2)
    rig.channels.restart(rig.clock.now)
    rig.tend_for(20)
    assert [c.spawned_at for c in rig.of("queue-channel")] == [0, 2]


def test_restart_time_is_not_counted_as_the_new_childs_uptime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow probe must not make a fast crash after the bounce look healthy."""
    rig = _Rig(monkeypatch, queue=[ChildScript(), *[_FAST_FAIL] * 3])
    rig.start()
    rig.probe_seconds = 100.0
    rig.channels.restart(rig.clock.now)
    rig.tend_for(60)
    assert [c.spawned_at for c in rig.of("queue-channel")] == [0, 100, 106, 117]
    assert len(rig.events) == 1


def test_restart_with_failing_channel_probe_skips_only_the_bounce(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(monkeypatch)
    rig.start()
    capsys.readouterr()
    rig.probe_result = (False, "exit 1: ModuleNotFoundError: No module named 'mcp'")
    rig.channels.restart(rig.clock.now)
    assert _stderr_lines(capsys) == [
        "cw up: not restarting the channel servers onto the new install: the import"
        " check failed (exit 1: ModuleNotFoundError: No module named 'mcp'); they"
        f" keep running the old code (or stay down). kill -HUP {os.getpid()} retries"
    ]
    assert len(rig.children) == 2
    assert all(c.signals == [] and c.alive for c in rig.children)
    assert rig.events == []


def test_restart_spawn_failure_marks_that_channel_down_and_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch, queue=[ChildScript(), FileNotFoundError(2, "gone")])
    rig.start()
    rig.channels.restart(rig.clock.now)
    assert [payload for _, payload in rig.events] == [
        _down_payload(
            "queue-channel",
            child_returncode=None,
            failed_starts=1,
            reason="spawn_failed",
        )
    ]
    assert rig.of("pr-channel")[-1].alive
    # The old, already reaped child is forgotten: it is not a new failure.
    rig.tend_for(100)
    assert len(rig.of("queue-channel")) == 1
    assert len(rig.events) == 1


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


def test_stop_leaves_no_child(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(
        monkeypatch,
        queue=[ChildScript(on_sigint=None)],
        pr=[ChildScript(exit_after=3)],
    )
    rig.start()
    rig.clock.now = 5.0
    rig.channels.stop()
    stubborn, gone = rig.children
    assert stubborn.signals == [signal.SIGINT]
    assert stubborn.killed is True
    assert rig.clock.now == 20.0
    assert gone.signals == []
    assert gone.returncode == 0
    rig.channels.stop()
    assert stubborn.signals == [signal.SIGINT]


def test_stop_signals_every_channel_before_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch, queue=[ChildScript(on_sigint=None)])
    rig.start()
    rig.channels.stop()
    assert [c.signal_times for c in rig.children] == [[0.0], [0.0]]


def test_stop_before_start_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch)
    rig.channels.stop()
    assert rig.children == []


@pytest.mark.platform_sensitive
def test_channels_stop_kills_real_sleepers(
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    specs = up.channel_specs()
    children: list[subprocess.Popen[bytes]] = []

    def _spawn(
        argv: list[str], _env: dict[str, str], _label: str | None = None
    ) -> subprocess.Popen[bytes]:
        assert tuple(argv) == specs[len(children)].argv
        children.append(sleeper())
        return children[-1]

    channels = up.Channels(specs)
    channels.start(_spawn, dict(os.environ), 0.0)
    channels.stop()
    assert len(children) == 2
    assert all(child.returncode is not None for child in children)


# ---------------------------------------------------------------------------
# pre-flight and wiring
# ---------------------------------------------------------------------------


def _loop(monkeypatch: pytest.MonkeyPatch, status: LoopStatus, pid: int | None) -> None:
    monkeypatch.setattr(
        "cw.up.assess_dispatch_loop", lambda: LoopAssessment(status, pid, None, None)
    )


def _spec_on(port: int) -> up.ChannelSpec:
    return up.ChannelSpec("queue-channel", ("unused",), "127.0.0.1", port, "json")


@pytest.mark.parametrize(
    "status", [LoopStatus.MATCH, LoopStatus.STALE, LoopStatus.IDENTITY_UNKNOWN]
)
def test_refuses_when_dispatch_loop_running(
    monkeypatch: pytest.MonkeyPatch, status: LoopStatus
) -> None:
    _loop(monkeypatch, status, 4242)
    with pytest.raises(DispatchServeError) as caught:
        up.preflight([])
    assert str(caught.value) == (
        "dispatch loop already running (pid 4242) — stop it first"
    )


def test_refuses_when_channel_port_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    _loop(monkeypatch, LoopStatus.NO_LOOP, None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(DispatchServeError) as caught:
            up.preflight([_spec_on(port)])
    assert str(caught.value) == (
        f"queue-channel already running: 127.0.0.1:{port} is in use — stop it first"
    )
    up.preflight([_spec_on(port)])


@pytest.mark.platform_sensitive
def test_port_in_use_ignores_a_recently_closed_server() -> None:
    """A TIME_WAIT connection left by a stopped server is not a running one.

    The listener sets SO_REUSEADDR, as uvicorn does; Linux needs it on both.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            served, _ = listener.accept()
            served.close()
            assert client.recv(1) == b""
    assert up.port_in_use("127.0.0.1", port) is False


def test_port_in_use_ignores_other_bind_errors() -> None:
    """192.0.2.0/24 is never local: EADDRNOTAVAIL is left to the server."""
    assert up.port_in_use("192.0.2.1", 8789) is False


def test_run_up_wires_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    captured: dict[str, object] = {}

    def _preflight(specs: Sequence[up.ChannelSpec]) -> None:
        assert list(specs) == list(up.channel_specs())
        order.append("preflight")

    def _supervise(**kwargs: object) -> None:
        order.append("supervise")
        captured.update(kwargs)

    monkeypatch.setattr("cw.up.preflight", _preflight)
    monkeypatch.setattr("cw.up.run_supervised_serve", _supervise)
    up.run_up(_OPTIONS)
    assert order == ["preflight", "supervise"]
    assert isinstance(captured.pop("companions"), up.Channels)
    assert captured == {
        "max_parallel": 3,
        "use_plan": True,
        "parent": "sess-1",
        "quiet": True,
        "auto_ff": False,
        "client": "acme",
        "max_restarts": 2,
        "label": "dispatch     ",
    }


def test_run_up_refusal_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []
    monkeypatch.setattr(
        "cw.up.run_supervised_serve", lambda **kwargs: started.append(kwargs)
    )
    _loop(monkeypatch, LoopStatus.MATCH, 4242)
    with pytest.raises(DispatchServeError, match="pid 4242"):
        up.run_up(_OPTIONS)
    assert started == []
