"""Wake a paused session so it reads its inbox (GitHub #2212).

**This is a resume-with-continuity respawn, not a live-turn injection.**
``docs/spikes/claude-bg-wakeup-drop-findings.md`` (#1889) already investigated
and ruled out a mid-turn delivery primitive for ``claude --bg``: "There is no
code path anywhere in ``src/cw/`` that injects a message, re-resumes a
session, or delivers any notification *into* a running ``claude --bg``
process." :class:`~cw.native_daemon.NativeDaemonClient` has no inject/queue
method, and none is invented here. What this module does is compose the
mechanism the dead-surface respawn in the deleted ``cw.session`` used for exactly
this kind of recovery: ``_resolve_resume_cwd`` -> ``_resume_spawn_args`` ->
``spawn_bg(extra_args=["--resume", ...])`` -> ``_verify_roster_registration``
-> ``mutate_state`` -> ``record_event``.

**Scope is deliberately restricted to sessions that are already paused AND
whose park an operator message can clear** (#2287). When a dev-queue row owns
the session and is ``BLOCKED_ON_USER``, its ``disposition`` decides: a park
waiting on an operator answer resumes; a mechanical park (dirty worktree,
merge gate, attempt cap, ...) is refused with a reason naming the
disposition, because respawning it only wastes a run -- the message stays
queued. ``SessionStatus.IDLE`` does not override a row's park; it gates
only a session no ``BLOCKED_ON_USER`` row owns. Delivering to a genuinely
live session is deferred to **#2255**, and
:func:`ResumeTriggerAdapter.trigger` returns before touching the daemon at
all in either refusal case. The restriction is not polish deferred for
later: ``SessionStatus`` carries no signal finer than ACTIVE/IDLE, so nothing
today distinguishes "mid-tool-call" from "paused, safe to interrupt," and
this module does not invent one. See ``docs/adr/0017-session-inbox-and-
resume-trigger.md`` for the decision record.

``daemon.stop()`` is never called. ``grep -n "\\.stop(" src/cw/session.py``
returned nothing (module deleted) -- the branch this module copies
has never needed it either, for any session it has ever respawned -- and the
gate is what makes that safe: by definition the session is not concurrently
mid-task.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple, Protocol, runtime_checkable

from cw.auto_dev_result import PAUSED_FOR_USER_INPUT_STATUSES
from cw.config import get_client, load_state, mutate_state
from cw.dev_queue import list_tickets
from cw.exceptions import CwError
from cw.history import EventType, HistoryEvent, record_event
from cw.models import (
    TERMINAL_SESSION_STATUSES,
    CwState,
    QueueItemStatus,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
)
from cw.native_daemon import get_native_daemon_client, resolve_permission_mode
from cw.session_inbox import advance_cursor, read_unconsumed, session_inbox_dir
from cw.spawn import (
    _ROSTER_POLL_INTERVAL_SECS,
    _ROSTER_POLL_TIMEOUT_SECS,
    _verify_roster_registration,
    worker_disallowed_tools_arg,
)
from cw.worker_effort import resolve_worker_effort_args
from cw.worker_profile_launch import worker_profile_args
from cw.worktree import check_not_main_checkout

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cw.models import ClientConfig, Session, SessionInboxMessage, TicketTask
    from cw.native_daemon import NativeDaemonClient

logger = logging.getLogger(__name__)

DEFERRED_LIVE_DELIVERY_REASON = (
    "session is live and mid-task; live-session delivery is deferred to #2255"
)
_NO_TRANSCRIPT_REASON = (
    "session has no claude_session_id, so there is no transcript to resume"
    " into; the message stays queued for a future resume"
)
_DELIVERED_REASON = "session respawned with --resume; it will read its inbox"
_ALREADY_RESUMED_REASON = (
    "session was already resumed by a concurrent trigger; message stays"
    " queued for its next pause"
)
_VANISHED_REASON = "session no longer exists; message stays queued"
_PARK_NOT_RESOLVABLE_REASON = (
    "session's task is parked for {park}, which an operator message cannot"
    " clear; the session was not respawned and the message stays queued"
    " (inspect with `cw dev-queue show {ticket_id} -c {client}`)"
)

# Purposes that receive worktree cwd (impl works on the feature branch).
# Moved verbatim from the deleted ``cw.session`` (RFC 0013 D-S4, #2129) with
# the resume helpers below. ``idea`` left this set with #2130 (RFC 0013 A2).
WORKTREE_PURPOSES: frozenset[str] = frozenset({SessionPurpose.IMPL.value})


def _resolve_resume_cwd(session: Session, client: ClientConfig) -> Path:
    """Resolve the respawn cwd for a dead resume surface, guarding #940.

    Implements the R2 decision table so a re-spawned worker never lands on the
    operator's main checkout (the #925/#766 isolation breach):

    - (i)  DAEMON-origin with ``worktree_path is None`` — corrupted state; raise
           rather than silently respawn into the main checkout.
    - (ii) USER-origin with a worktree-homed purpose AND a set ``worktree_path``
           — verify that worktree does not degenerately resolve to the main
           checkout (the #300 shape) before respawn. A USER worktree purpose with
           ``worktree_path is None`` (e.g. an ``impl`` session started on a
           non-worktree client) is legitimately main-homed and needs no guard.
    - (iii) USER-origin with a non-worktree purpose (``debt`` etc.) — legitimately
            main-homed; no guard.
    """
    if session.origin is SessionOrigin.DAEMON and session.worktree_path is None:
        msg = (
            f"Refusing to resume DAEMON session {session.name}: worktree_path is"
            " unset (corrupted state). A daemon worker must never respawn into"
            " the operator main checkout."
        )
        raise CwError(msg)
    session_cwd: Path = session.worktree_path or session.workspace_path
    if (
        session.origin is SessionOrigin.USER
        and session.worktree_path is not None
        and session.purpose in WORKTREE_PURPOSES
    ):
        check_not_main_checkout(session_cwd, client)
    return session_cwd


def _resume_spawn_args(
    session: Session, client: ClientConfig
) -> tuple[list[str], str | None]:
    """Compute (extra_args, permission_mode) for a dead-surface respawn.

    Mirrors the ``spawn_create_impl`` chokepoint. ``--resume <uuid>`` re-enters
    the Claude transcript when available. For DAEMON-origin sessions only
    (USER-origin inherits the operator's interactive defaults): forward
    ``--model`` from ``client.worker_model`` (#248), forward ``--effort``
    from ``client.worker_effort`` (#2350), forward any
    ``worker_disallowed_tools_arg`` deny (cw's ``EnterWorktree`` deny, #3957,
    plus the operator's ``OrchestratorConfig.disallowed_mcp_tools``; registered
    orchestrators get only the operator's patterns), forward the worker
    profile's MCP narrowing for the session's lane (RFC 0022 P3, #4106; none
    for an orchestrator or an ``ORCHESTRATE`` purpose), and fall back to
    ``bypassPermissions`` when the pinned model lacks ``--permission-mode
    auto`` (#1111).
    """
    extra_args: list[str] = []
    if session.claude_session_id:
        extra_args = ["--resume", session.claude_session_id]

    if session.origin != SessionOrigin.DAEMON:
        return extra_args, None

    if client.worker_model:
        extra_args = [*extra_args, "--model", client.worker_model]
    extra_args = [
        *extra_args,
        *resolve_worker_effort_args(client.worker_model, client.worker_effort),
    ]
    extra_args = [
        *extra_args,
        *worker_disallowed_tools_arg(orchestrator=session.is_orchestrator),
        *worker_profile_args(
            client,
            lane=session.lane,
            cwd=session.worktree_path or session.workspace_path,
            purpose=session.purpose,
            orchestrator=session.is_orchestrator,
        ),
    ]

    permission_mode = resolve_permission_mode(client.worker_model)
    return extra_args, permission_mode


# Dispositions an operator message can resolve (#2287): the four parks that
# wait on an operator answer, plus the abandoned-exit park -- the worker posted
# a park comment for the operator and exited without a sentinel, which
# docs/adr/0017-session-inbox-and-resume-trigger.md names as the canonical
# "awaiting an operator" signal. The literal mirrors
# cw.reconcile._shared._constants._STOPPED_WITHOUT_SENTINEL_REASON (private to
# reconcile, so not imported here); a drift test pins the two together.
_MESSAGE_RESOLVABLE_DISPOSITIONS: frozenset[str] = PAUSED_FOR_USER_INPUT_STATUSES | {
    "stopped_without_sentinel"
}
# The "agent asked a question" arm: a ``blocked`` sentinel whose blocker reason
# is ``plan_ambiguous`` (KNOWN_BLOCKER_REASONS in auto_dev_result/schema/_vocab.py;
# the open question rides in blocker.details, see opencode_runner.py). Every
# other ``blocked`` reason (agent_block, impl_failed, tool_denied, ...) is
# fixed by a fresh session or an operator verb, not by a message.
_AGENT_QUESTION_DISPOSITION = "blocked"
_AGENT_QUESTION_BLOCKER_REASONS: frozenset[str] = frozenset({"plan_ambiguous"})


class ResumeTriggerResult(NamedTuple):
    """Outcome of one resume attempt.

    ``delivered=False`` is an ordinary, expected outcome -- a gate refusal or
    a respawn failure -- and never implies the message failed to queue. The
    two are independent: ``cw session send`` appends before it triggers.
    """

    delivered: bool
    reason: str
    surface_ref: str | None = None


@runtime_checkable
class ResumeTriggerAdapter(Protocol):
    """Protocol for waking a paused session so it reads a queued message."""

    def trigger(
        self, session: Session, message: SessionInboxMessage
    ) -> ResumeTriggerResult:
        """Attempt to wake *session* to read *message*.

        Never raises for an ineligible or unreachable session: the message is
        already durably queued by the time this is called, so a failure here
        is reported, not propagated.
        """
        ...


def _owning_task(session: Session) -> TicketTask | None:
    """Return the dev-queue row that owns *session*, or ``None``.

    A row links to its session through ``session_id``, or through
    ``codex_orphan_session_id`` for the codex boot-orphan park, which clears
    ``session_id``. First match wins, as before.
    """
    return next(
        (
            t
            for t in list_tickets(session.client)
            if session.id in (t.session_id, t.codex_orphan_session_id)
        ),
        None,
    )


def _park_is_message_resolvable(task: TicketTask) -> bool:
    """Whether an operator message can clear *task*'s ``BLOCKED_ON_USER`` park.

    An allowlist, so an unknown or missing disposition fails closed.
    """
    if task.disposition in _MESSAGE_RESOLVABLE_DISPOSITIONS:
        return True
    return (
        task.disposition == _AGENT_QUESTION_DISPOSITION
        and task.blocked_reason in _AGENT_QUESTION_BLOCKER_REASONS
    )


def _describe_park(task: TicketTask) -> str:
    """Name *task*'s park for a refusal reason."""
    if task.disposition is None:
        return "no recorded disposition (disposition unknown)"
    park = f"disposition '{task.disposition}'"
    if task.disposition != _AGENT_QUESTION_DISPOSITION:
        return park
    if task.blocked_reason is None:
        return f"{park} (no blocker reason recorded)"
    return f"{park} (blocker reason '{task.blocked_reason}')"


def _gate_refusal(session: Session) -> str | None:
    """Return why *session* must not be respawned, or ``None`` when eligible.

    The owning row is the only authoritative park-reason signal:
    ``Session.status`` carries only ACTIVE/IDLE and says nothing about why a
    session stopped, and ``_route_stopped_without_sentinel``'s docstring states
    it is never touched on a BLOCKED_ON_USER transition. So the row is read
    first, and an IDLE session whose row is parked for a mechanical reason is
    refused like an ACTIVE one (#2287).

    - Owning row ``BLOCKED_ON_USER``: eligible only when
      :func:`_park_is_message_resolvable`; otherwise the refusal names the
      disposition.
    - No row, or a row in another status: IDLE is eligible (an ad hoc
      USER-origin session has no row at all); anything else is live and
      deferred to #2255.
    """
    task = _owning_task(session)
    if task is not None and task.status is QueueItemStatus.BLOCKED_ON_USER:
        if _park_is_message_resolvable(task):
            return None
        return _PARK_NOT_RESOLVABLE_REASON.format(
            park=_describe_park(task), ticket_id=task.ticket_id, client=task.client
        )
    if session.status is SessionStatus.IDLE:
        return None
    return DEFERRED_LIVE_DELIVERY_REASON


def _build_resume_prompt(messages: list[SessionInboxMessage]) -> str:
    """Compose the prompt the respawned session wakes up on.

    Message bodies are inlined rather than merely referenced so the session
    can act on them even if it never calls back into the inbox -- the inbox
    remains the durable record and the cursor the replay guard, but a woken
    session should not need a second round trip to learn what it was asked.

    Takes every unconsumed message, not just the one that triggered this
    respawn: a session can accumulate more than one queued message while
    paused (a gate refusal, then a later successful trigger), and the reader
    this function feeds is the *only* consumer of the mailbox in production
    (#2212 review finding 1) -- skipping straight to the newest message
    would silently drop any earlier ones still sitting unconsumed.
    """
    if len(messages) == 1:
        message = messages[0]
        return (
            f"The operator ({message.author}) has answered the question you"
            f" paused on:\n\n{message.body}\n\nContinue from where you left off."
        )
    body = "\n\n".join(
        f"[{m.created_at.isoformat()}] {m.author}:\n{m.body}" for m in messages
    )
    return (
        "The operator has sent the following queued messages while you were"
        f" paused, oldest first:\n\n{body}\n\nContinue from where you left off."
    )


def _resume_trigger_lock_path(session_id: str) -> Path:
    """Return the path to a session's resume-trigger claim lock."""
    return session_inbox_dir(session_id) / ".resume-trigger.lock"


@contextlib.contextmanager
def _resume_trigger_lock(session_id: str) -> Iterator[None]:
    """Serialize resume-trigger attempts for one session.

    A per-session file lock, not the global ``sessions_lock()``: held across
    the whole eligibility-recheck -> spawn -> state-commit sequence so two
    concurrent ``cw session send`` calls on the same session cannot both
    pass eligibility and double-spawn (#2212 review finding 3), while
    leaving every *other* session's ``cw`` operations unblocked during the
    (potentially multi-second) daemon spawn and roster-registration poll --
    unlike ``sessions_lock()``, which is a single global file and would
    stall the whole fleet for that window.
    """
    session_inbox_dir(session_id).mkdir(parents=True, exist_ok=True)
    fd = _resume_trigger_lock_path(session_id).open("w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


class NativeDaemonResumeTriggerAdapter:
    """Resume trigger backed by ``claude --bg`` (the one production harness).

    A second real harness is deliberately not built here: codex is wired in
    this repo only as a one-shot review subprocess, not a resumable worker
    session, so a second adapter would mean inventing worker-spawn machinery
    that does not exist. The Protocol boundary is what makes that a follow-up
    rather than a rewrite.
    """

    def __init__(
        self,
        *,
        native_daemon: NativeDaemonClient | None = None,
        roster_poll_timeout: float = _ROSTER_POLL_TIMEOUT_SECS,
        roster_poll_interval: float = _ROSTER_POLL_INTERVAL_SECS,
    ) -> None:
        # Resolved lazily in _respawn, not here: constructing
        # RealNativeDaemonClient does no I/O and cannot fail (it only stores
        # a path), so there was never a gate-bypass risk either way -- this
        # is cleanliness only, reading better next to the rest of the lazy
        # per-attempt state in _respawn (#2212 review finding 6).
        self._native_daemon_override = native_daemon
        self._roster_poll_timeout = roster_poll_timeout
        self._roster_poll_interval = roster_poll_interval

    def trigger(
        self, session: Session, message: SessionInboxMessage
    ) -> ResumeTriggerResult:
        """Respawn *session* with ``--resume`` so it wakes on *message*."""
        refusal = _gate_refusal(session)
        if refusal is not None:
            return ResumeTriggerResult(delivered=False, reason=refusal)
        if not session.claude_session_id:
            return ResumeTriggerResult(delivered=False, reason=_NO_TRANSCRIPT_REASON)
        try:
            return self._respawn(session, message)
        except (CwError, OSError) as exc:
            # OSError alongside CwError: a pre-commit mutate_state failure
            # (disk full, permission error writing sessions.json) is a real
            # respawn failure that must be reported like any other, not
            # left to propagate out of this Protocol's "never raises"
            # contract (#2212 review round 2, finding 3, pre-commit half).
            logger.warning("resume trigger for session %s failed: %s", session.id, exc)
            return ResumeTriggerResult(
                delivered=False, reason=f"daemon respawn failed: {exc}"
            )

    def _respawn(
        self, session: Session, message: SessionInboxMessage
    ) -> ResumeTriggerResult:
        """Run the dead-surface respawn composition. Raises CwError on failure.

        The whole body runs under a per-session lock (#2212 review finding
        3): re-reads fresh state and re-checks the full eligibility gate --
        both the task-status half and daemon liveness -- before spawning
        anything, so a second concurrent call for the same session, whether
        racing this one or arriving after it already committed, either finds
        the task no longer ``BLOCKED_ON_USER`` (or parked on a disposition a
        message cannot clear, #2287) and declines, or finds the
        session already live and declines, rather than double-spawning
        (#2212 review round 2, finding 1/2: a liveness-only recheck let a
        task that moved out of BLOCKED_ON_USER between the outer gate and
        this lock still get respawned).

        Split into a gate/spawn/commit/finalize sequence (#2212 review round
        4, finding 4) so the pre-commit/post-commit boundary -- the subtlest
        thing in this module -- is visible from the shape of the calls, not
        only from the comments inside one long function. The lock still
        spans the entire sequence; extraction changes nothing about what is
        guarded.
        """
        daemon = self._native_daemon_override or get_native_daemon_client()
        client = get_client(session.client)

        with _resume_trigger_lock(session.id):
            gate = self._recheck_gate(session.id, daemon)
            if isinstance(gate, ResumeTriggerResult):
                return gate
            fresh = gate

            session_cwd = _resolve_resume_cwd(fresh, client)
            extra_args, permission_mode = _resume_spawn_args(fresh, client)
            # Every message still unconsumed, not just the one that
            # triggered this call -- at-least-once mailbox semantics
            # (#2212 review finding 1). Falls back to the triggering
            # message itself only if the inbox somehow shows nothing
            # unconsumed (e.g. a caller that never durably queued it).
            unconsumed = read_unconsumed(fresh.id) or [message]

            new_short_id = self._spawn_and_verify(
                daemon, session.id, session_cwd, unconsumed, extra_args, permission_mode
            )
            self._commit_resume(daemon, session, fresh, new_short_id)
            return self._finalize_post_commit(session, fresh, unconsumed, new_short_id)

    def _recheck_gate(
        self, session_id: str, daemon: NativeDaemonClient
    ) -> Session | ResumeTriggerResult:
        """Re-validate eligibility against freshly reloaded state.

        Returns the fresh :class:`~cw.models.Session` on success, or the
        decline result ``_respawn`` should return immediately otherwise.
        Isolated from the spawn/commit sequence so "should this even be
        attempted" reads as one block (#2212 review round 4, finding 4).
        """
        fresh = load_state().find_by_name_or_id(session_id)
        if fresh is None:
            return ResumeTriggerResult(delivered=False, reason=_VANISHED_REASON)
        if not fresh.claude_session_id:
            return ResumeTriggerResult(delivered=False, reason=_NO_TRANSCRIPT_REASON)
        refusal = _gate_refusal(fresh)
        if refusal is not None:
            # The outer gate in trigger() checked eligibility against
            # whatever Session the caller happened to pass in; a second
            # racing call that reaches the lock later must recheck the
            # task half too, not just daemon liveness below -- otherwise a
            # task that moved out of BLOCKED_ON_USER, or onto a park a
            # message cannot clear, between the outer check and this lock
            # still gets respawned (#2212 review round 2, finding 1/2;
            # #2287). Mechanical reuse of the same gate, just against
            # freshly reloaded state.
            return ResumeTriggerResult(delivered=False, reason=refusal)
        if (
            fresh.surface_ref
            and fresh.surface_ref in daemon.list_live_session_short_ids()
        ):
            return ResumeTriggerResult(
                delivered=False,
                reason=_ALREADY_RESUMED_REASON,
                surface_ref=fresh.surface_ref,
            )
        return fresh

    def _stop_and_log(
        self, daemon: NativeDaemonClient, session_id: str, short_id: str, why: str
    ) -> None:
        """Best-effort stop of an orphaned pre-commit surface; log on failure.

        A failed stop leaks an untracked process with nothing recording it
        -- previously silent (#2212 review round 4, finding 2). Never
        raises: a failed cleanup must not mask the original error the
        caller is about to re-raise.
        """
        try:
            daemon.stop(short_id)
        except Exception:
            logger.exception(
                "resume trigger for session %s: failed to stop orphaned"
                " surface %s after %s -- process may be leaked; reconcile"
                " is the remaining safety net",
                session_id,
                short_id,
                why,
            )

    def _spawn_and_verify(
        self,
        daemon: NativeDaemonClient,
        session_id: str,
        session_cwd: Path,
        unconsumed: list[SessionInboxMessage],
        extra_args: list[str],
        permission_mode: str | None,
    ) -> str:
        """Spawn the resumed surface and confirm roster registration.

        Raises CwError (from ``_verify_roster_registration``) after
        stopping the orphaned process on a registration failure --
        nothing has been committed to sessions.json yet at this point.
        """
        new_short_id = daemon.spawn_bg(
            cwd=session_cwd,
            prompt=_build_resume_prompt(unconsumed),
            extra_args=extra_args or None,
            permission_mode=permission_mode,
        )
        try:
            _verify_roster_registration(
                daemon,
                new_short_id,
                timeout=self._roster_poll_timeout,
                interval=self._roster_poll_interval,
            )
        except (CwError, OSError):
            # Registration failed after the process was already spawned --
            # stop it rather than leaving an orphan the operator's
            # `delivered=False` result gives no hint even exists (#2212
            # review finding 3). OSError is caught alongside CwError because
            # the roster poll reads a file and trigger() already treats the
            # two as one failure class (#2212 review round 6).
            self._stop_and_log(
                daemon, session_id, new_short_id, "roster-verify failure"
            )
            raise
        return new_short_id

    def _commit_resume(
        self,
        daemon: NativeDaemonClient,
        session: Session,
        fresh: Session,
        new_short_id: str,
    ) -> None:
        """Commit the respawn to sessions.json, or compensate and raise.

        The precondition inside ``_update`` -- the session row is still
        present, non-terminal, and unmoved since ``fresh`` was read -- is
        what makes a no-op write visible as a failure instead of silently
        succeeding (#2212 review round 4, finding 1). ``mutate_state``
        returning is not the same as the write having happened: the session
        can vanish, reach a terminal status, or be independently mutated by
        another ``mutate_state`` caller during the spawn/roster-verify
        window above -- none of that window is guarded by
        ``_resume_trigger_lock``, only concurrent resume triggers are.
        Raising here routes the no-op case into the same pre-commit
        compensation as a roster-verify or ``mutate_state`` I/O failure:
        stop the surface, do not advance the cursor -- a no-op update never
        committed anything, so it belongs on that side of the line by the
        boundary's own logic.
        """

        def _update(state: CwState) -> None:
            live = state.find_by_name_or_id(session.id)
            if (
                live is None
                or live.status in TERMINAL_SESSION_STATUSES
                or live.surface_ref != fresh.surface_ref
            ):
                msg = (
                    f"session {session.id} state changed during respawn"
                    " (vanished, went terminal, or was concurrently"
                    " updated elsewhere); commit aborted"
                )
                raise CwError(msg)
            live.surface_ref = new_short_id
            live.status = SessionStatus.ACTIVE
            live.resumed_at = datetime.now(UTC)

        try:
            mutate_state(_update)
        except (CwError, OSError):
            # Nothing committed yet -- same compensation as a
            # roster-verify failure above (#2212 review round 2, finding 3,
            # pre-commit half): a spawned process with no committed state
            # is exactly the orphan finding 3 already covers, so stop it
            # before propagating.
            self._stop_and_log(daemon, session.id, new_short_id, "commit failure")
            raise

    def _finalize_post_commit(
        self,
        session: Session,
        fresh: Session,
        unconsumed: list[SessionInboxMessage],
        new_short_id: str,
    ) -> ResumeTriggerResult:
        """Record the history event and advance the cursor after a commit.

        Past this point state IS committed: surface_ref/status/resumed_at
        point at the new, genuinely-live process. A failure in the history
        event or the mailbox cursor below must NOT stop the surface (#2212
        review round 2, finding 3, post-commit half) -- that would leave
        sessions.json asserting a live surface_ref for a process we just
        killed, manufacturing exactly the phantom shape compute_drift
        exists to detect, at the moment of failure. The operator-approved
        choice (see docs/adr/0017-session-inbox-and-resume-trigger.md) is
        to accept the write's own at-least-once/idempotent-replay invariant
        and reconcile's safety net instead: log loudly and surface it in
        the returned reason, but the session did genuinely resume.
        """
        try:
            # The history-bus SESSION_RESUMED record every daemon respawn
            # already emits (the deleted cw.session respawn). Distinct from
            # cw.events.record_event, which the CLI layer emits for the
            # inbox append -- same name, different module, different
            # signature, neither substituting for the other.
            record_event(
                session.client,
                HistoryEvent(
                    event_type=EventType.SESSION_RESUMED,
                    client=session.client,
                    session_id=session.id,
                    session_name=session.name,
                    purpose=session.purpose,
                ),
            )
            advance_cursor(fresh.id, unconsumed[-1].id)
        except OSError as exc:
            logger.exception(
                "session %s resumed (surface %s) but the post-commit"
                " history event or mailbox cursor write failed -- state is"
                " authoritative and the surface is genuinely live, so it"
                " was not stopped; the cursor may replay this message on a"
                " future resume (at-least-once)",
                session.id,
                new_short_id,
            )
            return ResumeTriggerResult(
                delivered=True,
                reason=(
                    f"{_DELIVERED_REASON}; post-commit event/cursor write"
                    f" failed, see logs: {exc}"
                ),
                surface_ref=new_short_id,
            )

        return ResumeTriggerResult(
            delivered=True, reason=_DELIVERED_REASON, surface_ref=new_short_id
        )


class FakeResumeTriggerAdapter:
    """In-memory adapter for tests. Records all calls; no real I/O.

    Mirrors ``FakeNativeDaemonClient``'s list-recording shape.
    """

    def __init__(self, *, result: ResumeTriggerResult | None = None) -> None:
        self.trigger_calls: list[tuple[str, str]] = []
        self.result = result or ResumeTriggerResult(
            delivered=True, reason=_DELIVERED_REASON, surface_ref="fake0001"
        )

    def trigger(
        self, session: Session, message: SessionInboxMessage
    ) -> ResumeTriggerResult:
        """Record ``(session id, message id)`` and return the canned result."""
        self.trigger_calls.append((session.id, message.id))
        return self.result


def get_resume_trigger_adapter() -> ResumeTriggerAdapter:
    """Return the active resume-trigger adapter.

    Always the native-daemon one in production; tests inject
    :class:`FakeResumeTriggerAdapter` at the call site, mirroring
    ``get_native_daemon_client``.
    """
    return NativeDaemonResumeTriggerAdapter()
