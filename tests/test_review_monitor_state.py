"""Characterization tests for review-monitor state persistence (#2499).

Covers ``state_path_for_repo``, ``_merge_states``, ``_load_json_state``,
``load_state`` (including legacy migration), ``save_state`` and
``cmd_list_repos`` (moving to ``review_monitor_lib/state.py``), plus the
per-repo lock ``locked_state`` and the corrupt-file contract (#3983).
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests import _review_monitor_helpers as helpers

_OLD = "2026-01-01T00:00:00+00:00"
_NEW = "2026-02-01T00:00:00+00:00"


def _state(*prs: Any, completed: dict[str, object] | None = None) -> Any:
    return helpers.get("MonitorState")(
        monitored={f"{pr.repo}#{pr.pr_number}": pr for pr in prs},
        completed=dict(completed or {}),
    )


def test_state_path_for_repo_flattens_owner_separator(
    review_monitor_state_dir: Path,
) -> None:
    assert helpers.get("state_path_for_repo")("acme/widgets") == (
        review_monitor_state_dir / "acme--widgets.json"
    )


def test_merge_states_keeps_newer_entry_and_adds_missing() -> None:
    central = _state(
        helpers.make_pr(pr_number=1, last_checked_at=_NEW, last_seen_sha="c1"),
        helpers.make_pr(pr_number=2, last_checked_at=_OLD, last_seen_sha="c2"),
        completed={"acme/widgets#5": {"reason": "central"}},
    )
    legacy = _state(
        helpers.make_pr(pr_number=1, last_checked_at=_OLD, last_seen_sha="l1"),
        helpers.make_pr(pr_number=2, last_checked_at=_NEW, last_seen_sha="l2"),
        helpers.make_pr(pr_number=3, last_checked_at=_OLD, last_seen_sha="l3"),
        completed={
            "acme/widgets#5": {"reason": "legacy"},
            "acme/widgets#6": {"reason": "legacy"},
        },
    )

    merged = helpers.get("_merge_states")(central, legacy)

    shas = {k: pr.last_seen_sha for k, pr in merged.monitored.items()}
    assert shas == {
        "acme/widgets#1": "c1",
        "acme/widgets#2": "l2",
        "acme/widgets#3": "l3",
    }
    assert merged.completed["acme/widgets#5"] == {"reason": "central"}
    assert merged.completed["acme/widgets#6"] == {"reason": "legacy"}


def test_load_state_missing_files_is_empty(review_monitor_state_dir: Path) -> None:
    state = helpers.get("load_state")(helpers.REPO)

    assert state.monitored == {}
    assert state.completed == {}


def test_load_state_corrupt_shape_starts_fresh_with_warning(
    review_monitor_state_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    review_monitor_state_dir.mkdir(parents=True)
    path = helpers.get("state_path_for_repo")(helpers.REPO)
    path.write_text(json.dumps({"monitored": {helpers.KEY: {}}}))

    with caplog.at_level("WARNING"):
        state = helpers.get("load_state")(helpers.REPO)

    assert state.monitored == {}
    assert any("Corrupt monitor state file" in r.message for r in caplog.records)


def test_load_state_migrates_legacy_file_when_no_central(
    review_monitor_state_dir: Path,
) -> None:
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text(json.dumps(_state(helpers.make_pr()).to_dict()))

    state = helpers.get("load_state")(helpers.REPO)

    assert helpers.KEY in state.monitored
    assert not legacy_file.exists()
    assert helpers.stored_pr().last_seen_sha == "deadbeef"


def test_load_state_merges_legacy_into_existing_central(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr(pr_number=1))
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text(json.dumps(_state(helpers.make_pr(pr_number=2)).to_dict()))

    state = helpers.get("load_state")(helpers.REPO)

    assert set(state.monitored) == {"acme/widgets#1", "acme/widgets#2"}
    assert not legacy_file.exists()


def test_load_state_warns_when_legacy_file_cannot_be_deleted(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text(json.dumps(_state(helpers.make_pr()).to_dict()))
    real_unlink = Path.unlink
    denied = "unlink denied"

    def _unlink(self: Path, missing_ok: bool = False) -> None:
        if self == legacy_file:
            raise PermissionError(denied)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _unlink)
    with caplog.at_level("WARNING"):
        state = helpers.get("load_state")(helpers.REPO)

    assert helpers.KEY in state.monitored
    assert legacy_file.exists()
    assert any(
        "Could not delete legacy state file" in r.message and denied in r.message
        for r in caplog.records
    )


def test_save_state_writes_indented_json_atomically(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr())

    path = helpers.get("state_path_for_repo")(helpers.REPO)
    text = path.read_text()
    assert text.endswith("}\n")
    assert text.startswith('{\n  "monitored"')
    assert list(review_monitor_state_dir.iterdir()) == [path]


def test_list_repos_missing_dir_is_empty(review_monitor_state_dir: Path) -> None:
    assert helpers.get("cmd_list_repos")() == []


def test_list_repos_unflattens_first_separator_only(
    review_monitor_state_dir: Path,
) -> None:
    review_monitor_state_dir.mkdir(parents=True)
    for name in ("zeta--app.json", "acme--widgets--v2.json", "notes.txt"):
        (review_monitor_state_dir / name).write_text("{}")

    assert helpers.get("cmd_list_repos")() == ["acme/widgets--v2", "zeta/app"]


# ---------------------------------------------------------------------------
# Per-repo lock: locked_state (#3983)
# ---------------------------------------------------------------------------

_CORRUPT_KINDS = ["truncated", "wrong_shape", "non_object", "invalid_utf8"]


def _lock_path() -> Path:
    state_file: Path = helpers.get("state_path_for_repo")(helpers.REPO)
    return state_file.with_name(state_file.name + ".lock")


def _enter_locked_state() -> None:
    with helpers.get("locked_state")(helpers.REPO):
        pass


def test_locked_state_times_out_while_another_holder_has_the_lock(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.patch(monkeypatch, "LOCK_TIMEOUT_S", 0.05)

    with (
        helpers.get("locked_state")(helpers.REPO),
        pytest.raises(TimeoutError) as excinfo,
    ):
        _enter_locked_state()

    assert str(_lock_path()) in str(excinfo.value)


def test_locked_state_releases_the_lock_on_normal_exit(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.patch(monkeypatch, "LOCK_TIMEOUT_S", 0.05)

    _enter_locked_state()
    _enter_locked_state()


def test_locked_state_releases_the_lock_when_the_block_raises(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.patch(monkeypatch, "LOCK_TIMEOUT_S", 0.05)
    boom = "boom inside the locked block"

    def _raise_inside() -> None:
        with helpers.get("locked_state")(helpers.REPO):
            raise RuntimeError(boom)

    with pytest.raises(RuntimeError, match=boom):
        _raise_inside()

    _enter_locked_state()


def test_locked_state_serializes_concurrent_read_modify_write(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr())
    workers = 8
    start = threading.Barrier(workers)

    def _bump() -> None:
        start.wait()
        with helpers.get("locked_state")(helpers.REPO) as state:
            pr = state.monitored[helpers.KEY]
            seen = pr.nudge_count
            time.sleep(0.01)  # widen the read-modify-write window
            pr.nudge_count = seen + 1
            helpers.get("save_state")(state, helpers.REPO)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in [pool.submit(_bump) for _ in range(workers)]:
            future.result()

    assert helpers.stored_pr().nudge_count == workers


def test_locked_state_yields_empty_state_and_lock_file_is_not_a_repo(
    review_monitor_state_dir: Path,
) -> None:
    with helpers.get("locked_state")(helpers.REPO) as state:
        assert state.monitored == {}
        assert state.completed == {}

    assert _lock_path().exists()
    assert helpers.get("cmd_list_repos")() == []


@pytest.mark.parametrize("kind", _CORRUPT_KINDS)
def test_locked_state_refuses_a_corrupt_file_and_leaves_it_untouched(
    kind: str, review_monitor_state_dir: Path
) -> None:
    path, payload = helpers.write_corrupt_state(kind)

    with pytest.raises(helpers.get("StateCorruptError")):
        _enter_locked_state()

    assert path.read_bytes() == payload


@pytest.mark.parametrize("kind", _CORRUPT_KINDS)
def test_load_state_strict_raises_state_corrupt_error(
    kind: str, review_monitor_state_dir: Path
) -> None:
    path, payload = helpers.write_corrupt_state(kind)

    with pytest.raises(helpers.get("StateCorruptError")) as excinfo:
        helpers.get("load_state")(helpers.REPO, strict=True)

    assert isinstance(excinfo.value, OSError)
    assert str(path) in str(excinfo.value)
    assert "left untouched" in str(excinfo.value)
    assert path.read_bytes() == payload


def test_load_state_non_strict_corrupt_warns_on_stderr_and_never_migrates(
    review_monitor_state_dir: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, payload = helpers.write_corrupt_state()
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text(json.dumps(_state(helpers.make_pr()).to_dict()))

    with caplog.at_level("WARNING"):
        state = helpers.get("load_state")(helpers.REPO)

    assert state.monitored == {}
    assert any("Corrupt monitor state file" in r.message for r in caplog.records)
    warnings = [
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("Warning: Corrupt monitor state file")
    ]
    assert len(warnings) == 1
    assert str(path) in warnings[0]
    assert path.read_bytes() == payload
    assert legacy_file.exists()


@pytest.mark.parametrize("strict", [False, True], ids=["non-strict", "strict"])
def test_load_state_corrupt_legacy_warns_and_stays_in_place(
    strict: bool,
    review_monitor_state_dir: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.seed_prs(helpers.make_pr())
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text("{not json")

    with caplog.at_level("WARNING"):
        state = helpers.get("load_state")(helpers.REPO, strict=strict)

    assert helpers.KEY in state.monitored
    assert any("Corrupt legacy state file" in r.message for r in caplog.records)
    warnings = [
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("Warning: Corrupt legacy state file")
    ]
    assert len(warnings) == 1
    assert str(legacy_file) in warnings[0]
    assert legacy_file.read_text() == "{not json"


# (command function, positional args) for every command that writes state.
_PR = (42, helpers.REPO)
_STATE_WRITERS = [
    pytest.param("cmd_register", (42, "author", helpers.REPO, "/w", "s1")),
    pytest.param("cmd_ack_delta", (*_PR, "s1")),
    pytest.param("cmd_drop", _PR),
    pytest.param("cmd_complete", (*_PR, "merged")),
    pytest.param("cmd_update_slack_cursor", (*_PR, "1.0")),
    pytest.param("cmd_set_status", (*_PR, "watching")),
    pytest.param("cmd_confirm_thread", (*_PR, "t1")),
    pytest.param("cmd_record_nudge", _PR),
    pytest.param("cmd_mark_notified", (*_PR, "x")),
    pytest.param("cmd_mark_escalated", _PR),
    pytest.param("cmd_catchup", ()),
    pytest.param("cmd_record_auto_fix", _PR),
    pytest.param("cmd_record_channel_bump", _PR),
    pytest.param("cmd_mark_comment_review", (*_PR, "R1", "neutral")),
]


@pytest.mark.parametrize(("name", "args"), _STATE_WRITERS)
def test_every_state_writer_waits_on_the_repo_lock(
    name: str,
    args: tuple[object, ...],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helpers.seed_prs(helpers.make_pr())
    state_file = helpers.get("state_path_for_repo")(helpers.REPO)
    before = state_file.read_bytes()
    helpers.patch(monkeypatch, "LOCK_TIMEOUT_S", 0.05)

    with helpers.get("locked_state")(helpers.REPO), pytest.raises(TimeoutError):
        helpers.get(name)(*args)

    assert state_file.read_bytes() == before


def test_save_state_temp_name_is_per_process(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renamed: list[str] = []
    real_rename = Path.rename

    def _rename(self: Path, target: Path) -> Path:
        renamed.append(self.name)
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", _rename)
    helpers.seed_prs(helpers.make_pr())

    state_name = helpers.get("state_path_for_repo")(helpers.REPO).name
    assert renamed == [f"{state_name}.{os.getpid()}.tmp"]
