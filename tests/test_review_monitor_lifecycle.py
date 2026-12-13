"""Characterization tests for review-monitor PR lifecycle commands (#2499).

Covers ``_normalize_thread_ids``, ``cmd_register``'s create and re-anchor
paths, ``ack-delta``, ``set-status``, ``confirm-thread`` and the Slack cursor
commands (moving to ``review_monitor_lib/lifecycle.py``). The canonical-path
override and the register/drop/complete CLI result lines are covered in
``tests/test_review_monitor.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from freezegun import freeze_time

from tests import _review_monitor_helpers as helpers


def _status(**fields: object) -> Any:
    return helpers.get("ThreadStatus")(**{"file": "a.py", "line": 3, **fields})


@pytest.mark.parametrize(
    ("raw", "ids"),
    [
        (None, []),
        ([], []),
        (["t1", "t2"], ["t1", "t2"]),
        (["t1,t2", " t3 ,", ","], ["t1", "t2", "t3"]),
    ],
)
def test_normalize_thread_ids_splits_comma_joined_values(
    raw: list[str] | None, ids: list[str]
) -> None:
    assert helpers.get("_normalize_thread_ids")(raw) == ids


def test_register_creates_pr_with_threads_details_and_slack(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.patch(monkeypatch, "CANONICAL_REPO_PATHS", {helpers.REPO: "/canon"})

    result = helpers.get("cmd_register")(
        42,
        "reviewer",
        helpers.REPO,
        "/tmp/agent-worktree",
        "sha1",
        review_id="R1",
        threads=["t1,t2"],
        thread_details=[{"id": "t1", "file": "a.py", "line": 3}],
        slack_channel="C1",
        slack_ts="1.0",
    )

    assert result == {
        "registered": True,
        "key": helpers.KEY,
        "sha": "sha1",
        "updated": False,
    }
    pr = helpers.stored_pr()
    assert (pr.role, pr.repo_path, pr.our_review_id) == ("reviewer", "/canon", "R1")
    assert pr.our_threads == ["t1", "t2"]
    assert pr.thread_status == {"t1": _status()}
    assert (pr.slack_channel, pr.slack_ts) == ("C1", "1.0")


def test_register_update_reanchors_merges_and_heals(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(
        helpers.make_pr(
            repo_path="/stale/worktree",
            delta_base_sha="old-base",
            our_threads=["t1"],
            thread_status={"t1": _status(resolved=True)},
            slack_channel="C1",
            slack_ts="1.0",
            nudge_count=3,
        )
    )

    result = helpers.get("cmd_register")(
        42,
        "author",
        helpers.REPO,
        "/canon/widgets",
        "sha2",
        threads=["t1", "t2"],
        thread_details=[
            {"id": "t1", "file": "other.py", "line": 9},
            {"id": "t2", "file": "b.py", "line": None},
        ],
        slack_channel="C2",
        slack_ts="2.0",
    )

    assert result["updated"] is True
    pr = helpers.stored_pr()
    assert pr.repo_path == "/canon/widgets"
    assert (pr.last_seen_sha, pr.delta_base_sha) == ("sha2", "sha2")
    assert pr.our_threads == ["t1", "t2"]
    assert pr.thread_status["t1"] == _status(resolved=True)
    assert pr.thread_status["t2"] == _status(file="b.py", line=None)
    assert (pr.slack_channel, pr.slack_ts) == ("C2", "2.0")
    assert pr.nudge_count == 3


def test_register_update_keeps_slack_fields_when_omitted(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr(slack_channel="C1", slack_ts="1.0"))

    helpers.get("cmd_register")(42, "author", helpers.REPO, "/r", "sha2")

    pr = helpers.stored_pr()
    assert (pr.slack_channel, pr.slack_ts) == ("C1", "1.0")


_REFUSAL = {
    "registered": False,
    "dropped": True,
    "key": helpers.KEY,
    "sha": "sha9",
    "updated": False,
}


def _state_file() -> Path:
    path: Path = helpers.get("state_path_for_repo")(helpers.REPO)
    return path


def _register(**kwargs: Any) -> Any:
    return helpers.get("cmd_register")(
        42, "author", helpers.REPO, "/canon/widgets", "sha9", **kwargs
    )


def test_drop_of_a_monitored_pr_records_reason_and_keeps_earlier_fields(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr(nudge_count=2))

    with freeze_time("2026-10-05T16:00:00+00:00"):
        result = helpers.get("cmd_drop")(42, helpers.REPO)

    assert result == {"dropped": True, "key": helpers.KEY}
    state = helpers.get("load_state")(helpers.REPO)
    assert state.monitored == {}
    entry = state.completed[helpers.KEY]
    assert entry["reason"] == helpers.get("DROPPED_REASON") == "dropped"
    assert entry["completed_at"] == "2026-10-05T16:00:00+00:00"
    assert (entry["role"], entry["nudge_count"]) == ("author", 2)
    assert state.is_dropped(helpers.KEY)


def test_drop_of_an_unmonitored_pr_still_sticks_and_merges_earlier_fields(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(
        helpers.make_pr(pr_number=1),
        completed={helpers.KEY: {"reason": "merged", "note": "kept"}},
    )

    with freeze_time("2026-10-05T16:00:00+00:00"):
        result = helpers.get("cmd_drop")(42, helpers.REPO)

    assert result == {"dropped": False, "key": helpers.KEY}
    entry = helpers.get("load_state")(helpers.REPO).completed[helpers.KEY]
    assert entry == {
        "reason": "dropped",
        "note": "kept",
        "repo": helpers.REPO,
        "pr_number": 42,
        "completed_at": "2026-10-05T16:00:00+00:00",
    }
    assert "acme/widgets#1" in helpers.get("load_state")(helpers.REPO).monitored


@pytest.mark.parametrize(
    "after_drop",
    [
        pytest.param(
            lambda: helpers.get("cmd_register")(
                42, "author", helpers.REPO, "/w", "sha2"
            ),
            id="register",
        ),
        pytest.param(
            lambda: helpers.get("cmd_complete")(42, helpers.REPO, "merged"),
            id="complete",
        ),
        pytest.param(
            lambda: helpers.get("cmd_set_status")(42, helpers.REPO, "approved"),
            id="set-status",
        ),
    ],
)
def test_a_drop_survives_the_writers_that_run_after_it(
    after_drop: Any, review_monitor_state_dir: Path
) -> None:
    helpers.seed_prs(helpers.make_pr())
    helpers.get("cmd_drop")(42, helpers.REPO)

    after_drop()

    state = helpers.get("load_state")(helpers.REPO)
    assert helpers.KEY not in state.monitored
    assert state.completed[helpers.KEY]["reason"] == "dropped"
    assert state.is_dropped(helpers.KEY)


def test_drop_with_no_state_file_creates_the_record(
    review_monitor_state_dir: Path,
) -> None:
    helpers.get("cmd_drop")(42, helpers.REPO)

    assert helpers.get("load_state")(helpers.REPO).is_dropped(helpers.KEY)


def test_register_on_a_dropped_pr_refuses_and_leaves_state_bytes_unchanged(
    review_monitor_state_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    helpers.seed_prs(helpers.make_pr())
    helpers.get("cmd_drop")(42, helpers.REPO)
    before = _state_file().read_bytes()

    with caplog.at_level("WARNING"):
        result = _register()

    assert result == _REFUSAL
    assert _state_file().read_bytes() == before
    assert (
        f"register: {helpers.KEY} was dropped; not registering it. This is not an "
        "error: leave it dropped (only the operator undoes a drop, with --undrop)."
    ) in caplog.text


def test_register_undrop_clears_the_record_then_registers(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr())
    helpers.get("cmd_drop")(42, helpers.REPO)

    result = _register(undrop=True)

    assert result == {
        "registered": True,
        "key": helpers.KEY,
        "sha": "sha9",
        "updated": False,
    }
    state = helpers.get("load_state")(helpers.REPO)
    assert helpers.KEY in state.monitored
    assert helpers.KEY not in state.completed
    assert not state.is_dropped(helpers.KEY)


def test_register_undrop_on_a_non_dropped_pr_leaves_a_merged_record_alone(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(
        helpers.make_pr(pr_number=1), completed={helpers.KEY: {"reason": "merged"}}
    )

    result = _register(undrop=True)

    assert result["registered"] is True
    state = helpers.get("load_state")(helpers.REPO)
    assert state.completed[helpers.KEY] == {"reason": "merged"}
    assert helpers.KEY in state.monitored


def test_register_success_result_has_no_dropped_key(
    review_monitor_state_dir: Path,
) -> None:
    assert set(_register()) == {"registered", "key", "sha", "updated"}


def test_register_makes_no_gh_call_so_a_marked_pr_registers(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = helpers.FakeCommands().install(monkeypatch)

    assert _register()["registered"] is True
    assert fake.calls == []


def test_a_monitored_entry_wins_over_a_stale_dropped_record(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr(), completed={helpers.KEY: {"reason": "dropped"}})

    state = helpers.get("load_state")(helpers.REPO)
    result = _register()

    assert not state.is_dropped(helpers.KEY)
    assert result["registered"] is True
    assert result["updated"] is True


def test_forget_drop_ignores_a_non_dropped_entry(
    review_monitor_state_dir: Path,
) -> None:
    state = helpers.get("MonitorState")(
        monitored={}, completed={helpers.KEY: {"reason": "merged"}}
    )

    state.forget_drop(helpers.KEY)

    assert state.completed == {helpers.KEY: {"reason": "merged"}}


def test_older_state_file_without_a_reason_loads_unchanged(
    review_monitor_state_dir: Path,
) -> None:
    _state_file().parent.mkdir(parents=True)
    legacy = {"monitored": {}, "completed": {helpers.KEY: {"completed_at": "x"}}}
    _state_file().write_text(json.dumps(legacy))

    state = helpers.get("load_state")(helpers.REPO)

    assert state.completed == legacy["completed"]
    assert not state.is_dropped(helpers.KEY)
    assert _register()["registered"] is True


def test_ack_delta_unknown_pr_reports_error(review_monitor_state_dir: Path) -> None:
    assert helpers.get("cmd_ack_delta")(42, helpers.REPO, "sha9") == {
        "error": f"PR {helpers.KEY} not found in monitored"
    }


@freeze_time("2026-10-05T16:00:00+00:00")
def test_ack_delta_advances_only_the_delta_baseline(
    review_monitor_state_dir: Path,
) -> None:
    helpers.seed_prs(helpers.make_pr(last_seen_sha="head", delta_base_sha="base"))

    result = helpers.get("cmd_ack_delta")(42, helpers.REPO, "head")

    assert result == {"pr_number": 42, "delta_base_sha": "head", "acked": True}
    pr = helpers.stored_pr()
    assert (pr.last_seen_sha, pr.delta_base_sha) == ("head", "head")
    assert pr.last_checked_at == "2026-10-05T16:00:00+00:00"


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("cmd_set_status", ("approved",)),
        ("cmd_confirm_thread", ("t1",)),
        ("cmd_update_slack_cursor", ("5.0",)),
    ],
)
def test_void_lifecycle_commands_warn_on_unknown_pr(
    review_monitor_state_dir: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    command: str,
    args: tuple[str, ...],
) -> None:
    with caplog.at_level("WARNING"):
        assert helpers.get(command)(42, helpers.REPO, *args) is None

    assert any(
        command in r.message and helpers.KEY in r.message for r in caplog.records
    )
    assert capsys.readouterr().out == ""


def test_set_status_persists(review_monitor_state_dir: Path) -> None:
    helpers.seed_prs(helpers.make_pr())

    helpers.get("cmd_set_status")(42, helpers.REPO, "approved")

    assert helpers.stored_pr().status == "approved"


def test_confirm_thread_unknown_thread_warns_and_changes_nothing(
    review_monitor_state_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    helpers.seed_prs(helpers.make_pr(thread_status={"t1": _status()}))

    with caplog.at_level("WARNING"):
        helpers.get("cmd_confirm_thread")(42, helpers.REPO, "t9")

    assert any("thread 't9' not tracked" in r.message for r in caplog.records)
    assert helpers.stored_pr().thread_status["t1"].code_changed is False


@pytest.mark.parametrize(
    ("others", "status", "unaddressed"),
    [({}, "ready_to_approve", []), ({"t2": _status()}, "watching", ["t2"])],
    ids=["last-thread", "one-left"],
)
def test_confirm_thread_marks_code_changed_and_prints_summary(
    review_monitor_state_dir: Path,
    capsys: pytest.CaptureFixture[str],
    others: dict[str, Any],
    status: str,
    unaddressed: list[str],
) -> None:
    helpers.seed_prs(helpers.make_pr(thread_status={"t1": _status(), **others}))

    helpers.get("cmd_confirm_thread")(42, helpers.REPO, "t1")

    assert json.loads(capsys.readouterr().out) == {
        "confirmed": "t1",
        "status": status,
        "all_addressed": not unaddressed,
        "unaddressed": unaddressed,
    }
    pr = helpers.stored_pr()
    assert pr.thread_status["t1"].code_changed is True
    assert pr.status == status


def test_slack_cursor_round_trip(review_monitor_state_dir: Path) -> None:
    cursor = helpers.get("cmd_slack_thread_cursor")
    assert cursor(42, helpers.REPO) == {
        "error": f"PR {helpers.KEY} not found in monitored"
    }
    helpers.seed_prs(helpers.make_pr(slack_channel="C1", slack_ts="1.0"))

    helpers.get("cmd_update_slack_cursor")(42, helpers.REPO, "1.5")

    assert cursor(42, helpers.REPO) == {
        "slack_channel": "C1",
        "slack_ts": "1.0",
        "slack_last_seen_ts": "1.5",
    }
