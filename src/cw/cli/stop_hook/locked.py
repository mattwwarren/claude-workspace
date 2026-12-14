"""The Stop hook's ``sessions_lock`` window.

:func:`_resolve_stop_under_lock` is the only place the Stop hook takes
``sessions_lock``: the whole ``with sessions_lock():`` block -- session
lookup, idempotency and stale-hook guards, the USER-origin IDLE mark
(:func:`_handle_user_origin_stop`), and the headless resolution -- lives here
as one unit, and this is the only submodule that imports ``sessions_lock`` or
``load_state``. It also hosts the lockless pre-lock step
(:func:`_prepare_sentinel_before_lock`, #2566): a session snapshot read with
no lock held (:func:`_peek_session_for_stop`, also the #4034 origin lookup),
then the transcript parse and scope git, so the locked section never runs a
subprocess (ADR-0019). A sibling step
(:func:`_prepare_usage_before_lock`, #4101) reads the claude-native transcript
usage the same way, so ``headless`` can record it in the COMPLETED
``save_state``. Skips return a typed :class:`_StopSkipped` (#4034). Imports
``_constants``, ``headless``, ``sentinel`` and ``usage_prepare``.
Split out of the flat ``cli/stop_hook.py`` (#2496).
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from cw.cli.stop_hook._constants import _LOGGER_NAME, StopEarlyReturn
from cw.cli.stop_hook.headless import _resolve_and_complete_headless_session
from cw.cli.stop_hook.sentinel import (
    _prepare_headless_sentinel,
    _reconstruct_emitted_sentinel,
)
from cw.cli.stop_hook.usage_prepare import _prepare_claude_usage
from cw.config import (
    load_state,
    save_state,
    sessions_lock,
)
from cw.exceptions import CwError
from cw.models import TERMINAL_SESSION_STATUSES, SessionOrigin, SessionStatus
from cw.reconcile import _has_terminal_sentinel, impl_branch_verdicts_for_session

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from cw.cli.stop_hook.headless import _HeadlessResolution
    from cw.cli.stop_hook.sentinel import _PreparedSentinel
    from cw.models import CwState, Session
    from cw.models.usage import SessionUsage

logger = logging.getLogger(_LOGGER_NAME)

# A Stop on a session in any of these is an idempotent no-op. Add IDLE because
# a USER-origin session reaches it on every Stop, but keep the canonical
# terminal-status set as the source of truth for the other members.
_SETTLED_STATUSES = TERMINAL_SESSION_STATUSES | frozenset({SessionStatus.IDLE})
_HEADLESS_CONTEXT_KEY = "headless"


def _handle_user_origin_stop(
    state: CwState,
    session: Session,
    claude_session_id: object,
) -> bool:
    """Handle a Stop hook for a USER-origin (interactive) session.

    Issue #165 Phase B: mark an ACTIVE session IDLE (no SESSION_COMPLETED,
    no daemon stop). A non-ACTIVE session is left untouched. Returns True
    when the caller should stop processing (always, for USER origin).
    """
    if session.status != SessionStatus.ACTIVE:
        # BACKGROUNDED (or any non-ACTIVE state) — silent no-op so a
        # Stop hook firing on a session the user has explicitly
        # parked doesn't flip its status.
        return True
    session.status = SessionStatus.IDLE
    if isinstance(claude_session_id, str):
        session.claude_session_id = claude_session_id
    save_state(state)
    return True


class _LockedStop(NamedTuple):
    """What ``signal_stop`` needs after ``sessions_lock`` releases."""

    session: Session
    claude_session_id: object
    resolution: _HeadlessResolution


def _headless_context(context: dict[str, object]) -> bool:
    """True when the hook context marks a headless dispatch session."""
    return bool(context.get(_HEADLESS_CONTEXT_KEY))


class _StopSkipped(NamedTuple):
    """A locked-section skip: why, and the session as it was decided (#4034).

    ``session`` is ``None`` only for ``SESSION_NOT_FOUND``. A NamedTuple is
    always truthy, so callers discriminate with ``isinstance``.
    """

    reason: StopEarlyReturn
    session: Session | None


def _peek_session_for_stop(cw_session_id: str) -> Session | None:
    """Lockless snapshot of one session; ``None`` when absent or unreadable.

    ``save_state`` writes atomically, so the read is never torn (#2566). A
    failed read is logged at WARNING, never raised. Used by the pre-lock
    sentinel step and by the #4034 origin lookup at the pre-lock
    ``background_tasks`` return.
    """
    try:
        return next((s for s in load_state().sessions if s.id == cw_session_id), None)
    except (OSError, ValueError, CwError):
        logger.warning(
            "session=%s pre-lock session snapshot failed; headless sentinel "
            "will be parsed in-lock without scope verification",
            cw_session_id,
            exc_info=True,
        )
        return None


def _prepare_sentinel_before_lock(
    context: dict[str, object],
    *,
    cwd_value: str,
    cw_session_id: str,
    claude_session_id: object,
    ticket_id_value: object,
) -> _PreparedSentinel | None:
    """Parse and scope-verify the headless transcript sentinel with no lock held.

    #2566 (ADR-0019): the scope check runs git (``merge-base``, ``diff
    --numstat``), so it happens here, before :func:`_resolve_stop_under_lock`
    takes ``sessions_lock``. Reads a lockless session snapshot (``save_state``
    writes atomically, so it is never torn) and prepares only when the locked
    section would parse the transcript: a headless context, a DAEMON session
    that is not settled, and no reconstructable emitted ``last_result`` (#536
    emit precedence needs no parse; an unreconstructable one falls back to the
    parse, so it is prepared). The locked section re-validates the session and
    stays authoritative.

    Returns ``None`` ("not prepared") when it skips, or when the snapshot
    cannot be read -- logged, never raised, so the locked section still
    harvests the sentinel, without scope verification.
    """
    if not _headless_context(context):
        return None
    snapshot = _peek_session_for_stop(cw_session_id)
    if (
        snapshot is None
        or snapshot.origin is not SessionOrigin.DAEMON
        or snapshot.status in _SETTLED_STATUSES
    ):
        return None
    if (
        _has_terminal_sentinel(snapshot)
        and _reconstruct_emitted_sentinel(snapshot) is not None
    ):
        return None
    return _prepare_headless_sentinel(
        snapshot, cwd_value, claude_session_id, ticket_id_value
    )


def _defers_without_sentinel(prepared: _PreparedSentinel | None) -> bool:
    """True when the headless Stop was parsed and holds no sentinel.

    Such a Stop defers and completes nothing, so reading its transcript for
    usage would be wasted work on a hook that fires every turn. ``None`` means
    "not prepared" and never defers here.
    """
    return prepared is not None and prepared.sentinel is None


def _impl_branch_verdicts_before_lock(
    context: dict[str, object],
    *,
    cw_session_id: str,
    prepared: _PreparedSentinel | None,
) -> AbstractContextManager[None]:
    """Probe the session's IMPL branch for a conflict with no lock held (#4145).

    The locked section routes a claude-native completion through the
    ``branch_behind_main`` gate, which reads a precomputed verdict and runs no
    git there (ADR-0019). This step computes that verdict first, for a headless
    Stop that will route a sentinel, and returns the context manager that
    installs it around the locked section. A non-headless Stop, or one that
    defers for want of a sentinel, gets a no-op and runs no git. The returned
    manager is built here, so no git runs when the ``with`` enters it.
    """
    if not _headless_context(context) or _defers_without_sentinel(prepared):
        return nullcontext()
    return impl_branch_verdicts_for_session(
        str(context.get("ticket_id")), cw_session_id
    )


def _prepare_usage_before_lock(
    *,
    cwd_value: str,
    cw_session_id: str,
    claude_session_id: object,
    ticket_id_value: object,
    will_complete: bool,
) -> SessionUsage | None:
    """Read the claude-native transcript usage with no lock held (#4101).

    Advisory and fail-open (ADR-0003: the Stop hook is the canonical completion
    signal, so this step must never abort ``signal_stop`` before the session is
    marked COMPLETED). Mirrors :func:`_prepare_sentinel_before_lock`: a lockless
    session snapshot, then the transcript read. Not headless-gated, so
    non-headless DAEMON sessions are covered too.

    Returns ``None`` ("not prepared") when the Stop will not complete the
    session, the snapshot cannot be read, the session is missing, non-DAEMON or
    already settled, or the read fails. The failure warnings carry the
    exception class name only: no ``exc_info`` and no ``str(exc)`` on the read,
    because a decode error could quote transcript text.
    """
    if not will_complete:
        return None
    try:
        snapshot = next(
            (s for s in load_state().sessions if s.id == cw_session_id), None
        )
    except (OSError, ValueError, CwError):
        logger.warning(
            "session=%s pre-lock usage snapshot failed; claude usage not "
            "recorded for this Stop",
            cw_session_id,
            exc_info=True,
        )
        return None
    if (
        snapshot is None
        or snapshot.origin is not SessionOrigin.DAEMON
        or snapshot.status in _SETTLED_STATUSES
    ):
        return None
    try:
        return _prepare_claude_usage(
            snapshot, cwd_value, claude_session_id, ticket_id_value
        )
    except (OSError, ValueError, CwError, RuntimeError, TypeError) as exc:
        logger.warning(
            "session=%s pre-lock usage read failed (%s); claude usage not "
            "recorded for this Stop",
            cw_session_id,
            type(exc).__name__,
        )
        return None


def _resolve_stop_under_lock(
    hook_payload: dict[str, object],
    context: dict[str, object],
    *,
    cwd_value: str,
    cw_session_id: str,
    complete_session: bool,
) -> _LockedStop | _StopSkipped:
    """Look up the session and resolve this Stop under ``sessions_lock``.

    Returns a typed :class:`_StopSkipped` when ``signal_stop`` has nothing
    further to do: no such session, an already-settled one (idempotency
    guard), a stale hook, or a USER-origin session (marked IDLE here). The
    caller records it after the lock releases (#4034); nothing is emitted
    under the lock. Extracted from ``signal_stop``
    (#2458) to keep it under the branch/return caps.

    #2566: the headless transcript sentinel is parsed and scope-verified by
    :func:`_prepare_sentinel_before_lock` before the lock is taken; nothing in
    the locked section runs git. #4101: the claude-native transcript usage is
    read by :func:`_prepare_usage_before_lock` before the lock too, and is
    recorded in the same ``save_state`` that marks the session COMPLETED.
    """
    claude_session_id = hook_payload.get("session_id")
    ticket_id_value = context.get("ticket_id")
    prepared = _prepare_sentinel_before_lock(
        context,
        cwd_value=cwd_value,
        cw_session_id=cw_session_id,
        claude_session_id=claude_session_id,
        ticket_id_value=ticket_id_value,
    )
    # #4101: read the claude-native usage with no lock held, like the sentinel
    # above. Skipped on a headless Stop that will defer for want of a sentinel.
    prepared_usage = _prepare_usage_before_lock(
        cwd_value=cwd_value,
        cw_session_id=cw_session_id,
        claude_session_id=claude_session_id,
        ticket_id_value=ticket_id_value,
        will_complete=complete_session and not _defers_without_sentinel(prepared),
    )
    # #4145: bound before the `with`, so the conflict probe's git runs with no
    # lock held; the statement only installs the verdict it computed.
    verdicts = _impl_branch_verdicts_before_lock(
        context, cw_session_id=cw_session_id, prepared=prepared
    )
    # Why not mutate_state: dual-lock (dev_queue_lock nested at the TIMED_OUT path).
    # The daemon.stop() network call runs in signal_stop after this lock releases.
    with sessions_lock(), verdicts:
        state = load_state()
        session = next((s for s in state.sessions if s.id == cw_session_id), None)
        if session is None:
            return _StopSkipped(StopEarlyReturn.SESSION_NOT_FOUND, None)
        if session.status in _SETTLED_STATUSES:
            return _StopSkipped(StopEarlyReturn.SESSION_SETTLED, session)

        # Issue #285: stale-hook guard. When dispatch reuses a worktree for a
        # blocked→retry sequence, spawn_create_impl overwrites cw-context.json with
        # the new session's ID *before* the old Claude process finishes. The old
        # process can then fire one final Stop hook: the hook reads the new session's
        # CW ID from context but carries the old Claude UUID in its payload. Without
        # this guard the stale hook would parse the old (blocked) transcript and
        # apply that sentinel to the new session's task, reverting it to PENDING.
        # Fix: drop any DAEMON-origin hook whose Claude UUID doesn't match this
        # session's surface_ref (the 8-char prefix stored at spawn time).
        # USER-origin sessions are interactive and never have cw-context.json
        # overwritten by dispatch, so the guard does not apply to them.
        if (
            session.origin is SessionOrigin.DAEMON
            and isinstance(claude_session_id, str)
            and session.surface_ref is not None
            and not claude_session_id.startswith(session.surface_ref)
        ):
            return _StopSkipped(StopEarlyReturn.STALE_CLAUDE_SESSION, session)

        # Issue #165 Phase B: USER-origin sessions are interactive — the Stop
        # hook fires at every agent turn but the human is still driving. Mark
        # IDLE so wait loops / daemon triggers can react, but do NOT emit
        # SESSION_COMPLETED (no dev_queue task to retire) and do NOT call
        # native_daemon.stop (no roster entry to clean up). DAEMON-origin
        # falls through to the existing COMPLETED transition below.
        if session.origin is SessionOrigin.USER:
            _handle_user_origin_stop(state, session, claude_session_id)
            return _StopSkipped(StopEarlyReturn.USER_ORIGIN, session)

        # Issue #176 Layer 1: headless backstop.
        #
        # A headless DAEMON session must NOT be silently marked COMPLETED unless
        # it emitted an AUTO_DEV_RESULT sentinel. The bg_tasks guard in
        # signal_stop defers when a subagent is in flight, but the parent's
        # *next* turn may end (with background_tasks=[]) before it has finished
        # its post-wait pipeline work — a silent orphan.
        #
        # Detection: DAEMON-origin + ``context["headless"]`` truthy.
        # Sentinel check: look for the sentinel open tag in the Claude transcript.
        # No sentinel: defer unconditionally (ADR-0014) — there is no wall-clock
        # budget and no TIMED_OUT transition — so another Stop hook (or
        # reconcile) can catch it later. A dispatch whose prompt never emits a
        # sentinel must therefore spawn with ``headless=False``.
        #
        # The guard does NOT replace the bg_tasks deferral — both fire independently.
        # ``headless: true`` in cw-context.json is written by spawn_create_impl
        # when dispatch launches a /auto-dev session. Absent (or False) for legacy
        # sessions and non-headless daemon sessions — those fall through to the
        # normal COMPLETED path unchanged.
        is_headless = session.origin is SessionOrigin.DAEMON and bool(
            context.get(_HEADLESS_CONTEXT_KEY)
        )
        now = datetime.now(UTC)

        # Resolves the sentinel, routes it through the #251 staged-advance
        # authority, and (if accepted, and complete_session) marks the session
        # COMPLETED. rescued is None when the caller must bail without further
        # action -- no sentinel under budget, or a #1031 stage-mismatch route
        # refusal. landed_terminal (#1273) distinguishes the case where the
        # bail was itself a BlockedResult that landed the task terminal-FAILED,
        # leaking the daemon worker. A #1189 raced-to-terminal lookup miss
        # (#1692) is NOT a bail -- rescued comes back False (not None) and the
        # session completes normally, with task_already_terminal marking why.
        resolution = _resolve_and_complete_headless_session(
            state,
            session,
            context=context,
            cwd_value=cwd_value,
            claude_session_id=claude_session_id,
            ticket_id_value=ticket_id_value,
            is_headless=is_headless,
            now=now,
            complete_session=complete_session,
            prepared=prepared,
            prepared_usage=prepared_usage,
        )
    return _LockedStop(session, claude_session_id, resolution)
