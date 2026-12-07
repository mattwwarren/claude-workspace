"""Tests for .claude/scripts/review_monitor.py.

The script lives outside the src/ tree, so it is loaded by path through
``tests/_review_monitor_helpers.py``, whose ``get``/``patch`` read and patch
every module binding a name (#2499).

The ``reviews``/``comments`` fixture payloads below are hand-authored literals
restricted to documented REST fields (``id``, ``pull_request_review_id``,
``line``, ``path``, ``body``, ``state``, ``submitted_at``, ``user.login``) —
they are NOT captured from a live API response, since none was available for
this ticket.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import _review_monitor_helpers as helpers


def test_blank_body_own_review_reconstructed_from_inline_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    comments = [
        {
            "pull_request_review_id": 100,
            "line": 12,
            "path": "foo.py",
            "body": "nit: rename this",
        },
        {
            "pull_request_review_id": 100,
            "line": 30,
            "path": "foo.py",
            "body": "consider a guard clause",
        },
    ]
    helpers.patch(monkeypatch, "_run_gh", lambda *_a, **_k: json.dumps(comments))
    inline_by_review = helpers.get("_fetch_inline_comment_bodies_by_review")(
        "acme/widgets", 42
    )

    pr = helpers.make_pr()
    reviews = [
        {
            "id": 100,
            "state": "COMMENTED",
            "body": "",
            "submitted_at": "2026-09-01T00:00:00Z",
            "user": {"login": "matt-w"},
        }
    ]
    helpers.get("_collect_new_comment_reviews")(
        pr,
        reviews,
        formal_cutoff="",
        our_username="matt-w",
        inline_by_review=inline_by_review,
    )

    assert "100" in pr.comment_reviews
    body = pr.comment_reviews["100"].body
    assert "nit: rename this" in body
    assert "consider a guard clause" in body


def test_blank_body_other_authors_review_still_skipped() -> None:
    pr = helpers.make_pr()
    reviews = [
        {
            "id": 100,
            "state": "COMMENTED",
            "body": "",
            "submitted_at": "2026-09-01T00:00:00Z",
            "user": {"login": "someone-else"},
        }
    ]
    inline_by_review = {"100": ["a comment"]}
    helpers.get("_collect_new_comment_reviews")(
        pr,
        reviews,
        formal_cutoff="",
        our_username="matt-w",
        inline_by_review=inline_by_review,
    )
    assert "100" not in pr.comment_reviews


def test_no_inline_comments_skips_extra_gh_api_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pr = helpers.make_pr()
    reviews = [
        {
            "id": 200,
            "state": "COMMENTED",
            "body": "already has content",
            "submitted_at": "2026-09-01T00:00:00Z",
            "user": {"login": "matt-w"},
        }
    ]
    calls: list[list[str]] = []

    def _fake_run_gh(args: list[str], repo: str | None = None) -> str:
        calls.append(args)
        if args and args[0] == "api" and args[1].endswith("/reviews"):
            return json.dumps(reviews)
        return ""

    helpers.patch(monkeypatch, "_run_gh", _fake_run_gh)
    helpers.get("_refresh_comment_reviews")(
        pr, "acme/widgets", 42, sha_changed=False, our_username="matt-w"
    )

    assert len(calls) == 1
    assert not any("pulls/42/comments" in call[-1] for call in calls)


def test_outdated_line_none_comments_excluded_from_reconstruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    comments = [
        {
            "pull_request_review_id": 100,
            "line": None,
            "path": "foo.py",
            "body": "outdated comment",
        },
        {
            "pull_request_review_id": 100,
            "line": 5,
            "path": "foo.py",
            "body": "live comment",
        },
    ]
    helpers.patch(monkeypatch, "_run_gh", lambda *_a, **_k: json.dumps(comments))
    result = helpers.get("_fetch_inline_comment_bodies_by_review")("acme/widgets", 42)
    assert result["100"] == ["live comment"]


def test_fetch_inline_comment_bodies_handles_malformed_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helpers.patch(monkeypatch, "_run_gh", lambda *_a, **_k: "not json")
    result = helpers.get("_fetch_inline_comment_bodies_by_review")("acme/widgets", 42)
    assert result == {}


def test_blank_body_own_review_no_matching_inline_comments_still_skipped() -> None:
    pr = helpers.make_pr()
    reviews = [
        {
            "id": 100,
            "state": "COMMENTED",
            "body": "",
            "submitted_at": "2026-09-01T00:00:00Z",
            "user": {"login": "matt-w"},
        }
    ]
    inline_by_review = {"999": ["unrelated"]}
    helpers.get("_collect_new_comment_reviews")(
        pr,
        reviews,
        formal_cutoff="",
        our_username="matt-w",
        inline_by_review=inline_by_review,
    )
    assert "100" not in pr.comment_reviews


def test_no_env_var_falls_back_to_given_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(helpers.get("CANONICAL_REPO_PATHS_ENV"), raising=False)
    assert helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt") == "/tmp/wt"


def test_no_env_var_falls_back_to_repo_dict_when_no_given_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(helpers.get("CANONICAL_REPO_PATHS_ENV"), raising=False)
    helpers.patch(
        monkeypatch, "CANONICAL_REPO_PATHS", {"acme/widgets": "/canonical/widgets"}
    )
    assert (
        helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
        == "/canonical/widgets"
    )


def test_env_var_overrides_given_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        helpers.get("CANONICAL_REPO_PATHS_ENV"),
        json.dumps({"acme/widgets": "/home/x/clones/widgets"}),
    )
    assert (
        helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
        == "/home/x/clones/widgets"
    )


def test_env_var_only_overrides_matching_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        helpers.get("CANONICAL_REPO_PATHS_ENV"),
        json.dumps({"other/repo": "/home/x/clones/other"}),
    )
    assert helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt") == "/tmp/wt"


def test_malformed_json_falls_back_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(helpers.get("CANONICAL_REPO_PATHS_ENV"), "{not json")
    with caplog.at_level("WARNING"):
        result = helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
    assert result == "/tmp/wt"
    assert any(
        helpers.get("CANONICAL_REPO_PATHS_ENV") in r.message for r in caplog.records
    )


def test_non_object_json_falls_back_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(helpers.get("CANONICAL_REPO_PATHS_ENV"), json.dumps(["a", "b"]))
    with caplog.at_level("WARNING"):
        result = helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
    assert result == "/tmp/wt"
    assert any(
        helpers.get("CANONICAL_REPO_PATHS_ENV") in r.message for r in caplog.records
    )


def test_non_string_value_falls_back_and_warns_with_key_and_type(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(
        helpers.get("CANONICAL_REPO_PATHS_ENV"), json.dumps({"acme/widgets": 123})
    )
    with caplog.at_level("WARNING"):
        result = helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
    assert result == "/tmp/wt"
    messages = [r.message for r in caplog.records]
    assert any(helpers.get("CANONICAL_REPO_PATHS_ENV") in m for m in messages)
    assert any("acme/widgets" in m for m in messages)
    assert any("int" in m for m in messages)


def test_empty_string_env_var_warns_and_falls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(helpers.get("CANONICAL_REPO_PATHS_ENV"), "")
    with caplog.at_level("WARNING"):
        result = helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
    assert result == "/tmp/wt"
    assert any(
        helpers.get("CANONICAL_REPO_PATHS_ENV") in r.message for r in caplog.records
    )


def test_empty_path_entry_warns_and_is_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(
        helpers.get("CANONICAL_REPO_PATHS_ENV"), json.dumps({"acme/widgets": ""})
    )
    with caplog.at_level("WARNING"):
        result = helpers.get("_canonical_repo_path")("acme/widgets", "/tmp/wt")
    assert result == "/tmp/wt"
    messages = [r.message for r in caplog.records]
    assert any(helpers.get("CANONICAL_REPO_PATHS_ENV") in m for m in messages)
    assert any("acme/widgets" in m for m in messages)


# ---------------------------------------------------------------------------
# register / drop / complete report a result (#2189)
# ---------------------------------------------------------------------------


def test_register_cli_prints_one_line_json_on_success(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _err = helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())

    assert code == 0
    assert out.count("\n") == 1
    assert json.loads(out) == {
        "registered": True,
        "key": helpers.KEY,
        "sha": "abc123",
        "updated": False,
    }
    assert (
        helpers.get("load_state")(helpers.REPO).monitored[helpers.KEY].last_seen_sha
        == "abc123"
    )


def test_register_cli_reregister_reports_updated_true(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv("abc123"))
    code, out, _err = helpers.run_cli(
        monkeypatch, capsys, *helpers.register_argv("def456")
    )

    assert code == 0
    assert json.loads(out) == {
        "registered": True,
        "key": helpers.KEY,
        "sha": "def456",
        "updated": True,
    }
    pr = helpers.get("load_state")(helpers.REPO).monitored[helpers.KEY]
    assert pr.last_seen_sha == "def456"
    assert pr.delta_base_sha == "def456"


def test_register_cli_with_threads_and_details_still_one_line(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _err = helpers.run_cli(
        monkeypatch,
        capsys,
        *helpers.register_argv(),
        "--threads",
        "t1",
        "t2",
        "--thread-details",
        '[{"id":"t1","file":"a.py","line":3}]',
    )

    assert code == 0
    assert out.count("\n") == 1
    assert json.loads(out)["registered"] is True
    pr = helpers.get("load_state")(helpers.REPO).monitored[helpers.KEY]
    assert pr.our_threads == ["t1", "t2"]
    assert pr.thread_status["t1"].file == "a.py"
    assert pr.thread_status["t1"].line == 3


def test_register_cli_exits_nonzero_when_state_unwritable(
    tmp_path: Path,
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A regular file where the state directory should be: the real mkdir in
    # save_state raises FileExistsError (an OSError) — no mocking needed.
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    helpers.patch(monkeypatch, "CENTRAL_STATE_DIR", blocker)

    code, out, err = helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())

    assert code == 1
    assert out == ""
    assert "Error" in err
    assert helpers.KEY in err
    assert "registered" not in out


def test_drop_cli_reports_dropped_true(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())
    code, out, _err = helpers.run_cli(
        monkeypatch, capsys, "drop", "42", "--repo", helpers.REPO
    )

    assert code == 0
    assert out.count("\n") == 1
    assert json.loads(out) == {"dropped": True, "key": helpers.KEY}
    assert helpers.KEY not in helpers.get("load_state")(helpers.REPO).monitored


def test_drop_cli_not_monitored_reports_false_exit_0(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _err = helpers.run_cli(
        monkeypatch, capsys, "drop", "42", "--repo", helpers.REPO
    )

    assert code == 0
    assert json.loads(out) == {"dropped": False, "key": helpers.KEY}


def test_complete_cli_reports_completed_true_with_reason(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())
    code, out, _err = helpers.run_cli(
        monkeypatch,
        capsys,
        "complete",
        "42",
        "--repo",
        helpers.REPO,
        "--reason",
        "approved",
    )

    assert code == 0
    assert out.count("\n") == 1
    assert json.loads(out) == {
        "completed": True,
        "key": helpers.KEY,
        "reason": "approved",
    }
    state = helpers.get("load_state")(helpers.REPO)
    assert helpers.KEY not in state.monitored
    assert helpers.KEY in state.completed


def test_complete_cli_not_monitored_reports_false_exit_0(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _err = helpers.run_cli(
        monkeypatch, capsys, "complete", "42", "--repo", helpers.REPO
    )

    assert code == 0
    assert json.loads(out) == {
        "completed": False,
        "key": helpers.KEY,
        "reason": "merged",
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["drop", "42", "--repo", helpers.REPO],
        ["complete", "42", "--repo", helpers.REPO],
    ],
    ids=["drop", "complete"],
)
def test_drop_and_complete_cli_exit_nonzero_on_state_write_error(
    argv: list[str],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())

    disk_full_message = "disk full"

    def _raise_oserror(*_a: object, **_k: object) -> None:
        raise OSError(disk_full_message)

    helpers.patch(monkeypatch, "save_state", _raise_oserror)
    code, out, err = helpers.run_cli(monkeypatch, capsys, *argv)

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert argv[0] in err
    assert helpers.KEY in err
    assert "disk full" in err


def test_register_subprocess_prints_result_line(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "GLOBAL_CLAUDE_REVIEW_MONITOR_DIR": str(tmp_path / "state"),
    }
    env.pop(helpers.get("CANONICAL_REPO_PATHS_ENV"), None)
    result = subprocess.run(
        [sys.executable, str(helpers.ENTRY_SCRIPT), *helpers.register_argv()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["registered"] is True


# ---------------------------------------------------------------------------
# state-read failures must not read as successful mutations (#2189)
# ---------------------------------------------------------------------------

_UNREADABLE_MESSAGE = "state unreadable"


def _fail_reading(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Make ``Path.read_text`` raise ``OSError`` for *target* only.

    Mocks the source of the exception (the read), so the write path stays
    healthy — the shape of the bug: a read that fails while a write succeeds.
    """
    real_read_text = Path.read_text

    def _read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == target:
            raise PermissionError(_UNREADABLE_MESSAGE)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)


@pytest.mark.parametrize(
    "argv",
    [
        helpers.register_argv("def456"),
        ["drop", "42", "--repo", helpers.REPO],
        ["complete", "42", "--repo", helpers.REPO],
    ],
    ids=["register", "drop", "complete"],
)
def test_mutation_cli_exits_nonzero_when_state_unreadable(
    argv: list[str],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv("abc123"))
    state_file = helpers.get("state_path_for_repo")(helpers.REPO)
    before = state_file.read_bytes()

    _fail_reading(monkeypatch, state_file)
    code, out, err = helpers.run_cli(monkeypatch, capsys, *argv)

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert argv[0] in err
    assert helpers.KEY in err
    assert _UNREADABLE_MESSAGE in err
    # The unreadable file is left exactly as it was — never replaced by fresh state.
    assert state_file.read_bytes() == before


def test_load_state_strict_raises_on_unreadable_state_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())
    _fail_reading(monkeypatch, helpers.get("state_path_for_repo")(helpers.REPO))

    with pytest.raises(OSError, match=_UNREADABLE_MESSAGE):
        helpers.get("load_state")(helpers.REPO, strict=True)


@pytest.mark.parametrize(
    "argv",
    [
        helpers.register_argv("def456"),
        ["drop", "42", "--repo", helpers.REPO],
        ["complete", "42", "--repo", helpers.REPO],
    ],
    ids=["register", "drop", "complete"],
)
def test_mutation_cli_exits_nonzero_when_legacy_state_unreadable(
    argv: list[str],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Central file absent, legacy file present and unreadable — same contract.

    Round 1 only gated the central-file read (#2189); an unreadable legacy
    file reached the same silent-success outcome through the other door.
    """
    legacy_file = helpers.get("LEGACY_STATE_FILE")
    legacy_file.write_text(json.dumps({"monitored": {}, "completed": {}}))
    assert not helpers.get("state_path_for_repo")(helpers.REPO).exists()

    _fail_reading(monkeypatch, legacy_file)
    code, out, err = helpers.run_cli(monkeypatch, capsys, *argv)

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert argv[0] in err
    assert helpers.KEY in err
    assert _UNREADABLE_MESSAGE in err
    # The unreadable legacy file is left exactly as it was — never migrated
    # (which would delete it) or silently skipped as a successful mutation.
    assert legacy_file.exists()


def test_load_state_default_degrades_to_empty_on_unreadable_state_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Every non-mutation caller relies on this graceful fallback.
    helpers.run_cli(monkeypatch, capsys, *helpers.register_argv())
    _fail_reading(monkeypatch, helpers.get("state_path_for_repo")(helpers.REPO))

    with caplog.at_level("WARNING"):
        state = helpers.get("load_state")(helpers.REPO)

    assert state.monitored == {}
    assert any(_UNREADABLE_MESSAGE in r.message for r in caplog.records)


def test_load_state_strict_raises_on_corrupt_json_and_leaves_the_file(
    review_monitor_state_dir: Path,
) -> None:
    # Corrupt-but-readable content must not read as an empty state: a strict
    # caller goes on to write, and the write would replace the corrupt file (#3983).
    path, payload = helpers.write_corrupt_state("truncated")

    with pytest.raises(helpers.get("StateCorruptError")):
        helpers.get("load_state")(helpers.REPO, strict=True)

    assert path.read_bytes() == payload


def test_register_cli_malformed_thread_details_exits_nonzero(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = helpers.run_cli(
        monkeypatch,
        capsys,
        *helpers.register_argv(),
        "--thread-details",
        "[not json",
    )

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert helpers.KEY in err
    assert "Traceback" not in err
    assert not helpers.get("state_path_for_repo")(helpers.REPO).exists()


# ---------------------------------------------------------------------------
# a corrupt state file is never overwritten (#3983)
# ---------------------------------------------------------------------------

_PR_ARGV = ["42", "--repo", helpers.REPO]
_STATE_WRITING_ARGV = [
    pytest.param(helpers.register_argv(), id="register"),
    pytest.param(["drop", *_PR_ARGV], id="drop"),
    pytest.param(["complete", *_PR_ARGV], id="complete"),
    pytest.param(["ack-delta", *_PR_ARGV, "--sha", "abc"], id="ack-delta"),
    pytest.param(["set-status", *_PR_ARGV, "--status", "watching"], id="set-status"),
    pytest.param(["confirm-thread", *_PR_ARGV, "--thread", "t1"], id="confirm-thread"),
    pytest.param(
        ["update-slack-cursor", *_PR_ARGV, "--last-seen-ts", "1.0"],
        id="update-slack-cursor",
    ),
    pytest.param(["record-nudge", *_PR_ARGV], id="record-nudge"),
    pytest.param(["mark-notified", *_PR_ARGV, "--state", "x"], id="mark-notified"),
    pytest.param(["mark-escalated", *_PR_ARGV], id="mark-escalated"),
    pytest.param(["record-auto-fix", *_PR_ARGV], id="record-auto-fix"),
    pytest.param(["record-channel-bump", *_PR_ARGV], id="record-channel-bump"),
    pytest.param(
        [
            "mark-comment-review",
            *_PR_ARGV,
            "--review-id",
            "R1",
            "--classification",
            "neutral",
        ],
        id="mark-comment-review",
    ),
    pytest.param(["check", *_PR_ARGV], id="check"),
    pytest.param(["catchup"], id="catchup"),
    pytest.param(
        ["discover", "--repo", helpers.REPO, "--repo-path", "/r"], id="discover"
    ),
    pytest.param(
        ["recover-reviews", "--repo", helpers.REPO, "--repo-path", "/r"],
        id="recover-reviews",
    ),
]


@pytest.mark.parametrize("argv", _STATE_WRITING_ARGV)
def test_state_writing_cli_refuses_a_corrupt_state_file(
    argv: list[str],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.FakeCommands().install(monkeypatch)
    path, payload = helpers.write_corrupt_state()

    code, out, err = helpers.run_cli(monkeypatch, capsys, *argv)

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert str(path) in err
    assert "Traceback" not in err
    assert path.read_bytes() == payload


def test_consume_pending_keeps_the_pending_file_on_a_corrupt_state_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, payload = helpers.write_corrupt_state()
    inbox = helpers.get("PENDING_INBOX_DIR")
    inbox.mkdir(parents=True)
    pending = inbox / "drop.json"
    pending_text = json.dumps(
        {
            "pr": "42",
            "repo": helpers.REPO,
            "slack_channel": "C1",
            "slack_ts": "1.0",
            "sha": "abc",
        }
    )
    pending.write_text(pending_text)

    code, out, err = helpers.run_cli(monkeypatch, capsys, "consume-pending")

    assert code != 0
    assert out == ""
    assert str(path) in err
    assert pending.read_text() == pending_text
    assert path.read_bytes() == payload


def _corrupt_warning_lines(err: str) -> list[str]:
    return [
        line
        for line in err.splitlines()
        if line.startswith("Warning: Corrupt monitor state file")
    ]


def test_status_json_stays_strict_on_a_corrupt_state_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, payload = helpers.write_corrupt_state()

    code, out, err = helpers.run_cli(
        monkeypatch, capsys, "status", "--repo", helpers.REPO, "--json"
    )

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert str(path) in err
    assert path.read_bytes() == payload


def test_status_table_warns_once_and_shows_empty_state_on_a_corrupt_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, payload = helpers.write_corrupt_state()

    code, out, err = helpers.run_cli(
        monkeypatch, capsys, "status", "--repo", helpers.REPO
    )

    assert code == 0
    assert "No PRs currently monitored." in out
    warnings = _corrupt_warning_lines(err)
    assert len(warnings) == 1
    assert str(path) in warnings[0]
    assert path.read_bytes() == payload


def test_nudge_ok_fails_closed_with_one_warning_on_a_corrupt_file(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, payload = helpers.write_corrupt_state()

    code, out, err = helpers.run_cli(
        monkeypatch, capsys, "nudge-ok", "42", "--repo", helpers.REPO
    )

    assert code == 0
    assert json.loads(out)["allowed"] is False
    warnings = _corrupt_warning_lines(err)
    assert len(warnings) == 1
    assert str(path) in warnings[0]
    assert path.read_bytes() == payload


@pytest.mark.parametrize(
    "argv", [["status", "--all"], ["pending-channel-bumps"]], ids=lambda a: a[0]
)
def test_all_repo_readers_warn_once_per_corrupt_repo(
    argv: list[str],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, first_bytes = helpers.write_corrupt_state(repo=helpers.REPO)
    second, second_bytes = helpers.write_corrupt_state("wrong_shape", "acme/gadgets")

    code, _, err = helpers.run_cli(monkeypatch, capsys, *argv)

    assert code == 0
    warnings = _corrupt_warning_lines(err)
    assert len(warnings) == 2
    assert sum(str(first) in line for line in warnings) == 1
    assert sum(str(second) in line for line in warnings) == 1
    assert first.read_bytes() == first_bytes
    assert second.read_bytes() == second_bytes


def test_main_reports_an_oserror_from_an_unwrapped_command_without_a_traceback(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helpers.seed_prs(helpers.make_pr())
    disk_full = "disk full"

    def _raise_oserror(*_a: object, **_k: object) -> None:
        raise OSError(disk_full)

    helpers.patch(monkeypatch, "save_state", _raise_oserror)

    code, out, err = helpers.run_cli(
        monkeypatch,
        capsys,
        "set-status",
        "42",
        "--repo",
        helpers.REPO,
        "--status",
        "approved",
    )

    assert code == 1
    assert out == ""
    assert err.startswith("Error: set-status failed:")
    assert disk_full in err
    assert "Traceback" not in err
