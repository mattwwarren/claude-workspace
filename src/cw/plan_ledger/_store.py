"""Digest-keyed ledger store under ``state_dir()/plan_ledgers``.

One file per ledger: ``plan_ledgers/<client>/<ticket>/<digest>.json``.

Content-addressed and lock-free, in the ``cw.ticket_snapshot._store`` shape:
a write of identical bytes is a no-op and a file is never rewritten. The read
path checks, in order, the row digest's shape, that the file exists, that its
bytes hash to the row digest, that it decodes, parses and is a JSON object
with an integer ``schema_version`` no newer than this cw, that it validates,
and that its ``ticket_id`` and ``client`` match the row. Any failure raises
:class:`LedgerUntrustedError` with a typed ``reason``; the file is never
repaired or rewritten.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from cw.atomic import atomic_write_text
from cw.config import refuse_real_state_write, state_dir
from cw.models import _SAFE_TICKET_ID
from cw.plan_ledger._models import (
    PLAN_LEDGER_SCHEMA_VERSION,
    LedgerRefusedError,
    LedgerUntrustedError,
    PlanLedger,
    canonical_ledger_json,
    enforce_caps,
)
from cw.ticket_snapshot._models import check_client, digest_of, digest_or_none

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

PLAN_LEDGER_DIR_NAME = "plan_ledgers"
DIR_MODE = 0o700
FILE_MODE = 0o600


def ledger_path(client: str, ticket_id: str, digest: str) -> Path:
    """The store path, composed at call time so a test's state-dir swap moves it."""
    if not _SAFE_TICKET_ID.match(ticket_id):
        msg = "ticket id is not a safe path segment"
        raise LedgerRefusedError(msg)
    if digest_or_none(digest) is None:
        msg = "plan ledger digest is not a sha256 hex digest"
        raise LedgerRefusedError(msg)
    return (
        state_dir()
        / PLAN_LEDGER_DIR_NAME
        / check_client(client)
        / ticket_id
        / f"{digest}.json"
    )


def _ensure_dir(directory: Path) -> None:
    directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    directory.chmod(DIR_MODE)


def write_ledger(ledger: PlanLedger) -> str:
    """Write *ledger* content-addressed and return its digest. Takes no lock."""
    enforce_caps(ledger)
    text = canonical_ledger_json(ledger)
    digest = digest_of(text)
    path = ledger_path(ledger.client, ledger.ticket_id, digest)
    refuse_real_state_write(path)
    _ensure_dir(path.parent.parent.parent)
    _ensure_dir(path.parent.parent)
    _ensure_dir(path.parent)
    # A file under this name may hold other bytes: the row must never be
    # pointed at content that the next read refuses.
    if not path.exists() or path.read_bytes() != text.encode("utf-8"):
        atomic_write_text(path, text)
    path.chmod(FILE_MODE)
    return digest


def _decode(raw: bytes) -> dict[str, Any]:
    """*raw* as a JSON object, or :class:`LedgerUntrustedError` ``invalid``."""
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        msg = "plan ledger is not valid UTF-8"
        raise LedgerUntrustedError(msg, reason="invalid") from exc
    except ValueError as exc:
        msg = "plan ledger is not valid JSON"
        raise LedgerUntrustedError(msg, reason="invalid") from exc
    if not isinstance(data, dict):
        msg = "plan ledger is not a JSON object"
        raise LedgerUntrustedError(msg, reason="invalid")
    return data


_V1: Final = 1
_RECORD_FIELDS: Final = ("findings", "carried_obligations")


def _upgraded_v1(data: dict[str, Any]) -> dict[str, Any]:
    """A schema-1 ledger as schema 2: every record is ``record_only`` (#4254).

    Schema 1 never asked the reviewer for a status, so its records are still
    open whether or not the plan addressed them; they must not gate.
    """
    upgraded: dict[str, Any] = {**data, "schema_version": PLAN_LEDGER_SCHEMA_VERSION}
    for field in _RECORD_FIELDS:
        records = data.get(field)
        if isinstance(records, list):
            upgraded[field] = [
                {**record, "record_only": True} if isinstance(record, dict) else record
                for record in records
            ]
    return upgraded


def _validated(data: dict[str, Any]) -> PlanLedger:
    version = data.get("schema_version")
    if type(version) is not int:
        msg = "plan ledger schema_version is not an integer"
        raise LedgerUntrustedError(msg, reason="invalid")
    if version > PLAN_LEDGER_SCHEMA_VERSION:
        msg = "plan ledger schema_version is newer than this cw reads"
        raise LedgerUntrustedError(msg, reason="too_new")
    if version < 1:
        msg = "plan ledger schema_version is below 1"
        raise LedgerUntrustedError(msg, reason="invalid")
    if version == _V1:
        data = _upgraded_v1(data)
    try:
        return PlanLedger.model_validate(data)
    except ValidationError as exc:
        msg = "plan ledger failed validation"
        raise LedgerUntrustedError(msg, reason="invalid") from exc


def read_ledger(task: TicketTask) -> PlanLedger | None:
    """Return the row's stored ledger, or None when the row has no digest.

    Raises :class:`LedgerUntrustedError` (``missing``, ``mismatch``,
    ``invalid`` or ``too_new``). An OSError on the file read is ``invalid``.
    """
    digest = task.plan_ledger_digest
    if digest is None:
        return None
    if digest_or_none(digest) is None:
        msg = "row plan ledger digest is not a sha256 hex digest"
        raise LedgerUntrustedError(msg, reason="invalid")
    path = ledger_path(task.client, task.ticket_id, digest)
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        msg = "plan ledger file is missing"
        raise LedgerUntrustedError(msg, reason="missing") from exc
    except OSError as exc:
        msg = f"plan ledger unreadable: {type(exc).__name__}"
        raise LedgerUntrustedError(msg, reason="invalid") from exc
    if hashlib.sha256(raw).hexdigest() != digest:
        msg = "plan ledger bytes do not hash to the row digest"
        raise LedgerUntrustedError(msg, reason="mismatch")
    ledger = _validated(_decode(raw))
    if ledger.ticket_id != task.ticket_id or ledger.client != task.client:
        msg = "plan ledger ticket_id or client does not match the row"
        raise LedgerUntrustedError(msg, reason="mismatch")
    return ledger


def delete_ledger(client: str, ticket_id: str, digest: str) -> None:
    """Remove one stored ledger file; an absent file is not an error."""
    ledger_path(client, ticket_id, digest).unlink(missing_ok=True)
