"""Advisory ``start-context`` doctor check (#4102, RFC 0022 M2).

One line per ``(client, lane, stage)`` group: the median start-context token
count over sessions completed (or started) in the last 7 days. Informational
only: every line is ``ok=True, warn=False``, and there is no threshold or
budget judgment (ADR-0021, D-M3). Reads the hot ``sessions.json`` only, through
the already-loaded ``link_state``; never raises out of ``run_doctor``.
"""

from __future__ import annotations

import statistics
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from cw.doctor._shared import CheckResult

if TYPE_CHECKING:
    from cw.models import CwState, Session

_CHECK_NAME = "start-context"
_WINDOW_DAYS = 7
_NO_LANE = "none"
_NO_STAGE = "unknown"


def _in_window(session: Session, cutoff: datetime) -> bool:
    anchor = session.completed_at or session.started_at
    return anchor >= cutoff


def _group_key(session: Session) -> tuple[str, str, str]:
    stage = session.stage.value if session.stage else _NO_STAGE
    return (session.client, session.lane or _NO_LANE, stage)


def _group_detail(values: list[int]) -> str:
    median = round(statistics.median(values))
    return (
        f"median start context {median:,} tokens over {len(values)} session(s)"
        f" in the last {_WINDOW_DAYS}d"
    )


def _check_start_context(state: CwState | None) -> list[CheckResult]:
    """Report the recent start-context median per client, lane and stage."""
    if state is None:
        return [CheckResult(_CHECK_NAME, ok=True, detail="skipped: state did not load")]
    cutoff = datetime.now(UTC) - timedelta(days=_WINDOW_DAYS)
    groups: dict[tuple[str, str, str], list[int]] = {}
    for session in state.sessions:
        usage = session.usage
        if usage is None or usage.start_context_tokens is None:
            continue
        if not _in_window(session, cutoff):
            continue
        groups.setdefault(_group_key(session), []).append(usage.start_context_tokens)
    if not groups:
        return [
            CheckResult(
                _CHECK_NAME,
                ok=True,
                detail=(
                    f"no recorded sessions in the last {_WINDOW_DAYS}d;"
                    " see `cw session show <id>` for one session"
                ),
            )
        ]
    return [
        CheckResult(
            f"{_CHECK_NAME}/{client}/{lane}/{stage}",
            ok=True,
            detail=_group_detail(values),
        )
        for (client, lane, stage), values in sorted(groups.items())
    ]
