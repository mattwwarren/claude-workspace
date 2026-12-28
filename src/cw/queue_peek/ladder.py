"""The WAIT / PEEK / STOP recommendation ladder for ``cw queue peek``.

Pure scoring over a row's idle gap, PR state, sentinel status, attempt counters
and what the session is observably waiting on, with the thresholds it uses. No
I/O. The ladder takes no age: cw enforces no session timeout (ADR-0014), so how
long a session has run says nothing about whether to stop it (#4636).
"""

from __future__ import annotations

from cw.models import Stage

# Thresholds, in minutes. Purely advisory: nothing in cw acts on them, they
# recommend attention and peek/stop stays the OPERATOR's call.
IDLE_PEEK_MIN: int = 7  # idle this long with no PR → check for stall
IDLE_STALL_MIN: int = 15  # idle this long → likely stuck
IDLE_POST_PR_MIN: int = 5  # idle this long after PR shipped → stuck in stage5
STOP_UNPRODUCTIVE_ATTEMPTS_MIN: int = 3  # at or above this unproductive-attempt
# count → systemic failure (mirrors the admission gate's signal, GitHub
# #1750/#1768)

# idle_min at or below this = "demonstrably writing" (#2044) — any
# STOP-flavored verdict is downgraded to PEEK regardless of which arm
# proposed it, once, at the aggregation point, instead of each arm
# re-deriving its own liveness check.
#
# Grounded in the 2026-08-26/27 sprint's observed separation:
# false-positive STOP verdicts on live sessions fired at
# idle_min 0.0, 0.1, 0.3, 0.5 (#2017 sessions 8682e4d7, bf947d61,
# 7c159163); the sprint's one true-positive STOP fired at idle_min 31.5
# (#2029 session d505b5ef, all review subagents terminal). 2.0 sits
# inside that 0.5-to-31.5 gap with no observed values in it, so the
# exact value is not delicate — anything from ~1 to ~25 would have
# classified all of these identically.
IDLE_LIVE_MAX_MIN: float = 2.0

_STAGE_ORDER: tuple[Stage, ...] = (
    Stage.HARDEN,
    Stage.PLAN,
    Stage.IMPL,
    Stage.REVIEW,
    Stage.FINALIZE,
)


def _reached_deep_stage(high_water: Stage | None) -> bool:
    if high_water is None:
        # unknown = no signal; does NOT suppress STOP (per R2)
        return False
    return _STAGE_ORDER.index(high_water) >= _STAGE_ORDER.index(Stage.REVIEW)


def _name_wait(reason: str, waiting_on: str | None) -> str:
    """Append the observed wait, if any, to an idle-based reason (#4636)."""
    return reason if waiting_on is None else f"{reason}; waiting on {waiting_on}"


def _stage5_rec(idle_min: float | None, waiting_on: str | None) -> tuple[str, str]:
    """Return recommendation for a shipped+PR-open (stage-5 wait) session."""
    if idle_min is not None and idle_min > IDLE_STALL_MIN:
        reason = f"shipped + PR open but idle {idle_min:.0f}min — CI may be hung"
        return ("PEEK", _name_wait(reason, waiting_on))
    return ("WAIT", "shipped + PR open — auto-merge CI in progress")


def _stall_check(
    idle_min: float | None,
    pr_state: str | None,
    waiting_on: str | None,
) -> tuple[str, str]:
    """Return recommendation based on the idle thresholds.

    Handles the generic idle ladder when no PR-merge, stage-5 or retry-loop
    case applies. With *waiting_on* set every PEEK reason names the wait, and
    the no-PR stall is a PEEK instead of a STOP-OR-PEEK.
    """
    if idle_min is None:
        reason = "no assistant activity on record — verify session is alive"
        return ("PEEK", _name_wait(reason, waiting_on))
    if idle_min > IDLE_STALL_MIN and pr_state:
        reason = f"idle {idle_min:.0f}min with PR {pr_state} — check the session"
        return ("PEEK", _name_wait(reason, waiting_on))
    if idle_min > IDLE_PEEK_MIN and not pr_state:
        idle = f"idle {idle_min:.0f}min, no PR"
        if waiting_on is not None:
            return ("PEEK", f"{idle} — waiting on {waiting_on}")
        if idle_min > IDLE_STALL_MIN:
            return ("STOP-OR-PEEK", f"{idle} — likely stuck; peek before stop")
        return ("PEEK", f"{idle} — check for tool denial")
    return ("WAIT", f"idle {idle_min:.0f}min — below the stall thresholds")


def _score_session(
    idle_min: float | None,
    pr_state: str | None,
    sentinel_status: str | None,
    unproductive_attempts: int,
    stage_high_water: Stage | None = None,
    usage_limit_detected: bool = False,
    child_active: bool = False,
    waiting_on: str | None = None,
) -> tuple[str, str]:
    """Return the first matching arm's recommendation, before the liveness gate.

    *waiting_on* reaches the idle arms only: an observed wait does not soften
    the merged-PR or retry-loop verdict (#4636).
    """
    if pr_state == "MERGED" and idle_min is not None and idle_min > IDLE_POST_PR_MIN:
        return (
            "STOP",
            f"PR merged + worker idle {idle_min:.0f}min — stuck in post-create wait",
        )
    if sentinel_status == "shipped" and pr_state == "OPEN":
        return _stage5_rec(idle_min, waiting_on)
    if (
        unproductive_attempts >= STOP_UNPRODUCTIVE_ATTEMPTS_MIN
        and not _reached_deep_stage(stage_high_water)
        and not child_active
    ):
        if usage_limit_detected:
            return (
                "PEEK",
                f"unproductive attempt {unproductive_attempts} but usage-limit "
                "outage detected in transcript — verify before stopping",
            )
        return (
            "STOP",
            f"unproductive attempt {unproductive_attempts} — systemic, not transient",
        )
    return _stall_check(idle_min, pr_state, waiting_on)


def _gate_stop_on_liveness(
    rec: str, reason: str, idle_min: float | None
) -> tuple[str, str]:
    """Downgrade any STOP-flavored verdict to PEEK when idle_min shows the
    session is demonstrably writing (#2044).

    Applied once, after every _score_session arm has had its say, instead
    of as a per-arm condition each arm must remember to add — #2028/PR
    #2038 gated only the unproductive_attempts arm on child_active, and
    another arm reproduced the identical false-STOP 46 minutes later
    because it never consulted idle_min at all (#2044 comment 1). One
    gate at the verdict level closes every arm, present and future.

    idle_min is None (no signal) does NOT suppress STOP — mirrors
    _reached_deep_stage's "unknown = no signal" convention.
    """
    if not rec.startswith("STOP"):
        return rec, reason
    if idle_min is None or idle_min > IDLE_LIVE_MAX_MIN:
        return rec, reason
    return (
        "PEEK",
        f"{reason}; idle {idle_min:.1f}m indicates active writing — "
        "verify before stopping",
    )


def recommend(
    idle_min: float | None,
    pr_state: str | None,
    sentinel_status: str | None,
    unproductive_attempts: int,
    stage_high_water: Stage | None = None,
    usage_limit_detected: bool = False,
    child_active: bool = False,
    *,
    has_timestamps: bool = True,
    waiting_on: str | None = None,
) -> tuple[str, str]:
    """Return (recommendation, reasoning) from the peek-stop ladder.

    ``unproductive_attempts`` — not raw ``attempts`` — drives the
    STOP-by-attempt-count branch, mirroring the dispatch admission gate's
    #1750 signal (GitHub #1768). ``child_active`` (#2028) suppresses that
    same branch — an actively-writing subagent means the attempt counter is
    describing the session's past, not its present, so it must not
    independently drive a STOP while a child is demonstrably working; the
    row falls through to ``_stall_check``, which already reads the
    child-rescued ``idle_min``.

    ``has_timestamps`` is False when the row has neither an age nor an idle
    time. ``waiting_on`` (#4636) is ``waiting.describe_wait``'s phrase for the
    gate job, subagent or tool call the session is waiting on, or None. It
    turns the no-PR idle stall into a PEEK and is named in idle-based PEEK
    reasons; the merged-PR and retry-loop verdicts ignore it.

    Every arm's return value is finally routed through
    ``_gate_stop_on_liveness`` (#2044), which downgrades any STOP when
    ``idle_min`` shows the session is demonstrably writing. A future arm that
    returns a new STOP is covered automatically.
    """
    if has_timestamps:
        rec, reason = _score_session(
            idle_min=idle_min,
            pr_state=pr_state,
            sentinel_status=sentinel_status,
            unproductive_attempts=unproductive_attempts,
            stage_high_water=stage_high_water,
            usage_limit_detected=usage_limit_detected,
            child_active=child_active,
            waiting_on=waiting_on,
        )
    else:
        rec, reason = (
            "PEEK",
            _name_wait(
                "no transcript timestamps — verify session is alive", waiting_on
            ),
        )
    return _gate_stop_on_liveness(rec, reason, idle_min)
