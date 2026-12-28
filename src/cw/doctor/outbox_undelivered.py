"""Undelivered outbox comment check for cw doctor (#4607, RFC 0028 R1).

A later release removes the per-client outbox (RFC 0028 X2), so a comment still
queued in it would be lost unnoticed. One ``CheckResult`` per undelivered entry,
per unreadable record and per unlistable directory, each ``ok=True, warn=True``
(advisory); nothing to report gives no row. Every client directory on disk is
read, whether or not ``clients.yaml`` names it. Read-only: no lock, no claim, no
write. This module goes away with the outbox (X2). Leaf module -- no
cross-``doctor`` dependencies beyond ``_shared``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw._util import format_compact_age
from cw.doctor._shared import CheckResult
from cw.outbox import (
    OutboxRecordError,
    OutboxState,
    body_path,
    client_dir,
    list_clients,
    outbox_root,
    read_parts,
    record_path,
    scan_records,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.outbox import OutboxEntry

_CHECK_NAME = "outbox-undelivered"
_REMOVAL = "a later release removes the outbox, so post or drop it first"


def _warning(name: str, detail: str) -> CheckResult:
    return CheckResult(name, ok=True, warn=True, detail=f"{detail}; {_REMOVAL}")


def _unlistable(name: str, directory: Path, exc: OSError) -> CheckResult:
    return _warning(
        name,
        f"unreadable outbox directory {directory} ({type(exc).__name__});"
        " its entries cannot be listed",
    )


def _entry_check(entry: OutboxEntry, now: datetime) -> CheckResult:
    state = entry.state.value
    if entry.reason is not None:
        state = f"{state} ({entry.reason.value})"
    body = f"body {body_path(entry.client, entry.id)}"
    try:
        read_parts(entry)
    except OutboxRecordError:
        body = f"{body} (unreadable)"
    return _warning(
        f"{_CHECK_NAME}/{entry.client}/{entry.id}",
        f"undelivered comment: client {entry.client}, ticket {entry.ticket},"
        f" age {format_compact_age(now - entry.created_at)}, state {state};"
        f" record {record_path(entry.client, entry.id)}, {body}",
    )


def _client_checks(client: str, now: datetime) -> list[CheckResult]:
    """Undelivered entries oldest first, then unreadable records by file name."""
    try:
        scan = scan_records(client)
    except OSError as exc:
        return [_unlistable(f"{_CHECK_NAME}/{client}", client_dir(client), exc)]
    undelivered = sorted(
        (e for e in scan.entries if e.state is not OutboxState.DELIVERED),
        key=lambda e: (e.created_at, e.id),
    )
    checks = [_entry_check(entry, now) for entry in undelivered]
    checks.extend(
        _warning(
            f"{_CHECK_NAME}/{client}/{path.stem}",
            f"unreadable outbox entry: client {client}, file {path} ({exc})",
        )
        for path, exc in scan.unreadable
    )
    return checks


def _check_outbox_undelivered() -> list[CheckResult]:
    """Report every comment the outbox still holds undelivered."""
    try:
        clients = list_clients()
    except OSError as exc:
        return [_unlistable(_CHECK_NAME, outbox_root(), exc)]
    now = datetime.now(UTC)
    return [check for client in clients for check in _client_checks(client, now)]
