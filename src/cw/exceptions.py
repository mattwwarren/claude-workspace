"""Exception hierarchy for cw."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from cw._usage_limit_patterns import USAGE_LIMIT_PATTERNS

# ``datetime`` is deliberately imported at RUNTIME above rather than listed here
# (#1409 review round 1): ``parse_usage_limit_reset`` and
# ``UsageLimitError.__init__`` both annotate it, and ``from __future__ import
# annotations`` turns those annotations into strings — so a TYPE_CHECKING-only
# import makes ``typing.get_type_hints()`` on either one raise NameError.
# Sibling modules (``native_daemon``, ``dispatch/loop``) import it
# unconditionally for the same reason.
if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cw.models import Session
    from cw.sprint import AppliedBuildout


# Canonical identities for the state locks.  Keep these in the dependency-light
# lock/error layer so the guard, acquisition helpers, and timeout exceptions
# all use the same names without importing the configuration module.
SESSIONS_LOCK_NAME = "sessions"
DEV_QUEUE_LOCK_NAME = "dev_queue"
CLIENTS_LOCK_NAME = "clients"
CONCURRENCY_OVERRIDE_LOCK_NAME = "concurrency_override"

# Usage-limit detection regex, compiled from the table in
# ``cw._usage_limit_patterns`` (#2220). It matches every observed Claude
# blocking usage-limit wording: "You've hit your session limit", "Usage limit
# reached", "usage limit; resets <time>" and "· limit resets <time>". The
# non-blocking continue/credits notices are deliberately not matched.
#
# The strings come from an external binary and can change without notice, so
# each wording is a data row there with its provenance, not a branch here.
# Reset-bearing rows use lookaheads so ``match.end()`` lands right after
# "limit": ``parse_usage_limit_reset`` applies the companion below at the LAST
# match's end (R5), and a consuming pattern would swallow the "resets" it needs.
#
# Four consumers (native_daemon, queue_peek, reconcile/_shared, tests) depend on
# this broad "detect anything" match, so the reset-time fragment is parsed by the
# separate anchored companion below rather than by adding capture groups here
# (#1409).
USAGE_LIMIT_RE = re.compile(
    "|".join(f"(?:{entry.pattern})" for entry in USAGE_LIMIT_PATTERNS),
    re.IGNORECASE,
)

# Anchored companion to USAGE_LIMIT_RE: the "· resets <time>" fragment that
# follows a matched usage-limit phrase (#1409). Applied with .match() to a short
# window immediately after the detector's match, never searched over whole text.
#
# Hardening notes:
# - Only bounded quantifiers, and none nested, so there is no catastrophic
#   backtracking on adversarial input.
# - Explicit [0-9] rather than \d: int() accepts non-ASCII digits (e.g.
#   Arabic-Indic "٣"), and a reset time written in them is not something we want
#   to guess at.
# - Unicode \s is kept so the NNBSP/NBSP separators Claude renders still match.
# - The optional date prefix is a weekday (``Mon``) or a month-day (``Sep 26,``);
#   the month-day form is the wording a running session's mid-turn limit stop
#   prints (#2324).
USAGE_LIMIT_RESET_RE = re.compile(
    r"\W{0,8}resets\s{1,4}"
    r"(?:(?P<day>mon|tue|wed|thu|fri|sat|sun)[a-z]{0,6}\s{1,4}"
    r"|(?P<month>[a-z]+)\.?"
    r"\s{1,4}(?P<mday>[0-9]{1,2}),?\s{1,4})?"
    r"(?P<hour>[0-9]{1,2})(?::(?P<minute>[0-9]{2}))?\s?(?P<mer>[ap])\.?m\b",
    re.IGNORECASE,
)

_DAYS_PER_WEEK = 7
# Weekday abbreviations in datetime.weekday() order (Monday == 0).
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Accepted month spellings. Keep the token validation explicit so an arbitrary
# suffix cannot be silently accepted by slicing it down to an abbreviation.
_MONTH_ALIASES = {
    alias: month
    for month, aliases in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for alias in aliases
}
# Every accepted reset lies strictly under this far ahead. The time-only and
# weekday forms cannot reach it; a month-day form can name any date, so it is
# held to the same bound rather than trusted.
_MAX_RESET_HORIZON = timedelta(days=_DAYS_PER_WEEK)
_HOURS_PER_MERIDIEM = 12
# Valid 12-hour-clock components. Kept as ranges so the membership tests read as
# domain checks rather than PLR2004 magic-number comparisons.
_MERIDIEM_HOURS = range(1, 13)
_MINUTES = range(60)
# How far past the detector's match the reset fragment may start. Long enough for
# the separator Claude renders ("·", " -- ", a newline) plus the fragment itself;
# short enough that an unrelated later "resets" cannot be picked up.
_USAGE_LIMIT_RESET_SCAN_CHARS = 96
# Only the tail of the input is scanned. Keeps the whole parse linear in a bounded
# amount of work no matter how much output the subprocess produced, and preserves
# last-occurrence-wins (the currently-active limit is the last one printed).
_USAGE_LIMIT_PARSE_MAX_CHARS = 65_536


def parse_usage_limit_reset(text: str, *, now: datetime) -> datetime | None:
    """Return the instant a Claude usage limit resets, or None (#1409).

    **The spawn-time wording is UNVERIFIED against a real capture.** No
    captured ``claude --bg`` usage-limit message exists, and a usage limit
    cannot be induced on demand. The recognised forms and every test fixture
    are derived from *interactive* Claude transcript wording — ``resets
    3:45pm``, ``resets Mon 12:00am``, ``resets 11pm (America/New_York)`` — and,
    for the templates added in #2220, from strings in the installed ``claude``
    binary rather than a captured spawn message. Those templates are anchored
    by lookahead so the anchor ends right after "limit". If the real
    spawn-time text differs, this returns None and dispatch keeps today's flat
    ``usage_limit_backoff_seconds`` back-off.

    *now* MUST be timezone-aware; production passes the host-local clock via
    ``native_daemon._local_now()`` (``datetime.now(_host_timezone())``), a real
    :class:`~zoneinfo.ZoneInfo` rather than a frozen offset, so the DST
    transition table is consulted at resolution time (review round 2). A naive
    *now* yields None rather than raising — this function is total by
    construction, since it runs on untrusted subprocess output at a spawn
    failure.

    Resolution rules (from the #1344 comment history, as narrowed for the
    spawn path):

    - **R1** — a bare wall-clock time is read in *now*'s own timezone and any
      trailing annotation (``(America/New_York)``, ``ET``) is ignored. The
      offset is resolved at the CANDIDATE's date, not at *now*'s, so pass a
      *now* whose ``tzinfo`` carries the zone's DST rules (a
      :class:`~zoneinfo.ZoneInfo`, as ``native_daemon._local_now`` supplies) —
      a fixed-offset *now* silently freezes today's offset onto a reset that
      may sit on the other side of a transition.
    - **R2** — a time-only form that has already passed yields None; it never
      rolls forward to tomorrow.
    - **R3, deliberately inverted** — a weekday form naming *today* at a time
      that has already passed also yields None. The literal R3 reading
      (~zero back-off) would make every 30s tick re-claim and re-revert the
      task, charging ``unproductive_attempts`` until the attempt ceiling
      parks it minutes later.
    - **R5** — the LAST usage-limit phrase in *text* is the anchor.
    - **Month-day** (#2324) — ``resets Sep 26, 11pm``, the wording a running
      session's mid-turn stop prints, names that date in *now*'s year (the
      next year once it has passed, for a reset read across New Year). R1
      applies unchanged: the wall clock is read in *now*'s zone, not the
      annotation's. A date 7 days or more away yields None.

    The result is always strictly future, structurally under 7 days out, and
    returned as an aware UTC instant (the ``usage_limited_until`` sidecar
    compares against ``datetime.now(UTC)``, and a naive value would be
    silently dropped there).
    """
    if now.utcoffset() is None:
        return None
    tail = text[-_USAGE_LIMIT_PARSE_MAX_CHARS:]
    # R5: the last limit phrase is the currently-active one. finditer over the
    # capped tail is linear, and the window handed to the anchored companion
    # regex below is a fixed 96 characters.
    anchors = list(USAGE_LIMIT_RE.finditer(tail))
    if not anchors:
        return None
    end = anchors[-1].end()
    fragment = USAGE_LIMIT_RESET_RE.match(
        tail[end : end + _USAGE_LIMIT_RESET_SCAN_CHARS]
    )
    if fragment is None:
        return None
    return _resolve_reset_candidate(fragment, now=now)


def _resolve_reset_candidate(
    fragment: re.Match[str], *, now: datetime
) -> datetime | None:
    """Turn a matched ``resets <time>`` fragment into an aware UTC instant.

    Split out of :func:`parse_usage_limit_reset` to keep both functions inside
    the PLR0911 return budget. Returns None for any component out of range, for
    any candidate that is not strictly in the future, and for any candidate
    :data:`_MAX_RESET_HORIZON` or further out.
    """
    hour = int(fragment["hour"])
    minute = int(fragment["minute"]) if fragment["minute"] else 0
    if hour not in _MERIDIEM_HOURS or minute not in _MINUTES:
        return None
    hour24 = hour % _HOURS_PER_MERIDIEM
    if fragment["mer"].lower() == "p":
        hour24 += _HOURS_PER_MERIDIEM

    candidate = _reset_candidate_on_named_date(
        fragment, now.replace(hour=hour24, minute=minute, second=0, microsecond=0)
    )
    if candidate is None:
        return None
    # fold is applied AFTER the date shift because timedelta arithmetic
    # resets it to 0. fold=1 selects the SECOND pass through an ambiguous wall
    # clock (the repeated hour on a fall-back day) -- the later instant, so the
    # spawn gate never reopens before the limit actually lifts. It has no
    # effect on an unambiguous time. On the other transition a named wall clock
    # inside the spring-forward gap does not exist at all; fold=1 then resolves
    # it with the post-transition offset, i.e. the EARLIER of the two readings,
    # which can only shorten the window (safe, and self-correcting on re-hit).
    candidate = candidate.replace(fold=1)
    # One check covers the time-only already-passed case (R2), the
    # weekday-names-today already-passed case (inverted R3), and a month-day
    # already passed this year; a positive weekday delta is always in the
    # future, so nothing else can reach here past.
    if candidate <= now or candidate - now >= _MAX_RESET_HORIZON:
        return None
    return candidate.astimezone(UTC)


def _reset_candidate_on_named_date(
    fragment: re.Match[str], today_at: datetime
) -> datetime | None:
    """Move *today_at* (the reset's wall clock, today) onto the named date.

    A weekday names the next such day (today included). A month-day names that
    date in the current year, or the next year when it has already passed --
    so ``resets Jan 2`` read on Dec 30 lands in January; the horizon check in
    :func:`_resolve_reset_candidate` rejects any other far-off roll. Returns
    None for an impossible month-day such as ``Feb 30``. No named date leaves
    *today_at* unchanged.
    """
    day = fragment["day"]
    if day is not None:
        delta = (_WEEKDAYS.index(day.lower()) - today_at.weekday()) % _DAYS_PER_WEEK
        return today_at + timedelta(days=delta)
    month = fragment["month"]
    if month is None:
        return today_at
    month_number = _MONTH_ALIASES.get(month.lower())
    if month_number is None:
        return None
    try:
        candidate = today_at.replace(
            month=month_number,
            day=int(fragment["mday"]),
        )
        if candidate.date() < today_at.date():
            candidate = candidate.replace(year=candidate.year + 1)
    except ValueError:
        return None
    return candidate


class CwError(Exception):
    """Base exception for all cw errors."""

    __slots__ = ()


class WorktreeError(CwError):
    """Error from git worktree operations."""

    __slots__ = ()


class MissingWorkspaceError(WorktreeError):
    """Raised when a client's workspace directory does not exist.

    This is a config-hygiene condition (stale/misconfigured entry), not a git
    operation failure. Callers should treat it as a soft skip rather than an
    error that contributes to exit-1 semantics.
    """

    __slots__ = ()


class GitTimeoutError(WorktreeError):
    """A bounded read-only git call (``fetch`` / ``ls-remote``) ran out of time (#2910).

    Raised by ``cw.worktree._git._run_git`` when ``subprocess.run`` kills git
    at its timeout. Only the dispatch tick's fetch gate passes a timeout, and
    every caller degrades on this error (freshness unknown, a friction note) and
    never sets a disposition, parks or reverts a row (ADR-0014).
    """

    __slots__ = ()


class FetchSkippedError(GitTimeoutError):
    """The tick's fetch gate declined to start a read-only git call (#2910).

    The tick's fetch budget is spent, or the client is backing off after a
    fetch timeout. A subclass of :class:`GitTimeoutError` so callers degrade
    exactly as they do for an expiry.
    """

    __slots__ = ()


class StaleWorktreeError(WorktreeError):
    """A pre-existing worktree is checked out on a branch other than requested.

    Raised only by ``create_worktree``'s idempotent-reuse guard (#404). Kept
    distinct from the base :class:`WorktreeError` so the dispatch loop can
    force-remove the stale tree and let the task retry — without conflating it
    with other git failures (notably the main-checkout guard) that must never
    trigger a removal.
    """

    __slots__ = ()


class BranchHeldByWorktreeError(WorktreeError):
    """``create_worktree`` found the requested branch already checked out in
    another worktree (git's "already used by worktree at '<path>'" fatal).

    Most often an orphaned harness ``Agent(isolation="worktree")`` workspace
    left behind at a path (e.g. under ``.claude/worktrees/agent-<id>``) that
    cw's own GC never scans, because it carries no ``Session``/``TicketTask``
    row for cw to recognize as live (#2017). This is a refusal + diagnostic
    report, not a removal (#2034) — the holder is never touched, since cw
    cannot tell whether it is still in use.
    """

    __slots__ = ("holder_path",)

    def __init__(self, message: str, *, holder_path: Path) -> None:
        super().__init__(message)
        self.holder_path = holder_path


class UnknownClientError(CwError):
    """A client name is not in ``clients.yaml`` (#2662).

    Raised only by ``cw.config._lookup_client``. A subclass of ``CwError``
    with the same message as before, so every existing ``except CwError`` is
    unaffected. It carries ``name`` (the requested client) and ``available``
    (the configured client names, sorted) so a caller can tell an unknown
    name apart from an unreadable or invalid ``clients.yaml`` by type, not by
    message. An empty ``available`` means no clients are configured at all.
    """

    __slots__ = ("available", "name")

    def __init__(self, message: str, *, name: str, available: tuple[str, ...]) -> None:
        super().__init__(message)
        self.name = name
        self.available = available


class WorktreeOccupiedError(WorktreeError):
    """``create_worktree`` refused to hand back a worktree another worker may be using.

    Raised only by ``create_worktree``'s reuse refresh (a non-``None``
    ``refresh`` options object, #2213, #2238) when a live cw session in
    persisted state, a live daemon-roster worker, or an INDETERMINATE read of
    either (fail closed) is homed on the worktree. It carries the two facts a
    handler needs: ``path`` (the worktree) and ``reason`` (which occupant, or
    that occupancy could not be ruled out).

    It is an exception rather than a return value so a caller cannot get it
    wrong by forgetting to look: an ignored boolean or report field lets a spawn
    path carry on into an occupied tree (the dispatch claim path did exactly
    that). Every caller that would spawn into, dispatch against, or mutate the
    worktree must abort.

    It is deliberately NOT a :class:`StaleWorktreeError`. The dispatch claim path
    force-removes a stale worktree on that branch; an occupied one must never be
    removed, only left for a later attempt. A tree that is merely dirty, diverged
    or behind is NOT this error: that is "not refreshed", and the tree is the
    caller's to use as it is.
    """

    __slots__ = ("path", "reason")

    def __init__(self, message: str, *, path: Path, reason: str) -> None:
        super().__init__(message)
        self.path = path
        self.reason = reason


class WorktreeSetupError(CwError):
    """A client's ``worktree_setup`` command failed or could not run (#4445).

    Deliberately not a :class:`WorktreeError`: the lane circuit breaker counts
    those, and this failure parks its one row instead. The message is stamped
    as the park's breadcrumbs, so it never carries command output.
    """

    __slots__ = ()


class WorktreeSetupClaimLostError(CwError):
    """The row was cancelled or claimed again while ``worktree_setup`` ran (#4445).

    Another process owns the row's state now, so the dispatch claim path spawns
    nothing and leaves the row as it is.
    """

    __slots__ = ()


class HookContextConflictError(CwError):
    """Hook-context injection refused to overwrite a worktree's existing state.

    The existing
    ``.claude/cw-context.json`` references a session that is still
    non-terminal in cw state, so its hook context must not be stolen
    (issue #427 fix 2).

    The exception supplies ``conflicting_session_id`` — the id of the session
    that blocks the reuse. The dispatch claim path stamps it onto the owning
    task so concierge recipe 1 can refuse to requeue a row it already proved
    cannot spawn until that session is closed (GitHub #1674).

    ``genuinely_live`` (#2077) is True only when the
    raise site independently corroborated the conflicting session's liveness
    via :func:`cw.worktree.live_home_reason` (a live session or daemon worker
    is actually homed on the worktree), not merely its non-terminal status in
    cw state. The dispatch claim path releases such a conflict without
    charging a spawn error -- it resolves on its own once that session
    finishes. Reason 1 never sets it True.
    """

    __slots__ = ("conflicting_session_id", "genuinely_live")

    def __init__(
        self,
        message: str,
        *,
        conflicting_session_id: str | None = None,
        genuinely_live: bool = False,
    ) -> None:
        super().__init__(message)
        self.conflicting_session_id = conflicting_session_id
        self.genuinely_live = genuinely_live


class RemoteRefUnresolvedError(CwError):
    """No remote ref could be verified for a fix-loop branch (GitHub #2209).

    Raised by :func:`cw.reconcile.review_recipes.fix_agent.dispatch_fix_agent`
    when no candidate in its reported/upstream/templated ladder has a tip equal
    to the worktree's HEAD — either because nothing resolves at all, or because
    every ref that does resolve is stale.

    A typed subclass so ``cw.reconcile.fix_dispatch`` can discriminate this one
    class without matching message text: every other ``CwError`` keeps the
    generic clear-the-handoff-and-revert path, while this one parks the row
    BLOCKED_ON_USER with the action list retained. The split matters because
    since #2075 the generic path charges no attempt, so a ref that can never
    resolve would otherwise loop review -> failed dispatch -> review forever.
    """

    __slots__ = ()


class BaseMergeConflictError(CwError):
    """Merging the base branch into a fix-loop branch would conflict.

    Raised by ``cw.reconcile.review_recipes.fix_agent._probe_default_merge``
    when ``origin/<base>`` conflicts with the worktree. Nothing is merged. A
    typed subclass so ``cw.reconcile.fix_dispatch`` parks the row
    ``fix_dispatch_merge_conflict`` instead of the generic clear-and-revert.
    """

    __slots__ = ()


class DisclaimerNotAcceptedError(CwError):
    """Raised when ``claude --bg`` fails because the user has not accepted
    the bypass-permissions disclaimer.

    Detection: the substring ``"requires accepting the disclaimer first"`` is
    present in ``CalledProcessError.stderr``. Verified against the live
    ``claude`` binary at version 2.1.150 via ``strings`` — the full stderr line
    emitted by that binary is::

        --bg with bypassPermissions requires accepting the disclaimer first.
        Run `claude --dangerously-skip-permissions` once interactively.

    Remediation: run ``claude --dangerously-skip-permissions`` once interactively
    to accept the disclaimer (persisted to ``~/.claude/settings.json`` as
    ``skipDangerousModePermissionPrompt: true``).
    """

    __slots__ = ()


class ClaudeBinaryNotFoundError(CwError):
    """Raised when ``claude --bg`` cannot start: the ``claude`` binary is missing.

    ``RealNativeDaemonClient.spawn_bg`` raises this when ``subprocess.run``
    reports ``FileNotFoundError`` for the executable itself. That is a
    host-level fault, never the ticket's, so
    ``cw.dispatch.claim.spawn._INFRA_SPAWN_ERRORS`` does not charge
    ``unproductive_attempts`` for it (#2695, #2722). The spawn-error backoff,
    ``spawn_error_count`` and the lane circuit breaker still apply.

    A pure ``CwError`` (not also an ``OSError``) so every existing
    ``except CwError`` handler behaves as before. A non-zero ``claude --bg``
    exit or an unparseable session id stays a plain ``CwError`` on purpose:
    charging bounds a deterministic per-ticket failure.
    """

    __slots__ = ()


class LaneMoveError(CwError):
    """Raised when a ticket cannot be moved or reprioritized due to its status."""

    __slots__ = ()


class LaneNotFoundError(CwError):
    """Raised when a target lane is not declared for the client."""

    __slots__ = ()


class CodexLegacyRecoveryMarkerError(CwError):
    """The ``cw codex migrate-legacy`` marker file is corrupt (#2389).

    Raised by :func:`cw.codex_legacy_recovery.load_codex_legacy_marker` when
    the marker is not valid JSON or fails its schema. A hard error on
    purpose: reading a corrupt marker as "absent" would re-run recovery over
    sessions it already acted on, and reading it as "complete" would let B2
    retire the boot sweep with legacy sessions still live. The message names
    the file so the operator can inspect it.
    """

    __slots__ = ()


class ConfigValidationError(CwError):
    """A config-facing Pydantic model (``ClientConfig``, ``OrchestratorConfig``,
    etc.) failed validation while loading ``clients.yaml`` or
    ``orchestrator.yaml`` (GitHub #1200).

    Raised by :func:`cw.config.load_clients` and
    :func:`cw.config.load_orchestrator_config`, wrapping the underlying
    ``pydantic.ValidationError`` so callers (the CLI boundary's
    ``handle_errors``, the dispatch loop's guarded config reload, ``cw
    doctor``'s loader-failure checks) can catch one ``CwError`` subclass
    instead of reaching across the pydantic import boundary. The message
    names the offending file and, via the wrapped pydantic error text, the
    specific field/key that failed -- e.g. an ``extra="forbid"`` rejection of
    a typo'd config key. It is also raised when either file is not valid
    UTF-8, with a fixed message that never includes file bytes (#2554).
    """

    __slots__ = ()


class UsageLimitError(CwError):
    """Raised when ``claude --bg`` fails because a fleet-wide usage limit is active.

    Detection: output matches :data:`USAGE_LIMIT_RE`. Both spawn-time
    (``CalledProcessError`` path) and post-spawn (stdout without session ID) paths
    raise this error.

    Back-off: callers (dispatch loop) set a ``usage_limited_until`` window and skip
    further spawns until it elapses. See :func:`cw.dispatch.run_dispatch_loop`.

    ``reset_at`` carries the instant the limit lifts, when the spawn-time output
    named one that :func:`parse_usage_limit_reset` could resolve (#1409). It is
    parsed once at the raise site in ``cw.native_daemon``, from the RAW
    subprocess text rather than from ``message`` (the stdout branch embeds a
    ``repr()``). It stays None whenever the text carried no resolvable reset,
    which is the signal for the dispatch loop to fall back to the flat
    ``usage_limit_backoff_seconds`` window. Keyword-only and defaulted, so every
    pre-existing message-only raiser stays valid.
    """

    __slots__ = ("reset_at",)

    def __init__(self, message: str, *, reset_at: datetime | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class SpawnUnregisteredError(CwError):
    """Raised when a spawned worker never appears in the daemon roster.

    After ``claude --bg`` returns a short session id, cw polls the daemon
    roster to verify the supervisor actually adopted the worker. When the id
    is absent after the polling window elapses, this error is raised instead
    of leaving a phantom RUNNING session for reconcile to find: under the
    default ``reap_policy: signal_only`` that only proposes a reap and parks
    the task for the operator.

    The caller (dispatch loop) handles it the same as any broad spawn
    failure: revert the task to PENDING for retry. A distinct
    ``SESSION_SPAWN_UNREGISTERED`` event is emitted before the raise so the
    failure is diagnosable in the event inbox.
    """

    __slots__ = ()


class WorkerLaunchedError(CwError):
    """A spawn step failed AFTER the worker was launched (#2502, #2592).

    Raised by :func:`cw.spawn.spawn_create_impl` when anything after
    ``daemon.spawn_bg`` returned fails: the cw session-id lookup from the
    transcript, the parent lookup, or the ``sessions.json`` write.
    :class:`SpawnUnregisteredError` is the one exception: it stays a backend
    failure. Also raised by the fire-and-forget spawn skeleton
    (``cw.executor.core``, codex and opencode; formerly aider too) when reading the
    launched process's start time or storing its liveness handle fails
    (#2592). The worker is live when this is raised, so it is the opposite of
    that error and of :class:`DisclaimerNotAcceptedError`, which both mean no
    usable worker exists.

    Contract for every caller: a worker exists. Adopt it (record
    ``session_id`` wherever a successful spawn would have been recorded), never
    spawn it again, and never count this as a backend failure (no spawn-error
    backoff, no lane circuit-breaker increment). The raise site has already
    paged ``session.needs_attention``. An unrecorded daemon worker is stopped
    by the leaked-worker sweep, not by the caller. A fire-and-forget local
    process is NOT swept: the operator acts as the page directs.

    ``session_id`` is the cw session id the worker was launched under; it may
    be absent from ``sessions.json`` when the state write was what failed.
    ``surface_ref`` is the daemon short id, or ``None`` for a fire-and-forget
    local process, whose liveness handle is ``Session.local_liveness``. The
    message embeds the original error's text so a caller that only logs
    ``str(exc)`` still shows the cause.
    """

    __slots__ = ("session_id", "surface_ref")

    def __init__(
        self, message: str, *, session_id: str, surface_ref: str | None
    ) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.surface_ref = surface_ref


class ApproveGateError(CwError):
    """Raised when a ticket cannot be approved because it is not at an approval gate."""

    __slots__ = ()


class AmbiguousSessionIdentifierError(CwError):
    """A session *name* matched more than one session (#2237).

    Raised by :meth:`cw.models.CwState.find_by_name_or_id`. ``Session.name``
    (``client/label``) repeats across retries by design, so resolving it to
    one arbitrary row (the newest in one caller, the oldest in another) once
    let a recovery command act on a terminal sibling while the live session
    kept its slot. The message lists every candidate as
    ``<id>  <status>  started <started_at>`` and tells the operator to pass
    an id, which is unique by construction.
    """

    __slots__ = ("candidates", "identifier")

    def __init__(self, identifier: str, candidates: Sequence[Session]) -> None:
        lines = [
            f"Session name {identifier!r} matches {len(candidates)} sessions:",
            *(
                f"  {s.id}  {s.status.value}  started {s.started_at.isoformat()}"
                for s in candidates
            ),
            "pass an id to choose",
        ]
        super().__init__("\n".join(lines))
        self.identifier = identifier
        self.candidates = tuple(candidates)


class SessionCallerError(CwError):
    """The process asking for a session's inbox is not provably that session (#4606).

    ``code`` is the stable reason the MCP tools return as ``error``; ``detail``
    is the sentence shown beside it and never carries message content.
    """

    __slots__ = ("code", "detail")

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class UnknownInboxMessageError(CwError):
    """An acknowledgement named a message id the session's inbox does not hold."""

    __slots__ = ()


class DuplicatedHunkError(CwError):
    """The same hunk appears twice for the same file in a consolidate payload.

    Raised by ``cw.cli.review._diff_integrity._check_no_duplicate_hunks``
    (#1924). A hand-assembled envelope whose ``diff`` was reconstructed from
    memory can repeat a hunk verbatim; the matcher then validates evidence
    against a diff that no commit ever produced. Distinct files carrying
    byte-identical hunk text are legitimate and never raise — the file path is
    part of the duplicate key.
    """

    __slots__ = ()


class PlaceholderDiffError(CwError):
    """A consolidate payload's ``diff`` never carried a real diff.

    Raised by ``cw.cli.review._diff_integrity._check_not_placeholder_diff``
    (#1924) for an unresolved template token (``<diff here>``,
    ``<insert diff>``, ``...``) or for text too short to be a diff that also
    carries no ``diff --git`` header. Deliberately narrow, mirroring
    ``cw.auto_dev_result.parse._is_placeholder_sentinel_text``: silently
    accepting a real diff matters more than catching every possible stub.
    """

    __slots__ = ()


class DiffBaseMismatchError(CwError):
    """A payload's ``diff`` is not the real diff for its base.

    Raised by ``cw.cli.review._diff_integrity._check_diff_matches_base``
    (#1924) when ``cw review consolidate --base <ref>`` or
    ``cw review verify-fixes --base <ref>`` (#1988) finds that the payload's
    diff text differs from
    ``git diff --no-color <base>...<reviewed_sha>``, or when that git
    invocation itself fails (an unresolvable ref).
    """

    __slots__ = ()


class DocumentsFromReadError(CwError):
    """A ``--documents-from`` source could not be read into documents.

    Raised by ``cw.cli.review.consolidate._resolve_documents_from_files`` and
    ``._load_reviewer_document`` (#1924) when the source path's parent does not
    exist, or when a matched file is unreadable, is not JSON, or does not
    validate as a ``ReviewerFindingsDocument``. The message always names the
    offending path so the operator can fix that one file rather than guess.
    """

    __slots__ = ()


class PlanReadError(CwError):
    """A ``cw review consolidate --plan`` source could not be read (#2101).

    Raised by ``cw.cli.review.consolidate._load_planned_files`` when the named
    plan file cannot be read from disk. Mirrors ``DocumentsFromReadError``'s
    shape for a different CLI option — the message always names the offending
    path.
    """

    __slots__ = ()


class EmitValidationError(CwError):
    """Raised by emit_result_locked() when the payload fails AutoDevResult
    validation. Carries the formatted field-error lines (see _format_errors
    in cw.result) so the cw result emit CLI wrapper can reproduce the
    existing 'field.path: message' stderr lines byte-identically without
    reaching back across the pydantic import boundary.
    """

    __slots__ = ("errors",)

    def __init__(self, message: str, *, errors: list[str]) -> None:
        super().__init__(message)
        self.errors = errors


class PlanDraftBindingError(CwError):
    """``cw result emit`` could not bind a claimed ``plan_draft_fingerprint``
    to a plan draft on disk (#2382): the payload claimed a draft but none
    exists at the resolved path, or the file could not be read. Carries the
    operator-facing message; nothing has been written when it is raised.
    """

    __slots__ = ()


class EmitSessionNotFoundError(CwError):
    """Raised by emit_result_locked() when the resolved session_id has no
    matching session in state. Carries the session id so callers (the CLI
    wrapper) can reconstruct the "Session '<id>' not found; no state was
    modified." message without re-deriving it.
    """

    __slots__ = ("session_id",)

    def __init__(self, message: str, *, session_id: str) -> None:
        super().__init__(message)
        self.session_id = session_id


class RequeueStateError(CwError):
    """Raised when a ticket cannot be requeued because it is not BLOCKED_ON_USER."""

    __slots__ = ()


class RequeueStageError(CwError):
    """Raised when requeue would regress a ticket to an earlier stage."""

    __slots__ = ()


class RequeueLiveSessionError(CwError):
    """Raised when a requeue is refused because a daemon-live session still
    exists for the ticket, or cannot be ruled out (GitHub #2275).

    Carries the live session ids (``Session.id``) as structured data, mirroring
    ``EmitSessionNotFoundError``'s shape, so a downstream catcher (auto_fix_ci's
    ``PR_ACTION_FAILED`` payload) does not have to re-parse the message.
    """

    __slots__ = ("session_ids",)

    def __init__(self, message: str, *, session_ids: tuple[str, ...]) -> None:
        super().__init__(message)
        self.session_ids = session_ids


class RequeueRosterUnreadableError(RequeueLiveSessionError):
    """Raised when a requeue is refused because the daemon roster at
    ``roster_path`` is unreadable or malformed, so a live session for the
    ticket cannot be ruled out (GitHub #2275, fail closed like #2213).

    A ``RequeueLiveSessionError`` subclass so every existing live-session
    catcher (CLI, ``drain``, ``auto_fix_ci``'s latch rollback) inherits the
    refusal; ``classify_requeue_live_session_error`` tags it distinctly.
    ``session_ids`` is always empty: no session is known to be live.
    """

    __slots__ = ("roster_path",)

    def __init__(self, message: str, *, roster_path: Path) -> None:
        super().__init__(message, session_ids=())
        self.roster_path = roster_path


class UnblockStateError(CwError):
    """Raised when a ticket cannot be unblocked because it is not park-marked."""

    __slots__ = ()


class DispatchServeError(CwError):
    """Raised when the dispatch supervisor exhausts its restart budget.

    Raised instead of ``sys.exit`` so the CLI boundary (``handle_errors``)
    owns the process-exit decision and programmatic callers get a catchable
    signal rather than a hard process kill.
    """

    __slots__ = ()


class VersionDriftError(DispatchServeError):
    """Raised when the dispatch loop detects it is running stale code.

    Caught by :func:`run_dispatch_serve` to trigger a clean restart without
    counting toward the crash cap — a version reload is intentional, not a
    crash. A supervised child (#3726) converts it to exit 75.
    """

    __slots__ = ()


class DispatchLoopLockedError(CwError):
    """Raised when a dispatch loop is launched while another already holds the
    process-lifetime singleton lock (GitHub #1362).

    ``run_dispatch_loop`` acquires an advisory, non-blocking ``fcntl.flock``
    over ``DISPATCH_LOOP_LOCK`` at entry. A second launch (via ``cw dev-queue
    run`` or ``cw dev-queue serve``, including ``run --once``) fails fast with
    this error, whose message names the holding process's PID and normalized
    command so the operator can stop it or re-launch with ``--force``. A plain
    :class:`CwError` subclass — deliberately NOT a :class:`DispatchServeError`
    — so :func:`run_dispatch_serve` re-raises it immediately instead of
    swallowing it into its crash-restart/backoff loop.
    """

    __slots__ = ()


class RfcContractError(CwError):
    """An RFC does not satisfy the buildout input contract.

    Raised by :func:`cw.sprint.parse_rfc` when a required section or ticket
    field is absent, or when a ticket cites a decision/ticket/epic that the RFC
    does not define. The message always names the exact defect (e.g. "missing
    section: ## Tickets") so the operator can fix the RFC rather than guess.
    """

    __slots__ = ()


class SprintApplyError(CwError):
    """Raised when :func:`cw.sprint.apply_plan` cannot complete a `gh`
    issue-creation pass — any milestone/epic/ticket lookup or create call
    that reports failure (``ok=False`` or a ``None`` return).

    Carries the partial ``AppliedBuildout`` state accumulated before the
    failure via ``applied``, so the operator can see exactly what was already
    created or skipped and re-run ``cw sprint apply`` to resume rather than
    starting over (creation is idempotent by title). The type is only
    available under ``TYPE_CHECKING`` — ``cw.sprint`` imports from
    ``cw.exceptions``, so importing ``AppliedBuildout`` at runtime here would
    cycle; the annotation is deferred (``from __future__ import annotations``)
    so this never executes at import time.
    """

    __slots__ = ("applied",)

    def __init__(self, message: str, *, applied: AppliedBuildout | None = None) -> None:
        super().__init__(message)
        self.applied = applied


class CwLockReentrancyError(CwError):
    """Raised when a guarded state-file lock is re-entered by the thread holding it.

    Every lock wrapped in :func:`cw._lock_guard.lock_guard` (ADR-0019) is a
    per-open-fd ``fcntl.flock``, which is not reentrant: a second acquisition
    by the same thread opens a fresh fd and blocks forever in ``flock()``
    against the fd the outer acquisition holds (GitHub #1228, the review-recipe
    act phase re-entering ``reconcile()`` from inside its own locked body). The
    guard checks a thread-local held stack before any ``open()`` or ``flock()``
    syscall and raises this instead, so the hang becomes a catchable error.
    The review-recipe dispatchers (``_dispatch_auto_fix_ci``,
    ``_dispatch_address_review``) no longer re-enter: #1229 moved them to run
    after ``reconcile()`` releases ``sessions_lock``, so for them this guard is
    a backstop, not a live path. ``_reconcile_usage_limited`` still tolerates
    it: it wraps ``reconcile()`` in a broad ``except Exception``, so a
    re-entry there is logged rather than fatal. Another thread waiting on the
    same lock is not a re-entry and still blocks. Carries the logical
    ``lock_name``, the lock ``path`` and ``held``, the thread's held lock
    names, outermost first.
    """

    __slots__ = ("held", "lock_name", "path")

    def __init__(
        self, message: str, *, lock_name: str, path: Path, held: tuple[str, ...]
    ) -> None:
        super().__init__(message)
        self.lock_name = lock_name
        self.path = path
        self.held = held


class CwLockOrderError(CwError):
    """Raised when a guarded lock is acquired against the ADR-0019 hierarchy.

    Locks are ranked ``SESSIONS`` < ``STATE`` < ``LEAF`` and a thread must
    acquire them in non-decreasing rank; nothing may be acquired while a leaf
    lock (an event inbox, a session inbox, a history file) is held. Raised by
    :func:`cw._lock_guard.lock_guard` only when ``CW_LOCK_DEBUG=1`` (the test
    suite sets it); with the variable unset the guard logs a WARNING and
    proceeds. Carries ``lock_name``, ``path`` and ``rank_name`` of the lock
    being acquired and ``held``, the thread's held lock names, outermost first.
    """

    __slots__ = ("held", "lock_name", "path", "rank_name")

    def __init__(
        self,
        message: str,
        *,
        lock_name: str,
        path: Path,
        rank_name: str,
        held: tuple[str, ...],
    ) -> None:
        super().__init__(message)
        self.lock_name = lock_name
        self.path = path
        self.rank_name = rank_name
        self.held = held


class LockTimeoutError(CwError):
    """Raised when a bounded state-lock acquisition cannot take the lock in time.

    The opt-in ``bounded=True`` mode of the sessions, dev_queue, clients and
    concurrency_override locks polls for up to ``CW_SESSIONS_LOCK_TIMEOUT_S``
    and then raises this rather than hanging behind a stuck holder (GitHub
    #2491, #2501). The default unbounded acquisition blocks and never raises
    it. The message is operator-facing and names the lock; ``lock_name``,
    ``lock_path`` and ``waited_s`` (the wait of THIS acquisition only) are
    carried for callers that log structured fields. The sessions lock raises
    the :class:`SessionsLockTimeoutError` subclass.
    """

    __slots__ = ("lock_name", "lock_path", "waited_s")

    def __init__(
        self, message: str, *, lock_name: str, lock_path: Path, waited_s: float
    ) -> None:
        super().__init__(message)
        self.lock_name = lock_name
        self.lock_path = lock_path
        self.waited_s = waited_s


class SessionsLockTimeoutError(LockTimeoutError):
    """Raised when a bounded ``sessions_lock`` cannot acquire the lock in time.

    Only ``sessions_lock(bounded=True)`` (and ``mutate_state(..., bounded=True)``)
    raise this; the default unbounded acquisition blocks and never raises it.
    Another process (typically ``cw dev-queue serve``, mid-reconcile) held the
    advisory flock past the ``CW_SESSIONS_LOCK_TIMEOUT_S`` wait (GitHub #2491).
    Before the bound existed the blocked caller hung indefinitely, which also
    blocked the documented recovery command ``cw spawn close``.
    The message is operator-facing: it names the lock path and the wait, says
    how to find the holder (``lsof``; the lock file records no PID), and what
    to do if the holder is wedged or merely slow. Carries ``lock_path`` and
    ``waited_s`` for callers that log structured fields; ``lock_name`` is
    always ``"sessions"``.
    """

    __slots__ = ()

    def __init__(self, message: str, *, lock_path: Path, waited_s: float) -> None:
        super().__init__(
            message,
            lock_name=SESSIONS_LOCK_NAME,
            lock_path=lock_path,
            waited_s=waited_s,
        )


class ClaimTierArmingError(CwError):
    """Raised when the ledger's claim tier is armed with drift-checking off.

    The codex review ledger's claim-match suppression tier resolved enabled
    for a task whose ``disposition_drift_check_enabled`` resolved ``False``
    (GitHub #2232). Drift-checking is what keeps a stale settle from silently
    suppressing a re-raised finding; arming the fuzzy tier without it removes
    that protection with no visible symptom, which is the exact failure mode
    ADR-0016 named as the reason a rollback and a drift signal are
    preconditions for ever arming the tier at all.

    Raised by :func:`cw.codex_background._run_codex_review_and_complete`, at
    the same point the claim tier's own enabling is resolved — the one place
    both values are in hand for the same task and lane. It reaches the
    operator through that daemon thread's existing ``_log.exception`` path
    rather than a dedicated blocked reason, the same as every other
    misconfiguration-shaped exception its broad ``except Exception:`` already
    catches. Deliberately narrow: this is one cross-field refusal, not a
    general config-validation framework. ``ConfigValidationError`` would be
    the wrong type — that one wraps a ``pydantic.ValidationError`` at LOAD
    time, and both config files loaded cleanly here.
    """

    __slots__ = ()


class AdoptionRefusedError(CwError):
    """Raised when ``cw dev-queue add --adopt-pr`` must refuse an adoption.

    RFC 0016 R7: the intake refusals (gh unreadable, fork PR, a PR that is
    not OPEN, a head branch failing the charset) and the live-row conflict
    check inside ``add_ticket``'s lock (the PR or its branch already carried
    by a live row, or an existing ``(client, ticket_id)`` row) all raise this.
    A refusal writes no row; the message names what to fix.
    """

    __slots__ = ()
