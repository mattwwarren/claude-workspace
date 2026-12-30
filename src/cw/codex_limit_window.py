"""The host-wide codex usage-limit hold (#4171).

When a codex turn fails with "You've hit your usage limit", every later codex
launch on this host fails the same way until the account resets: codex auth is
per host, not per client. This module keeps one fleet-wide deadline in the
``dispatch_state.json`` sidecar under :data:`CODEX_USAGE_LIMITED_UNTIL_KEY`.

- The detached codex job arms it (:func:`arm_codex_usage_limit`, called from
  ``cw.codex_usage.RecordingRunner``) before its session completes.
- The dispatch claim screens codex-backend PENDING rows against it
  (:func:`load_codex_usage_limited_until`); Claude and opencode rows are never
  held, and the per-client Claude window (``usage_limited_until``) is neither
  read nor written here.
- Routing requeues a ``codex_usage_limit`` park uncharged while the hold is
  live.
- ``cw dev-queue usage-limit clear-codex`` lifts it
  (:func:`clear_codex_usage_limit`).

A lapse needs no event and no clear mark: every reader re-reads the key and
ignores a deadline already passed.

Unrelated to :mod:`cw.codex_usage`, which is token accounting.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import yaml

from cw.config import load_orchestrator_config
from cw.dispatch_state import (
    _load_dispatch_state_raw,
    _parse_future_instant,
    mutate_dispatch_state,
    record_usage_limit_armed,
    resolve_usage_limited_until,
)
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import CODEX_BACKEND, OrchestratorConfig, OrchestratorEventType
from cw.native_daemon import _local_now

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

#: The sidecar key of the host-wide codex hold: one ISO deadline.
CODEX_USAGE_LIMITED_UNTIL_KEY: Final = "codex_usage_limited_until"

#: The command that lifts the hold early, named in every operator surface.
CLEAR_CODEX_COMMAND: Final = "cw dev-queue usage-limit clear-codex"

# codex-cli 0.177.1 names the reset as "try again at 3:05 PM" (same local day)
# or "try again at Dec 15th, 2026 3:05 PM" (another day). Bounded: fixed-width
# fields, no nested quantifiers. "try again later" has no time and no match.
_RESET_PATTERN = re.compile(
    r"try again at\s+"
    r"(?:(?P<month>[A-Za-z]{3})\s+(?P<day>\d{1,2})(?:st|nd|rd|th),\s+"
    r"(?P<year>\d{4})\s+)?"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\s?(?P<meridiem>[AaPp][Mm])",
    re.IGNORECASE,
)
# A fixed month table: no locale-dependent ``strptime``.
_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_HOURS_ON_A_CLOCK: Final = 12
# The message drops seconds, so the stated minute is rounded up by one.
_RESET_SLACK: Final = timedelta(minutes=1)

_ARM_WRITE_FAILED = "codex usage-limit hold: sidecar write failed for %s"
_LOG_PREFIX = "codex usage-limit hold"


def _wall_clock(match: re.Match[str], now: datetime) -> datetime:
    """The stated local wall-clock instant; ``ValueError`` when impossible."""
    hour = int(match["hour"])
    if not 1 <= hour <= _HOURS_ON_A_CLOCK:
        msg = f"hour {hour} is not on a 12-hour clock"
        raise ValueError(msg)
    hour %= _HOURS_ON_A_CLOCK
    if match["meridiem"].lower() == "pm":
        hour += _HOURS_ON_A_CLOCK
    if match["month"] is None:
        return now.replace(
            hour=hour, minute=int(match["minute"]), second=0, microsecond=0
        )
    month = _MONTHS.index(match["month"].lower()) + 1
    return datetime(
        int(match["year"]),
        month,
        int(match["day"]),
        hour,
        int(match["minute"]),
        tzinfo=now.tzinfo,
    )


def parse_codex_usage_limit_reset(message: str, *, now: datetime) -> datetime | None:
    """The reset instant a codex usage-limit *message* names, or ``None``.

    *now* is an aware instant in the host zone: a time with no date is read on
    *now*'s local day, in that zone. The stated minute gains one minute, since
    the format drops seconds. "try again later", an unknown month and an
    impossible date or time give ``None``; so does no match at all.
    """
    match = _RESET_PATTERN.search(message)
    if match is None:
        return None
    try:
        return _wall_clock(match, now) + _RESET_SLACK
    except ValueError:
        return None


def _codex_until_from_payload(payload: Mapping[str, Any]) -> datetime | None:
    return _parse_future_instant(
        payload.get(CODEX_USAGE_LIMITED_UNTIL_KEY), datetime.now(UTC)
    )


def load_codex_usage_limited_until() -> datetime | None:
    """The live codex hold's deadline, or ``None`` when there is none.

    An unlocked read of the atomically written sidecar, like
    :func:`cw.dispatch_state.load_usage_limited_until`. It takes no lock and
    runs no subprocess, so routing may call it under ``dev_queue_lock`` and
    ``sessions_lock`` (ADR-0019); it must not take ``dispatch_state_lock``. A
    lapsed, naive or malformed value, or an unreadable sidecar, reads as
    ``None``.
    """
    return _codex_until_from_payload(_load_dispatch_state_raw())


def merge_and_save_codex_usage_limited_until(until: datetime) -> bool:
    """Persist *until* as the hold unless a later one is already live.

    The one writer of the key: a locked read-merge-write that never shortens
    a live hold. Returns True only when the hold changed and was persisted; a
    write failure is logged and returns False.
    """
    changed = False

    def _merge(payload: dict[str, Any]) -> bool:
        nonlocal changed
        current = _codex_until_from_payload(payload)
        if current is not None and current >= until:
            return False
        payload[CODEX_USAGE_LIMITED_UNTIL_KEY] = until.isoformat()
        changed = True
        return True

    written = mutate_dispatch_state(
        _merge, failure_msg=_ARM_WRITE_FAILED, failure_args=(until.isoformat(),)
    )
    return written and changed


def _backoff_seconds() -> int:
    """``usage_limit_backoff_seconds`` from orchestrator.yaml, or its default."""
    try:
        return load_orchestrator_config(create=False).usage_limit_backoff_seconds
    except (CwError, OSError, yaml.YAMLError) as exc:
        logger.warning(
            "%s: orchestrator.yaml could not be read (%s); using the default "
            "usage_limit_backoff_seconds",
            _LOG_PREFIX,
            type(exc).__name__,
        )
        return OrchestratorConfig().usage_limit_backoff_seconds


def arm_codex_usage_limit(message: str, *, ticket_id: str) -> datetime | None:
    """Arm the host-wide codex hold for a usage-limit *message*; never raises.

    The deadline is the reset the message names, else the flat
    ``usage_limit_backoff_seconds`` (also for a past or distant reset). Only a
    write that changed the hold logs the arm WARNING and records
    ``dispatch.usage_limit_armed`` with ``backend: "codex"``. A config,
    sidecar or event-log failure is logged and swallowed, so the turn result
    always reaches its caller. Returns the deadline when it was armed.
    """
    reset_at = parse_codex_usage_limit_reset(message, now=_local_now())
    until = resolve_usage_limited_until(datetime.now(UTC), reset_at, _backoff_seconds())
    if not merge_and_save_codex_usage_limited_until(until):
        return None
    logger.warning(
        "codex usage limit reported for %s: holding codex-backend dispatch until "
        "%s; lift early with: %s",
        ticket_id,
        until.isoformat(),
        CLEAR_CODEX_COMMAND,
    )
    try:
        record_usage_limit_armed(
            None,
            until=until,
            reset_at=reset_at,
            backend=CODEX_BACKEND,
            ticket_id=ticket_id,
        )
    except OSError as exc:
        logger.warning(
            "%s: the dispatch.usage_limit_armed event could not be recorded: %s",
            _LOG_PREFIX,
            exc,
        )
    return until


def _clear_payload(old_until: datetime, cleared_at: datetime) -> dict[str, object]:
    """The ``dispatch.usage_limit_cleared`` payload of an operator codex clear."""
    return {
        "backend": CODEX_BACKEND,
        "trigger": "operator",
        "clients_affected": [],
        "sessions_affected": 0,
        "detected_at": None,
        "cleared_at": cleared_at.isoformat(),
        "cleared_by": "",
        "old_until": old_until.isoformat(),
        "rows_released": [],
        "forced": False,
        "probe": "skipped",
    }


def clear_codex_usage_limit() -> datetime | None:
    """Remove the codex hold; return the live deadline it removed, if any.

    A strict mutate: a sidecar ``OSError`` propagates to the caller. A lapsed
    key is dropped and returns ``None``. The caller records the clear with
    :func:`record_codex_usage_limit_cleared` when this returns a deadline.
    """
    removed: datetime | None = None

    def _pop(payload: dict[str, Any]) -> bool:
        nonlocal removed
        if CODEX_USAGE_LIMITED_UNTIL_KEY not in payload:
            return False
        removed = _codex_until_from_payload(payload)
        del payload[CODEX_USAGE_LIMITED_UNTIL_KEY]
        return True

    mutate_dispatch_state(_pop)
    return removed


def record_codex_usage_limit_cleared(old_until: datetime) -> None:
    """Record the operator's ``dispatch.usage_limit_cleared`` for the codex hold.

    An event-log ``OSError`` propagates, so the command can say the hold was
    cleared but not audited.
    """
    record_event(
        OrchestratorEventType.USAGE_LIMIT_CLEARED,
        _clear_payload(old_until, datetime.now(UTC)),
    )


__all__ = [
    "CLEAR_CODEX_COMMAND",
    "CODEX_USAGE_LIMITED_UNTIL_KEY",
    "arm_codex_usage_limit",
    "clear_codex_usage_limit",
    "load_codex_usage_limited_until",
    "merge_and_save_codex_usage_limited_until",
    "parse_codex_usage_limit_reset",
    "record_codex_usage_limit_cleared",
]
