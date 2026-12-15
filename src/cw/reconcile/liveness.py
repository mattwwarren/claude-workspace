"""Transcript-staleness liveness bucketing for reconcile (RFC 0008 W2).

Classifies each live DAEMON session's transcript-mtime staleness into one of
four latched buckets (:class:`~cw.models.LivenessBucket`) and emits
``session.liveness_changed`` on each crossing. Pure observability: this sweep
never dispositions a session or mutates the dev queue — it only stamps
``Session.liveness_bucket`` and records events. See GitHub #1001.

Since the process-kill-timeout removal, this sweep is also the home of the
operator distress signal the destructive timers used to provide as a side
effect: a session crossing INTO the top staleness bucket while it is still in
the daemon roster, has emitted no sentinel, and is not merely awaiting a
subagent additionally emits ``SESSION_NEEDS_ATTENTION`` + a push
notification. Multi-dimensional evidence (roster presence, transcript
staleness, sentinel absence, subagent-await), edge-triggered by the bucket
crossing itself, and zero mutation beyond the bucket latch — the operator is
educated; nothing is killed.

The subagent-await limb of that evidence is **age-bounded** (#2012). It was
originally unconditional — any outstanding ``agent_spawn_stamp`` entry
suppressed the distress signal forever, with no expiry — so a session whose
async subagent dispatch silently never launched looked definitionally healthy
to this watchdog indefinitely. Past
``OrchestratorConfig.fix_loop_await_deadline_minutes`` the suppression lifts
and the signal fires under the discriminating
``fix_loop_await_deadline_exceeded`` paused_status. Still signal-only: the
deadline stops suppressing a signal, it never dispositions anything
(ADR-0014).

One more carve-out on that distress leg (#2135): a session whose ticket task
is already parked ``BLOCKED_ON_USER`` with
``disposition="stopped_without_sentinel"`` — the Stop hook's abandoned-exit
park — and whose ``session_id`` this session owns does not page. That row has
already been surfaced by its own ``session.needs_attention``, so a recurring
``session_unresponsive`` for the same condition is noise. Signal-only again:
nothing is mutated, bucket latching and ``session.liveness_changed`` are
untouched, every other disposition still pages, and the predicate is
evaluated per tick so a requeue re-enables the signal with no special casing.

One more discriminating reason on that distress leg (#2251): when the
transcript's last record is a ``queue-operation`` enqueue notification that no
later turn consumed -- a backgrounded Bash call's completion landing on a
headless session nothing will ever resume -- the signal fires as
``unconsumed_queue_notification``, naming the notification text. It is checked
ahead of ``dangling_tool_use`` (most specific signal first). Signal-only like
every other reason here.

One attribution carve-out (#4001): a fix session (``<client>/fix-<ticket>``) is
attributed to its queue row through ``fix_dispatch_session_id``, so its page and
``session.liveness_changed`` name that ticket and stage. ``requeue_command``
stays null: a requeue does not resume a fix session.

One evidence-source exception (#2417): a DAEMON session with no ``surface_ref``,
no ``claude_session_id``, no ``local_liveness`` handle, and a purpose other than
``ORCHESTRATE`` has no transcript to measure and was previously skipped forever
(reading as LIVE and holding its lane slot). It is now aged from
``Session.started_at`` through the same ladder, and both events carry
``staleness_source`` (``transcript`` | ``session_age``) so ``stale_minutes``
stays interpretable. Still signal-only: elapsed age is evidence of
unobservability, never proof of death.

Once per page (#2153): the distress page fires once per *evidence key*
(``paused_status``, the staleness-basis transcript timestamp, the owned row's
status), stamped onto ``Session.liveness_attention_evidence_key``. The renotify
interval is only a re-evaluation cadence: a due re-evaluation with an unchanged
key re-arms the cadence and emits nothing. The page carries the last-record
evidence and the operator's close/requeue commands, built in the
:mod:`cw.reconcile.liveness_page` leaf module. Still signal-only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from cw.config import save_state
from cw.dev_queue import load_dev_queue
from cw.events import record_event
from cw.models import (
    DEFAULT_STAGE,
    LivenessBucket,
    OrchestratorEventType,
    QueueItemStatus,
    SessionOrigin,
    SessionPurpose,
)
from cw.reconcile import _deps
from cw.reconcile._shared import (
    _DANGLING_TOOL_USE_REASON,
    _FIX_LOOP_AWAIT_DEADLINE_EXCEEDED_REASON,
    _LIVE_STATUSES,
    _SESSION_UNRESPONSIVE_REASON,
    _STOPPED_WITHOUT_SENTINEL_REASON,
    _UNCONSUMED_QUEUE_NOTIFICATION_REASON,
    _USAGE_LIMITED_MID_TURN_REASON,
    DanglingToolUseEvidence,
    _detect_dangling_tool_use,
    _detect_unconsumed_queue_notification,
    _has_terminal_sentinel,
    _transcript_age_seconds,
    _unresolved_subagent_spawn_age_seconds,
    fix_dispatch_row_for_session,
    ticket_id_for_session,
)
from cw.reconcile.liveness_page import (
    compute_evidence_key,
    evidence_payload_fields,
    format_evidence_suffix,
    summarize_last_transcript_record,
)

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models import CwState, OrchestratorConfig, Session, Stage, TicketTask
    from cw.reconcile.liveness_page import LastRecordSummary

# Unit conversion for fix_loop_await_deadline_minutes, which is compared
# against a seconds-valued spawn age (#2012).
_SECONDS_PER_MINUTE = 60

# Fallback floor (minutes) used when both liveness_buckets_minutes is empty
# and a stage has no per-stage override — mirrors the historical
# IDLE_WATCHDOG_SECONDS-style hardcoded fallback pattern in _shared.py.
_DEFAULT_LIVENESS_FIRST_BUCKET_MINUTES = 15

# Index positions within OrchestratorConfig.liveness_buckets_minutes.
# Named to avoid PLR2004 magic-value comparisons in the length checks below;
# the ladder degrades gracefully (threshold simply unreachable) when the
# configured list is shorter than expected.
_STALE_30M_INDEX = 1
_STALE_45M_INDEX = 2

# What ``LivenessCandidate.stale_minutes`` measures (#2417). ``transcript`` is
# the transcript-mtime age of a surface-backed session; ``session_age`` is the
# time since ``Session.started_at`` for an unobservable session (no surface, no
# Claude session id, no local handle) that has no transcript to measure at all.
StalenessSource = Literal["transcript", "session_age"]
_SOURCE_TRANSCRIPT: StalenessSource = "transcript"
_SOURCE_SESSION_AGE: StalenessSource = "session_age"


@dataclass(frozen=True)
class LivenessCandidate:
    """Classification result from the liveness detect phase.

    A pure observation: no ``ProposedAction``, no disposition, no queue
    mutation. Only produced when the newly-classified bucket differs from
    the session's currently-persisted ``liveness_bucket`` (edge-detect, not
    a consecutive-observation counter like ``idle_observation_count``).
    See GitHub #1001.
    """

    session_id: str
    ticket_id: str | None
    client: str | None
    stage: Stage
    old_bucket: LivenessBucket
    new_bucket: LivenessBucket
    stale_minutes: float
    # Signal-only operator distress flag: True when this crossing enters the
    # top bucket AND the session has emitted no sentinel AND is not awaiting a
    # subagent *within its deadline* (multi-dimensional evidence, not bare
    # elapsed time). Drives a SESSION_NEEDS_ATTENTION + push in the act phase;
    # never a disposition.
    # #2135: withheld entirely for a row parked BLOCKED_ON_USER by the
    # Stop-hook abandoned-exit park, which has already paged through its own
    # session.needs_attention. See _is_parked_stopped_without_sentinel.
    distress: bool = False
    # #2012 — how long this session's outstanding subagent spawn has been
    # unresolved, or None when there is no outstanding spawn (or no readable
    # stamp age for one). Read once in the detect phase so the act phase never
    # re-reads the stamp mid-tick.
    spawn_age_seconds: float | None = None
    # #2012 — set (to the effective deadline, in minutes) ONLY when distress
    # fired *because* an outstanding subagent spawn blew that deadline, rather
    # than because no spawn explained the quietness. Both the discriminant for
    # the fix_loop_await_deadline_exceeded paused_status and the value its
    # breadcrumb names. Precomputed from config here for the same reason
    # next_renotify_eligible_at is: the act phase takes no config.
    spawn_deadline_minutes: int | None = None
    # #1482 — the unresolved, non-subagent tool_use evidence explaining this
    # session's quietness, or None when there is none (or when it doesn't
    # apply). Computed only when spawn_age is None (mirrors
    # spawn_deadline_minutes' own gating) -- an outstanding subagent spawn is
    # #2012's/#1969's domain, never this one's, so the two fields are
    # mutually exclusive by construction.
    dangling_tool_use: DanglingToolUseEvidence | None = None
    # #2251 — the redacted text of a queue-operation enqueue notification left
    # unconsumed at the transcript tail, or None. Gated exactly like
    # dangling_tool_use (distress_base and spawn_age is None) and computed
    # first; when set, the dangling_tool_use scan is skipped, so the two are
    # mutually exclusive by construction.
    unconsumed_queue_notification: str | None = None
    elapsed_seconds: float = 0.0
    # RFC 0008 W2 re-evaluation cadence (#1858, #2153). Set whenever the
    # distress gate held (a page OR a deduped re-evaluation); the next time this
    # session is re-evaluated, stamped onto
    # Session.liveness_attention_next_eligible_at. On a page it is also the
    # payload's renotify_marker -- once per page, not once per interval.
    next_renotify_eligible_at: datetime | None = None
    # #2417 — which evidence ``stale_minutes`` was measured from. Carried into
    # both liveness events so the number stays interpretable. A ``session_age``
    # candidate skips every worktree-scoped distress gate (spawn stamp,
    # transcript-tail scans): a reused worktree's leftovers belong to an
    # earlier stage, never to a session that has no transcript of its own.
    staleness_source: StalenessSource = _SOURCE_TRANSCRIPT
    # #2153 — the page's dedup key (liveness_page.compute_evidence_key), set
    # whenever the distress gate held; the last-record summary, set only on a
    # page (never on a deduped re-evaluation or a session_age candidate); and
    # whether the key equalled the stored one, which turns distress off so the
    # act phase only re-arms the cadence.
    evidence_key: str | None = None
    last_record: LastRecordSummary | None = None
    deduped: bool = False
    # #4001 — True when this session is a fix dispatch attributed to its queue
    # row through ``fix_dispatch_session_id`` (see _attribute_session). The
    # page then names that row's ticket and stage, but ``requeue_command`` stays
    # null: a requeue --from-cancelled is wrong for a live RUNNING review row
    # that closing the fix session releases through the fix_dispatch watcher.
    fix_dispatch: bool = False


def _attribute_session(
    session: Session,
    task_by_ticket: dict[str, TicketTask],
) -> tuple[str | None, TicketTask | None, TicketTask | None]:
    """Attribute a daemon session to its ticket, row and fix row (#4001).

    Returns ``(ticket_id, task, fix_row)``. The name-derived path is unchanged:
    ``task`` is the row for the name's ticket and stays ``None`` for a fix
    session, so the parked/usage-limit predicates and the evidence key keep
    their current behavior. Only when the name yields no ticket does the fix
    binding supply ``ticket_id`` and ``fix_row``. A shadowed row (last-row-wins
    across clients) fails open to ``(None, None, None)``.
    """
    ticket_id = ticket_id_for_session(session.name)
    if ticket_id is not None:
        return ticket_id, task_by_ticket.get(ticket_id), None
    fix_row = fix_dispatch_row_for_session(session, task_by_ticket.values())
    if fix_row is None:
        return None, None, None
    return fix_row.ticket_id, None, fix_row


def _classify_liveness_bucket(
    stale_minutes: float,
    *,
    stage: Stage,
    config: OrchestratorConfig,
) -> LivenessBucket:
    """Classify staleness into a bucket via floor-suppression.

    *stale_minutes* is evidence-source-neutral: transcript-mtime age for the
    ordinary sweep, session age for the unobservable-session fallback (#2417);
    the other callers pass their own staleness measures.

    The per-stage floor (``liveness_first_bucket_by_stage``, falling back to
    ``liveness_buckets_minutes[0]``) is checked FIRST: below it a session is
    always LIVE, regardless of the global thresholds. Global thresholds are
    then evaluated top-down (45m, then 30m, else 15m). Branch order is
    load-bearing — the floor check must precede the global-threshold checks,
    or a session at 32m with a 35m floor and a 30m global stale_30m threshold
    would wrongly classify stale_30m instead of live.

    The stale_30m threshold is additionally gated on exceeding the floor: a
    global threshold at or below the effective floor for a stage is entirely
    swallowed by the floor's own (stale_15m) rung rather than separately
    firing, since every stale_minutes value that clears the floor trivially
    also clears a smaller global threshold. Concretely, an IMPL session
    (floor=35, global stale_30m=30) ascending 30/34/38/42/44 minutes must
    never emit stale_30m — it goes straight from LIVE (<35) to stale_15m
    (>=35, <45). Labels otherwise keep their global-threshold identity; only
    the entry point moves. stale_45m needs no such guard: it is always the
    top rung, so crossing it is correct regardless of where the floor sits.
    See the RFC 0008 W2 round-2 binding decision (GitHub #1001).

    Degrades gracefully when ``liveness_buckets_minutes`` is misconfigured to
    a length other than 3: missing thresholds are simply never reached.
    """
    thresholds = config.liveness_buckets_minutes
    default_floor = (
        thresholds[0] if thresholds else _DEFAULT_LIVENESS_FIRST_BUCKET_MINUTES
    )
    floor = config.liveness_first_bucket_by_stage.get(stage, default_floor)
    if stale_minutes < floor:
        return LivenessBucket.LIVE
    threshold_45m = (
        thresholds[_STALE_45M_INDEX] if len(thresholds) > _STALE_45M_INDEX else None
    )
    if threshold_45m is not None and stale_minutes >= threshold_45m:
        return LivenessBucket.STALE_45M
    threshold_30m = (
        thresholds[_STALE_30M_INDEX] if len(thresholds) > _STALE_30M_INDEX else None
    )
    if (
        threshold_30m is not None
        and threshold_30m > floor
        and stale_minutes >= threshold_30m
    ):
        return LivenessBucket.STALE_30M
    return LivenessBucket.STALE_15M


def _is_parked_stopped_without_sentinel(
    task: TicketTask | None, session: Session
) -> bool:
    """True iff *task* is parked by the #2135 abandoned-exit park FOR *session*.

    Signal-only suppression key for the distress leg: the row has already
    paged via its own ``session.needs_attention``, so a second recurring
    ``session_unresponsive`` for the same condition is noise. Any other
    disposition (or no task at all) keeps paging.

    Matched by ``session_id`` because ``task_by_ticket`` is keyed by bare
    ticket id (client stripped, last row wins), so two clients' tickets
    sharing an id -- or a same-client add-after-terminal duplicate -- can
    resolve to the wrong row. A collision must fail open to paging, never
    silence a page; the park deliberately leaves ``session_id`` set, so the
    match costs one conjunct.
    """
    return (
        task is not None
        and task.status is QueueItemStatus.BLOCKED_ON_USER
        and task.disposition == _STOPPED_WITHOUT_SENTINEL_REASON
        and task.session_id == session.id
    )


def _has_usage_limit_act_for(task: TicketTask | None, session: Session) -> bool:
    """True iff *task* carries a mid-turn usage-limit act for *session* (#2324).

    That act already paged through its own ``session.needs_attention`` and is
    dispositioning the row, so a ``session_unresponsive`` page for the same
    quiet session is noise. Matched by the intent's ``session_id`` for the
    same ticket-keyed-lookup reason as
    :func:`_is_parked_stopped_without_sentinel`: a collision fails open to
    paging.
    """
    return (
        task is not None
        and task.usage_limit_act is not None
        and task.usage_limit_act.session_id == session.id
    )


def _is_parked_usage_limited_mid_turn(
    task: TicketTask | None, session: Session
) -> bool:
    """True iff *task* is parked by the mid-turn usage-limit act FOR *session*.

    The signal-only branch of that act parks the row BLOCKED_ON_USER /
    ``usage_limited_mid_turn`` and leaves the session alive. The park
    transition clears ``usage_limit_act``, so :func:`_has_usage_limit_act_for`
    stops matching the moment it lands, yet the quiet session is still fully
    explained by the act's earlier ``session.needs_attention``. Same shape and
    same fail-open-to-paging ``session_id`` match as
    :func:`_is_parked_stopped_without_sentinel`: the park deliberately leaves
    ``session_id`` set (#2324).
    """
    return (
        task is not None
        and task.status is QueueItemStatus.BLOCKED_ON_USER
        and task.disposition == _USAGE_LIMITED_MID_TURN_REASON
        and task.session_id == session.id
    )


def _is_unobservable_session(session: Session) -> bool:
    """True iff *session* has no surface, no Claude id, and no local handle.

    The #2417 fallback population: nothing exists to read a transcript from
    (no ``surface_ref`` / ``claude_session_id``) and no local process handle
    hands authority to ``reconcile/local.py``. ``ORCHESTRATE`` sessions are
    excluded, mirroring doctor wedge class 9 (#2237). Handle-less ``codex``
    rows are deliberately NOT excluded; the act is signal-only.
    """
    return (
        session.surface_ref is None
        and session.claude_session_id is None
        and session.local_liveness is None
        and session.purpose is not SessionPurpose.ORCHESTRATE
    )


def _staleness_evidence(
    session: Session,
    *,
    now: datetime,
    native_live: set[str],
) -> tuple[float, StalenessSource] | None:
    """Return ``(age_seconds, source)`` for *session*, or None to skip it.

    An unobservable session ages from ``started_at`` and NEVER consults
    ``_transcript_age_seconds``: its widened sibling-transcript glob would
    attribute any post-start ``*.jsonl`` in a reused worktree (a lingering
    earlier-stage worker, an operator session) to this session and label that
    unattributable data ``transcript`` (#2417). Every other session keeps the
    original gate: ``surface_ref`` present in the daemon roster and a readable
    transcript, else skipped this tick (fail-open).
    """
    if _is_unobservable_session(session):
        return (now - session.started_at).total_seconds(), _SOURCE_SESSION_AGE
    if session.surface_ref is None or session.surface_ref not in native_live:
        return None
    age_seconds = _transcript_age_seconds(session, now)
    if age_seconds is None:
        return None
    return age_seconds, _SOURCE_TRANSCRIPT


def _detect_liveness_candidates(
    state: CwState,
    *,
    now: datetime,
    native_live: set[str],
    config: OrchestratorConfig,
    task_by_ticket: dict[str, TicketTask],
) -> list[LivenessCandidate]:
    """Pure classification phase for the liveness-bucket sweep.

    Returns a list of :class:`LivenessCandidate` objects: one per session
    whose newly-classified bucket differs from its persisted
    ``liveness_bucket`` (a bucket crossing), plus one per session that stays
    latched at ``STALE_45M`` with no crossing but whose re-evaluation cadence
    is due (a level-detect re-evaluation, #1858). A distress candidate whose
    evidence key equals the stored one comes back ``deduped`` with
    ``distress=False``: once per page, the interval only re-evaluates
    (#2153). Makes zero writes to state, queue, or event bus.

    The ``distress`` flag additionally carves out a row parked by the #2135
    abandoned-exit park (see :func:`_is_parked_stopped_without_sentinel`); the
    candidate itself is still produced, so the bucket latch is unaffected.

    Gating (RFC 0008 W2 round-1, R2): DAEMON origin + status in
    ``_LIVE_STATUSES`` + ``surface_ref`` present in *native_live* — the same
    3-condition gate as ``_detect_idle_candidates``, deliberately WITHOUT its
    ``_has_terminal_sentinel`` check (a session that already emitted a
    sentinel this tick can still cross a staleness bucket before its task
    routes). A session whose transcript cannot be located is skipped this
    tick (fail-open — no bucket assigned without positive staleness
    evidence). See GitHub #1001.

    The one exception (#2417) is an *unobservable* session — null
    ``surface_ref``, null ``claude_session_id``, no ``local_liveness`` handle,
    purpose not ``ORCHESTRATE`` (see :func:`_is_unobservable_session`): it is
    classified by its age since ``started_at`` through the same ladder, with
    ``staleness_source="session_age"``, instead of being skipped forever.
    """
    candidates: list[LivenessCandidate] = []
    for session in state.sessions:
        # A registered orchestrator waits quietly for pushes by design (#3967).
        if session.origin is not SessionOrigin.DAEMON or session.is_orchestrator:
            continue
        if session.status not in _LIVE_STATUSES:
            continue
        evidence = _staleness_evidence(session, now=now, native_live=native_live)
        if evidence is None:
            continue
        age_seconds, staleness_source = evidence
        stale_minutes = age_seconds / 60.0
        ticket_id, task, fix_row = _attribute_session(session, task_by_ticket)
        stage_row = task if task is not None else fix_row
        stage = stage_row.stage if stage_row is not None else DEFAULT_STAGE
        new_bucket = _classify_liveness_bucket(
            stale_minutes, stage=stage, config=config
        )
        # is_renotify: level-detect for a session still latched at the top
        # bucket whose renotify debounce window has elapsed (#1858). Mutually
        # exclusive with is_crossing by construction, so a session recovering
        # out of STALE_45M this same tick is always classified as a crossing,
        # never double-counted as a renotify.
        is_crossing = new_bucket != session.liveness_bucket
        is_renotify = (
            not is_crossing
            and new_bucket is LivenessBucket.STALE_45M
            and (
                session.liveness_attention_next_eligible_at is None
                or now >= session.liveness_attention_next_eligible_at
            )
        )
        if not is_crossing and not is_renotify:
            continue
        # Distress evaluation (signal-only): only entering/staying at the top
        # bucket qualifies, and only when the quietness is not explained by an
        # already-emitted sentinel or by an outstanding agent_spawn_stamp entry
        # that is still INSIDE its deadline. Re-evaluated fresh on every
        # renotify check, not latched from the initial fire. All reads —
        # detect-phase purity preserved (ADR-0006 inv. 1).
        #
        # #2012: the subagent-await conjunct used to be an unconditional
        # `not _read_unresolved_subagent_spawn(...)` — any outstanding spawn
        # suppressed the operator signal forever, with no age bound at all,
        # which is precisely why a wedged fix-loop dispatch stayed invisible to
        # this otherwise correctly-armed watchdog. The suppression is now
        # bounded: past fix_loop_await_deadline_minutes it lifts. A spawn_age
        # of None means "no outstanding spawn, or no readable bound for one",
        # and both must NOT suppress — an unbounded wait is the failure mode.
        # Still signal-only: no disposition follows from the deadline
        # (ADR-0014).
        #
        # #2135: a row the Stop hook already parked BLOCKED_ON_USER on
        # abandoned-exit evidence paged once through its own
        # session.needs_attention; re-paging it here is noise. Signal-only --
        # nothing is mutated, the bucket latch and session.liveness_changed
        # still fire below, and the predicate is re-evaluated every tick, so a
        # requeued row (status leaves BLOCKED_ON_USER) is distress-eligible
        # again with no special casing.
        #
        # #2324: the mid-turn usage-limit act is withheld on the same terms,
        # both while its intent is in flight and once its signal-only park
        # has landed (which clears the intent but leaves the session alive).
        is_top_bucket = new_bucket is LivenessBucket.STALE_45M
        distress_base = (
            is_top_bucket
            and not _has_terminal_sentinel(session)
            and not _is_parked_stopped_without_sentinel(task, session)
            and not _has_usage_limit_act_for(task, session)
            and not _is_parked_usage_limited_mid_turn(task, session)
        )
        # #2417: the spawn-stamp read and both transcript-tail scans are
        # worktree-scoped. A session_age candidate has no transcript of its
        # own, and a reused worktree's stamp/transcript belong to an earlier
        # stage, so none of the three may suppress or reshape its page.
        scan_worktree = distress_base and staleness_source == _SOURCE_TRANSCRIPT
        spawn_age = (
            _unresolved_subagent_spawn_age_seconds(session.worktree_path, now)
            if scan_worktree
            else None
        )
        # #1482 / #2251 — only scanned when no outstanding subagent spawn
        # explains the quietness (spawn_age is None); an outstanding spawn is
        # #2012's domain regardless of what else is in the transcript. The
        # more specific unconsumed-notification signal is checked first and,
        # when present, skips the dangling_tool_use scan.
        unconsumed_queue_notification = (
            _detect_unconsumed_queue_notification(session)
            if scan_worktree and spawn_age is None
            else None
        )
        dangling_tool_use = (
            _detect_dangling_tool_use(session)
            if scan_worktree
            and spawn_age is None
            and unconsumed_queue_notification is None
            else None
        )
        deadline_seconds = config.fix_loop_await_deadline_minutes * _SECONDS_PER_MINUTE
        deadline_exceeded = spawn_age is not None and spawn_age >= deadline_seconds
        distress = distress_base and (spawn_age is None or deadline_exceeded)
        if is_renotify and not distress:
            # Re-evaluation due but no longer distress-eligible this tick
            # (e.g. a terminal sentinel landed since the last check). No
            # candidate, no mutation -- next_eligible_at is left as-is so
            # this is re-checked (cheaply) on every subsequent tick without
            # needing a separate rearm. A distress re-evaluation whose key is
            # unchanged is NOT skipped here: _page_evidence marks it deduped.
            continue
        next_renotify_eligible_at = (
            now + timedelta(minutes=config.liveness_attention_renotify_interval_minutes)
            if distress
            else None
        )
        candidate = LivenessCandidate(
            session_id=session.id,
            ticket_id=ticket_id,
            client=session.client,
            stage=stage,
            old_bucket=session.liveness_bucket,
            new_bucket=new_bucket,
            stale_minutes=stale_minutes,
            distress=distress,
            spawn_age_seconds=spawn_age,
            spawn_deadline_minutes=(
                config.fix_loop_await_deadline_minutes
                if distress and deadline_exceeded
                else None
            ),
            elapsed_seconds=(now - session.started_at).total_seconds(),
            next_renotify_eligible_at=next_renotify_eligible_at,
            dangling_tool_use=dangling_tool_use,
            unconsumed_queue_notification=unconsumed_queue_notification,
            staleness_source=staleness_source,
            fix_dispatch=fix_row is not None,
        )
        # #2153: a deduped distress candidate is still appended -- the act
        # phase re-arms its cadence -- so the skip above stays the only one.
        if distress:
            candidate = _page_evidence(candidate, session, task)
        candidates.append(candidate)
    return candidates


def _page_evidence(
    candidate: LivenessCandidate, session: Session, task: TicketTask | None
) -> LivenessCandidate:
    """Attach the #2153 evidence key, deduping against the stored one.

    The cheap key comes first; the full-transcript summary scan runs only when
    the key changed (never for a ``session_age`` candidate, which has no
    transcript of its own). An equal key turns ``distress`` off and marks the
    candidate ``deduped`` so the act phase only re-arms the cadence.
    """
    paused_status, _ = _distress_signal_text(candidate)
    session_age = candidate.staleness_source == _SOURCE_SESSION_AGE
    key = compute_evidence_key(
        session, paused_status=paused_status, task=task, session_age=session_age
    )
    if key == session.liveness_attention_evidence_key:
        return replace(candidate, distress=False, deduped=True, evidence_key=key)
    return replace(
        candidate,
        evidence_key=key,
        last_record=None if session_age else summarize_last_transcript_record(session),
    )


def _distress_signal_text(candidate: LivenessCandidate) -> tuple[str, str]:
    """Return the ``(paused_status, breadcrumbs)`` pair for a distress fire.

    Four shapes:

    * **An unconsumed queue-operation enqueue at the transcript tail** (#2251)
      — ``unconsumed_queue_notification``, naming the (redacted) notification
      text: typically a backgrounded Bash call's completion that a headless
      session was never resumed to process.
    * **An unresolved, non-subagent tool_use at the transcript tail** (#1482)
      — ``dangling_tool_use``, naming the tool (and, when available, a
      redacted command snippet) most commonly an orphaned permission prompt
      no headless session can answer.
    * **No outstanding subagent spawn and no dangling tool_use** — the
      historical ``session_unresponsive`` signal, byte-identical to its
      pre-#2012 text so existing consumers and operator muscle memory are
      undisturbed.
    * **An outstanding spawn past its deadline** (#2012) —
      ``fix_loop_await_deadline_exceeded``, naming both how long the spawn has
      been unresolved and the deadline it blew. R3's bar for this deadline was
      that it "knows what it is waiting for and can name what failed"; a
      generic ``session_unresponsive`` would not, and the operator's next move
      differs (chase a dispatch that produced no subagent, vs. a session that
      simply went quiet).

    The first two are each mutually exclusive with the deadline branch by
    construction -- both are only computed when ``spawn_age`` (and therefore
    ``spawn_deadline_minutes``) is ``None`` -- so checking them first cannot
    shadow it; and the first two exclude each other (the dangling_tool_use scan
    is skipped when a notification was found). All four are signal-only: the
    session is left running either way (ADR-0014).

    A fifth, source-keyed shape precedes all four (#2417): a ``session_age``
    candidate (no surface, no Claude id, no transcript, no local handle) has no
    transcript to call flat, so it reports session-age/unobservable evidence
    under the same ``session_unresponsive`` paused_status. The worktree-scoped
    scans are skipped for it, so the four shapes above are unreachable for it.
    """
    if candidate.staleness_source == _SOURCE_SESSION_AGE:
        return (
            _SESSION_UNRESPONSIVE_REASON,
            f"session age {candidate.stale_minutes:.0f}m at stage "
            f"{candidate.stage.value}; elapsed {candidate.elapsed_seconds:.0f}s; "
            "no surface, no Claude session id, no transcript, no local "
            "liveness handle (unobservable — never started or "
            "unmonitorable); no sentinel; session left running",
        )
    common = (
        f"transcript flat {candidate.stale_minutes:.0f}m at stage "
        f"{candidate.stage.value}; elapsed {candidate.elapsed_seconds:.0f}s"
    )
    if candidate.unconsumed_queue_notification is not None:
        return (
            _UNCONSUMED_QUEUE_NOTIFICATION_REASON,
            f"{common}; no sentinel, no pending subagent; transcript tail is an "
            "unconsumed queue-operation enqueue notification the session was "
            "never resumed to process: "
            f"{candidate.unconsumed_queue_notification}; session left running",
        )
    if candidate.dangling_tool_use is not None:
        evidence = candidate.dangling_tool_use
        snippet = f" ({evidence.command_snippet})" if evidence.command_snippet else ""
        return (
            _DANGLING_TOOL_USE_REASON,
            f"{common}; no sentinel, no pending subagent; unresolved "
            f"{evidence.tool_name} call{snippet}; session left running",
        )
    deadline_minutes = candidate.spawn_deadline_minutes
    if deadline_minutes is None:
        return (
            _SESSION_UNRESPONSIVE_REASON,
            f"{common}; no sentinel, no pending subagent; session left running",
        )
    spawn_minutes = (candidate.spawn_age_seconds or 0.0) / _SECONDS_PER_MINUTE
    return (
        _FIX_LOOP_AWAIT_DEADLINE_EXCEEDED_REASON,
        f"{common}; no sentinel; subagent spawn unresolved for "
        f"{spawn_minutes:.0f}m, past the {deadline_minutes}m await deadline; "
        "session left running",
    )


def _act_on_liveness_candidates(
    state: CwState,
    candidates: list[LivenessCandidate],
) -> None:
    """Act phase: latch each crossing candidate's new bucket and emit its
    events.

    Every candidate here represents either a bucket crossing (mutates state
    and emits ``SESSION_LIVENESS_CHANGED``) or a due re-evaluation at an
    already-latched top bucket (bucket untouched, #1858). A ``distress``
    candidate pages once (:func:`_fire_dead_session_page`); a ``deduped`` one
    only re-arms the re-evaluation cadence -- no event, no push (#2153).
    Calls ``save_state(state)`` once when any candidates are present,
    mirroring the other reconcile act phases. See GitHub #1001.
    """
    if not candidates:
        return
    session_by_id = {s.id: s for s in state.sessions}
    for candidate in candidates:
        # Every candidate was derived from this same state.sessions list in
        # the detect phase (see _detect_liveness_candidates), so the lookup
        # always hits — matches the direct-index pattern used by sibling
        # act phases (e.g. stalled.py) rather than a defensive .get().
        session = session_by_id[candidate.session_id]
        if candidate.old_bucket != candidate.new_bucket:
            session.liveness_bucket = candidate.new_bucket
            record_event(
                OrchestratorEventType.SESSION_LIVENESS_CHANGED,
                {
                    "session_id": candidate.session_id,
                    "ticket_id": candidate.ticket_id,
                    "client": candidate.client,
                    "stage": candidate.stage.value,
                    "old_bucket": candidate.old_bucket.value,
                    "new_bucket": candidate.new_bucket.value,
                    "stale_minutes": candidate.stale_minutes,
                    "staleness_source": candidate.staleness_source,
                },
                correlation_id=candidate.ticket_id,
            )
            if candidate.new_bucket is not LivenessBucket.STALE_45M:
                session.liveness_attention_next_eligible_at = None
                session.liveness_attention_evidence_key = None
        if candidate.distress:
            _fire_dead_session_page(session, candidate)
        elif candidate.deduped:
            session.liveness_attention_next_eligible_at = _require_next_eligible_at(
                candidate
            )
    save_state(state)


def _require_next_eligible_at(candidate: LivenessCandidate) -> datetime:
    """Narrow ``next_renotify_eligible_at``, failing loud if it is missing.

    It is always set alongside distress (and therefore on a deduped
    candidate) in the detect phase; narrowing explicitly rather than trusting
    the invariant silently keeps ``.isoformat()`` mypy-safe and fail-loud.
    """
    next_eligible_at = candidate.next_renotify_eligible_at
    if next_eligible_at is None:
        msg = (
            "liveness candidate has distress=True but no "
            "next_renotify_eligible_at (detect-phase invariant violated)"
        )
        raise ValueError(msg)
    return next_eligible_at


def _fire_dead_session_page(session: Session, candidate: LivenessCandidate) -> None:
    """Emit the once-per-evidence-key dead-session page (#1858, #2153).

    Stamps the re-evaluation cadence and the evidence key together, then
    emits ``SESSION_NEEDS_ATTENTION`` -- the historical breadcrumb
    byte-identical plus the evidence/remedy suffix, and the additive payload
    keys -- and one push. Signal-only: nothing is closed or requeued.
    """
    next_eligible_at = _require_next_eligible_at(candidate)
    evidence_key = candidate.evidence_key
    if evidence_key is None:
        msg = (
            "liveness candidate has distress=True but no evidence_key "
            "(detect-phase invariant violated)"
        )
        raise ValueError(msg)
    session.liveness_attention_next_eligible_at = next_eligible_at
    session.liveness_attention_evidence_key = evidence_key
    paused_status, breadcrumbs = _distress_signal_text(candidate)
    # #4001: a fix session names its row's ticket but gets no requeue remedy.
    requeue_ticket_id = None if candidate.fix_dispatch else candidate.ticket_id
    suffix = format_evidence_suffix(
        candidate.last_record,
        session_id=session.id,
        ticket_id=requeue_ticket_id,
        client=session.client,
        stale_minutes=candidate.stale_minutes,
        session_age=candidate.staleness_source == _SOURCE_SESSION_AGE,
    )
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": session.id,
            "session_name": session.name,
            "client": session.client,
            "ticket_id": candidate.ticket_id,
            "claude_session_id": session.claude_session_id,
            "paused_status": paused_status,
            "breadcrumbs": breadcrumbs + suffix,
            "crashed": False,
            "stage": candidate.stage.value,
            "stale_minutes": candidate.stale_minutes,
            "elapsed_seconds": candidate.elapsed_seconds,
            "staleness_source": candidate.staleness_source,
            "renotify_marker": next_eligible_at.isoformat(),
            **evidence_payload_fields(
                candidate.last_record,
                session_id=session.id,
                ticket_id=requeue_ticket_id,
                client=session.client,
                evidence_key=evidence_key,
            ),
        },
        correlation_id=candidate.ticket_id,
    )
    # One push per page, never per re-evaluation: a deduped candidate never
    # reaches here (#2153).
    _deps.fire_push_notification(session.name, session.client)


def record_session_liveness_changes(
    state: CwState,
    *,
    now: datetime,
    native_live: set[str],
    config: OrchestratorConfig,
    task_by_ticket: dict[str, TicketTask] | None = None,
) -> list[LivenessCandidate]:
    """Detect and latch transcript-staleness bucket crossings for DAEMON sessions.

    Combines the detect and act phases (mirrors
    ``flag_silently_idle_daemon_sessions`` / ``revert_stalled_headless_sessions``
    in sibling submodules). ``task_by_ticket`` may be pre-loaded by the caller
    to avoid a duplicate dev-queue read within the same reconcile tick; when
    omitted it is loaded here. Returns the list of crossings applied this
    tick. See GitHub #1001.
    """
    resolved_task_by_ticket = (
        task_by_ticket
        if task_by_ticket is not None
        else {t.ticket_id: t for t in load_dev_queue().tasks}
    )
    candidates = _detect_liveness_candidates(
        state,
        now=now,
        native_live=native_live,
        config=config,
        task_by_ticket=resolved_task_by_ticket,
    )
    _act_on_liveness_candidates(state, candidates)
    return candidates
