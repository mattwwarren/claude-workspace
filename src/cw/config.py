"""Configuration loading and state persistence."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import sys
import time
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click
import yaml
from pydantic import TypeAdapter, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from cw import _config_migrate, _lock_hold, _state_backup
from cw._flock import (
    acquire_flock,
    acquire_sessions_flock,
    clear_lock_holder,
    fail_open_holder_bookkeeping,
    open_holder_lock_fd,
    record_lock_holder,
)
from cw._git import run_git
from cw._lock_guard import LockRank, lock_guard
from cw.atomic import atomic_write_text
from cw.exceptions import (
    CLIENTS_LOCK_NAME,
    CONCURRENCY_OVERRIDE_LOCK_NAME,
    SESSIONS_LOCK_NAME,
    ConfigValidationError,
    CwError,
    DispatchLoopLockedError,
    UnknownClientError,
)
from cw.models import (
    ClientConfig,
    ConcurrencyOverrides,
    CwState,
    LaneConfig,
    OrchestratorConfig,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

# Client names appear unquoted in shell commands (env var prefixes),
# filesystem paths (queue dirs, history dirs), and multiplexer workspace
# names. Restrict to safe characters to prevent injection.
_SAFE_CLIENT_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")

# Branch names: alphanumeric, slashes, dots, dashes, underscores.
# Prevents YAML injection via crafted branch strings.
_SAFE_BRANCH_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9/_.-]*$")

_EMPTY_CLIENTS_DOC = "clients:\n"
_STORE_SCHEMA_VERSION_ADAPTER: TypeAdapter[int] = TypeAdapter(int)


def _lock_holder_command() -> str:
    """The holder's self-reported command for the sessions-lock record (#2694).

    The Click command path (``cw spawn close``) when a Click context is
    active, else the basename of ``argv[0]``. Never the full argv: free-text
    options (``cw session send --message ...``) must not be persisted into
    the lock file or echoed in another process's timeout message.
    """
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        return ctx.command_path
    return Path(sys.argv[0] if sys.argv else "cw").name


@contextlib.contextmanager
def _guarded_state_lock(
    lock_name: str,
    lock_path: Path,
    rank: LockRank,
    acquire: Callable[[Any], None],
    *,
    record_holder: bool = False,
) -> Iterator[None]:
    """Guard and hold a state-lock fd using the lock-specific *acquire*.

    Also times the wait and the hold for :mod:`cw._lock_hold` (#2637): the
    hold runs from *acquire* returning to just before ``LOCK_UN``. The note
    taken after unlock is in-memory; the sidecar write runs in the outer
    ``finally``, after ``lock_guard`` has popped, and only once this thread
    holds no guarded lock.

    *record_holder* (#2694, the sessions lock only) opens the file with
    :func:`cw._flock.open_holder_lock_fd` (``"a+"``, so a losing contender
    never erases the record; read-only if the file cannot be written) and
    writes/clears the holder record. Holder bookkeeping fails open: every
    exception it raises (the command lookup included) is logged and ignored
    by :func:`cw._flock.fail_open_holder_bookkeeping`, so it never stops the
    body running or the lock being released.
    """
    try:
        with lock_guard(lock_name, lock_path, rank):
            fd = (
                open_holder_lock_fd(lock_path) if record_holder else lock_path.open("w")
            )
            requested = time.monotonic()
            try:
                acquire(fd)
            except BaseException:
                fd.close()
                raise
            acquired = time.monotonic()
            try:
                if record_holder:
                    fail_open_holder_bookkeeping(
                        "record",
                        lambda: record_lock_holder(fd, cmd=_lock_holder_command()),
                    )
                yield
            finally:
                released = time.monotonic()
                try:
                    if record_holder:
                        fail_open_holder_bookkeeping(
                            "clear", lambda: clear_lock_holder(fd)
                        )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    fd.close()
                    _lock_hold.note_hold(
                        lock_name,
                        held_s=released - acquired,
                        waited_s=acquired - requested,
                    )
    finally:
        _lock_hold.flush_pending(state_dir, state_file)


_xdg_config = os.environ.get("XDG_CONFIG_HOME", "")
_xdg_data = os.environ.get("XDG_DATA_HOME", "")
CONFIG_DIR = Path(_xdg_config) / "cw" if _xdg_config else Path.home() / ".config" / "cw"
STATE_DIR = (
    Path(_xdg_data) / "cw" if _xdg_data else Path.home() / ".local" / "share" / "cw"
)
EVENTS_DIR = STATE_DIR / "events"
HISTORY_DIR = STATE_DIR / "history"
PR_WATCHER_DIR = STATE_DIR / "pr_watcher"
REVIEW_MONITOR_DIR = Path.home() / ".claude" / "review-monitor"
CLIENTS_FILE = CONFIG_DIR / "clients.yaml"
STATE_FILE = STATE_DIR / "sessions.json"

# Snapshot of the *real* (pre-monkeypatch) state/config roots, captured once
# at import time. refuse_real_state_write() compares write targets against
# these frozen values, so it still detects an escape even after the names
# above have been monkeypatched to a tmp_path by the autouse
# tmp_config_dir fixture (the ordinary, expected case) — see GitHub #1017.
_REAL_STATE_DIR = STATE_DIR
_REAL_CONFIG_DIR = CONFIG_DIR

ORCHESTRATOR_CONFIG_DIR = Path.home() / ".claude-workspace"
ORCHESTRATOR_CONFIG_FILE = ORCHESTRATOR_CONFIG_DIR / "orchestrator.yaml"
DEV_QUEUE_FILE = STATE_DIR / "dev_queue.json"
DEV_QUEUE_LOCK = STATE_DIR / ".dev_queue.lock"
DEV_PLAN_FILE = STATE_DIR / "dev_plan.json"
DEV_PLAN_LOCK = STATE_DIR / ".dev_plan.lock"
DEV_PLAN_OUTPUT_DIR = STATE_DIR / "plan_output"
SESSIONS_LOCK = STATE_DIR / ".sessions.lock"
CLIENTS_LOCK = CONFIG_DIR / ".clients.yaml.lock"
CONCURRENCY_OVERRIDE_FILE = STATE_DIR / "concurrency_overrides.json"
CONCURRENCY_OVERRIDE_LOCK = STATE_DIR / ".concurrency_overrides.lock"
# Session-scoped "what am I working on" pointer (#1644), read by
# ``cw statusline render`` and written by ``cw focus set/clear``. Keyed by
# Claude Code session id; entries never expire and are never pruned.
FOCUS_FILE = STATE_DIR / "focus.json"
FOCUS_LOCK = STATE_DIR / ".focus.lock"
# Run record and B2 gate for ``cw codex migrate-legacy`` (RFC 0014 B1, #2389).
CODEX_LEGACY_RECOVERY_FILE = STATE_DIR / "codex_legacy_recovery.json"
CODEX_LEGACY_RECOVERY_LOCK = STATE_DIR / ".codex_legacy_recovery.lock"
# Process-lifetime singleton lock for the dispatch loop (#1362). A single
# GLOBAL file (no --client keying): only one run_dispatch_loop may run at a
# time against a given STATE_DIR.
DISPATCH_LOOP_LOCK = STATE_DIR / ".dispatch_loop.lock"

_DEFAULT_ORCHESTRATOR_YAML = """\
tick_interval_seconds: 30
default_ceiling: 2
per_client_ceiling: {}
# max_parallel_clients: null  # uncomment to cap how many clients dispatch per tick
linear_prefix_map: {}
reap_policy: signal_only  # default: signal only; set to auto to restore self-healing
busy_wait_guard_enabled: true  # default: true; false disables cw guard-busy-wait
busy_wait_guard_repeat_threshold: 3  # default: 3; identical Bash calls before a block
busy_wait_guard_window_seconds: 300  # default: 300; rolling window for the count above
subagent_spawn_guard_enabled: true  # default: true; false allows forked/untyped spawns
background_tool_guard_enabled: true  # default: true; false allows Monitor and bg Bash
# disallowed_mcp_tools: []  # patterns denied to every DAEMON worker, e.g.
#   ["mcp__plugin_linear_linear__*"] to block Linear MCP in headless workers.
#   MIGRATION: github-issues clients that relied on the old automatic Linear
#   block (#726) must set this explicitly now — the tracker heuristic is gone.
"""


# Path accessors — read module-level globals at call time so monkeypatching
# `cw.config.STATE_DIR` (etc.) reaches every consumer without needing to
# patch each module's own binding. Never `from cw.config import STATE_DIR`
# in a consumer; always call the accessor.


def config_dir() -> Path:
    return CONFIG_DIR


def state_dir() -> Path:
    return STATE_DIR


def events_dir() -> Path:
    return EVENTS_DIR


def history_dir() -> Path:
    return HISTORY_DIR


def pr_watcher_dir() -> Path:
    return PR_WATCHER_DIR


def diagnostics_dir(session_id: str) -> Path:
    """Return the per-session executor-diagnostics bundle dir (#1239).

    Executor-neutral: ``state_dir()/sessions/<session_id>/diagnostics``. Reads
    ``state_dir()`` at call time so monkeypatching ``cw.config.STATE_DIR``
    (the autouse ``tmp_config_dir`` fixture) reaches it, same as every other
    accessor here. Composition only — the directory is created lazily by the
    writer (``executor_diagnostics.persist_diagnostics_bundle``), not here.
    """
    return state_dir() / "sessions" / session_id / "diagnostics"


def review_monitor_dir() -> Path:
    return REVIEW_MONITOR_DIR


def clients_file() -> Path:
    return CLIENTS_FILE


def state_file() -> Path:
    return STATE_FILE


def orchestrator_config_file() -> Path:
    return ORCHESTRATOR_CONFIG_FILE


def dev_queue_file() -> Path:
    return DEV_QUEUE_FILE


def dev_queue_lock() -> Path:
    return DEV_QUEUE_LOCK


def dev_plan_file() -> Path:
    return DEV_PLAN_FILE


def dev_plan_lock() -> Path:
    return DEV_PLAN_LOCK


def dev_plan_output_dir() -> Path:
    return DEV_PLAN_OUTPUT_DIR


def sessions_lock_file() -> Path:
    return SESSIONS_LOCK


def clients_lock_file() -> Path:
    return CLIENTS_LOCK


def concurrency_override_file() -> Path:
    return CONCURRENCY_OVERRIDE_FILE


def concurrency_override_lock_file() -> Path:
    return CONCURRENCY_OVERRIDE_LOCK


def dispatch_loop_lock_file() -> Path:
    return DISPATCH_LOOP_LOCK


def focus_file() -> Path:
    return FOCUS_FILE


def focus_lock_file() -> Path:
    return FOCUS_LOCK


def codex_legacy_recovery_file() -> Path:
    return CODEX_LEGACY_RECOVERY_FILE


def codex_legacy_recovery_lock_file() -> Path:
    return CODEX_LEGACY_RECOVERY_LOCK


def _under_pytest() -> bool:
    """Return True when running inside a pytest process. Monkeypatchable seam."""
    return "pytest" in sys.modules


def refuse_real_state_write(path: Path) -> None:
    """Raise CwError if *path* resolves under the real cw state/config dir
    while pytest is running.

    Belt-and-suspenders guard against GitHub #1017 (a live dev_queue.json
    clobbered by GEN-A/GEN-B test-fixture data): ``save_state``,
    ``merge_and_save_usage_limited_until``, ``_save_concurrency_overrides``,
    ``save_dev_queue``, and ``init_client`` call this immediately before
    their atomic write, so a write that somehow escapes the autouse
    ``tmp_config_dir`` fixture (a stale module-level path binding, or a
    code path exercised before the fixture applies) fails loudly instead
    of silently corrupting ``~/.local/share/cw`` or ``~/.config/cw``. A
    no-op outside pytest — production ``cw`` runs are never affected.

    Detection is in-process only (``sys.modules`` membership): a real
    subprocess (e.g. a test that shells out to the installed ``cw``
    binary) spawns a fresh interpreter that never imports pytest, so this
    guard does not see or block writes from that process. See GitHub
    #1017's root-cause notes, which point at a subprocess/integration
    write path as a plausible cause of the original incident.
    """
    if not _under_pytest():
        return
    resolved = path.resolve()
    for real_root in (_REAL_STATE_DIR, _REAL_CONFIG_DIR):
        real_resolved = real_root.resolve()
        if resolved == real_resolved or real_resolved in resolved.parents:
            msg = (
                f"refusing real-state write: {path} resolves under "
                f"{real_root} while running under pytest (GitHub #1017 "
                "guard). Check for a stale module-level path binding or a "
                "write that runs before tmp_config_dir applies."
            )
            raise CwError(msg)


@contextlib.contextmanager
def concurrency_override_lock(*, bounded: bool = False) -> Iterator[None]:
    """Acquire an exclusive file lock over the concurrency_overrides.json write window.

    Hold it across every load→mutate→write of the overrides. Rank STATE;
    lock discipline (re-entry, order): ADR-0019. Unbounded by default;
    ``bounded=True`` (operator ``cw config concurrency`` / ``cw lane
    pause|resume`` only, #2501) raises
    :class:`~cw.exceptions.LockTimeoutError` after the ``cw._flock`` wait.
    """
    lock_path = concurrency_override_lock_file()
    state_dir().mkdir(parents=True, exist_ok=True)
    with _guarded_state_lock(
        CONCURRENCY_OVERRIDE_LOCK_NAME,
        lock_path,
        LockRank.STATE,
        lambda fd: acquire_flock(
            fd,
            lock_path,
            lock_name=CONCURRENCY_OVERRIDE_LOCK_NAME,
            bounded=bounded,
        ),
    ):
        yield


@contextlib.contextmanager
def sessions_lock(
    *, bounded: bool = False, timeout_s: float | None = None
) -> Iterator[None]:
    """Acquire an exclusive file lock over the sessions.json write window.

    Hold this across every load_state → mutate → save_state sequence so
    concurrent ``cw`` processes cannot clobber each other's mutations. Rank
    SESSIONS, the outermost lock. Lock discipline: ADR-0019. A same-thread
    nested acquisition raises :class:`~cw.exceptions.CwLockReentrancyError`
    before any I/O instead of deadlocking in ``flock()`` (#1228).

    Unbounded by default, bounded by opt-in (GitHub #2491). The default
    (``bounded=False``) blocks until the lock is free and never raises
    :class:`~cw.exceptions.SessionsLockTimeoutError`. That is deliberate: many
    callers take this lock AFTER an irreversible side effect to persist the
    record of it (a worker spawned, a result emitted, a review finished). A
    timeout there would orphan the live worker or drop the result, and the
    caller's broad ``except`` would revert the task to PENDING so the next tick
    spawns a duplicate. Those callers must wait. ``bounded=True`` is for
    observe/operator callers with no side effect before the lock
    (``cw spawn close``, the reconcile pass): it polls for up to
    :func:`~cw._flock.sessions_lock_timeout_seconds` (default 60s,
    ``CW_SESSIONS_LOCK_TIMEOUT_S``) and then raises the timeout error rather
    than hanging behind a wedged ``cw dev-queue serve``. The env var applies to
    ``bounded=True`` callers only. An explicit *timeout_s* replaces that wait
    for this acquisition: ``cw spawn close`` passes 5 s (#2694). Which files
    may opt in is pinned by an allowlist test (``tests/test_config.py``).

    The holder records ``{"pid", "cmd", "acquired_at"}`` in the lock file
    while it holds it (#2694, best effort), so a contender's timeout can name
    it; the file is opened ``"a+"`` so a losing contender never erases it.
    """
    lock_path = sessions_lock_file()
    state_dir().mkdir(parents=True, exist_ok=True)
    with _guarded_state_lock(
        SESSIONS_LOCK_NAME,
        lock_path,
        LockRank.SESSIONS,
        lambda fd: acquire_sessions_flock(
            fd, lock_path, bounded=bounded, timeout_s=timeout_s
        ),
        record_holder=True,
    ):
        yield


def mutate_state(
    fn: Callable[[CwState], None],
    *,
    bounded: bool = False,
    timeout_s: float | None = None,
) -> CwState:
    """Load state, apply fn in place under sessions_lock, save and return.

    *bounded* and *timeout_s* are forwarded to :func:`sessions_lock`: leave
    *bounded* ``False`` (the default) unless the caller has no irreversible
    side effect before this call.

    Not reentrant (ADR-0019): code already inside a ``with sessions_lock():``
    block (e.g. ``reconcile._reconcile_locked``) gets
    :class:`~cw.exceptions.CwLockReentrancyError` and must mutate the loaded
    state and ``save_state`` directly instead.

    Invariant: every ``save_state`` call outside ``config.py`` is either
    inside a ``with sessions_lock():`` block **or** in a helper whose
    docstring states the caller must hold the lock (the reconcile pattern).
    Sites in ``cli.py`` and ``orchestrate.py`` that cannot
    use this helper carry a ``# Why not mutate_state:`` comment explaining
    the disqualifying condition (subprocess inside lock, dual-lock, or
    network call).
    """
    with sessions_lock(bounded=bounded, timeout_s=timeout_s):
        state = load_state()
        fn(state)
        save_state(state)
        return state


@contextlib.contextmanager
def clients_lock(*, bounded: bool = False) -> Iterator[None]:
    """Acquire an exclusive file lock over the clients.yaml write window.

    Hold it across every load→mutate→write in ``init_client`` and the ``cw
    lane add|rm`` commands so concurrent ``cw init`` processes cannot clobber
    each other's edits. Rank STATE; lock discipline: ADR-0019. Unbounded by
    default; ``bounded=True`` (operator commands only, #2501) raises
    :class:`~cw.exceptions.LockTimeoutError` after the ``cw._flock`` wait.
    """
    lock_path = clients_lock_file()
    config_dir().mkdir(parents=True, exist_ok=True)
    with _guarded_state_lock(
        CLIENTS_LOCK_NAME,
        lock_path,
        LockRank.STATE,
        lambda fd: acquire_flock(
            fd, lock_path, lock_name=CLIENTS_LOCK_NAME, bounded=bounded
        ),
    ):
        yield


PID_KEY = "pid"
CMD_KEY = "cmd"


def _current_command_str() -> str:
    """Return a normalized ``cw ...`` command string for the current process.

    Normalizes ``sys.argv[0]`` to its basename (dropping any interpreter/venv
    path) joined with the remaining argv via ``shlex.join`` -- e.g. ``cw
    dev-queue serve --quiet``. Written into the dispatch-loop lock file as the
    holder's self-reported identity (#1362).
    """
    argv0 = Path(sys.argv[0]).name if sys.argv else "cw"
    # A `python -m cw` child of `serve --supervised` (#3726) reports as `cw`.
    argv0 = "cw" if argv0 == "__main__.py" else argv0
    return shlex.join([argv0, *sys.argv[1:]])


def _dispatch_loop_holder_message(lock_path: Path) -> str:
    """Build the "already running" error message from the holder's identity JSON.

    Reads the pid+cmd JSON a live holder wrote into *lock_path*. Falls back to
    "holder unknown" text (rather than crashing) when the file is empty,
    unreadable, or malformed -- a losing acquisition attempt must surface a
    clean, actionable error even if the winner's identity is unavailable.
    """
    try:
        data = json.loads(lock_path.read_text())
        pid = data[PID_KEY]
        cmd = data[CMD_KEY]
    except (OSError, ValueError, KeyError, TypeError):
        return (
            "dispatch loop already running (holder unknown)"
            " — stop it first or use --force"
        )
    return (
        f"dispatch loop already running (pid {pid}: {cmd})"
        " — stop it first or use --force"
    )


@contextlib.contextmanager
def dispatch_loop_lock(
    *, identity: Mapping[str, object] | None = None
) -> Iterator[None]:
    """Acquire the process-lifetime singleton lock for the dispatch loop (#1362).

    Only one :func:`cw.dispatch.run_dispatch_loop` may run at a time against a
    given ``STATE_DIR``. Unlike the sibling ``*_lock`` context managers here
    (which block on ``LOCK_EX``), this acquires ``LOCK_EX | LOCK_NB`` so a
    second launch fails fast with :class:`~cw.exceptions.DispatchLoopLockedError`
    instead of blocking behind the running loop. The advisory lock is held for
    the full lifetime of the ``with`` block and released on every exit path
    (normal return, ``once=True`` early return, any raised exception).

    Divergence from the sibling skeleton: the file is opened ``"r+"`` after
    ``touch(exist_ok=True)`` rather than ``"w"``. ``"w"`` truncates on open
    *before* the flock attempt, so a losing non-blocking acquisition would
    destroy the winning holder's still-live identity JSON. On a successful
    acquisition the file is truncated and re-populated with this process's
    ``{"pid", "cmd"}`` identity so a later contender can name the holder.
    *identity* keys (the loop's code identity, #2729) are merged into it.
    """
    # Built before the truncate so the empty-file window is no longer.
    holder = json.dumps(
        {**(identity or {}), PID_KEY: os.getpid(), CMD_KEY: _current_command_str()}
    )
    state_dir().mkdir(parents=True, exist_ok=True)
    lock_path = dispatch_loop_lock_file()
    lock_path.touch(exist_ok=True)
    fd = lock_path.open("r+")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            message = _dispatch_loop_holder_message(lock_path)
            raise DispatchLoopLockedError(message) from exc
        # Won the lock — safe to truncate and write our identity now.
        #
        # Why not an atomic temp-file + os.replace() here: os.replace() would
        # swap the underlying inode out from under this held fd's flock,
        # leaving a fresh, unlocked inode at this path that a losing
        # contender could then successfully flock -- breaking the mutex
        # itself, which is strictly worse than the narrow race this would
        # fix. There IS a real (but narrow) window between this truncate and
        # the write below completing where a concurrent losing acquirer's
        # unlocked read (_dispatch_loop_holder_message) could see stale or
        # empty content; a fully correct fix requires a separate, atomically
        # -replaced holder-info file independent of the lock file, which is
        # more design than this narrow, cosmetic-only race (worst case: a
        # transiently stale-but-plausible PID in an error message that
        # already degrades gracefully to "holder unknown" on any read
        # failure) currently warrants.
        fd.seek(0)
        fd.truncate()
        fd.write(holder)
        fd.flush()
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


def _read_config_text(path: Path) -> str:
    """Read a YAML config file as UTF-8, mapping undecodable bytes to a config error.

    The message is fixed: UnicodeDecodeError's own text carries the offending
    byte and offset, so it is never interpolated (#2554).
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{path}: file is not valid UTF-8"
        raise ConfigValidationError(msg) from exc


def _parse_yaml_text(text: str) -> Any:
    """Parse *text* as safe YAML, using libyaml's C loader when it is present.

    The C loader is ~8x faster on a multi-client ``clients.yaml`` (#2936). Its
    error text differs from the pure-Python parser's and ``cw doctor`` prints
    ``parse failed: {exc}``, so a C-loader ``YAMLError`` re-parses with the
    pure-Python loader to keep the message the same either way.
    """
    if yaml.__with_libyaml__:
        try:
            return yaml.load(text, Loader=yaml.CSafeLoader)
        except yaml.YAMLError:
            pass  # re-parse below so the error text is the pure-Python one
    return yaml.safe_load(text)


def load_clients() -> dict[str, ClientConfig]:
    """Load client configurations from ~/.config/cw/clients.yaml."""
    path = clients_file()
    return parse_clients_text(_read_config_text(path), path) if path.exists() else {}


def parse_clients_text(text: str, path: Path) -> dict[str, ClientConfig]:
    """Parse and validate a ``clients.yaml`` document; *path* only names it."""
    raw = _parse_yaml_text(text)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        msg = f"{path}: top-level document must be a mapping, got {type(raw).__name__}"
        raise ConfigValidationError(msg)
    if not raw or "clients" not in raw:
        return {}

    clients_raw = raw["clients"]
    if not isinstance(clients_raw, dict):
        msg = f"{path}: 'clients' must be a mapping, got {type(clients_raw).__name__}"
        raise ConfigValidationError(msg)

    # Read global notification default
    global_notifications = bool(raw.get("notifications", False))

    clients: dict[str, ClientConfig] = {}
    for name, data in clients_raw.items():
        if not isinstance(name, str):
            msg = (
                f"{path}: client name must be a string, got "
                f"{type(name).__name__}: {name!r}"
            )
            raise ConfigValidationError(msg)
        if not _SAFE_CLIENT_NAME.match(name):
            msg = (
                f"Invalid client name '{name}':"
                " must start with alphanumeric and contain only [a-zA-Z0-9._-]"
            )
            raise CwError(msg)
        if not isinstance(data, dict):
            msg = (
                f"{path}: invalid config for client '{name}': expected a "
                f"mapping, got {type(data).__name__}"
            )
            raise ConfigValidationError(msg)
        try:
            client = ClientConfig(name=name, **data)
        except (ValidationError, TypeError) as exc:
            msg = f"{path}: invalid config for client '{name}': {exc}"
            raise ConfigValidationError(msg) from exc
        # Apply global notification default if not set per-client
        if "notifications" not in data and global_notifications:
            client.notifications = True
        clients[name] = client
    return clients


def _lookup_client(clients: dict[str, ClientConfig], name: str) -> ClientConfig:
    """Look up name in clients, raising UnknownClientError with a hint.

    ``UnknownClientError`` is a ``CwError`` carrying the requested name and the
    sorted configured names (#2662).
    """
    if name not in clients:
        configured = tuple(sorted(clients))
        available = ", ".join(configured) or "(none configured)"
        msg = f"Unknown client '{name}'. Available: {available}"
        raise UnknownClientError(msg, name=name, available=configured)
    return clients[name]


def get_client(name: str) -> ClientConfig:
    """Get a client config by name, raising if not found."""
    return _lookup_client(load_clients(), name)


def _read_persisted_store(path: Path) -> object:
    """Read JSON and validate its version before migration can overwrite it."""
    raw = json.loads(path.read_text())
    if isinstance(raw, dict) and (version := raw.get("schema_version")) is not None:
        raw["schema_version"] = _STORE_SCHEMA_VERSION_ADAPTER.validate_python(version)
    return raw


def load_state() -> CwState:
    """Load persisted session state, migrating legacy schemas in memory.

    Pure read: never writes. A legacy file is migrated in memory only; the
    pre-migration backup is taken by ``save_state`` on the first write (#2951).
    """
    with _lock_hold.timed_state_io():
        path = state_file()
        if not path.exists():
            return CwState()
        raw = _read_persisted_store(path)
        if isinstance(raw, dict):
            raw = _config_migrate.migrate_cw_state(raw)
        return CwState.model_validate(raw)


def save_state(state: CwState, *, retirement_confirmation: str | None = None) -> None:
    """Persist session state to disk atomically.

    The caller owns sessions_lock. This function never acquires it.
    On the first write over a legacy-schema file, copies the pre-migration
    bytes to ``.sessions.json.0.x-backup`` before overwriting (#2951). The
    backup is decided from the on-disk file, so it holds for any writer.
    """
    with _lock_hold.timed_state_io():
        path = state_file()
        refuse_real_state_write(path)
        state_dir().mkdir(parents=True, exist_ok=True)
        _state_backup.backup_retired_sessions(
            path, confirmation=retirement_confirmation
        )
        _state_backup.backup_legacy_state(path)
        atomic_write_text(path, state.model_dump_json(indent=2))


def load_orchestrator_config(
    *, create: bool = True, strict_root: bool = False
) -> OrchestratorConfig:
    """Load orchestrator.yaml, optionally requiring a mapping or empty document."""
    path = orchestrator_config_file()
    if not path.exists():
        if not create:
            return OrchestratorConfig()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_DEFAULT_ORCHESTRATOR_YAML, encoding="utf-8")
    content = _read_config_text(path)
    raw = yaml.safe_load(content)
    if not strict_root and not raw:
        return OrchestratorConfig()
    if strict_root and raw is None:
        node = yaml.compose(content, Loader=yaml.SafeLoader)
        if node is None or node.start_mark.index == node.end_mark.index:
            return OrchestratorConfig()
    try:
        return OrchestratorConfig.model_validate(raw)
    except ValidationError as exc:
        msg = f"{path}: {exc}"
        raise ConfigValidationError(msg) from exc


def _load_concurrency_overrides() -> ConcurrencyOverrides:
    """Load ConcurrencyOverrides from disk; return empty model if absent or invalid."""
    path = concurrency_override_file()
    if not path.exists():
        return ConcurrencyOverrides()
    try:
        return ConcurrencyOverrides.model_validate_json(path.read_text())
    except (ValueError, OSError):
        return ConcurrencyOverrides()


def _save_concurrency_overrides(overrides: ConcurrencyOverrides) -> None:
    """Persist ConcurrencyOverrides to disk atomically (caller holds lock)."""
    path = concurrency_override_file()
    refuse_real_state_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, overrides.model_dump_json())


def load_effective_config() -> OrchestratorConfig:
    """Return OrchestratorConfig with runtime overrides merged in.

    Loads declared config from orchestrator.yaml and runtime overrides from
    concurrency_overrides.json.  Override values win over declared values when
    not None.  Returns a new OrchestratorConfig; does not mutate the declared
    config on disk.
    """
    declared = load_orchestrator_config()
    overrides = _load_concurrency_overrides()

    updates: dict[str, object] = {}

    if overrides.max_parallel_clients is not None:
        updates["max_parallel_clients"] = overrides.max_parallel_clients

    if overrides.clients:
        merged_ceiling = dict(declared.per_client_ceiling)
        for client_name, client_override in overrides.clients.items():
            if client_override.ceiling is not None:
                merged_ceiling[client_name] = client_override.ceiling
        updates["per_client_ceiling"] = merged_ceiling

    # Lane-level overrides (paused, max_parallel) are per-ClientConfig, not
    # per-OrchestratorConfig.  They are applied by load_effective_clients().

    if updates:
        return declared.model_copy(update=updates)
    return declared


def load_effective_clients(
    clients: dict[str, ClientConfig] | None = None,
) -> dict[str, ClientConfig]:
    """Return clients with lane-level runtime overrides (pause) merged in.

    Reads declared clients from clients.yaml (or takes them as *clients*, so a
    caller that already loaded the file does not parse it again, #2936) and
    applies the ``paused`` lane override from concurrency_overrides.json.
    Override wins when not None.  Only ``paused`` is merged; ``max_parallel``
    overrides are not.  Returns new ClientConfig objects; does not mutate
    clients.yaml on disk or the *clients* passed in.

    Use this instead of load_clients() wherever the scheduler makes per-lane
    dispatch decisions so that cw lane pause/resume affects running dispatches.
    """
    clients = load_clients() if clients is None else clients
    overrides = _load_concurrency_overrides()
    if not overrides.lanes:
        return clients
    result: dict[str, ClientConfig] = {}
    for name, client in clients.items():
        patched: list[LaneConfig] = []
        any_changed = False
        for lane_cfg in client.effective_lanes:
            key = f"{name}/{lane_cfg.name}"
            lane_override = overrides.lanes.get(key)
            if lane_override is not None and lane_override.paused is not None:
                patched.append(
                    lane_cfg.model_copy(update={"paused": lane_override.paused})
                )
                any_changed = True
            else:
                patched.append(lane_cfg)
        if any_changed:
            result[name] = client.model_copy(update={"lanes": patched})
        else:
            result[name] = client
    return result


def get_effective_client(name: str) -> ClientConfig:
    """Get a client config with lane-level runtime overrides merged, raising if absent.

    Effective analogue of :func:`get_client`: shares its lookup/raise contract
    (via :func:`_lookup_client`) over :func:`load_effective_clients` so callers
    that surface lane pause/circuit-breaker state (``cw lane ls``) reflect
    overrides. See #875.
    """
    return _lookup_client(load_effective_clients(), name)


def ensure_config() -> None:
    """Create config directory and example file if missing."""
    config_dir().mkdir(parents=True, exist_ok=True)
    clients_path = clients_file()
    if not clients_path.exists():
        example = (
            Path(__file__).parent.parent.parent / "config" / "clients.example.yaml"
        )
        if example.exists():
            clients_path.write_text(
                example.read_text(encoding="utf-8"), encoding="utf-8"
            )
            click.echo(f"Created default config at {clients_path}")
        else:
            clients_path.write_text("clients: {}\n", encoding="utf-8")
            click.echo(f"Created empty config at {clients_path}")


def show_config() -> None:
    """Display current configuration."""
    clients = load_clients()
    clients_path = clients_file()
    if not clients:
        click.echo("No clients configured.")
        click.echo(f"Edit {clients_path} to add clients.")
        return

    click.echo(f"Config: {clients_path}\n")
    for name, client in sorted(clients.items()):
        click.echo(f"  {name}:")
        if client.is_worktree_client:
            click.echo(f"    repo:   {client.repo_path}")
            click.echo(f"    branch: {client.branch}")
        else:
            click.echo(f"    path:   {client.workspace_path}")
            click.echo(f"    branch: {client.default_branch}")
        if client.worktree_base:
            click.echo(f"    worktrees: {client.worktree_base}")


def _is_git_repo(path: Path) -> bool:
    """Check if a path is inside a git repository."""
    try:
        # run_git strips GIT_* so leaked worktree env doesn't affect detection.
        result = run_git(
            ["-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    else:
        return result.returncode == 0


def _validate_init_inputs(
    name: str,
    workspace_path: Path,
    default_branch: str,
) -> None:
    """Validate all inputs for init_client.

    Performs format validation (name, branch) and filesystem checks
    (directory exists, git repository). The git check invokes a subprocess.
    """
    if not _SAFE_CLIENT_NAME.match(name):
        msg = (
            f"Invalid client name '{name}':"
            " must start with alphanumeric and contain only [a-zA-Z0-9._-]"
        )
        raise CwError(msg)

    if not _SAFE_BRANCH_NAME.match(default_branch):
        msg = (
            f"Invalid branch name '{default_branch}':"
            " must start with alphanumeric and contain only [a-zA-Z0-9/_.-]"
        )
        raise CwError(msg)

    if not workspace_path.is_dir():
        msg = f"Path does not exist or is not a directory: {workspace_path}"
        raise CwError(msg)

    if not _is_git_repo(workspace_path):
        msg = f"Path is not a git repository: {workspace_path}"
        raise CwError(msg)


def init_client(
    name: str,
    workspace_path: Path,
    *,
    default_branch: str = "main",
    bounded: bool = False,
    before_write: Callable[[], Callable[[], None]] | None = None,
    after_write: Callable[[bytes], None] | None = None,
) -> None:
    """Add a new client to clients.yaml.

    Validates inputs, creates config dir/file if needed, and uses
    ruamel.yaml round-trip parsing to preserve existing comments. *bounded*
    is forwarded to :func:`clients_lock` (``cw init`` passes ``True``).

    Both callbacks run under the lock. *before_write* runs after the
    duplicate-name check and returns an undo, called if the client is then not
    written; raising from it refuses the registration. *after_write* receives
    the exact bytes written to clients.yaml.
    """
    _validate_init_inputs(name, workspace_path, default_branch)

    # Ensure config dir exists
    config_dir().mkdir(parents=True, exist_ok=True)
    clients_path = clients_file()

    with clients_lock(bounded=bounded):
        # Round-trip parse-modify-write with ruamel.yaml (preserves comments)
        rt = YAML(typ="rt")
        rt.default_flow_style = False

        if clients_path.exists():
            content = clients_path.read_text()
            doc = rt.load(content) if content.strip() else rt.load(_EMPTY_CLIENTS_DOC)
        else:
            doc = rt.load(_EMPTY_CLIENTS_DOC)

        if not isinstance(doc, dict) or "clients" not in doc:
            msg = (
                f"{clients_path} exists but has no 'clients:' key."
                " Add a 'clients:' key or delete the file to recreate."
            )
            raise CwError(msg)

        clients_map = doc["clients"]
        if clients_map is None:
            clients_map = CommentedMap()
            doc["clients"] = clients_map

        if name in clients_map:
            msg = f"Client '{name}' already exists in {clients_path}"
            raise CwError(msg)

        # Build the new client entry
        entry = CommentedMap()
        entry["workspace_path"] = str(workspace_path)
        entry["default_branch"] = default_branch

        clients_map[name] = entry

        undo = before_write() if before_write is not None else None
        # Why: guarded here (immediately before the content write) rather than
        # before config_dir().mkdir()/clients_lock() above, unlike the other
        # refuse_real_state_write call sites. A pre-guard escape only costs an
        # idempotent mkdir(exist_ok=True) and a lock-file touch against the
        # real config dir — not the data-clobbering content write this guard
        # exists to prevent — so closing the lock-acquisition window wasn't
        # judged worth the larger, differently-shaped change of guarding
        # every *_lock() context manager. See GitHub #1017 plan decision.
        try:
            buf = StringIO()
            rt.dump(doc, buf)
            refuse_real_state_write(clients_path)
            atomic_write_text(clients_path, buf.getvalue())
        except BaseException:
            if undo is not None:
                undo()
            raise
        if after_write is not None:
            after_write(buf.getvalue().encode("utf-8"))
