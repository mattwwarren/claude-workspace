"""Tests for cw.doctor.outbox_undelivered -- the outbox-undelivered check (#4607).

The check is a pure read of the per-client outbox. The ``run_doctor()``
registration and ``--json`` cases live here so ``tests/test_doctor.py`` does not
grow.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from freezegun import freeze_time

from cw import outbox
from cw.config import state_dir
from cw.doctor import format_report_json, run_doctor
from cw.doctor.outbox_undelivered import _check_outbox_undelivered
from cw.outbox import (
    OUTBOX_SCHEMA_VERSION,
    OutboxReason,
    OutboxRole,
    OutboxState,
    make_entry_id,
)
from tests._shared.outbox_builders import CLIENT, claim_as, enqueue

if TYPE_CHECKING:
    from pathlib import Path

    from cw.doctor._shared import CheckResult

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_OTHER_CLIENT = "client-b"
_PREFIX = "outbox-undelivered"
_REMOVAL = "a later release removes the outbox, so post or drop it first"


def _enqueue_at(
    when: datetime, client: str = CLIENT, *, marker: str = "m1"
) -> outbox.OutboxEntry:
    with freeze_time(when):
        return enqueue(client, marker=marker).entry


def _settle(
    monkeypatch: pytest.MonkeyPatch,
    state: OutboxState,
    reason: OutboxReason,
    *,
    client: str = CLIENT,
    when: datetime = _NOW,
) -> None:
    """Claim the client's one pending entry and settle it as *state*."""
    with freeze_time(when):
        (claimed,) = claim_as(monkeypatch, None, client)
        outbox.settle(
            client,
            claimed.id,
            claim_token=claimed.claim_token or "",
            state=state,
            reason=reason,
        )


def _check(now: datetime = _NOW) -> list[CheckResult]:
    with freeze_time(now):
        return _check_outbox_undelivered()


def _name(entry_id: str, client: str = CLIENT) -> str:
    return f"{_PREFIX}/{client}/{entry_id}"


def _detail(
    entry: outbox.OutboxEntry,
    *,
    age: str,
    state: str,
    body_note: str = "",
) -> str:
    record = outbox.record_path(entry.client, entry.id)
    body = outbox.body_path(entry.client, entry.id)
    return (
        f"undelivered comment: client {entry.client}, ticket {entry.ticket},"
        f" age {age}, state {state}; record {record}, body {body}{body_note};"
        f" {_REMOVAL}"
    )


def _snapshot() -> dict[str, tuple[bytes | None, int, int]]:
    seen: dict[str, tuple[bytes | None, int, int]] = {}
    for path in [state_dir(), *sorted(state_dir().rglob("*"))]:
        stat = path.stat()
        data = path.read_bytes() if path.is_file() else None
        seen[str(path)] = (data, stat.st_mtime_ns, stat.st_mode)
    return seen


class TestCheckOutboxUndelivered:
    def test_no_outbox_directory_reports_nothing_and_creates_nothing(self) -> None:
        assert _check() == []
        assert not (state_dir() / "outbox").exists()

    def test_delivered_entries_are_not_listed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enqueue_at(_NOW)
        _settle(monkeypatch, OutboxState.DELIVERED, OutboxReason.POSTED)

        assert _check() == []

    @pytest.mark.parametrize(
        ("state", "reason", "shown"),
        [
            (OutboxState.PENDING, None, "pending"),
            (OutboxState.CLAIMED, None, "claimed"),
            (
                OutboxState.UNVERIFIED,
                OutboxReason.READBACK_UNVERIFIED,
                "unverified (readback_unverified)",
            ),
            (
                OutboxState.FAILED,
                OutboxReason.TOOL_UNAVAILABLE,
                "failed (tool_unavailable)",
            ),
        ],
    )
    def test_undelivered_entry_is_listed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        state: OutboxState,
        reason: OutboxReason | None,
        shown: str,
    ) -> None:
        entry = _enqueue_at(_NOW - timedelta(hours=3))
        if state is OutboxState.CLAIMED:
            claim_as(monkeypatch, None)
        elif reason is not None:
            _settle(monkeypatch, state, reason)

        (result,) = _check()

        assert result.name == _name(entry.id)
        assert result.ok is True
        assert result.warn is True
        assert result.detail == _detail(entry, age="3h", state=shown)

    def test_age_is_from_creation_not_last_update(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _enqueue_at(_NOW - timedelta(days=5))
        _settle(
            monkeypatch,
            OutboxState.FAILED,
            OutboxReason.TURN_FAILED,
            when=_NOW - timedelta(days=1),
        )

        (result,) = _check()

        assert result.detail == _detail(entry, age="5d", state="failed (turn_failed)")

    def test_clients_sorted_then_oldest_first(self) -> None:
        # Older entries get the larger ids, so file-name order is not age order.
        newer_marker, older_marker = sorted(
            ("m1", "m2"),
            key=lambda m: make_entry_id(OutboxRole.TICKETS, "T-1", m),
        )
        other = _enqueue_at(_NOW - timedelta(days=9), _OTHER_CLIENT)
        older = _enqueue_at(_NOW - timedelta(hours=2), marker=older_marker)
        newer = _enqueue_at(_NOW - timedelta(minutes=5), marker=newer_marker)

        results = _check()

        assert [r.name for r in results] == [
            _name(older.id),
            _name(newer.id),
            _name(other.id, _OTHER_CLIENT),
        ]
        assert results[1].detail == _detail(newer, age="5m", state="pending")

    def test_unreadable_records_are_listed_beside_good_ones(self) -> None:
        good = _enqueue_at(_NOW, marker="good")
        corrupt = _enqueue_at(_NOW, marker="corrupt")
        too_new = _enqueue_at(_NOW, marker="toonew")
        corrupt_path = outbox.record_path(CLIENT, corrupt.id)
        corrupt_path.write_text("{broken", encoding="utf-8")
        new_path = outbox.record_path(CLIENT, too_new.id)
        data = json.loads(new_path.read_text(encoding="utf-8"))
        data["schema_version"] = OUTBOX_SCHEMA_VERSION + 1
        new_path.write_text(json.dumps(data), encoding="utf-8")

        results = _check()

        assert results[0].name == _name(good.id)
        rows = {r.name: r for r in results[1:]}
        assert [r.name for r in results[1:]] == sorted(rows)
        assert rows[_name(corrupt.id)].detail == (
            f"unreadable outbox entry: client {CLIENT}, file {corrupt_path}"
            f" (cannot read outbox record {corrupt.id}.json); {_REMOVAL}"
        )
        assert rows[_name(too_new.id)].detail == (
            f"unreadable outbox entry: client {CLIENT}, file {new_path}"
            f" (outbox record {too_new.id}.json has a newer schema_version than"
            f" this cw); {_REMOVAL}"
        )
        assert all(r.ok and r.warn for r in results)

    @pytest.mark.parametrize("damage", ["missing", "tampered"])
    def test_bad_body_is_marked_unreadable(self, damage: str) -> None:
        entry = _enqueue_at(_NOW - timedelta(minutes=7))
        body = outbox.body_path(CLIENT, entry.id)
        if damage == "missing":
            body.unlink()
        else:
            body.write_text("changed", encoding="utf-8")

        (result,) = _check()

        assert result.detail == _detail(
            entry, age="7m", state="pending", body_note=" (unreadable)"
        )

    def test_unlistable_client_directory_is_listed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enqueue_at(_NOW)
        other = _enqueue_at(_NOW, _OTHER_CLIENT)
        real_scan = outbox.scan_records

        def scan(client: str) -> outbox.RecordScan:
            if client == CLIENT:
                raise PermissionError
            return real_scan(client)

        monkeypatch.setattr("cw.doctor.outbox_undelivered.scan_records", scan)

        results = _check()

        assert [r.name for r in results] == [
            f"{_PREFIX}/{CLIENT}",
            _name(other.id, _OTHER_CLIENT),
        ]
        assert results[0].ok is True
        assert results[0].warn is True
        assert results[0].detail == (
            f"unreadable outbox directory {outbox.client_dir(CLIENT)}"
            f" (PermissionError); its entries cannot be listed; {_REMOVAL}"
        )

    def test_unlistable_root_is_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def raise_permission() -> list[str]:
            raise PermissionError

        monkeypatch.setattr(
            "cw.doctor.outbox_undelivered.list_clients", raise_permission
        )

        (result,) = _check()

        assert result.name == _PREFIX
        assert result.ok is True
        assert result.warn is True
        assert result.detail == (
            f"unreadable outbox directory {outbox.outbox_root()}"
            f" (PermissionError); its entries cannot be listed; {_REMOVAL}"
        )

    def test_check_writes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _enqueue_at(_NOW, marker="claimed")
        claim_as(monkeypatch, None)
        _enqueue_at(_NOW, marker="pending")
        corrupt = _enqueue_at(_NOW, marker="corrupt")
        outbox.record_path(CLIENT, corrupt.id).write_text("{broken", encoding="utf-8")
        bodyless = _enqueue_at(_NOW, marker="bodyless")
        outbox.body_path(CLIENT, bodyless.id).unlink()
        before = _snapshot()

        results = _check()

        assert len(results) == 4
        assert _snapshot() == before


class TestRunDoctorOutboxUndelivered:
    def test_row_is_included_and_rendered(self, tmp_config_dir: Path) -> None:
        entry = _enqueue_at(_NOW)

        report = run_doctor()
        payload = json.loads(format_report_json(report))

        name = _name(entry.id)
        assert name in [c.name for c in report.checks]
        (row,) = [c for c in payload["checks"] if c["name"] == name]
        assert row["ok"] is True
        assert row["warn"] is True
