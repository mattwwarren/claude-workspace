#!/usr/bin/env python3
"""Host-wide execution slot for all-core test runs.

Several workers can reach the same full-suite gate at once. Each run starts
every core (`pytest -n auto`), so concurrent runs oversubscribe the host and one
of them crosses the 600s foreground ceiling. This script lets one all-core run
use the host at a time: an `fcntl.flock` on `~/.cw/gate-slot.lock`, shared by
every client and repo of one user.

Two entry points share `run()`:

  prep_pr_state.py gate-run <name>   a detected gate marked `host_slot: true`
  gate_slot.py --command '<string>'  any other test run (gate name `test-command`)

Behavior of `run(command, gate=...)`:

  * Not an all-core pytest run, or `~/.cw/gate-slot.off` exists: run the command
    directly.
  * Slot free: take it, write the holder record, run the command, release.
  * Slot busy: wait GATE_SLOT_BUSY_WAIT_SECONDS, never start the command in that
    call, and exit 75 with a `CW_GATE_SLOT_BUSY` line. The caller re-issues the
    same call, so waiting is never charged against a run. 160s is above 150s, so
    identical re-issues never trip the busy-wait guard's repeat rule (3 calls in
    300s), and below the 180s a subagent's foreground call may last.
  * Launcher dead while the lock is still held (a child outlived it): the same
    busy exit, plus one `CW_GATE_SLOT_ORPHANED` diagnostic line. Nothing parks.
  * Holder older than GATE_SLOT_HOLDER_MAX_AGE_SECONDS: run unslotted, with one
    `CW_GATE_SLOT_BYPASSED` line. Nothing is killed.
  * A fault in the slot's own I/O (an unwritable `~/.cw`, no lock support): run
    the command unslotted, with one `CW_GATE_SLOT_BYPASSED ... reason=<errno
    name>` line. Only the wrapped command's exit status can fail a gate, so the
    command run is inside no `try`.

The holder-age bypass and ADR-0014. The ADR's first invariant bars a clock
comparison that, on exceedance, mutates session status, the dev queue, the
daemon roster or a worktree. The bypass compares a holder's age with a
threshold, but on exceedance it changes none of those and kills nothing: the
caller's own command runs, as it would with no slot, and the age decides only
whether it waits first. This reads the invariant's second sentence ("thresholds
may only debounce or delay signals and re-checks") as scoped to the thing the
first sentence governs. That is an interpretation, recorded here because the ADR
carries no clarification for this case.

Busy classification. Exit 75 is reserved for the slot. A caller classifies a call
as busy only on exit 75 together with the `CW_GATE_SLOT_BUSY` marker, and only the
busy path, which never starts the command, returns 75. A command's own exit 75 is
reported as 1, with one plain stderr line saying so, on every path that runs the
command (direct, bypassed and slotted). A command that prints the marker therefore
cannot be mistaken for busy, whatever it exits with. Every other status passes
through unchanged.

Stdlib only, no `cw` import, Python 3.9 floor: it runs under a client host's
bare `python3`. The one sibling import is `gate_key`, for launcher liveness.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

# resolve(): an installed per-file symlink must still find its sibling script.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate_key

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_BUSY = 75
GATE_SLOT_BUSY_WAIT_SECONDS = 160
GATE_SLOT_HOLDER_MAX_AGE_SECONDS = 2700
HOLDER_CONFIRM_SECONDS = 2

# Every OSError the slot's own I/O can raise. A named tuple, so the one handler
# shape is spelled once and a narrower set is a one-line change.
_SLOT_IO_ERRORS: tuple[type[OSError], ...] = (OSError,)

_BYPASSED_MARKER = "CW_GATE_SLOT_BYPASSED"
TEST_COMMAND_GATE = "test-command"
UNKNOWN = "unknown"
_SIGNAL_EXIT_BASE = 128
_READ_BYTES = 4096

_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_PYTEST_RE = re.compile(r"(?<![\w-])pytest(?![\w-])")
_ALL_CORE_RE = re.compile(
    r"(?:^|\s)(?:-n\s*(?:auto|logical)|--numprocesses(?:=|\s+)(?:auto|logical))"
    r"(?=\s|$)"
)
_GATE_NAME_RE = re.compile(r"[\w.:+-]{1,64}")
_SINCE_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

_VERDICT_HELD = "held"
_VERDICT_BUSY = "busy"
_VERDICT_STALE = "stale"
_VERDICT_FAULTED = "faulted"
_JUDGE_BUSY = "busy"
_JUDGE_ORPHAN = "orphan"
_JUDGE_STALE = "stale"


class _Holder(NamedTuple):
    """A usable holder record: who holds the slot, and since when."""

    pid: int
    token: str | None
    gate: str
    since: str
    since_monotonic: float


class _Slot(NamedTuple):
    """What `_acquire` decided: held (with an fd), busy, stale or faulted."""

    kind: str
    fd: int | None = None
    holder: _Holder | None = None
    orphan: bool = False
    reason: str = UNKNOWN


# --- Predicate and paths --------------------------------------------------------------


def uses_all_cores(command: str) -> bool:
    """Whether one segment of *command* runs pytest with an all-core flag.

    Backslash continuations are joined, then the string is split on `&&`, `||`,
    `;`, `|` and newlines, so `pytest x && other -n auto` is not all-core.
    """
    joined = command.replace("\\\n", " ")
    return any(
        _PYTEST_RE.search(segment) is not None
        and _ALL_CORE_RE.search(segment) is not None
        for segment in _SPLIT_RE.split(joined)
    )


def slot_path() -> Path:
    """The lock file, read at call time so a test's HOME applies."""
    return Path.home() / ".cw" / "gate-slot.lock"


def off_path() -> Path:
    """The operator's off switch: its existence sends every run direct."""
    return Path.home() / ".cw" / "gate-slot.off"


# --- Clock and sleep seams ------------------------------------------------------------


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _monotonic() -> float:
    """POSIX CLOCK_MONOTONIC: one reference per boot, across processes.

    Unaffected by wall-clock steps, so a clock change cannot force a bypass.
    """
    return time.clock_gettime(time.CLOCK_MONOTONIC)


# --- Holder record --------------------------------------------------------------------


class _ShortWriteError(OSError):
    """The holder record was written only partly: not a usable acquisition."""


def _errno_name(exc: OSError) -> str:
    """The errno's symbolic name, never `str(exc)`, which carries the path."""
    if isinstance(exc, _ShortWriteError):
        return "short_write"
    return errno.errorcode.get(exc.errno or 0, UNKNOWN)


def _parse_holder(raw: bytes) -> _Holder | None:
    """The record, or None when it is unusable (never a bypass, never an orphan)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.endswith("\n"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    started = data.get("since_monotonic")
    token = data.get("token")
    gate = data.get("gate")
    since = data.get("since")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        return None
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        return None
    if not math.isfinite(started) or started > _monotonic():
        return None
    if token is not None and not isinstance(token, str):
        return None
    if not isinstance(gate, str) or not isinstance(since, str):
        return None
    return _Holder(pid, token, gate, since, float(started))


def _read_record(fd: int) -> _Holder | None:
    """The holder record. An OSError from the read itself is a slot fault."""
    return _parse_holder(os.pread(fd, _READ_BYTES, 0))


def _write_record(fd: int, gate: str) -> None:
    pid = os.getpid()
    record = {
        "pid": pid,
        "token": gate_key.process_start_token(pid, gate_key.Probe()),
        "gate": gate,
        "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "since_monotonic": _monotonic(),
    }
    data = (json.dumps(record) + "\n").encode("utf-8")
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    # One write, checked: a short count leaves a record that cannot be trusted, so
    # the caller releases the lock and runs unslotted instead of taking it.
    if os.write(fd, data) != len(data):
        raise _ShortWriteError(errno.EIO, "short holder-record write")


def _clear_record(fd: int) -> None:
    os.ftruncate(fd, 0)


def _unlock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)


def _try_lock(fd: int) -> bool:
    """Take the lock without blocking. Contention is the only False.

    `BlockingIOError` subclasses `OSError`, so contention is consumed here,
    before the caller's slot-fault handler can see it. Any other errno
    (`ENOLCK`) propagates there.
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


# --- Acquire --------------------------------------------------------------------------


def _launcher_dead(holder: _Holder) -> bool:
    if holder.token is None:
        return False
    proc = gate_key.Proc(holder.pid, holder.token)
    return not gate_key.proc_alive(proc, gate_key.Probe())


def _judge(holder: _Holder | None) -> str:
    """`stale` (too old), `orphan` (launcher dead) or `busy`. Stale wins."""
    if holder is None:
        return _JUDGE_BUSY
    if _monotonic() - holder.since_monotonic > GATE_SLOT_HOLDER_MAX_AGE_SECONDS:
        return _JUDGE_STALE
    if _launcher_dead(holder):
        return _JUDGE_ORPHAN
    return _JUDGE_BUSY


def _take(fd: int, gate: str) -> _Slot:
    _write_record(fd, gate)
    return _Slot(_VERDICT_HELD, fd=fd)


def _contended(fd: int, gate: str) -> _Slot:
    """The lock is held elsewhere: busy, or a holder the slot gives way to.

    A record that reads too old or orphaned is confirmed first: sleep, try the
    lock again, and act only when both reads are identical. This covers the
    instant between a new holder's lock and its record, when an older dead
    record is still in the file.
    """
    first = _read_record(fd)
    verdict = _judge(first)
    if verdict == _JUDGE_BUSY:
        return _Slot(_VERDICT_BUSY, holder=first)
    _sleep(HOLDER_CONFIRM_SECONDS)
    if _try_lock(fd):
        return _take(fd, gate)
    second = _read_record(fd)
    if second != first:
        return _Slot(_VERDICT_BUSY, holder=second)
    verdict = _judge(second)
    if verdict == _JUDGE_STALE:
        return _Slot(_VERDICT_STALE, holder=second)
    return _Slot(_VERDICT_BUSY, holder=second, orphan=verdict == _JUDGE_ORPHAN)


def _acquire(gate: str) -> _Slot:
    """Take the slot or decide why not. Raises only slot-I/O OSErrors.

    Every way out that does not hand back the lock closes the descriptor first,
    a raise included, so a launcher that locked but could not write its record
    frees the lock instead of leaving a holder with no record, which waiters
    could never bypass.
    """
    path = slot_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # O_NOFOLLOW: the record write truncates, so a symlink planted here must be a
    # slot fault (ELOOP), never a way into its target.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        slot = _take(fd, gate) if _try_lock(fd) else _contended(fd, gate)
    except _SLOT_IO_ERRORS:
        with contextlib.suppress(*_SLOT_IO_ERRORS):
            os.close(fd)
        raise
    if slot.fd is None:
        with contextlib.suppress(*_SLOT_IO_ERRORS):
            os.close(fd)
    return slot


# --- Output ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _field(value: str, pattern: re.Pattern[str]) -> str:
    """*value* when it is a short plain token, else `unknown`, so a hostile
    record cannot smuggle a second marker line onto stderr."""
    return value if pattern.fullmatch(value) else UNKNOWN


def _holder_fields(holder: _Holder | None) -> tuple[str, str, str]:
    if holder is None:
        return UNKNOWN, UNKNOWN, UNKNOWN
    return (
        str(holder.pid),
        _field(holder.gate, _GATE_NAME_RE),
        _field(holder.since, _SINCE_RE),
    )


def _report_busy(gate: str, slot: _Slot) -> None:
    pid, holder_gate, since = _holder_fields(slot.holder)
    name = _field(gate, _GATE_NAME_RE)
    if slot.orphan:
        _say(
            f"CW_GATE_SLOT_ORPHANED gate={name} holder_pid={pid} "
            f"holder_since={since} -- launcher dead, lock still held; "
            "find holders with lsof ~/.cw/gate-slot.lock"
        )
    _say(
        f"CW_GATE_SLOT_BUSY gate={name} holder_pid={pid} holder_gate={holder_gate} "
        f"holder_since={since} waited_s={GATE_SLOT_BUSY_WAIT_SECONDS} "
        "-- did NOT run; re-issue the identical call"
    )


def _report_waiting(gate: str, slot: _Slot) -> None:
    """One plain line for a gate job's log: who holds the slot it waits for.

    No `CW_GATE_SLOT_` marker: the job is waiting, so there is nothing for a
    caller to re-issue.
    """
    pid, holder_gate, since = _holder_fields(slot.holder)
    orphan = " (orphaned: its launcher is dead, the lock is still held)"
    _say(
        f"gate_slot: gate={_field(gate, _GATE_NAME_RE)} is waiting for the host "
        f"gate slot, held by pid={pid} gate={holder_gate} since={since}"
        f"{orphan if slot.orphan else ''}"
    )


def _report_bypass(gate: str, slot: _Slot) -> None:
    name = _field(gate, _GATE_NAME_RE)
    if slot.kind == _VERDICT_FAULTED:
        _say(
            f"{_BYPASSED_MARKER} gate={name} reason={slot.reason} "
            "-- running WITHOUT the slot"
        )
        return
    pid, _, since = _holder_fields(slot.holder)
    age = 0 if slot.holder is None else int(_monotonic() - slot.holder.since_monotonic)
    _say(
        f"{_BYPASSED_MARKER} gate={name} holder_pid={pid} holder_since={since} "
        f"holder_age_s={age} -- running WITHOUT the slot"
    )


# --- Run ------------------------------------------------------------------------------


def _spawn(command: str, pass_fds: Sequence[int], *, reserve_busy: bool) -> int:
    """Run `bash -c command` once with inherited streams; the exit status.

    A signal death maps to 128+N. With *reserve_busy* the command's own
    EXIT_BUSY is reported as 1, because that status is then the slot's. An
    OSError from launching propagates: the slot's fault handling never covers
    the command.
    """
    result = subprocess.run(
        ["bash", "-c", command], pass_fds=tuple(pass_fds), check=False
    )
    if result.returncode < 0:
        return _SIGNAL_EXIT_BASE - result.returncode
    if reserve_busy and result.returncode == EXIT_BUSY:
        _say(
            f"gate_slot: the command exited {EXIT_BUSY}, which is reserved for a "
            "busy slot; reporting 1"
        )
        return 1
    return result.returncode


def _drop(fd: int) -> list[OSError]:
    """Unlock, then close. Both are always attempted; each failure is returned.

    Closing the descriptor drops its flock too, so a failed unlock still frees
    the lock once the close succeeds.
    """
    faults: list[OSError] = []
    try:
        _unlock(fd)
    except _SLOT_IO_ERRORS as exc:
        faults.append(exc)
    try:
        os.close(fd)
    except _SLOT_IO_ERRORS as exc:
        faults.append(exc)
    return faults


def _release(fd: int, gate: str) -> None:
    """Clear the record, then drop the lock. The drop runs in `finally`, so a
    failed record clear cannot strand a held lock. Every fault prints one
    post-run line for the first one; the command's exit status is never touched."""
    faults: list[OSError] = []
    try:
        _clear_record(fd)
    except _SLOT_IO_ERRORS as exc:
        faults.append(exc)
    finally:
        faults.extend(_drop(fd))
    if faults:
        _say(
            f"{_BYPASSED_MARKER} gate={_field(gate, _GATE_NAME_RE)} "
            f"reason={_errno_name(faults[0])} -- slot release failed after the "
            "command ran; not run again"
        )


def _acquire_or_fault(gate: str) -> _Slot:
    try:
        return _acquire(gate)
    except _SLOT_IO_ERRORS as exc:
        return _Slot(_VERDICT_FAULTED, reason=_errno_name(exc))


def _switched_off() -> bool:
    """Whether the operator's off switch exists.

    os.access, not Path.exists: on Python 3.13 the latter raises PermissionError
    under an unsearchable ~/.cw, while this returns False and the same fault
    then surfaces in _acquire, inside the guard.
    """
    return os.access(off_path(), os.F_OK)


def _wait_for_slot(gate: str, busy_poll_seconds: float) -> _Slot | None:
    """Re-try the slot every *busy_poll_seconds* until it is not busy.

    Used by a detached gate job, whose caller polls by job id: it never returns
    the busy exit, so the runner waits in place. None means the off switch
    appeared during the wait: run without the slot.
    """
    slot = _acquire_or_fault(gate)
    if slot.kind == _VERDICT_BUSY:
        _report_waiting(gate, slot)
    while slot.kind == _VERDICT_BUSY:
        _sleep(busy_poll_seconds)
        if _switched_off():
            return None
        slot = _acquire_or_fault(gate)
    return slot


def run(command: str, *, gate: str, busy_poll_seconds: float | None = None) -> int:
    """Run *command* under the slot when it is all-core; its exit status.

    75 with a `CW_GATE_SLOT_BUSY` line means the command did NOT run. With
    *busy_poll_seconds* set, a busy slot is polled until free instead, and 75 is
    never returned for busy.
    """
    # A gate job reports its verdict on a marker line, so it keeps a command's
    # own EXIT_BUSY; only the exit-status-only path reserves it.
    reserve = busy_poll_seconds is None
    if not uses_all_cores(command) or _switched_off():
        return _spawn(command, (), reserve_busy=reserve)
    if busy_poll_seconds is None:
        slot = _acquire_or_fault(gate)
        if slot.kind == _VERDICT_BUSY:
            _sleep(GATE_SLOT_BUSY_WAIT_SECONDS)
            _report_busy(gate, slot)
            return EXIT_BUSY
    else:
        waited = _wait_for_slot(gate, busy_poll_seconds)
        if waited is None:
            return _spawn(command, (), reserve_busy=reserve)
        slot = waited
    fd = slot.fd
    if fd is None:
        _report_bypass(gate, slot)
        return _spawn(command, (), reserve_busy=reserve)
    code = _spawn(command, (fd,), reserve_busy=reserve)
    _release(fd, gate)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: `gate_slot.py --command '<shell string>'`."""
    parser = argparse.ArgumentParser(
        description="Run an all-core test command under the host-wide gate slot."
    )
    parser.add_argument(
        "--command", required=True, help="Shell string run as `bash -c <string>`"
    )
    args = parser.parse_args(argv)
    return run(args.command, gate=TEST_COMMAND_GATE)


if __name__ == "__main__":
    sys.exit(main())
