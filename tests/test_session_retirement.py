"""RFC 0013 forward migration fixtures. No operator state required."""

import logging

import pytest

from cw._config_migrate import migrate_cw_state
from cw.models import CwState
from tests._shared.session_seeding import _make_daemon_session


def test_v21_retains_worker_graph_and_counts_user_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = _make_daemon_session(id="parent", worker_session_ids=["worker"])
    worker = _make_daemon_session(id="worker", parent_session_id="parent")
    expected = [s.model_dump(mode="json") for s in (parent, worker)]
    rows = [dict(row, origin="daemon") for row in expected]
    rows.extend(dict(expected[0], id=str(i), origin="user") for i in range(2))
    with caplog.at_level(logging.WARNING):
        migrated = migrate_cw_state({"schema_version": 21, "sessions": rows})
        assert migrate_cw_state(migrated) == migrated
    assert caplog.messages == ["State v22 dropped 2 legacy USER sessions"]
    assert migrated["sessions"] == expected
    assert CwState.model_validate(migrated).sessions == [parent, worker]


@pytest.mark.parametrize("version", [21, 22])
@pytest.mark.parametrize("resumed", [None, "2026-12-19T10:00:00Z"])
def test_v23_migration_preserves_surface_and_links(
    version: int, resumed: str | None
) -> None:
    session = _make_daemon_session(
        id="worker", parent_session_id="parent", worker_session_ids=["child"]
    )
    bound = "2026-12-19T08:00:00Z"
    row = session.model_dump(mode="json")
    row.update(
        surface_bound_at=bound,
        auto_backgrounded=True,
        backgrounded_at="2026-12-19T09:00:00Z",
        resumed_at=resumed,
    )
    if version == 21:
        row["origin"] = "daemon"
    raw = migrate_cw_state({"schema_version": version, "sessions": [row]})
    assert raw["schema_version"] == 23
    expected = session.model_dump(mode="json")
    expected["surface_bound_at"] = resumed or bound
    assert raw["sessions"] == [expected]
    saved = CwState.model_validate(raw).model_dump_json()
    assert CwState.model_validate_json(saved).model_dump(mode="json") == raw
