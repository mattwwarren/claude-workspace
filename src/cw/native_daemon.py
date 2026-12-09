"""Native Claude daemon client for daemon-origin worker spawn.

Dispatched workers no longer run inside tmux/cmux panes; cw spawns them
directly into the Claude background daemon via ``claude --bg``. The
:class:`NativeDaemonClient` protocol abstracts that call surface so the
spawn and reconcile paths can be exercised in tests without shelling out.

Sessions are identified by the **short** Claude session id — the 8-char
hex prefix Claude prints on stdout (``backgrounded · <short>``) and uses
as the key in ``~/.claude/daemon/roster.json``. Storing the short id as
``Session.surface_ref`` lets reconcile compare against the roster in O(1)
and lets ``claude stop`` accept the same reference directly.

See GitHub issue #150 for the migration rationale.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cw._text import _bounded, redact
from cw.exceptions import (
    USAGE_LIMIT_RE,
    ClaudeBinaryNotFoundError,
    CwError,
    DisclaimerNotAcceptedError,
    UsageLimitError,
    parse_usage_limit_reset,
)

if TYPE_CHECKING:
    from datetime import tzinfo

_log = logging.getLogger(__name__)

# System timezone database entry, consulted by :func:`_host_timezone` when
# ``TZ`` is unset or does not name an IANA zone.
_LOCALTIME_PATH = Path("/etc/localtime")

# Length of the short Claude session id printed by ``claude --bg`` and
# used as the worker key in roster.json (first 8 hex chars of the UUID).
SHORT_SESSION_ID_LEN = 8
SHORT_SESSION_ID_RE = re.compile(rf"^[0-9a-f]{{{SHORT_SESSION_ID_LEN}}}$")

# Hex characters used in Claude daemon short session ids.
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")


def _is_native_surface_ref(ref: str) -> bool:
    """Return True if *ref* looks like an 8-char hex daemon short id."""
    return len(ref) == SHORT_SESSION_ID_LEN and all(c in _HEX_CHARS for c in ref)


# Default permission mode for dispatched workers — non-interactive, so a
# permission prompt would deadlock the session. ``auto`` matches the
# behavior the issue documents.
_DEFAULT_PERMISSION_MODE = "auto"

# Every worker model defaults to ``auto`` (#3626, operator decision on dev-queue
# row:2, 2026-11-19). There is no per-model allowlist and no bypass fallback:
# ``auto`` is the default for all ``worker_model`` values, including unpinned
# and unseen ids. A pinned model that does not support ``auto`` upstream fails
# upstream; the per-call way to keep bypass is an explicit ``permission_mode``.
# The operator has never used bypass permissions. See #1111 for the old
# fallback this supersedes, and CONFIG_REFERENCE.md for the reversal.


def resolve_permission_mode(
    worker_model: str | None, *, explicit: str | None = None
) -> str | None:
    """Derive the effective ``--permission-mode`` for a DAEMON-origin spawn.

    Shared by both DAEMON-origin spawn chokepoints (``spawn_create_impl`` and
    ``resume_session``) so the derivation can't drift between them. *explicit*
    — a caller-supplied ``permission_mode`` — always wins. Otherwise returns
    ``None`` for every *worker_model*, letting ``spawn_bg`` apply
    ``_DEFAULT_PERMISSION_MODE`` (``auto``). *worker_model* is accepted so the
    call sites keep one signature; the decision no longer depends on it (#3626).
    """
    del worker_model  # decision is model-independent (#3626)
    return explicit


# Path to the daemon's roster file. Keys under ``workers`` are short
# session ids; the daemon updates this file synchronously when a worker
# spawns or stops, so it's a reliable liveness oracle.
_ROSTER_PATH = Path.home() / ".claude" / "daemon" / "roster.json"
# FakeNativeDaemonClient's nominal roster path: never read, only reported.
_FAKE_ROSTER_PATH = Path("/fake/claude/daemon/roster.json")

# Base path for per-session supervisor state files. Each background session
# has a ``<short_id>/state.json`` under this directory containing
# ``resumeSessionId`` (the full UUID the supervisor associates with the
# session). See RFC 0001 Row 8 and GitHub issue #519.
_JOBS_PATH = Path.home() / ".claude" / "jobs"

# Regex that matches the short session id Claude prints on a successful
# ``claude --bg`` invocation: ``backgrounded · <8 hex chars>``.
_BG_STDOUT_PATTERN = re.compile(
    rf"backgrounded\s*·\s*([0-9a-f]{{{SHORT_SESSION_ID_LEN}}})"
)

# Claude Code 2.1.150 wraps the short id in ANSI color escapes
# (``backgrounded · \x1b[36m<id>\x1b[39m``). Strip CSI SGR sequences before
# matching so the parser tolerates terminal-formatted output.
_ANSI_CSI_PATTERN = re.compile(r"\x1b\[[0-9;]*m")

# Substring verified against claude binary 2.1.150 via ``strings``; full stderr is:
# "--bg with bypassPermissions requires accepting the disclaimer first.
#  Run `claude --dangerously-skip-permissions` once interactively."
_DISCLAIMER_REJECTION_PATTERN = "requires accepting the disclaimer first"


def _host_timezone() -> tzinfo:
    """Return the dispatch host's timezone WITH its DST rules (#1409).

    ``datetime.now(UTC).astimezone()`` flattens the host zone to the single
    fixed offset in effect right now. Applying that frozen offset to a wall
    clock on the far side of a DST transition is wrong by an hour, and for a
    spring-forward it is wrong in the UNSAFE direction: the reset instant lands
    an hour LATE, so dispatch stays parked past the moment the limit lifts. A
    :class:`~zoneinfo.ZoneInfo` keeps the transition table, so
    ``datetime.replace(hour=…)`` resolves the offset at the candidate's own
    date (review round 1).

    Resolution order, stdlib only, following ``orchestrator_config/orchestrator.py``'s
    ``attention_digest_window_tz`` ZoneInfo precedent: the ``TZ`` environment
    variable when it names an IANA zone, then the ``/etc/localtime`` database
    entry, then — only if both fail — the flattened fixed offset, which is no
    worse than the pre-#1409 behavior. ``TZ`` is read here rather than through
    libc so a test can pin a zone with ``monkeypatch.setenv`` and stay
    deterministic on any host, with no ``tzset`` fixture.
    """
    key = os.environ.get("TZ", "").strip().lstrip(":")
    if key:
        try:
            return ZoneInfo(key)
        except (ZoneInfoNotFoundError, ValueError):
            _log.debug("native_daemon: TZ=%r is not an IANA zone key", key)
    try:
        with _LOCALTIME_PATH.open("rb") as handle:
            return ZoneInfo.from_file(handle)
    except (OSError, ValueError):
        _log.debug(
            "native_daemon: %s unreadable; using the flat host offset", _LOCALTIME_PATH
        )
    flattened = datetime.now(UTC).astimezone().tzinfo
    return flattened if flattened is not None else UTC


def _local_now() -> datetime:
    """Return the current instant in the dispatch host's local timezone.

    A bare ``3:45pm`` in a Claude usage-limit message is read in the host's own
    zone (#1344 R1), so :func:`~cw.exceptions.parse_usage_limit_reset` resolves
    the candidate in whatever zone this instant carries — hence
    :func:`_host_timezone` rather than ``astimezone()``, which would hand the
    parser a fixed offset and mis-resolve any reset across a DST boundary.

    Kept as a module-level function rather than inlined so tests have an
    injectable clock seam — ``_usage_limit_error`` must call it as a module
    global for a ``monkeypatch.setattr("cw.native_daemon._local_now", ...)``
    to take effect. ``freeze_time`` alone is NOT a substitute for pinning the
    ZONE: freezegun fixes the instant but the host zone still decides the
    offset, so a freeze-only test asserts a different UTC instant on a dev box
    than on a UTC CI runner (the #671/#1727 green-locally/red-in-CI class).
    Tests that need a zone as well as an instant set ``TZ`` (see
    ``TestHostTimezoneDst``).
    """
    return datetime.now(_host_timezone())


def _usage_limit_error(message: str, raw_text: str) -> UsageLimitError:
    """Build the spawn-path :class:`UsageLimitError`, parsing *raw_text* (#1409).

    *raw_text* is the UNMODIFIED subprocess text — ``exc.stderr``/``exc.stdout``
    on the ``CalledProcessError`` branch, ``proc.stdout`` on the stdout branch.
    Never the caller's *message*: the stdout branch embeds a ``repr()`` of the
    output, whose escaped quotes and literal ``\\n`` the parser would have to
    undo. ANSI CSI sequences are stripped here (the stderr branch does not strip
    them itself) so both branches parse identically.

    Emits the ONE log line that carries the raw spawn-time message. It is logged
    here and nowhere else — ``claim.py`` deliberately does not log ``str(exc)``
    — so there is exactly one record per raise, whether or not a reset parsed.
    WARNING, not INFO: ``cw.cli._base._configure_logging`` uses ``basicConfig``
    at WARNING unless ``-v`` is passed, and the dispatch runbook never says to
    pass it, so an INFO line would be dropped on the first real occurrence —
    which is the sample this parser needs to be tuned against, the spawn-time
    wording being unverified.

    The logged excerpt is secret-scrubbed and length-bounded before it goes out
    (review round 1): ``exc.stderr``/``exc.stdout`` are captured subprocess
    output with no size bound and no guarantee about their contents, and the
    original binding ("log the raw message") never authorized dumping either
    one wholesale. Both helpers live in :mod:`cw._text` — a leaf module that
    imports nothing from ``cw``, so this module can import them at module
    scope without closing the ``cw.config`` -> ``cw._config_migrate`` ->
    ``cw.native_daemon`` cycle a module-level ``cw.executor_diagnostics``
    import would (that module imports ``cw.config``). ``cw.executor_diagnostics``
    re-exports both under the same names for its own callers. The excerpt is
    still taken PRE-ANSI-strip, so an escape sequence sitting between
    ``resets`` and the time stays visible in the sample.
    """
    reset_at = parse_usage_limit_reset(
        _ANSI_CSI_PATTERN.sub("", raw_text), now=_local_now()
    )
    _log.warning(
        "claude --bg usage limit: reset_at=%s raw=%r",
        reset_at,
        _bounded(redact(raw_text)),
    )
    return UsageLimitError(message, reset_at=reset_at)


def _spawn_clean_env(cwd: Path) -> dict[str, str]:
    """Return os.environ with GIT_* vars stripped and PWD set to cwd.

    Prevents the spawned ``claude --bg`` worker from inheriting GIT_DIR,
    GIT_WORK_TREE, or GIT_INDEX_FILE from the orchestrator's environment.
    Without this, worker git operations are misdirected to the orchestrator's
    ``.git`` / index file — leaking commits and uncommitted changes into the
    main checkout instead of staying in the worker's worktree (#766).

    ``subprocess.run(cwd=...)`` changes the OS-level CWD but does NOT update
    the ``$PWD`` environment variable.  If ``$PWD`` still points to the
    orchestrator's main checkout, the Claude daemon uses it as the project
    root, causing git ops to commit into the main checkout instead of the
    worker's worktree (#766).  Explicitly setting ``env["PWD"] = str(cwd)``
    ensures the worker sees the worktree as its project root.

    Mirrors the identical helper in ``spawn.py:_git_clean_env`` and
    ``worktree.py:_run_git``. The duplication is intentional for now:
    importing from ``spawn`` would create a circular import
    (``spawn`` already imports ``native_daemon``). A future shared util
    (e.g. ``cw._git``) can consolidate all three.

    Also unconditionally overrides (not setdefault) ``GH_PROMPT_DISABLED``,
    ``GH_PAGER``, ``GH_NO_UPDATE_NOTIFIER``, and ``GIT_TERMINAL_PROMPT`` so a
    headless daemon worker can never inherit a value that re-enables an
    interactive prompt — a `gh`/`git` call blocking on stdin with no human to
    answer it hangs the worker indefinitely with no error and no sentinel
    (#979). Note ``GH_PROMPT=disabled`` is not a real ``gh`` env var; the
    documented knob is ``GH_PROMPT_DISABLED``. ``CI`` is deliberately excluded
    — it silently reshapes the behavior of other tools (pytest plugins, etc.)
    beyond just prompt suppression.

    Finally points TMPDIR/TMP/TEMP at the neutral, worktree-independent
    ``~/.cw/tmp`` via the shared :func:`cw.worktree.apply_worker_tmpdir`
    (#2470, #2672), so scratch files never land on the host's shared ``/tmp``
    tmpfs. This env does NOT reach the worker it spawns: ``claude --bg``
    forwards none of it, and the first spawn's env seeds the supervisor whose
    frozen value every later worker inherits. A worktree-scoped value here
    became every worker's TMPDIR, and removing that worktree pulled it out
    from under the fleet (#2672). The worker's own ``<cwd>/.cw/tmp`` reaches
    it through the inline ``--settings`` argument every
    :meth:`RealNativeDaemonClient.spawn_bg` passes instead (see
    :func:`_worker_settings_args`, #4154), which also creates that dir.
    ``Path.home()`` is read at call time. The import is
    function-local on purpose: ``cw.worktree``'s package ``__init__`` imports
    ``_lifecycle``, which imports ``get_native_daemon_client`` from this
    module at module scope, so a module-level import here would be circular.
    """
    from cw.worktree import apply_worker_tmpdir

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PWD"] = str(cwd)
    # Unconditional overrides (not setdefault) — a worker's inherited
    # environment must not be able to re-enable interactive prompts.
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_PAGER"] = "cat"
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    apply_worker_tmpdir(env, Path.home())
    return env


def daemon_worker_tmpdir_env(worktree: Path) -> dict[str, str]:
    """Return TMPDIR/TMP/TEMP pointing at *worktree*'s own ``.cw/tmp`` (#2672).

    The ``env`` object of the inline ``--settings`` JSON every ``claude --bg``
    spawn carries (:func:`_worker_settings_args`, #4154). It cannot travel
    through the spawn env: ``claude --bg`` has no env-forwarding flag and does
    not populate the dispatch envelope's env slot (RFC 0001 Row 10, ADR-0003,
    #133; ``dispatch.env`` is ``{}`` in the live roster), and every worker is a
    pre-warmed process of the supervisor, whose env was seeded by whichever
    spawn started it. Nor can it travel through a project settings file:
    Claude Code ignores TMPDIR/TMP/TEMP in a project-level ``env`` block, which
    made #2672's ``settings.local.json`` block dead configuration. Resolves,
    creates and sets the dir through :func:`cw.worktree.apply_worker_tmpdir`,
    so there is one resolve/mkdir implementation. Function-local import for
    the same circularity reason as :func:`_spawn_clean_env`.

    Also makes the dir ignore itself: a checkout where cw never created a
    worktree has no ``.cw/`` entry in ``info/exclude``, so the worker's temp
    files would be untracked there and ``git add -A`` would stage them.
    """
    from cw.worktree import apply_worker_tmpdir

    env: dict[str, str] = {}
    scratch = apply_worker_tmpdir(env, worktree)
    (scratch / ".gitignore").write_text("*\n", encoding="utf-8")
    return env


# The ``claude`` flag that carries the per-worker settings JSON, both on the
# spawn argv and in the roster's ``dispatch.respawnFlags`` (#4154).
_SETTINGS_FLAG = "--settings"


def _worker_settings_args(cwd: Path) -> list[str]:
    """The ``--settings`` argv pair pinning the worker's TMPDIR to *cwd* (#4154).

    Inline JSON, not a file path: the probe on #4154 (claude 2.1.340) showed
    an inline ``--settings`` ``env`` beats the supervisor's inherited TMPDIR in
    both the main session and subagents, and the roster keeps the JSON string
    verbatim in ``dispatch.respawnFlags``. *cwd* is resolved so a symlinked
    worktree names its real path.
    """
    settings = {"env": daemon_worker_tmpdir_env(cwd.resolve())}
    return [_SETTINGS_FLAG, json.dumps(settings)]


def _roster_settings_tmpdir(fields: dict[str, object]) -> str | None:
    """``env.TMPDIR`` of the ``--settings`` JSON in ``dispatch.respawnFlags``.

    ``None`` for any missing or malformed piece (no ``dispatch``, flags not a
    list, no ``--settings`` or nothing after it, a value that is not a JSON
    object string, ``env`` not an object, ``TMPDIR`` not a string). Only the
    TMPDIR string is kept; the rest of the settings value is discarded.
    """
    dispatch = fields.get("dispatch")
    flags = dispatch.get("respawnFlags") if isinstance(dispatch, dict) else None
    if not isinstance(flags, list) or _SETTINGS_FLAG not in flags:
        return None
    index = flags.index(_SETTINGS_FLAG) + 1
    raw: object = flags[index] if index < len(flags) else None
    if not isinstance(raw, str):
        return None
    try:
        settings: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    env = settings.get("env") if isinstance(settings, dict) else None
    tmpdir = env.get("TMPDIR") if isinstance(env, dict) else None
    return tmpdir if isinstance(tmpdir, str) else None


class WorkerHome(NamedTuple):
    """One roster worker's short id paired with the ``cwd`` it was spawned in.

    :meth:`NativeDaemonClient.list_live_worker_cwds` collapses the roster
    down to bare paths, which is enough to ask "is *this* path occupied" but
    not enough to ask "does *this* roster entry still belong to a live cw
    session" -- that requires the short id to match against
    ``Session.surface_ref`` (#2480). :meth:`NativeDaemonClient.
    list_live_worker_homes` keeps both fields for callers that need the
    latter, chiefly :func:`cw.worktree.live_home_reason`.

    ``pid`` and ``proc_start`` carry the roster's ``pid`` and ``procStart``
    (``/proc/<pid>/stat`` field 22) for the ``worker-tmpdir-scope`` doctor
    check (#2672); ``None`` when the roster lacks them or holds a wrong type.
    ``started_at_ms`` carries the roster's top-level ``startedAt`` in epoch
    milliseconds (#2670), the age evidence the leaked-worker sweep needs before
    it stops an unrecorded worker; ``None`` when absent, wrong-typed or not
    positive, which the sweep reads as "cannot be evidenced" (fail closed).
    ``settings_tmpdir`` carries the ``env.TMPDIR`` of the ``--settings`` JSON
    recorded in the roster's ``dispatch.respawnFlags`` (#4154), the
    "configured" evidence for the doctor check; ``None`` when absent or
    malformed. NamedTuple equality includes every field.
    """

    short_id: str
    cwd: Path
    pid: int | None = None
    proc_start: str | None = None
    started_at_ms: int | None = None
    settings_tmpdir: str | None = None


@runtime_checkable
class NativeDaemonClient(Protocol):
    """Protocol for interacting with the Claude background daemon."""

    def spawn_bg(
        self,
        *,
        cwd: Path,
        prompt: str,
        extra_args: list[str] | None = None,
        permission_mode: str | None = None,
    ) -> str:
        """Spawn a backgrounded Claude session in *cwd* running *prompt*.

        *extra_args* are inserted before the prompt in the ``claude --bg``
        invocation — use to pass ``--resume <uuid>`` for transcript-resume
        or ``--append-system-prompt <text>`` for system-prompt injection.
        An empty or falsy *prompt* is omitted from the command so the
        session starts idle (tempo=blocked), ready for the user's first
        message.

        *permission_mode* overrides ``_DEFAULT_PERMISSION_MODE`` for the
        spawned session. Pass ``None`` to use the default (``"auto"``).

        Returns the 8-char short session id. Raises :class:`CwError` on
        spawn failure or unparseable stdout; a missing ``claude`` binary
        raises the typed :class:`ClaudeBinaryNotFoundError` (#2722).
        """
        ...

    @property
    def roster_path(self) -> Path:
        """The ``roster.json`` this client reads, for operator-facing messages."""
        ...

    def list_live_session_short_ids(self) -> set[str]:
        """Return the set of short session ids the daemon considers live.

        Reads ``roster.json``; an unreadable or malformed roster yields an
        empty set so the caller can fall back to outage-safe behavior.
        """
        ...

    def list_live_session_short_ids_fail_closed(self) -> set[str] | None:
        """Return the live short session ids, or None when the roster is unreadable.

        The fail-closed twin of :meth:`list_live_session_short_ids`, for a
        caller about to *mutate* on the answer (the requeue live-session guard,
        GitHub #2275) -- same split as :meth:`list_live_worker_cwds` (#2213):
        ``None`` means the roster could not be read or understood and the
        caller must assume a session may be live; an *absent* roster (no
        daemon has ever run) is an empty set.
        """
        ...

    def list_live_worker_cwds(self) -> frozenset[Path] | None:
        """Return the working directories of the daemon's live workers, or None.

        Answers "which worktree is a live worker homed on" for callers about to
        *mutate* a worktree, so unlike :meth:`list_live_session_short_ids` it
        fails **closed**: ``None`` means the roster could not be read or
        understood and the caller must assume a worker may be live. An
        *absent* roster (no daemon has ever run) is an empty frozenset. Paths
        are returned exactly as recorded; callers normalize before comparing.
        """
        ...

    def list_live_worker_homes(self) -> frozenset[WorkerHome] | None:
        """Return (short id, cwd) for every daemon worker, or None (fail closed).

        Same fail-closed contract as :meth:`list_live_worker_cwds` (an absent
        roster is an empty frozenset; anything else wrong is ``None``), but
        keeps each entry's short id alongside its ``cwd`` so a caller can
        match it against ``Session.surface_ref`` -- occupancy is decided by
        *which cw session, if any, owns this worker*, not by ``cwd`` alone
        (#2480). Paths are returned exactly as recorded; callers normalize
        before comparing.
        """
        ...

    def stop(self, short_id: str) -> None:
        """Stop a backgrounded Claude session. Best-effort, no raise."""
        ...


def _read_roster_workers(path: Path) -> dict[str, object] | None:
    """Read the roster's ``workers`` mapping: the one parser for roster.json.

    Shared by :meth:`RealNativeDaemonClient.list_live_session_short_ids` (the
    fail-open liveness view), its fail-closed twin
    :meth:`RealNativeDaemonClient.list_live_session_short_ids_fail_closed`, and
    :meth:`RealNativeDaemonClient.list_live_worker_cwds` (the fail-closed
    occupancy view) so they can never disagree about what the file says.

    Returns ``{}`` when the roster file is absent (no daemon has ever run) and
    ``None`` for every other failure -- another ``OSError``, bytes that are not
    valid UTF-8, invalid JSON, a top level that is not an object, or ``workers``
    missing / not an object -- each logged at WARNING. Callers decide what
    ``None`` means: fail open for liveness, fail closed for a mutation guard.
    Only ``OSError``, ``UnicodeDecodeError`` and ``json.JSONDecodeError`` are
    caught; anything else propagates.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("native daemon roster at %s is unreadable: %s", path, exc)
        return None
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        _log.warning("native daemon roster at %s is not valid JSON", path)
        return None
    workers = data.get("workers") if isinstance(data, dict) else None
    if not isinstance(workers, dict):
        _log.warning("native daemon roster at %s has no 'workers' object", path)
        return None
    return workers


def _build_spawn_argv(
    *,
    mode: str,
    extra_args: list[str] | None,
    prompt: str,
) -> list[str]:
    """Assemble the full ``claude --bg`` argv for a spawn call.

    The prompt is always appended AFTER extra_args so no preceding
    value-taking or variadic flag can consume it as a value.
    See GitHub issue #733 (``--disallowed-tools`` variadic regression).
    """
    cmd = ["claude", "--bg", "--permission-mode", mode]
    if extra_args:
        cmd.extend(extra_args)
    if prompt:
        cmd.append(prompt)
    return cmd


class RealNativeDaemonClient:
    """Real client that drives the ``claude`` CLI via subprocess.

    All three operations are intentionally simple shell-outs: the native
    daemon already provides synchronous roster updates, so we don't need
    a long-lived connection or JSON-RPC channel here.
    """

    def __init__(self, *, roster_path: Path | None = None) -> None:
        self._roster_path: Path = roster_path or _ROSTER_PATH

    def spawn_bg(
        self,
        *,
        cwd: Path,
        prompt: str,
        extra_args: list[str] | None = None,
        permission_mode: str | None = None,
    ) -> str:
        """Invoke ``claude --bg --permission-mode <mode>`` and parse short id.

        Every spawn carries ``--settings <json>`` naming the worker's own
        ``<cwd>/.cw/tmp`` as TMPDIR/TMP/TEMP (:func:`_worker_settings_args`,
        #4154), right after ``--permission-mode <mode>``. *extra_args* follow
        it, before *prompt*. An empty *prompt* is omitted so the session
        starts idle (tempo=blocked), ready for the user's first message.

        *permission_mode* overrides the default (``"auto"``). Pass ``None``
        to use the default.

        Raises :class:`ClaudeBinaryNotFoundError` when the ``claude``
        executable is missing, a plain :class:`CwError` when *cwd* is missing
        (a per-ticket fault), on a non-zero exit, or on unparseable stdout
        (#2722).
        """
        mode = _DEFAULT_PERMISSION_MODE if permission_mode is None else permission_mode
        cmd = _build_spawn_argv(
            mode=mode,
            extra_args=[*_worker_settings_args(cwd), *(extra_args or [])],
            prompt=prompt,
        )
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=_spawn_clean_env(cwd),
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as exc:
            # Why: subprocess.run raises FileNotFoundError for a missing cwd too,
            # with filename == the cwd. A vanished worktree is a per-ticket
            # fault and must keep charging, so only a missing executable is typed.
            if exc.filename is not None and Path(str(exc.filename)) == cwd:
                msg = f"claude --bg working directory missing: {cwd}"
                raise CwError(msg) from exc
            msg = "claude binary not on PATH; cannot spawn background session"
            raise ClaudeBinaryNotFoundError(msg) from exc
        except subprocess.CalledProcessError as exc:
            stderr_text = (exc.stderr or exc.stdout or "").strip()
            if USAGE_LIMIT_RE.search(stderr_text):
                msg = f"claude --bg failed: usage limit active. {stderr_text}"
                raise _usage_limit_error(msg, exc.stderr or exc.stdout or "") from exc
            if _DISCLAIMER_REJECTION_PATTERN in stderr_text:
                msg = (
                    "claude --bg failed: bypassPermissions disclaimer not accepted."
                    " To fix, run `claude --dangerously-skip-permissions`"
                    " once interactively."
                )
                raise DisclaimerNotAcceptedError(msg) from exc
            msg = (
                f"claude --bg exited {exc.returncode}: "
                f"{(exc.stderr or exc.stdout or '').strip()}"
            )
            raise CwError(msg) from exc

        stdout_clean = _ANSI_CSI_PATTERN.sub("", proc.stdout or "")
        match = _BG_STDOUT_PATTERN.search(stdout_clean)
        if match is None:
            if USAGE_LIMIT_RE.search(stdout_clean):
                msg = (
                    "claude --bg succeeded but usage limit detected"
                    f" in output: {proc.stdout!r}"
                )
                raise _usage_limit_error(msg, proc.stdout or "")
            msg = (
                "claude --bg succeeded but stdout did not contain a "
                f"recognizable session id: {proc.stdout!r}"
            )
            raise CwError(msg)
        return match.group(1)

    @property
    def roster_path(self) -> Path:
        """The ``roster.json`` path this client reads."""
        return self._roster_path

    def list_live_session_short_ids(self) -> set[str]:
        """Read ``roster.json`` and return the set of worker short ids.

        Fails open: an absent, unreadable or malformed roster yields an empty
        set (see :func:`_read_roster_workers`).
        """
        short_ids = self.list_live_session_short_ids_fail_closed()
        return set() if short_ids is None else short_ids

    def list_live_session_short_ids_fail_closed(self) -> set[str] | None:
        """Read ``roster.json``: worker short ids, or None if unreadable.

        An absent roster is an empty set; an unreadable or malformed one is
        ``None`` (logged at WARNING by :func:`_read_roster_workers`).
        """
        workers = _read_roster_workers(self._roster_path)
        if workers is None:
            return None
        return {key for key in workers if isinstance(key, str)}

    def list_live_worker_cwds(self) -> frozenset[Path] | None:
        """Return the ``cwd`` of every roster worker, or None (fail closed).

        An absent roster is an empty frozenset. Any other problem -- an
        unreadable or malformed file, or a worker entry that is not an object
        with a non-empty string ``cwd`` -- is ``None`` (logged at WARNING): a
        worker whose home cannot be determined might be homed on any worktree.

        A thin projection of :meth:`list_live_worker_homes` onto just the
        ``cwd`` half, so the two views can never disagree about what the
        roster says (#2480).
        """
        homes = self.list_live_worker_homes()
        if homes is None:
            return None
        return frozenset(home.cwd for home in homes)

    def list_live_worker_homes(self) -> frozenset[WorkerHome] | None:
        """Return (short id, cwd) for every roster worker, or None (fail closed).

        Same failure semantics as :meth:`list_live_worker_cwds`: an absent
        roster is an empty frozenset; an unreadable or malformed file, or a
        worker entry with no usable non-empty string ``cwd``, is ``None``
        (logged at WARNING). ``pid``/``procStart``/``startedAt`` do NOT fail
        closed: a missing or wrong-typed value is just ``None`` (#2672,
        #2670), and neither does the ``--settings`` TMPDIR (#4154, see
        :func:`_roster_settings_tmpdir`). ``startedAt`` is accepted only as a
        positive ``int`` (not a ``bool``) of epoch milliseconds.
        """
        workers = _read_roster_workers(self._roster_path)
        if workers is None:
            return None
        homes: set[WorkerHome] = set()
        for short_id, entry in workers.items():
            fields: dict[str, object] = entry if isinstance(entry, dict) else {}
            cwd = fields.get("cwd")
            if not isinstance(cwd, str) or not cwd:
                _log.warning(
                    "native daemon roster at %s: worker %s has no usable cwd",
                    self._roster_path,
                    short_id,
                )
                return None
            pid = fields.get("pid")
            proc_start = fields.get("procStart")
            started = fields.get("startedAt")
            homes.add(
                WorkerHome(
                    short_id,
                    Path(cwd),
                    pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
                    proc_start if isinstance(proc_start, str) else None,
                    started
                    if isinstance(started, int)
                    and not isinstance(started, bool)
                    and started > 0
                    else None,
                    _roster_settings_tmpdir(fields),
                )
            )
        return frozenset(homes)

    def stop(self, short_id: str) -> None:
        """Run ``claude stop <short_id>`` swallowing failures.

        Cleanup is best-effort — a missing or already-stopped worker is
        not actionable, and we don't want signal-stop's hook fire to bubble
        an error back into Claude. Failures are logged at WARNING.
        """
        try:
            subprocess.run(
                ["claude", "stop", short_id],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            _log.warning("native daemon: claude stop %s timed out or missing", short_id)


class FakeNativeDaemonClient:
    """In-memory adapter for tests. Records all calls; no real I/O."""

    def __init__(self) -> None:
        self._counter = 0
        self.spawn_calls: list[tuple[Path, str]] = []
        self.spawn_extra_args: list[list[str] | None] = []
        self.spawn_permission_modes: list[str | None] = []
        self.stop_calls: list[str] = []
        self._live: set[str] = set()
        self._cwd_by_id: dict[str, Path] = {}
        # Roster pid/procStart per seeded worker (#2672); absent means None.
        self._pid_by_id: dict[str, int] = {}
        self._proc_start_by_id: dict[str, str] = {}
        self._started_at_ms_by_id: dict[str, int] = {}
        # Roster ``--settings`` TMPDIR per seeded worker (#4154).
        self._settings_tmpdir_by_id: dict[str, str] = {}
        self.raise_usage_limit: bool = False
        self.usage_limit_reset_at: datetime | None = None
        self.raise_unregistered: bool = False
        # Simulates a present-but-unreadable roster for the fail-closed views
        # (list_live_worker_cwds, list_live_session_short_ids_fail_closed).
        self.roster_unreadable: bool = False
        # Nothing reads it; named in fail-closed refusal messages (#2275).
        self.roster_path: Path = _FAKE_ROSTER_PATH

    def spawn_bg(
        self,
        *,
        cwd: Path,
        prompt: str,
        extra_args: list[str] | None = None,
        permission_mode: str | None = None,
    ) -> str:
        """Record call, register a deterministic short id, return it.

        When ``raise_usage_limit`` is True, raises :class:`UsageLimitError`
        before incrementing the counter — so no slot is consumed. The raised
        error carries ``usage_limit_reset_at`` (default None) as its
        ``reset_at``, so threading tests can inject a reset instant directly
        instead of crafting a parseable usage-limit message (#1409).

        When ``raise_unregistered`` is True, returns the short id without
        adding it to the live set — simulating the intermittent flake where
        ``claude --bg`` returns a short id but the supervisor never registers
        the worker in ``roster.json`` (see GitHub issue #520).
        """
        if self.raise_usage_limit:
            msg = "fake: usage limit"
            raise UsageLimitError(msg, reset_at=self.usage_limit_reset_at)
        self._counter += 1
        short_id = f"{self._counter:08x}"
        self.spawn_calls.append((cwd, prompt))
        self.spawn_extra_args.append(extra_args)
        self.spawn_permission_modes.append(permission_mode)
        if not self.raise_unregistered:
            self._live.add(short_id)
            self._cwd_by_id[short_id] = cwd
            # Stamp the spawn instant as the roster does (#2670): freezegun
            # controls the age the leaked-worker sweep measures.
            self._started_at_ms_by_id[short_id] = int(
                datetime.now(UTC).timestamp() * 1000
            )
        return short_id

    def seed_live_worker(
        self,
        cwd: Path,
        *,
        pid: int | None = None,
        proc_start: str | None = None,
        started_at_ms: int | None = None,
        settings_tmpdir: str | None = None,
    ) -> str:
        """Register a live worker homed at *cwd* without a real spawn (#2213).

        Test-only seeding for occupancy tests: registers the worker directly in
        the live set so :meth:`list_live_worker_cwds` reports it, without
        appending to ``spawn_calls`` the way :meth:`spawn_bg` would -- a test
        proving "occupied, so nothing was spawned" must not itself record a
        spawn to make the occupant appear. Returns the short id, for a test
        that also wants to :meth:`stop` it. *pid*/*proc_start* surface on the
        worker's :class:`WorkerHome` (#2672). *started_at_ms* surfaces as the
        roster ``startedAt`` (#2670); the default ``None`` models a worker whose
        age cannot be evidenced, which the leaked-worker sweep spares.
        *settings_tmpdir* surfaces as the roster's ``--settings`` TMPDIR
        (#4154); ``None`` models a worker spawned without it.
        """
        self._counter += 1
        short_id = f"{self._counter:08x}"
        self._live.add(short_id)
        self._cwd_by_id[short_id] = cwd
        if pid is not None:
            self._pid_by_id[short_id] = pid
        if proc_start is not None:
            self._proc_start_by_id[short_id] = proc_start
        if started_at_ms is not None:
            self._started_at_ms_by_id[short_id] = started_at_ms
        if settings_tmpdir is not None:
            self._settings_tmpdir_by_id[short_id] = settings_tmpdir
        return short_id

    def list_live_session_short_ids(self) -> set[str]:
        """Return a copy of the in-memory live set."""
        return set(self._live)

    def list_live_session_short_ids_fail_closed(self) -> set[str] | None:
        """Return a copy of the in-memory live set; None if unreadable."""
        if self.roster_unreadable:
            return None
        return set(self._live)

    def list_live_worker_cwds(self) -> frozenset[Path] | None:
        """Return the spawn cwds of still-live workers; None if unreadable."""
        homes = self.list_live_worker_homes()
        if homes is None:
            return None
        return frozenset(home.cwd for home in homes)

    def list_live_worker_homes(self) -> frozenset[WorkerHome] | None:
        """Return (short id, cwd) of still-live workers; None if unreadable.

        A short id in ``_live`` with no recorded ``_cwd_by_id`` entry -- a
        test that pokes ``_live`` directly rather than going through
        ``spawn_bg``/``seed_live_worker`` -- is treated the same as the real
        client's "entry has no usable cwd": the whole read fails closed
        (``None``) instead of raising ``KeyError``.
        """
        if self.roster_unreadable:
            return None
        homes: set[WorkerHome] = set()
        for short_id in self._live:
            cwd = self._cwd_by_id.get(short_id)
            if cwd is None:
                return None
            homes.add(
                WorkerHome(
                    short_id,
                    cwd,
                    self._pid_by_id.get(short_id),
                    self._proc_start_by_id.get(short_id),
                    self._started_at_ms_by_id.get(short_id),
                    self._settings_tmpdir_by_id.get(short_id),
                )
            )
        return frozenset(homes)

    def stop(self, short_id: str) -> None:
        """Record call and drop from live set (idempotent)."""
        self.stop_calls.append(short_id)
        self._live.discard(short_id)


def _roster_presence_is(
    daemon: NativeDaemonClient, short_id: str, *, present: bool
) -> bool:
    """One roster read: is *short_id*'s presence the *present* being awaited?

    Presence keeps the fail-open read spawn registration has always used: an
    unreadable roster reads as "not registered yet". Absence is read fail
    closed: an unreadable roster never confirms a worker is gone, because the
    caller is about to act on that answer.
    """
    if present:
        return short_id in daemon.list_live_session_short_ids()
    live = daemon.list_live_session_short_ids_fail_closed()
    return live is not None and short_id not in live


def wait_for_roster_presence(
    daemon: NativeDaemonClient,
    short_id: str,
    *,
    present: bool,
    timeout: float,
    interval: float,
) -> bool:
    """Poll the roster until *short_id* is (or is no longer) in it; True iff it was.

    The one bounded roster poller. ``present=True`` confirms a spawn registered
    (``cw.spawn._verify_roster_registration``, #520); ``present=False``
    confirms a stop took effect (#2324), since :meth:`NativeDaemonClient.stop`
    swallows its own failures. Reconcile's mid-turn sweep no longer polls
    (#2549); it confirms from the roster on a later tick.
    Reads at least once, then every *interval* seconds until *timeout*.
    """
    deadline = time.monotonic() + timeout
    while True:
        if _roster_presence_is(daemon, short_id, present=present):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def get_native_daemon_client() -> NativeDaemonClient:
    """Return the active native-daemon client.

    Always returns a :class:`RealNativeDaemonClient` in production. Tests
    inject :class:`FakeNativeDaemonClient` directly via the parameter on
    spawn/reconcile entry points.
    """
    return RealNativeDaemonClient()


def _read_supervisor_state(
    short_id: str, jobs_path: Path | None
) -> dict[str, Any] | None:
    """Parse ``<jobs>/<short_id>/state.json`` into a dict, or None.

    Any read, decode or parse failure, or a non-object payload, yields None.
    ``UnicodeDecodeError`` is caught too: the permission-wait sweep calls this
    inside the reconcile tick, where an undecodable file must not abort it.
    """
    base = jobs_path if jobs_path is not None else _JOBS_PATH
    state_path = base / short_id / "state.json"
    try:
        raw = state_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def read_supervisor_resume_session_id(
    short_id: str, *, jobs_path: Path | None = None
) -> str | None:
    """Return the supervisor's resumeSessionId for *short_id*, or None.

    Reads ``~/.claude/jobs/<short_id>/state.json`` (or *jobs_path*) and
    extracts the ``resumeSessionId`` field. Returns ``None`` when the file
    is absent, unreadable, not valid JSON, or the key is missing — treat
    any of these as "no continuity claim from the supervisor" rather than
    an error. See RFC 0001 Row 8 and GitHub issue #519.
    """
    data = _read_supervisor_state(short_id, jobs_path)
    if data is None:
        return None
    value = data.get("resumeSessionId")
    return value if isinstance(value, str) else None


def read_supervisor_needs(
    short_id: str, *, jobs_path: Path | None = None
) -> str | None:
    """Return the supervisor's ``needs`` string for *short_id*, or None.

    ``needs`` names what a session waits on (for a permission wait, the request
    such as ``approve Entering worktree``). Same file and failure contract as
    :func:`read_supervisor_resume_session_id`; a non-string value is None (#3957).
    """
    data = _read_supervisor_state(short_id, jobs_path)
    if data is None:
        return None
    value = data.get("needs")
    return value if isinstance(value, str) else None
