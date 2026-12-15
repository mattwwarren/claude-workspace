"""Tests for cw.plan_ledger._store: the content-addressed ledger store (#4245)."""

from __future__ import annotations

import hashlib
import json

import pytest

from cw.config import state_dir
from cw.plan_ledger import (
    PLAN_LEDGER_SCHEMA_VERSION,
    LedgerRefusedError,
    LedgerUntrustedError,
    delete_ledger,
    ledger_path,
    read_ledger,
    write_ledger,
)
from cw.plan_ledger import _models as ledger_models
from cw.plan_ledger._models import canonical_ledger_json
from tests._shared.plan_ledger_builders import make_ledger
from tests._ticket_view_helpers import ACME, ACME_TICKET, make_task


def _plant(raw: bytes) -> str:
    """Place *raw* at the row's path under its own sha256; return the digest."""
    digest = hashlib.sha256(raw).hexdigest()
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return digest


def _untrusted(digest: str) -> str:
    with pytest.raises(LedgerUntrustedError) as exc_info:
        read_ledger(make_task(plan_ledger_digest=digest))
    return exc_info.value.reason


def test_path_layout() -> None:
    digest = "e" * 64
    assert ledger_path(ACME, ACME_TICKET, digest) == (
        state_dir() / "plan_ledgers" / ACME / ACME_TICKET / f"{digest}.json"
    )


def test_round_trip_modes_and_stable_digest() -> None:
    ledger = make_ledger()
    digest = write_ledger(ledger)
    assert digest == hashlib.sha256(canonical_ledger_json(ledger).encode()).hexdigest()
    assert write_ledger(make_ledger()) == digest
    path = ledger_path(ACME, ACME_TICKET, digest)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.parent.stat().st_mode & 0o777 == 0o700
    assert read_ledger(make_task(plan_ledger_digest=digest)) == ledger


def test_no_digest_reads_none() -> None:
    assert read_ledger(make_task()) is None


def test_absent_file_is_missing() -> None:
    assert _untrusted("e" * 64) == "missing"


def test_tampered_bytes_are_mismatch() -> None:
    digest = write_ledger(make_ledger())
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.write_text(canonical_ledger_json(make_ledger(round=9)), encoding="ascii")
    assert _untrusted(digest) == "mismatch"


@pytest.mark.parametrize(
    "updates", [{"ticket_id": "ACM-2"}, {"client": "other"}], ids=["ticket", "client"]
)
def test_another_rows_ledger_is_mismatch(updates: dict[str, object]) -> None:
    raw = canonical_ledger_json(make_ledger(**updates)).encode("ascii")
    assert _untrusted(_plant(raw)) == "mismatch"


def test_a_directory_in_place_of_the_file_is_invalid() -> None:
    digest = write_ledger(make_ledger())
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.unlink()
    path.mkdir()
    assert _untrusted(digest) == "invalid"


def test_non_hex_row_digest_is_invalid() -> None:
    assert _untrusted("not-a-digest") == "invalid"


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe",
        b"{not json",
        b"[1, 2]",
        b'{"schema_version": "1"}',
        b'{"schema_version": 1, "ticket_id": "ACM-1"}',
    ],
    ids=["utf8", "json", "object", "version", "validation"],
)
def test_bad_content_is_invalid(raw: bytes) -> None:
    assert _untrusted(_plant(raw)) == "invalid"


def test_newer_schema_is_too_new() -> None:
    data = json.loads(canonical_ledger_json(make_ledger()))
    data["schema_version"] = PLAN_LEDGER_SCHEMA_VERSION + 1
    assert _untrusted(_plant(json.dumps(data).encode())) == "too_new"


def test_over_cap_is_refused_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ledger_models, "MAX_LEDGER_BYTES", 10)
    with pytest.raises(LedgerRefusedError):
        write_ledger(make_ledger())
    assert not (state_dir() / "plan_ledgers").exists()


def test_write_replaces_an_existing_file_with_other_bytes() -> None:
    ledger = make_ledger()
    digest = write_ledger(ledger)
    path = ledger_path(ACME, ACME_TICKET, digest)
    path.write_bytes(b"tampered")
    assert write_ledger(ledger) == digest
    assert path.read_text(encoding="utf-8") == canonical_ledger_json(ledger)


@pytest.mark.parametrize("ticket", ["../x", "a/b", ""])
def test_unsafe_ticket_id_is_refused(ticket: str) -> None:
    with pytest.raises(LedgerRefusedError):
        ledger_path(ACME, ticket, "e" * 64)


def test_bad_digest_path_is_refused() -> None:
    with pytest.raises(LedgerRefusedError):
        ledger_path(ACME, ACME_TICKET, "../../x")


def test_delete_removes_and_tolerates_absence() -> None:
    digest = write_ledger(make_ledger())
    delete_ledger(ACME, ACME_TICKET, digest)
    assert not ledger_path(ACME, ACME_TICKET, digest).exists()
    delete_ledger(ACME, ACME_TICKET, digest)
