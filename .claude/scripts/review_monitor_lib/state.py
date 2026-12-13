"""Per-repo state persistence under the central review-monitor directory."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from utils.runtime_paths import review_monitor_dir

from review_monitor_lib.models import MonitorState

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)


# Central state directory — survives worktree cleanup
CENTRAL_STATE_DIR = review_monitor_dir()

# Legacy state file path (for migration — used in Task 2)
LEGACY_STATE_FILE = Path(".claude/review-monitor-state.json")

# Per-repo state lock: how long a writer waits for it, and how often it retries.
# Same values as ``gate_key.py``'s claim lock.
LOCK_TIMEOUT_S = 10.0
LOCK_POLL_S = 0.05


class StateCorruptError(OSError):
    """A state file exists and was read, but its content does not parse.

    Subclasses ``OSError`` so every existing "state read failure" handler (the
    CLI's mutation wrapper, discovery, status, the pending-inbox consumer)
    reports it as an ``Error: ... failed:`` line with exit 1 without edits. The
    file is never touched: a caller that would write refuses instead, so no
    command overwrites a corrupt file with fresh state (#3983).
    """


def state_path_for_repo(repo: str) -> Path:
    """Return central state path for a repo like 'owner/repo'."""
    safe_name = repo.replace("/", "--")
    return CENTRAL_STATE_DIR / f"{safe_name}.json"


def _merge_states(central: MonitorState, legacy: MonitorState) -> MonitorState:
    """Merge legacy state into central, keeping newer entries per PR."""
    for key, legacy_pr in legacy.monitored.items():
        if key not in central.monitored:
            central.monitored[key] = legacy_pr
        else:
            central_pr = central.monitored[key]
            if legacy_pr.last_checked_at > central_pr.last_checked_at:
                central.monitored[key] = legacy_pr
    for key, completed_data in legacy.completed.items():
        if key not in central.completed:
            central.completed[key] = completed_data
    return central


def _load_json_state(path: Path, *, strict: bool, label: str) -> MonitorState | None:
    """Read and parse one state file, honoring the ``strict`` OSError contract.

    Returns ``None`` when *path* does not exist. Content that does not parse
    (bad JSON, invalid UTF-8, a non-object, a wrong shape) raises
    ``StateCorruptError`` and the caller decides what to do; the file is never
    modified here. An unreadable file re-raises under ``strict`` and degrades
    to ``None`` with a warning otherwise. Shared by both state files
    ``load_state`` reads (central and legacy) so the strict guard covers each
    identically — see #2189 round 2, where a copy of this check lived only on
    the central-file read and the legacy read stayed silent.
    """
    if not path.exists():
        return None
    try:
        return MonitorState.from_dict(json.loads(path.read_text()))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        msg = (
            f"Corrupt {label} state file {path}: {e}; the file was left "
            "untouched — repair it or move it aside, then retry"
        )
        raise StateCorruptError(msg) from e
    except OSError as e:
        if strict:
            raise
        logger.warning("Corrupt %s state file %s, starting fresh: %s", label, path, e)
        return None


def _warn_corrupt(exc: StateCorruptError) -> None:
    """Tell the operator about a corrupt state file a reader is working around.

    The ``print`` is what guarantees a visible line: a bare ``logger.warning``
    only reaches stderr when the entry script's ``basicConfig`` ran and no
    other handler was installed first.
    """
    logger.warning("%s", exc)
    print(f"Warning: {exc}", file=sys.stderr)


def load_state(repo: str, *, strict: bool = False) -> MonitorState:
    """Load monitor state for a specific repo from the central directory.

    If no central file exists but a legacy ``.claude/review-monitor-state.json``
    is present in the current directory, the legacy data is migrated
    automatically: it is merged into central (newer ``last_checked_at`` wins
    per PR), saved to the central location, and the legacy file is deleted.

    ``strict`` is the contract for a caller that goes on to *write* the state:
    an ``OSError`` reading the central or legacy file, and a corrupt central
    file (``StateCorruptError``, itself an ``OSError``), propagate instead of
    reading as empty state — otherwise the write would replace whatever the
    file held. Writers get this through ``locked_state``. Without ``strict``
    (read-only callers) an unreadable file degrades to empty state with a
    warning, and a corrupt central file degrades to empty state with a
    ``Warning:`` line on stderr, returning before any legacy migration so it
    is never overwritten. A corrupt legacy file warns, stays in place and is
    not migrated, strict or not.

    Residual: the legacy migration below saves state from inside this call, so
    an unlocked caller that triggers it can write a stale merged state over a
    concurrent writer. It needs a legacy file to exist, which the migration
    deletes, so it is a one-time window; writers migrate under their lock.
    """
    state_file = state_path_for_repo(repo)
    try:
        central_state = _load_json_state(state_file, strict=strict, label="monitor")
    except StateCorruptError as exc:
        if strict:
            raise
        _warn_corrupt(exc)
        return MonitorState(monitored={}, completed={})

    try:
        legacy_state = _load_json_state(
            LEGACY_STATE_FILE, strict=strict, label="legacy"
        )
    except StateCorruptError as exc:
        _warn_corrupt(exc)
        legacy_state = None
    if legacy_state is not None:
        central_state = (
            legacy_state
            if central_state is None
            else _merge_states(central_state, legacy_state)
        )
        # Persist merged state and remove legacy file
        save_state(central_state, repo)
        try:
            LEGACY_STATE_FILE.unlink()
            logger.info(
                "Migrated legacy state from %s to central directory",
                LEGACY_STATE_FILE,
            )
        except OSError as e:
            logger.warning(
                "Could not delete legacy state file %s: %s", LEGACY_STATE_FILE, e
            )

    if central_state is None:
        return MonitorState(monitored={}, completed={})
    return central_state


def _flock_exclusive(fd: int, lock_path: Path) -> None:
    """Take an exclusive ``flock`` on *fd*, polling until ``LOCK_TIMEOUT_S``.

    Raises ``TimeoutError`` (an ``OSError``) naming *lock_path* on timeout, so
    the CLI's state-failure handlers report a wedged holder as ``Error:``.
    """
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                msg = (
                    f"timed out after {LOCK_TIMEOUT_S}s waiting for the review-monitor "
                    f"state lock {lock_path}"
                )
                raise TimeoutError(msg) from None
            time.sleep(LOCK_POLL_S)
        else:
            return


@contextlib.contextmanager
def locked_state(repo: str) -> Iterator[MonitorState]:
    """Yield *repo*'s state, loaded strictly, under an exclusive per-repo lock.

    Every read-modify-write of a state file runs inside this block, so two
    commands can never both save a state read before the other's save (the
    lost-update that erased a ``drop`` during a ``check``, #3983). Hold it only
    for the in-memory edit and the ``save_state``: never across a ``gh`` or
    ``git`` call, which has no timeout.

    The lock is ``<state>.json.lock`` next to the state file. It is never
    unlinked (unlinking races with waiters) and ``cmd_list_repos`` does not
    list it. A corrupt or unreadable state file raises before the block runs.
    """
    state_file = state_path_for_repo(repo)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_file.with_name(state_file.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _flock_exclusive(fd, lock_path)
        yield load_state(repo, strict=True)
    finally:
        os.close(fd)


def save_state(state: MonitorState, repo: str) -> None:
    """Save monitor state atomically to the central directory.

    Callers hold ``locked_state``. The temp name carries the pid so the one
    unlocked caller (the legacy migration inside ``load_state``) cannot tear
    another process's temp file.
    """
    state_file = state_path_for_repo(repo)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = state_file.with_name(f"{state_file.name}.{os.getpid()}.tmp")
    tmp_file.write_text(json.dumps(state.to_dict(), indent=2) + "\n")
    tmp_file.rename(state_file)


def cmd_list_repos() -> list[str]:
    """Return a list of repo names that have state files in the central directory."""
    if not CENTRAL_STATE_DIR.exists():
        return []
    repos = []
    for f in sorted(CENTRAL_STATE_DIR.glob("*.json")):
        repo_name = f.stem.replace("--", "/", 1)
        repos.append(repo_name)
    return repos
