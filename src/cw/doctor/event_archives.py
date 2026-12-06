"""Event-archive retention status for cw doctor (#4026).

Reports the dated ``events/inbox.<date>.jsonl`` archives (count, total size,
oldest date), the ``event_archive_retention_days`` setting, and the last sweep
from the ``event_archive_retention.json`` sidecar that
:mod:`cw.event_archive_retention` writes. Advisory only, like
``sessions-auto-prune``: always ``ok=True``; ``warn=True`` only when the last
sweep failed. Read-only: it never sweeps. Leaf module -- no cross-``doctor``
dependencies beyond ``_shared``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from cw._util import format_compact_age
from cw.doctor._shared import CheckResult, orchestrator_config_or_default
from cw.event_archive_retention import (
    ArchiveSweepStatus,
    ArchiveUsage,
    measure_event_archives,
    read_sweep_status,
)

_CHECK_NAME = "event-archives"
_DAYS_KEY = "event_archive_retention_days"
_BYTES_PER_MB = 1_000_000


def _mb(size: int) -> str:
    return f"{size / _BYTES_PER_MB:.1f} MB"


def _usage_detail(usage: ArchiveUsage) -> str:
    if usage.oldest is None:
        return f"{usage.files} files"
    return f"{usage.files} files, {_mb(usage.bytes)}, oldest {usage.oldest.isoformat()}"


def _sweep_detail(status: ArchiveSweepStatus | None, now: datetime) -> str:
    if status is None:
        return "last sweep: not run yet"
    age = format_compact_age(now - status.last_run_at)
    if status.status == "failed":
        return f"last sweep {age} ago FAILED: {status.error}"
    detail = (
        f"last sweep {age} ago removed {status.removed_files}"
        f" ({_mb(status.freed_bytes)})"
    )
    if status.errors:
        detail += f", {status.errors} could not be removed"
    return detail


def _check_event_archives() -> CheckResult:
    """Report the event archives and the last retention sweep (advisory)."""
    config = orchestrator_config_or_default()
    days = config.event_archive_retention_days
    try:
        usage = _usage_detail(measure_event_archives())
    except OSError as exc:
        usage = f"archives unreadable ({type(exc).__name__})"
    retention = f"retention {days}d" if days else f"retention disabled ({_DAYS_KEY}: 0)"
    status = read_sweep_status()
    detail = f"{usage}; {retention}; {_sweep_detail(status, datetime.now(UTC))}"
    warn = status is not None and status.status == "failed"
    return CheckResult(_CHECK_NAME, ok=True, warn=warn, detail=detail)
