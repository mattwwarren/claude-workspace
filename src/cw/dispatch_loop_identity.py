"""Code identity of the running dispatch loop versus the checkout (#2729).

``cw dev-queue serve`` keeps its modules in memory for days. When the checkout
it was imported from moves on, the old loop keeps rewriting the dev queue with
the old models, and pydantic drops every row field the old code does not know
(#2702). This module records the loop's code identity at start and holds the
one comparison ``cw doctor`` (check ``dispatch-loop-code``) and
``cw dev-queue resolve``/``approve`` (a stderr line) both render.

The identity is the package version plus the commit of the source checkout,
written with the loop's pid and start time into the singleton lock file
(``cw.config.dispatch_loop_lock``), the one file only the holder writes. It is
recorded once per process and never refreshed: nothing in the loop polls the
checkout, and an unsupervised loop never exits over a moved checkout
(``_check_version_drift`` is the only self-exit, and it compares dist-info
versions only). A loop run by ``cw dev-queue serve --supervised`` (#3726)
records its supervisor's pid as well; that supervisor polls this assessment
and restarts the loop at an idle point when it goes STALE.

Known limits:

- HEAD only: uncommitted edits to the checkout are invisible.
- The identity is read at the first ``run_dispatch_loop`` entry, not at
  import, so a pull in the seconds between process start and that call is
  missed.
- The dist-info ``version`` of an editable install lags the checkout, so the
  commit decides whenever both sides have one; the versions are compared only
  when neither side has a commit (a wheel or registry install). A commit on
  exactly one side is unknown, never a version match.
- The loop's side of the version is ``cw.__version__`` (what this process
  imported); the checkout's side is the dist-info now.
- A ``serve --force`` loop records nothing, so it is invisible here.
- "The checkout" is the tree ``cw.__file__`` was imported from. Running
  ``uv run cw ...`` from a feature worktree compares that worktree's HEAD
  against the loop's recorded tree and can report a spurious STALE.

Leaf module: depends on ``cw.config``, ``cw._git``, ``cw.process_start_time`` and
``cw.dispatch_reexec``; none of them imports it. No logging and no events: a
git failure degrades to an unknown commit, which the doctor check and the CLI
line already surface.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
import os
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

import cw
from cw._git import capture_head_sha
from cw._predicates import is_positive_real_int
from cw.config import PID_KEY, dispatch_loop_lock_file
from cw.dispatch_reexec import supervised_by_parent
from cw.process_start_time import read_process_start_time_ns

_CW_PACKAGE_NAME = "claude-workspace"
# Bounds the one ``git rev-parse HEAD``; a hung git must not stall the caller.
_GIT_TIMEOUT_S = 5.0
_COMMIT_LABEL_LEN = 12
# psutil derives a start time from boot time, which can wobble by about a
# second on some kernels; a recycled pid is off by far more than this.
START_TIME_TOLERANCE_NS = 2_000_000_000
_RESTART = "restart `cw dev-queue serve`"
_SUPERVISED_RESTART = (
    "its supervisor restarts it at the next idle tick once the new code passes"
    " its import check; if it has not, check the supervisor's stderr"
)
# Keys of the loop's lock-file record the identity adds, written by
# :func:`loop_record_fields`; ``cw.config.PID_KEY`` (imported above) is written
# and read by ``cw.config.dispatch_loop_lock`` itself.
PROC_START_KEY = "proc_start_ns"
VERSION_KEY = "version"
COMMIT_KEY = "commit"
# Written only by a supervised loop (#3726); absent from every other record.
SUPERVISOR_PID_KEY = "supervisor_pid"


class LoopStatus(StrEnum):
    """How the running dispatch loop's code relates to the checkout."""

    NO_LOOP = "no_loop"
    MATCH = "match"
    IDENTITY_UNKNOWN = "identity_unknown"
    STALE = "stale"


@dataclass(frozen=True)
class CodeIdentity:
    """A package version and a checkout commit; either may be unknown."""

    version: str | None
    commit: str | None

    def label(self) -> str:
        """``1.85.1 @ 3f2a9c1d4e5b``, either half alone, or ``unknown``."""
        parts = [
            part
            for part in (self.version, (self.commit or "")[:_COMMIT_LABEL_LEN])
            if part
        ]
        return " @ ".join(parts) if parts else "unknown"


def label_of(identity: CodeIdentity | None) -> str:
    """The identity's label, or ``unknown`` when there is none."""
    return identity.label() if identity is not None else "unknown"


@dataclass(frozen=True)
class LoopAssessment:
    """The outcome of :func:`assess_dispatch_loop` and its one wording."""

    status: LoopStatus
    pid: int | None
    recorded: CodeIdentity | None
    current: CodeIdentity | None
    # True only for a STALE loop whose recorded supervisor is alive (#3726).
    supervised: bool = False

    @property
    def message(self) -> str:
        """The single source of wording for doctor and the CLI."""
        loop = f"dispatch loop (pid {self.pid})"
        if self.status is LoopStatus.NO_LOOP:
            return "no dispatch loop lock holder recorded"
        if self.status is LoopStatus.MATCH:
            return f"{loop} matches the checkout ({label_of(self.current)})"
        if self.status is LoopStatus.STALE:
            action = _SUPERVISED_RESTART if self.supervised else _RESTART
            return (
                f"{loop} started on {label_of(self.recorded)} but the checkout"
                f" is at {label_of(self.current)}; {action}"
            )
        if self.recorded is None:
            return (
                f"{loop} did not record its code identity (it started before"
                f" this check existed); identity unknown, {_RESTART} to enable"
                " this check"
            )
        return (
            f"{loop} code identity cannot be compared with the checkout"
            f" (loop: {label_of(self.recorded)}; checkout: {label_of(self.current)});"
            " identity unknown"
        )


def _installed_version() -> str | None:
    # Any failure reading package metadata (not installed, corrupt dist-info)
    # is an unknown version: callers render "unknown", they never abort.
    version: str | None = None
    with contextlib.suppress(Exception):
        version = importlib.metadata.version(_CW_PACKAGE_NAME)
    return version


def _source_root_of(pkg: Path) -> Path | None:
    """The checkout root holding *pkg* as ``<root>/src/cw``, else ``None``.

    A wheel or registry install, or one nested inside an unrelated repo, is
    not a checkout, so no foreign HEAD is ever read. ``.git`` may be a file
    (a linked worktree).
    """
    root = pkg.parent.parent
    if pkg.parent.name != "src" or not (root / "pyproject.toml").is_file():
        return None
    return root if (root / ".git").exists() else None


def _source_root() -> Path | None:
    return _source_root_of(Path(cw.__file__).resolve().parent)


def _checkout_commit() -> str | None:
    root = _source_root()
    if root is None:
        return None
    return capture_head_sha(root, strict=False, timeout=_GIT_TIMEOUT_S) or None


def checkout_code_identity() -> CodeIdentity:
    """The checkout's identity now. Never raises; unknowns are ``None``."""
    return CodeIdentity(version=_installed_version(), commit=_checkout_commit())


@lru_cache(maxsize=1)
def process_code_identity() -> CodeIdentity:
    """The identity of the code this process loaded, read once.

    The version is ``cw.__version__``, resolved when ``cw`` was imported, so an
    editable reinstall after start does not change what this process records.
    Memoized so a ``serve`` in-process restart after a crash records the
    modules still in memory, not a checkout that moved since.
    """
    return CodeIdentity(version=cw.__version__, commit=_checkout_commit())


def loop_record_fields() -> dict[str, object]:
    """The identity keys the dispatch loop adds to its lock-file record."""
    identity = process_code_identity()
    fields: dict[str, object] = {
        PROC_START_KEY: read_process_start_time_ns(os.getpid()),
        VERSION_KEY: identity.version,
        COMMIT_KEY: identity.commit,
    }
    if supervised_by_parent():
        fields[SUPERVISOR_PID_KEY] = os.getppid()
    return fields


@dataclass(frozen=True)
class _LoopRecord:
    pid: int
    proc_start_ns: int | None
    # None for a record without the version key (a pre-#2729 loop).
    identity: CodeIdentity | None
    # None for an unsupervised loop or a record older than #3726.
    supervisor_pid: int | None = None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _read_record() -> _LoopRecord | None:
    """The holder's record, read without taking the lock.

    A flock probe would make a loop starting at that instant fail with a
    spurious "already running". A torn or empty read is no record, so the
    worst case is a quiet miss, never a false alarm.
    """
    try:
        data: object = json.loads(dispatch_loop_lock_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get(PID_KEY)
    if not is_positive_real_int(pid):
        return None
    identity = (
        CodeIdentity(
            version=_str_or_none(data.get(VERSION_KEY)),
            commit=_str_or_none(data.get(COMMIT_KEY)),
        )
        if VERSION_KEY in data
        else None
    )
    proc_start = data.get(PROC_START_KEY)
    supervisor = data.get(SUPERVISOR_PID_KEY)
    return _LoopRecord(
        pid,
        proc_start if is_positive_real_int(proc_start) else None,
        identity,
        supervisor if is_positive_real_int(supervisor) else None,
    )


def _holder_alive(record: _LoopRecord) -> bool:
    """The recorded pid is live and, when recorded, started when it said.

    A record without a start time is judged on the pid alone here;
    :func:`assess_dispatch_loop` never trusts that for a record that carries an
    identity.
    """
    started_ns = read_process_start_time_ns(record.pid)
    if started_ns is None:
        return False
    if record.proc_start_ns is None:
        return True
    return abs(started_ns - record.proc_start_ns) <= START_TIME_TOLERANCE_NS


def _judge(recorded: CodeIdentity, current: CodeIdentity) -> LoopStatus:
    """Commit decides when both sides have one.

    Versions are compared only when neither side has a commit. A commit on
    exactly one side means git failed on the other, and the dist-info version
    of an editable install lags the checkout, so that is unknown, not a match.
    """
    if recorded.commit is not None and current.commit is not None:
        same = recorded.commit == current.commit
    elif (
        recorded.commit is None
        and current.commit is None
        and recorded.version is not None
        and current.version is not None
    ):
        same = recorded.version == current.version
    else:
        return LoopStatus.IDENTITY_UNKNOWN
    return LoopStatus.MATCH if same else LoopStatus.STALE


def _supervisor_alive(record: _LoopRecord) -> bool:
    """The record names a supervisor pid that is a live process."""
    return (
        record.supervisor_pid is not None
        and read_process_start_time_ns(record.supervisor_pid) is not None
    )


def assess_dispatch_loop() -> LoopAssessment:
    """Compare the live dispatch loop's recorded identity with the checkout."""
    record = _read_record()
    if record is None or not _holder_alive(record):
        return LoopAssessment(LoopStatus.NO_LOOP, None, None, None)
    if record.identity is None:
        return LoopAssessment(LoopStatus.IDENTITY_UNKNOWN, record.pid, None, None)
    current = checkout_code_identity()
    if record.proc_start_ns is None:
        # The pid cannot be verified (psutil failed at loop start), so a
        # recycled pid would read as this loop: never STALE.
        return LoopAssessment(
            LoopStatus.IDENTITY_UNKNOWN, record.pid, record.identity, current
        )
    status = _judge(record.identity, current)
    return LoopAssessment(
        status,
        record.pid,
        record.identity,
        current,
        supervised=status is LoopStatus.STALE and _supervisor_alive(record),
    )
