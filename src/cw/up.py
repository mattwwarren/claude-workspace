"""``cw up``: the dispatch loop and both channel servers, supervised (#4358).

The dispatch loop runs under the ``serve --supervised`` parent unchanged
(:mod:`cw.dispatch_supervisor`). This module adds what that parent does not
have: the channel servers as its companions, and a pre-flight that refuses to
start next to a server that is already running.

A channel server matters less than dispatch. One that exits is restarted with
the supervisor's back-off; one that keeps failing is reported (a stderr line
and a ``dispatch.channel_down`` event) and left stopped while dispatch runs on.
Only a restart onto new code, or ``cw up`` itself starting again, retries it.
The supervisor asks for that restart on its STALE decision, on an operator
SIGHUP, and when the dispatch child exits 75 on its own.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

import click

from cw.cli.channels import pr_channel_serve, queue_channel_serve
from cw.dispatch_loop_identity import LoopStatus, assess_dispatch_loop
from cw.dispatch_serve import (
    _SERVE_BACKOFF_CAP_SECONDS,
    _SERVE_HEALTHY_RUN_SECONDS,
    _SERVE_INITIAL_BACKOFF_SECONDS,
)
from cw.dispatch_supervisor import (
    _PROBE_TIMEOUT_SECONDS,
    _START_FAILURE_LIMIT,
    probe_modules,
    run_supervised_serve,
)
from cw.events import record_event
from cw.exceptions import DispatchServeError
from cw.models import OrchestratorEventType

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cw.dispatch_supervisor import ServeOptions, SpawnChild, _Child

# Stopping a channel server: how long it gets after SIGINT before it is killed.
_CHANNEL_STOP_GRACE_SECONDS = 15.0

_DISPATCH_LABEL = "dispatch"
_QUEUE_LABEL = "queue-channel"
_PR_LABEL = "pr-channel"
# Output prefixes are padded to one width so the columns line up.
_LABEL_WIDTH = max(map(len, (_DISPATCH_LABEL, _QUEUE_LABEL, _PR_LABEL)))

_STARTED_LINE = "cw up: {label} started (pid {pid}, {host}:{port})"
_EXITED_LINE = "cw up: {label} (pid {pid}) exited with status {status}; restarting"
_DOWN_LINE = (
    "cw up: {label} is NOT running: it {detail}; not restarting it. Dispatch"
    " keeps running. It is tried again on the next code-change restart whose"
    " channel import check passes, or after kill -HUP {pid}; or restart cw up"
)
_PROBE_FAILED_LINE = (
    "cw up: not restarting the channel servers onto the new install: the import"
    " check failed ({detail}); they keep running the old code (or stay down)."
    " kill -HUP {pid} retries"
)


@dataclass(frozen=True)
class ChannelSpec:
    """One channel server: how it starts, where it listens, what it imports."""

    label: str
    argv: tuple[str, ...]
    host: str
    port: int
    module: str


def _channel_spec(label: str, command: click.Command, module: str) -> ChannelSpec:
    # What a bare ``serve`` would parse: the click defaults stay the one source.
    defaults = command.make_context(label, []).params
    return ChannelSpec(
        label=label,
        argv=(sys.executable, "-m", "cw", label, "serve"),
        host=defaults["host"],
        port=defaults["port"],
        module=module,
    )


def channel_specs() -> tuple[ChannelSpec, ...]:
    """Both channel servers, exactly as a bare ``cw <channel> serve`` runs them."""
    return (
        _channel_spec(_QUEUE_LABEL, queue_channel_serve, "cw.cw_queue_events_server"),
        _channel_spec(_PR_LABEL, pr_channel_serve, "cw.cw_pr_events_server"),
    )


def port_in_use(host: str, port: int) -> bool:
    """True when another process listens on *host*:*port*.

    Any other bind error is left for the server itself to report.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError as exc:
            return exc.errno == errno.EADDRINUSE
    return False


def preflight(specs: Sequence[ChannelSpec]) -> None:
    """Refuse when the dispatch loop or a channel server already runs.

    Raises:
        DispatchServeError: Naming the one that is running.
    """
    loop = assess_dispatch_loop()
    if loop.status is not LoopStatus.NO_LOOP:
        msg = f"dispatch loop already running (pid {loop.pid}) — stop it first"
        raise DispatchServeError(msg)
    for spec in specs:
        if port_in_use(spec.host, spec.port):
            msg = (
                f"{spec.label} already running: {spec.host}:{spec.port} is in use"
                " — stop it first"
            )
            raise DispatchServeError(msg)


@dataclass
class _Channel:
    """The live state of one channel server."""

    spec: ChannelSpec
    child: _Child | None = None
    started_at: float = 0.0
    failures: int = 0
    next_start_at: float = 0.0
    down: bool = False


class Channels:
    """The channel servers as companions of the dispatch supervisor."""

    _spawn: SpawnChild
    _env: dict[str, str]

    def __init__(
        self,
        specs: Sequence[ChannelSpec],
        probe: Callable[[Sequence[str], float], tuple[bool, str]] = probe_modules,
    ) -> None:
        self._channels = [_Channel(spec) for spec in specs]
        self._probe = probe

    def start(self, spawn: SpawnChild, env: dict[str, str], now: float) -> None:
        self._spawn = spawn
        self._env = env
        self._start_all(now)

    def tend(self, now: float) -> None:
        """Restart what exited; give up on a channel that keeps failing."""
        for channel in self._channels:
            if channel.child is not None:
                returncode = channel.child.poll()
                if returncode is None:
                    continue
                self._on_exit(channel, channel.child.pid, returncode, now)
            if not channel.down and now >= channel.next_start_at:
                try:
                    self._start(channel, now)
                except OSError as exc:
                    detail = f"could not be started ({type(exc).__name__})"
                    self._on_fast_failure(channel, detail, None, now)

    def restart(self, now: float) -> None:
        """Bounce every channel onto the installed code, given-up ones included.

        A failing import check skips the bounce: the old servers keep running.
        """
        began = time.monotonic()
        modules = [channel.spec.module for channel in self._channels]
        ok, detail = self._probe(modules, _PROBE_TIMEOUT_SECONDS)
        if not ok:
            click.echo(
                _PROBE_FAILED_LINE.format(detail=detail, pid=os.getpid()), err=True
            )
            return
        self.stop()
        # The probe and the stop take time that is not the new children's uptime.
        self._start_all(now + time.monotonic() - began)

    def stop(self) -> None:
        """SIGINT every live channel, then kill what outlives the grace."""
        live = [
            channel.child
            for channel in self._channels
            if channel.child is not None and channel.child.poll() is None
        ]
        for child in live:
            child.send_signal(signal.SIGINT)
        for child in live:
            try:
                child.wait(timeout=_CHANNEL_STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def _start_all(self, now: float) -> None:
        for channel in self._channels:
            channel.failures = 0
            channel.down = False
            try:
                self._start(channel, now)
            except OSError as exc:
                channel.failures = 1
                detail = f"could not be started ({type(exc).__name__})"
                self._give_up(channel, detail, None, "spawn_failed")

    def _start(self, channel: _Channel, now: float) -> None:
        spec = channel.spec
        child = self._spawn(list(spec.argv), self._env, spec.label.ljust(_LABEL_WIDTH))
        channel.child = child
        channel.started_at = now
        click.echo(
            _STARTED_LINE.format(
                label=spec.label, pid=child.pid, host=spec.host, port=spec.port
            ),
            err=True,
        )

    def _on_exit(
        self, channel: _Channel, pid: int, returncode: int, now: float
    ) -> None:
        channel.child = None
        if now - channel.started_at >= _SERVE_HEALTHY_RUN_SECONDS:
            channel.failures = 0
            channel.next_start_at = now
        else:
            detail = f"failed to stay up (last exit status {returncode})"
            self._on_fast_failure(channel, detail, returncode, now)
        if not channel.down:
            click.echo(
                _EXITED_LINE.format(
                    label=channel.spec.label, pid=pid, status=returncode
                ),
                err=True,
            )

    def _on_fast_failure(
        self, channel: _Channel, detail: str, returncode: int | None, now: float
    ) -> None:
        channel.failures += 1
        if channel.failures >= _START_FAILURE_LIMIT:
            self._give_up(channel, detail, returncode, "restart_budget_exhausted")
            return
        channel.next_start_at = now + min(
            _SERVE_INITIAL_BACKOFF_SECONDS * 2 ** (channel.failures - 1),
            _SERVE_BACKOFF_CAP_SECONDS,
        )

    def _give_up(
        self, channel: _Channel, detail: str, returncode: int | None, reason: str
    ) -> None:
        """Leave *channel* stopped, loudly; dispatch is not affected."""
        channel.down = True
        label = channel.spec.label
        click.echo(
            _DOWN_LINE.format(label=label, detail=detail, pid=os.getpid()), err=True
        )
        with contextlib.suppress(Exception):
            record_event(
                OrchestratorEventType.DISPATCH_CHANNEL_DOWN,
                payload={
                    "channel": label,
                    "child_returncode": returncode,
                    "failed_starts": channel.failures,
                    "reason": reason,
                },
            )


def run_up(options: ServeOptions) -> None:
    """Run the dispatch loop and both channel servers until stopped.

    Raises:
        DispatchServeError: When one of the three already runs, or when the
            dispatch loop cannot be kept running.
    """
    specs = channel_specs()
    preflight(specs)
    run_supervised_serve(
        **asdict(options),
        label=_DISPATCH_LABEL.ljust(_LABEL_WIDTH),
        companions=Channels(specs),
    )
