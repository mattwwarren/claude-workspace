"""Run an operator-declared command in its own process group (#2917, #4269).

:func:`run_declared_command` is the one seam that runs an operator command:
an argv list (no shell), its own session and process group, stdin closed,
stdout and stderr merged into a FILE (never a pipe). The whole group is
killed on every exit: a timeout, an interrupt or exception, a normal exit.

Why a file: with a pipe the call cannot return until every holder of the
write end has exited, so a background helper that keeps the inherited stdout
open would hold an unbounded call forever after the script itself exited.
With a file the call returns at the leader's exit; the clean-exit group kill
then reaps helpers still in the group. A descendant that left the group
(``setsid``) is never killed, and no longer delays the return either.

*timeout* ``None`` is unbounded (the repair recipes, #4269); the completion
check still passes its own bound.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
from typing import IO, TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

#: Characters of merged output kept as an outcome's tail.
TAIL_CHARS = 300
# Bytes read back from the end of the output file: enough for TAIL_CHARS of
# four-byte UTF-8 plus a partial leading sequence.
_TAIL_BYTES = TAIL_CHARS * 4 + 4


class CommandOutcome(NamedTuple):
    """A declared command's exit (None when it timed out) and its output tail."""

    returncode: int | None
    tail: str
    timed_out: bool = False


class CommandWatch(NamedTuple):
    """Optional observers of one declared command.

    *output_path* receives the live merged output (a temporary file when
    ``None``); *on_start* is called with ``(pgid, argv0)`` once the command is
    running, before it is waited on.
    """

    output_path: Path | None = None
    on_start: Callable[[int, str], None] | None = None


NO_WATCH = CommandWatch()


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the command's whole process group; it may already be gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


@contextlib.contextmanager
def _output_sink(output_path: Path | None) -> Iterator[IO[bytes]]:
    """A readable-back file for the merged output."""
    if output_path is None:
        with tempfile.TemporaryFile() as sink:
            yield sink
        return
    with output_path.open("w+b") as sink:
        yield sink


def _read_tail(sink: IO[bytes]) -> str:
    """The last :data:`TAIL_CHARS` characters written to *sink*."""
    size = sink.seek(0, os.SEEK_END)
    sink.seek(max(0, size - _TAIL_BYTES))
    return sink.read().decode("utf-8", errors="replace")[-TAIL_CHARS:]


def _wait(
    proc: subprocess.Popen[bytes],
    argv0: str,
    timeout: float | None,
    watch: CommandWatch,
) -> bool:
    """Wait for the leader; True when *timeout* expired (the group is killed)."""
    try:
        if watch.on_start is not None:
            watch.on_start(proc.pid, argv0)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.wait()
        return True
    except BaseException:
        # Why: the command leads its own session, so a SIGINT of the caller
        # never reaches it; without this kill it (and its children) would
        # outlive the scratch tree removed by the caller's ``finally``.
        _kill_group(proc)
        raise
    # A clean exit can still leave background children in the group.
    _kill_group(proc)
    return False


def run_declared_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float | None,
    watch: CommandWatch = NO_WATCH,
) -> CommandOutcome:
    """Run *argv* (no shell) in *cwd*; *timeout* ``None`` waits without limit.

    The command leads its own session, so its whole process group is killed
    on every exit path: a timeout, an exception or interrupt while waiting
    (re-raised, including one raised by ``watch.on_start``), and a normal
    exit that left background children behind. Output goes to a file, so a
    helper still holding stdout never delays the return.
    Raises ``OSError`` when the command cannot be launched at all, or when
    ``watch.output_path`` cannot be opened.
    """
    with (
        _output_sink(watch.output_path) as sink,
        subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as proc,
    ):
        timed_out = _wait(proc, argv[0], timeout, watch)
        tail = _read_tail(sink)
    if timed_out:
        return CommandOutcome(None, tail, timed_out=True)
    return CommandOutcome(proc.returncode, tail)
