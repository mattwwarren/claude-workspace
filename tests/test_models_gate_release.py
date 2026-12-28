"""The ``GateRelease`` row record (RFC 0028 P5, #4605)."""

from __future__ import annotations

from datetime import UTC, datetime

from cw.dev_queue.migrate import migrate_dev_queue
from cw.models import Stage, TicketTask
from cw.models.gate_release import GATE_RELEASES_KEY, GateRelease
from cw.models.tasks import DEV_QUEUE_SCHEMA_VERSION


def _release() -> GateRelease:
    return GateRelease(
        recipe="auto_adopt_clean_plan",
        from_stage=Stage.PLAN,
        session_id="sess-1",
        predicate_snapshot={"files": 3, "plan_reviewed": False, "tier": None},
        released_at=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
    )


def _raw(**row: object) -> dict[str, object]:
    base = {"ticket_id": "T-1", "client": "acme", "status": "pending"}
    return {"schema_version": 70, "tasks": [{**base, **row}]}


def test_the_wire_key_is_the_row_field() -> None:
    assert GATE_RELEASES_KEY == "gate_releases"
    assert GATE_RELEASES_KEY in TicketTask.model_fields


def test_a_release_round_trips_through_the_row() -> None:
    row = TicketTask(ticket_id="T-1", client="acme", gate_releases=[_release()])

    loaded = TicketTask.model_validate_json(row.model_dump_json())

    assert loaded.gate_releases == [_release()]


def test_the_row_field_is_always_dumped() -> None:
    row = TicketTask(ticket_id="T-1", client="acme")

    assert row.model_dump(mode="json")[GATE_RELEASES_KEY] == []


def test_an_unknown_key_from_a_newer_cw_is_ignored() -> None:
    raw = {**_release().model_dump(mode="json"), "later_field": 1}

    assert GateRelease.model_validate(raw) == _release()


def test_migrate_fills_gate_releases_on_a_v70_row() -> None:
    migrated = migrate_dev_queue(_raw())

    assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
    assert migrated["tasks"][0][GATE_RELEASES_KEY] == []


def test_migrate_preserves_recorded_releases() -> None:
    releases = [_release().model_dump(mode="json")]

    migrated = migrate_dev_queue(_raw(gate_releases=releases))

    assert migrated["tasks"][0][GATE_RELEASES_KEY] == releases
