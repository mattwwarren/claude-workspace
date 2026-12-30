"""RFC 0013 forward migration fixtures. No operator state required."""

import hashlib
import json
import logging
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cw._config_migrate import migrate_cw_state
from cw.cli import main
from cw.config import load_state, save_state
from cw.exceptions import CwError
from cw.models import CwState
from tests._shared.session_seeding import _make_daemon_session


def test_v21_retains_worker_graph_and_counts_user_rows(
    tmp_config_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = _make_daemon_session(id="parent", worker_session_ids=["worker"])
    worker = _make_daemon_session(id="worker", parent_session_id="parent")
    expected = [s.model_dump(mode="json") for s in (parent, worker)]
    rows = [dict(row, origin="daemon") for row in expected]
    rows.extend(dict(expected[0], id=str(i), origin="user") for i in range(2))
    rows.append(dict(expected[0], id="legacy-without-origin"))
    path = tmp_config_dir / ".local" / "share" / "cw" / "sessions.json"
    legacy = json.dumps({"schema_version": 21, "sessions": rows})
    path.write_text(legacy)
    old = path.with_name(".sessions.json.0.x-backup")
    old.write_text("old")
    with caplog.at_level(logging.WARNING):
        state = load_state()
        assert path.read_text() == legacy
        assert not list(path.parent.glob(".sessions.json.v22-*"))
        assert state.sessions == [parent, worker]
        with pytest.raises(CwError, match="migrate-sessions"):
            save_state(state)
        assert path.read_text() == legacy
        save_state(
            state, retirement_confirmation=hashlib.sha256(legacy.encode()).hexdigest()
        )
        assert load_state() == state
    assert caplog.messages == ["State v22 dropped 3 legacy USER sessions"]
    assert old.read_text() == "old"
    (audit,) = path.parent.glob(".sessions.json.v22-*.json")
    record = json.loads(audit.read_text())
    assert record["session_ids"] == ["0", "1", "legacy-without-origin"]
    assert record["count"] == 3
    assert record["migration"] == 22
    assert record["timestamp"]
    backup = path.with_name(record["backup"])
    assert backup.read_text() == legacy
    for file in (audit, backup):
        assert file.stat().st_mode & 0o077 == 0
    saved = json.loads(path.read_text())
    assert saved == {"schema_version": 23, "sessions": expected}
    assert migrate_cw_state(saved) == saved


def test_malformed_origin_aborts_before_dropping_rows() -> None:
    rows = [
        dict(_make_daemon_session().model_dump(mode="json"), origin="user"),
        {"origin": None},
    ]
    with pytest.raises(ValidationError, match="valid string"):
        migrate_cw_state({"schema_version": 21, "sessions": rows})
    assert len(rows) == 2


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


def test_audit_failure_preserves_original_for_retry(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw import _state_backup

    path = tmp_config_dir / ".local" / "share" / "cw" / "sessions.json"
    legacy = json.dumps(
        {"schema_version": 21, "sessions": [{"id": "retired", "origin": "user"}]}
    )
    path.write_text(legacy)

    digest = hashlib.sha256(legacy.encode()).hexdigest()

    def fail_audit(path: Path, text: str) -> None:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(_state_backup, "atomic_write_text", fail_audit)
        with pytest.raises(PermissionError):
            save_state(CwState(), retirement_confirmation=digest)
    assert path.read_text() == legacy
    _state_backup.backup_retired_sessions(path, confirmation=digest)
    (audit,) = path.parent.glob(".sessions.json.v22-*.json")
    first = audit.read_bytes()
    save_state(CwState(), retirement_confirmation=digest)
    assert audit.read_bytes() == first


@pytest.mark.parametrize(
    "schema", [{}, {"schema_version": None}, {"schema_version": 21}]
)
def test_migration_cli_requires_review_of_exact_file(
    tmp_config_dir: Path, schema: dict[str, int | None]
) -> None:
    """Exercise the real non-reentrant sessions lock through confirmation."""
    runner = CliRunner()
    args = ["migrate-sessions"]
    path = tmp_config_dir / ".local" / "share" / "cw" / "sessions.json"
    row = _make_daemon_session(id="former").model_dump(mode="json")
    legacy = json.dumps({**schema, "sessions": [dict(row, origin="user")]})
    path.write_text(legacy)
    with pytest.raises(CwError, match="migrate-sessions"):
        save_state(load_state())
    preview = runner.invoke(main, args)
    assert preview.exit_code == 0, preview.output
    data = json.loads(preview.stdout)
    assert data["session_ids"] == ["former"]
    assert data["count"] == 1
    assert path.read_text() == legacy
    apply = [*args, "--confirm", data["digest"]]
    path.write_text(legacy + " ")
    refused = runner.invoke(main, apply)
    assert refused.exit_code != 0
    assert "State changed" in refused.output
    assert path.read_text() == legacy + " "
    path.write_text(legacy)
    result = runner.invoke(main, apply)
    assert result.exit_code == 0, result.output
    assert load_state().sessions == []
    assert "No legacy" in runner.invoke(main, args).output
