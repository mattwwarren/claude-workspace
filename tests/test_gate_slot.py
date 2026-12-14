"""Tests for .claude/scripts/gate_slot.py: the host-wide execution slot.

The script is stdlib-only and runs under a client host's bare ``python3``, so it
is loaded by path and driven in-process (``run`` and its helpers), which is what
lets the ``.claude/scripts`` coverage floor see it. The clock and the sleeps go
through the module's ``_monotonic`` and ``_sleep`` seams, so no test waits and
none depends on host uptime. The autouse ``_isolate_home`` fixture points
``slot_path()`` and ``off_path()`` at a per-test HOME, subprocesses included.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import fcntl
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.models.orchestrator_config.orchestrator import OrchestratorConfig
from tests._shared.guard_fences import load_guard_script_module, run_guard_script_cli
from tests._shared.lock_helpers import _FakeClock, _hold_flock
from tests._shared.step25_gates import GATE_SLOT_SCRIPT

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [
    pytest.mark.usefixtures("clean_gate_env"),
    pytest.mark.platform_sensitive,
]

_mod = load_guard_script_module(GATE_SLOT_SCRIPT, "gate_slot")

GATE = "pytest-not-integration"
BUSY_WAIT = 160
CONFIRM = 2  # the confirm sleep ages the fake clock before the report
MAX_AGE = 2700
_NOW = 100_000.0
_SINCE = "2026-12-07T10:00:00Z"
_BUSY_LINE = (
    "CW_GATE_SLOT_BUSY gate={gate} holder_pid={pid} holder_gate={hgate} "
    "holder_since={since} waited_s=160 -- did NOT run; re-issue the identical call"
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    fake = _FakeClock()
    fake.now = _NOW
    monkeypatch.setattr(_mod, "_sleep", fake.sleep)
    monkeypatch.setattr(_mod, "_monotonic", fake.monotonic)
    return fake


def _all_core(marker: Path, code: int = 0) -> str:
    """A stand-in all-core command: appends one line to *marker*, exits *code*."""
    return f"echo ran >>{shlex.quote(str(marker))}; : pytest -n auto; exit {code}"


def _runs(marker: Path) -> int:
    return len(marker.read_text().splitlines()) if marker.exists() else 0


def _record(
    pid: int = 4242,
    *,
    token: str | None = None,
    gate: str = "other-gate",
    since: str = _SINCE,
    since_monotonic: Any = _NOW - 10,
) -> str:
    return (
        json.dumps(
            {
                "pid": pid,
                "token": token,
                "gate": gate,
                "since": since,
                "since_monotonic": since_monotonic,
            }
        )
        + "\n"
    )


def _write_record(text: str) -> None:
    path = _mod.slot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _lines(err: str, prefix: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith(prefix)]


def _lock_is_free() -> bool:
    path = _mod.slot_path()
    with path.open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(probe, fcntl.LOCK_UN)
    return True


def _dead_pid_and_token(
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> tuple[int, str]:
    """A pid that has exited, with the start token it had while alive."""
    child = sleeper()
    token = _mod.gate_key.process_start_token(child.pid, _mod.gate_key.Probe())
    assert token is not None
    child.kill()
    child.wait(timeout=10)
    return child.pid, token


# --- uses_all_cores -------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest tests/ -n auto",
        "pytest -nauto",
        "pytest -n logical",
        "pytest --numprocesses=auto",
        "pytest --numprocesses auto",
        "uv run --extra mcp pytest tests/ \\\n  -n auto -m 'not integration' \\\n"
        "  --cov=cw && uv run coverage report --fail-under=88",
    ],
)
def test_uses_all_cores_true(command: str) -> None:
    assert _mod.uses_all_cores(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest tests/ -m integration",
        "pytest -n 4",
        "xargs -n auto echo",
        "pytest tests/ && other-tool -n auto",
        "uv run mypy --strict src/",
    ],
)
def test_uses_all_cores_false(command: str) -> None:
    assert _mod.uses_all_cores(command) is False


# --- Constants and drift pin ------------------------------------------------------


def test_busy_wait_constant_and_drift_pin() -> None:
    config = OrchestratorConfig()
    assert _mod.GATE_SLOT_BUSY_WAIT_SECONDS == BUSY_WAIT
    assert _mod.GATE_SLOT_HOLDER_MAX_AGE_SECONDS == MAX_AGE
    assert _mod.EXIT_BUSY == 75
    # Identical re-issues BUSY_WAIT apart never reach the guard's repeat rule.
    assert (
        BUSY_WAIT * (config.busy_wait_guard_repeat_threshold - 1)
        > config.busy_wait_guard_window_seconds
    )
    assert BUSY_WAIT < 180  # the subagent foreground limit


def test_paths_are_read_at_call_time(tmp_path: Path) -> None:
    assert _mod.slot_path() == Path.home() / ".cw" / "gate-slot.lock"
    assert _mod.off_path() == Path.home() / ".cw" / "gate-slot.off"


# --- A free slot ----------------------------------------------------------------


def test_free_slot_creates_cw_dir_with_mode_0700(
    tmp_path: Path, clock: _FakeClock
) -> None:
    assert not (Path.home() / ".cw").exists()
    assert _mod.run(_all_core(tmp_path / "m"), gate=GATE) == 0
    mode = stat.S_IMODE((Path.home() / ".cw").stat().st_mode)
    assert mode == 0o700


@pytest.mark.parametrize("code", [0, 1, 7, 74, 76])
def test_free_slot_passes_the_exit_code_through(
    tmp_path: Path, clock: _FakeClock, code: int
) -> None:
    marker = tmp_path / "m"
    assert _mod.run(_all_core(marker, code), gate=GATE) == code
    assert _runs(marker) == 1
    assert clock.sleeps == []


def test_signal_death_maps_to_128_plus_n(tmp_path: Path, clock: _FakeClock) -> None:
    command = "kill -TERM $$; : pytest -n auto"
    assert _mod.run(command, gate=GATE) == 128 + signal.SIGTERM


def test_not_all_core_command_never_touches_the_lock(
    tmp_path: Path, clock: _FakeClock
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record())
        command = f"echo ran >>{shlex.quote(str(marker))}; : pytest -n 4; exit 3"
        assert _mod.run(command, gate="serial") == 3
    assert _runs(marker) == 1
    assert clock.sleeps == []


def test_released_after_success_and_after_failure(
    tmp_path: Path, clock: _FakeClock
) -> None:
    for code in (0, 9):
        assert _mod.run(_all_core(tmp_path / "m", code), gate=GATE) == code
        assert _lock_is_free()
        assert _mod.slot_path().read_text() == ""


def test_grandchild_outliving_a_finished_command_does_not_keep_the_slot(
    tmp_path: Path, clock: _FakeClock
) -> None:
    pidfile = tmp_path / "grandchild.pid"
    command = (
        f"(sleep 30 & echo $! >{shlex.quote(str(pidfile))}); : pytest -n auto; exit 0"
    )
    try:
        assert _mod.run(command, gate=GATE) == 0
        assert _lock_is_free()
    finally:
        if pidfile.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pidfile.read_text()), signal.SIGKILL)


def test_killed_launcher_with_a_live_child_leaves_the_slot_held(
    tmp_path: Path,
) -> None:
    pidfile = tmp_path / "child.pid"
    command = f"echo $$ >{shlex.quote(str(pidfile))}; : pytest -n auto; exec sleep 30"
    launcher = subprocess.Popen(
        [sys.executable, str(GATE_SLOT_SCRIPT), "--command", command],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = 0
    try:
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text().strip():
                child_pid = int(pidfile.read_text())
                break
            time.sleep(0.05)
        assert child_pid
        launcher.kill()
        launcher.wait(timeout=10)
        assert not _lock_is_free()
    finally:
        if child_pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait(timeout=10)


# --- A held slot ----------------------------------------------------------------


def test_held_slot_busy_exit_never_runs_the_command(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=4242, gate="other-gate"))
        rc = _mod.run(_all_core(marker), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _runs(marker) == 0
    assert _lines(err, "CW_GATE_SLOT_BUSY") == [
        _BUSY_LINE.format(gate=GATE, pid=4242, hgate="other-gate", since=_SINCE)
    ]
    assert sum(clock.sleeps) == BUSY_WAIT


def test_release_mid_wait_still_returns_busy_without_running(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()) as release:
        _write_record(_record())
        clock._on_sleep = lambda _n: release()
        rc = _mod.run(_all_core(marker), gate=GATE)
    assert rc == 75
    assert _runs(marker) == 0
    assert "CW_GATE_SLOT_BUSY" in capfd.readouterr().err


def test_stale_holder_is_bypassed_with_one_line(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    since_monotonic = _NOW - MAX_AGE - 1
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(since_monotonic=since_monotonic))
        rc = _mod.run(_all_core(marker, 7), gate=GATE)
        assert not _lock_is_free()  # the holder's lock is left alone
    err = capfd.readouterr().err
    assert rc == 7
    assert _runs(marker) == 1
    assert _lines(err, "CW_GATE_SLOT_BUSY") == []
    (line,) = _lines(err, "CW_GATE_SLOT_BYPASSED")
    assert line == (
        f"CW_GATE_SLOT_BYPASSED gate={GATE} holder_pid=4242 holder_since={_SINCE} "
        f"holder_age_s={MAX_AGE + 1 + CONFIRM} -- running WITHOUT the slot"
    )


def test_age_exactly_at_the_limit_is_busy(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(since_monotonic=_NOW - MAX_AGE))
        rc = _mod.run(_all_core(marker), gate=GATE)
    assert rc == 75
    assert _runs(marker) == 0
    assert "CW_GATE_SLOT_BYPASSED" not in capfd.readouterr().err


def test_record_that_changes_between_the_two_looks_never_bypasses(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    # Stale on its own, so only the identity check keeps it from being bypassed.
    replacement = _record(pid=5555, since_monotonic=_NOW - MAX_AGE - 50)

    def _swap(_count: int) -> None:
        _write_record(replacement)

    clock._on_sleep = _swap
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(since_monotonic=_NOW - MAX_AGE - 100))
        rc = _mod.run(_all_core(marker), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _runs(marker) == 0
    assert "CW_GATE_SLOT_BYPASSED" not in err
    assert "holder_pid=5555" in err


# Where a case can express it, the record is older than the limit, so it would be
# bypassed as stale if the check that rejects it were gone.
_UNUSABLE: list[tuple[str, str]] = [
    ("empty", ""),
    ("no_trailing_newline", _record(since_monotonic=_NOW - 5000).rstrip("\n")),
    ("invalid_json", "{nope\n"),
    ("non_object", "[1, 2]\n"),
    ("missing_field", json.dumps({"pid": 1, "since_monotonic": _NOW - 5000}) + "\n"),
    ("bool_pid", _record(pid=True, since_monotonic=_NOW - 5000)),
    ("bool_start", _record(since_monotonic=True)),
    (
        "nan_start",
        '{"pid": 4242, "token": null, "gate": "g", "since": "s", '
        '"since_monotonic": NaN}\n',
    ),
    ("infinite_start", _record(since_monotonic=float("-inf"))),
    ("string_start", _record(since_monotonic="5")),
    ("future_start", _record(since_monotonic=_NOW + 500)),
    ("zero_pid", _record(pid=0, since_monotonic=_NOW - 5000)),
]


@pytest.mark.parametrize(("case", "text"), _UNUSABLE, ids=[c for c, _ in _UNUSABLE])
def test_unusable_record_is_plain_busy(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    case: str,
    text: str,
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(text)
        rc = _mod.run(_all_core(marker), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _runs(marker) == 0
    assert _lines(err, "CW_GATE_SLOT_BYPASSED") == []
    assert _lines(err, "CW_GATE_SLOT_ORPHANED") == []
    assert len(_lines(err, "CW_GATE_SLOT_BUSY")) == 1
    assert clock.sleeps == [BUSY_WAIT]


# A NaN or future start is never older than the limit, so only the orphan line can
# show that the record was used.
@pytest.mark.parametrize("started", [float("nan"), _NOW + 500], ids=["nan", "future"])
def test_unusable_start_with_a_dead_launcher_gives_no_orphan_line(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    sleeper: Callable[[], subprocess.Popen[bytes]],
    started: float,
) -> None:
    pid, token = _dead_pid_and_token(sleeper)
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=pid, token=token, since_monotonic=started))
        rc = _mod.run(_all_core(tmp_path / "m"), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _lines(err, "CW_GATE_SLOT_ORPHANED") == []
    assert clock.sleeps == [BUSY_WAIT]


# --- Orphan -----------------------------------------------------------------------


def test_orphan_prints_one_orphan_line_then_busy(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    pid, token = _dead_pid_and_token(sleeper)
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=pid, token=token))
        rc = _mod.run(_all_core(marker), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _runs(marker) == 0
    assert _lines(err, "CW_GATE_SLOT_ORPHANED") == [
        f"CW_GATE_SLOT_ORPHANED gate={GATE} holder_pid={pid} holder_since={_SINCE} "
        "-- launcher dead, lock still held; find holders with lsof "
        "~/.cw/gate-slot.lock"
    ]
    assert len(_lines(err, "CW_GATE_SLOT_BUSY")) == 1
    assert _lines(err, "CW_GATE_SLOT_BYPASSED") == []


def test_orphan_older_than_the_limit_is_bypassed(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    pid, token = _dead_pid_and_token(sleeper)
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=pid, token=token, since_monotonic=_NOW - MAX_AGE - 1))
        rc = _mod.run(_all_core(marker), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 0
    assert _runs(marker) == 1
    assert len(_lines(err, "CW_GATE_SLOT_BYPASSED")) == 1
    assert _lines(err, "CW_GATE_SLOT_ORPHANED") == []


def test_null_token_gives_no_orphan_line(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    pid, _ = _dead_pid_and_token(sleeper)
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=pid, token=None))
        rc = _mod.run(_all_core(tmp_path / "m"), gate=GATE)
    err = capfd.readouterr().err
    assert rc == 75
    assert _lines(err, "CW_GATE_SLOT_ORPHANED") == []


def test_live_launcher_is_plain_busy(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    child = sleeper()
    token = _mod.gate_key.process_start_token(child.pid, _mod.gate_key.Probe())
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(pid=child.pid, token=token))
        rc = _mod.run(_all_core(tmp_path / "m"), gate=GATE)
    assert rc == 75
    assert "CW_GATE_SLOT_ORPHANED" not in capfd.readouterr().err
    assert clock.sleeps == [BUSY_WAIT]


# --- Off switch -------------------------------------------------------------------


def test_off_file_runs_directly_while_the_lock_is_held(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    _mod.off_path().parent.mkdir(parents=True, exist_ok=True)
    _mod.off_path().write_text("")
    with _hold_flock(_mod.slot_path()):
        _write_record(_record())
        assert _mod.run(_all_core(marker, 4), gate=GATE) == 4
    assert _runs(marker) == 1
    assert clock.sleeps == []
    assert "CW_GATE_SLOT" not in capfd.readouterr().err


# --- Slot I/O faults ----------------------------------------------------------------


def _assert_unslotted_fault(
    marker: Path, rc: int, err: str, reason: str, *, tail: str = "running WITHOUT"
) -> None:
    assert rc == 7
    assert _runs(marker) == 1
    assert _lines(err, "CW_GATE_SLOT_BUSY") == []
    (line,) = _lines(err, "CW_GATE_SLOT_BYPASSED")
    assert f"reason={reason} " in line
    assert tail in line


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
@pytest.mark.parametrize("mode", [0o500, 0o000])
def test_unwritable_cw_dir_runs_unslotted(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    mode: int,
) -> None:
    cw_dir = Path.home() / ".cw"
    cw_dir.mkdir(mode=0o700)
    cw_dir.chmod(mode)
    marker = tmp_path / "m"
    try:
        rc = _mod.run(_all_core(marker, 7), gate=GATE)
    finally:
        cw_dir.chmod(0o700)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "EACCES")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_cw_dir_through_the_cli(tmp_path: Path) -> None:
    cw_dir = Path.home() / ".cw"
    cw_dir.mkdir(mode=0o700)
    cw_dir.chmod(0o500)
    marker = tmp_path / "m"
    try:
        result = run_guard_script_cli(
            GATE_SLOT_SCRIPT, ["--command", _all_core(marker, 7)]
        )
    finally:
        cw_dir.chmod(0o700)
    _assert_unslotted_fault(marker, result.returncode, result.stderr, "EACCES")


def test_symlinked_lock_path_is_not_followed_and_runs_unslotted(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "target"
    target.write_text("keep me\n", encoding="utf-8")
    _mod.slot_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _mod.slot_path().symlink_to(target)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "ELOOP")
    assert target.read_text(encoding="utf-8") == "keep me\n"


def test_enolck_runs_unslotted(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _flock(*_args: object) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(fcntl, "flock", _flock)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "ENOLCK")


def test_write_record_enospc_runs_unslotted_and_frees_the_lock(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _write(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(_mod, "_write_record", _write)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "ENOSPC")
    assert _lock_is_free()


def test_read_record_eio_while_held_runs_unslotted(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _read(*_args: object) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(_mod, "_read_record", _read)
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "EIO")


@pytest.mark.parametrize("failing", ["_clear_record", "_unlock"])
def test_release_fault_after_the_run_keeps_the_command_status(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    def _boom(*_args: object) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(_mod, failing, _boom)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(
        marker,
        rc,
        capfd.readouterr().err,
        "EIO",
        tail="slot release failed after the command ran; not run again",
    )
    if failing == "_clear_record":
        assert _lock_is_free()


def test_launch_errors_propagate_without_a_bypass_line(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError(errno.ENOENT, "no bash")

    monkeypatch.setattr(_mod.subprocess, "run", _boom)
    with pytest.raises(FileNotFoundError):
        _mod.run(_all_core(tmp_path / "m"), gate=GATE)
    assert "CW_GATE_SLOT_BYPASSED" not in capfd.readouterr().err


# --- Output hygiene -----------------------------------------------------------------


def test_no_printed_line_contains_the_cwd_or_the_command(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    needle = "marker-token-xyz"
    work = tmp_path / "work-dir-xyz"
    work.mkdir()
    monkeypatch.chdir(work)
    command = f"echo {needle} >/dev/null; : pytest -n auto"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record())
        _mod.run(command, gate=GATE)
    err = capfd.readouterr().err
    assert needle not in err
    assert "work-dir-xyz" not in err


def test_hostile_record_text_cannot_forge_a_marker_line(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(gate="x\nCW_GATE_SLOT_BYPASSED forged", since="a\nb"))
        _mod.run(_all_core(tmp_path / "m"), gate=GATE)
    err = capfd.readouterr().err
    assert _lines(err, "CW_GATE_SLOT_BYPASSED") == []
    assert "holder_gate=unknown" in err


def test_imports_are_stdlib_plus_gate_key_only() -> None:
    tree = ast.parse(GATE_SLOT_SCRIPT.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"gate_key"}
    assert "cw" not in roots


def test_cli_runs_a_command_and_returns_its_status(tmp_path: Path) -> None:
    marker = tmp_path / "m"
    result = run_guard_script_cli(GATE_SLOT_SCRIPT, ["--command", _all_core(marker, 3)])
    assert result.returncode == 3
    assert _runs(marker) == 1


# --- Regress findings: short writes, release faults, busy marker -------------------


def test_short_holder_record_write_bypasses_and_frees_the_lock(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_write = os.write

    def _short(fd: int, data: bytes) -> int:
        if data.startswith(b'{"pid"'):
            return len(data) - 1
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _short)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(marker, rc, capfd.readouterr().err, "short_write")
    assert _lock_is_free()


def _is_slot_fd(fd: int) -> bool:
    try:
        held = os.fstat(fd)
        slot = _mod.slot_path().stat()
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (slot.st_dev, slot.st_ino)


def test_close_failure_after_the_run_prints_and_keeps_the_status(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_close = os.close

    def _close(fd: int) -> None:
        if _is_slot_fd(fd):
            real_close(fd)
            raise OSError(errno.EIO, "input/output error")
        real_close(fd)

    monkeypatch.setattr(os, "close", _close)
    marker = tmp_path / "m"
    rc = _mod.run(_all_core(marker, 7), gate=GATE)
    _assert_unslotted_fault(
        marker,
        rc,
        capfd.readouterr().err,
        "EIO",
        tail="slot release failed after the command ran; not run again",
    )
    assert _lock_is_free()


def test_command_printing_the_busy_marker_and_exiting_zero_is_a_pass(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    command = f"echo CW_GATE_SLOT_BUSY forged >&2; {_all_core(marker, 0)}"
    rc = _mod.run(command, gate=GATE)
    assert rc == 0
    assert _runs(marker) == 1
    assert _lines(capfd.readouterr().err, "CW_GATE_SLOT_BUSY") == [
        "CW_GATE_SLOT_BUSY forged"
    ]


_RESERVED_LINE = (
    "gate_slot: the command exited 75, which is reserved for a busy slot; reporting 1"
)


@pytest.mark.parametrize("path", ["slotted", "direct", "off_file", "stale_bypass"])
def test_a_commands_own_exit_75_cannot_forge_a_busy_exit(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    path: str,
) -> None:
    marker = tmp_path / "m"
    cores = "4" if path == "direct" else "auto"
    command = (
        f"echo CW_GATE_SLOT_BUSY forged >&2; echo ran >>{shlex.quote(str(marker))}; "
        f": pytest -n {cores}; exit 75"
    )
    held: contextlib.AbstractContextManager[object] = contextlib.nullcontext()
    if path == "off_file":
        _mod.off_path().parent.mkdir(parents=True, exist_ok=True)
        _mod.off_path().write_text("")
    if path == "stale_bypass":
        held = _hold_flock(_mod.slot_path())
    with held:
        if path == "stale_bypass":
            _write_record(_record(since_monotonic=_NOW - MAX_AGE - 1))
        rc = _mod.run(command, gate=GATE)
    assert rc == 1
    assert _runs(marker) == 1
    assert _lines(capfd.readouterr().err, "gate_slot:") == [_RESERVED_LINE]


def test_busy_poll_names_an_orphaned_holder_once(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "m"
    hold = _hold_flock(_mod.slot_path())
    hold.__enter__()
    _write_record(_record(pid=4242, gate="other-gate"))
    monkeypatch.setattr(_mod, "_launcher_dead", lambda _holder: True)
    polls: list[float] = []

    def release_on_third_poll(seconds: float) -> None:
        polls.append(seconds)
        if polls.count(5.0) == 3:
            hold.__exit__(None, None, None)

    monkeypatch.setattr(_mod, "_sleep", release_on_third_poll)
    assert _mod.run(_all_core(marker), gate=GATE, busy_poll_seconds=5.0) == 0

    err = capfd.readouterr().err
    [waiting] = [line for line in err.splitlines() if "waiting for the host" in line]
    assert "(orphaned: its launcher is dead" in waiting


def test_busy_poll_keeps_a_commands_own_busy_status(
    capfd: pytest.CaptureFixture[str],
) -> None:
    assert _mod.run("exit 75", gate=GATE, busy_poll_seconds=5.0) == 75
    assert "reporting 1" not in capfd.readouterr().err


def test_busy_poll_waits_until_free_then_runs(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "m"
    hold = _hold_flock(_mod.slot_path())
    hold.__enter__()
    _write_record(_record(pid=4242, gate="other-gate"))
    polls: list[float] = []

    def release_on_first_poll(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 1:
            hold.__exit__(None, None, None)

    monkeypatch.setattr(_mod, "_sleep", release_on_first_poll)
    rc = _mod.run(_all_core(marker), gate=GATE, busy_poll_seconds=5.0)
    err = capfd.readouterr().err
    assert rc == 0
    assert polls == [5.0]
    assert _runs(marker) == 1
    assert _lines(err, "CW_GATE_SLOT_BUSY") == []
    assert _lines(err, "CW_GATE_SLOT_") == []
    [waiting] = [line for line in err.splitlines() if "waiting for the host" in line]
    assert "pid=4242 gate=other-gate since=" in waiting
    assert "orphaned" not in waiting


def test_busy_poll_runs_once_the_off_file_appears(
    tmp_path: Path,
    clock: _FakeClock,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "m"
    polls: list[float] = []

    def switch_off_on_first_poll(seconds: float) -> None:
        polls.append(seconds)
        assert len(polls) == 1, "the waiter never saw the off file"
        _mod.off_path().write_text("")

    monkeypatch.setattr(_mod, "_sleep", switch_off_on_first_poll)
    with _hold_flock(_mod.slot_path()):
        _write_record(_record())
        rc = _mod.run(_all_core(marker, 4), gate=GATE, busy_poll_seconds=5.0)
        assert not _lock_is_free()

    assert rc == 4
    assert _runs(marker) == 1
    assert polls == [5.0]
    assert _lines(capfd.readouterr().err, "CW_GATE_SLOT_") == []


def test_busy_poll_bypasses_a_holder_past_the_age_limit(
    tmp_path: Path, clock: _FakeClock, capfd: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "m"
    with _hold_flock(_mod.slot_path()):
        _write_record(_record(since_monotonic=_NOW - MAX_AGE - 1))
        rc = _mod.run(_all_core(marker, 7), gate=GATE, busy_poll_seconds=5.0)
        assert not _lock_is_free()

    err = capfd.readouterr().err
    assert rc == 7
    assert _runs(marker) == 1
    (line,) = _lines(err, "CW_GATE_SLOT_BYPASSED")
    assert f"holder_age_s={MAX_AGE + 1 + CONFIRM} " in line
    assert _lines(err, "CW_GATE_SLOT_BUSY") == []
