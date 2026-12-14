"""TicketTask.plan_ledger_digest and dev-queue schema v68 (RFC 0024 P1, #4245)."""

from __future__ import annotations

from cw.dev_queue.storage import load_dev_queue, save_dev_queue
from cw.models import DEV_QUEUE_SCHEMA_VERSION, DevQueueStore, TicketTask
from tests._ticket_view_helpers import make_task


def test_plan_ledger_digest_defaults_unset() -> None:
    assert make_task().plan_ledger_digest is None


def test_plan_ledger_digest_round_trips() -> None:
    save_dev_queue(DevQueueStore(tasks=[make_task(plan_ledger_digest="e" * 64)]))
    assert load_dev_queue().tasks[0].plan_ledger_digest == "e" * 64


def test_a_blob_without_the_field_loads() -> None:
    blob = make_task().model_dump(mode="json")
    blob.pop("plan_ledger_digest", None)
    assert TicketTask.model_validate(blob).plan_ledger_digest is None


def test_schema_version_is_68() -> None:
    assert DEV_QUEUE_SCHEMA_VERSION == 68


def test_plan_ledger_digest_sits_after_snapshot_fetched_at() -> None:
    names = list(TicketTask.model_fields)
    assert names.index("plan_ledger_digest") == names.index("snapshot_fetched_at") + 1
