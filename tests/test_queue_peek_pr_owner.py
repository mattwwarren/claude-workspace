"""Tests for ``cw.queue_peek.pr_owner`` -- PR ownership evidence (#3988)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cw import queue_peek
from cw.exceptions import UnknownClientError
from cw.queue_peek import locate
from cw.queue_peek.pr_owner import OwnedPr, resolve_owned_pr
from tests._queue_peek_helpers import (
    NOW,
    bash_create_use,
    make_ticket_task,
    make_transcript,
    redirect_peek_paths,
    sentinel_payload,
    sentinel_text,
    tool_result_record,
    write_sessions,
)
from tests._reconcile_helpers import make_client_cfg

_CLIENT = "client-a"
_URL_920 = "https://github.com/org/repo/pull/920"
_URL_456 = "https://github.com/org/repo/pull/456"
_P = "cw.queue_peek.pr_owner"


@pytest.fixture
def fakes(tmp_path: Path) -> Any:
    """Patch every I/O seam of ``pr_owner``; yield the mocks by name."""
    client = make_client_cfg(tmp_path)
    with (
        patch(f"{_P}.get_client", return_value=client) as get_client,
        patch(f"{_P}._git_dir", return_value=tmp_path) as git_dir,
        patch(f"{_P}._resolve_repo_slug", return_value="org/repo") as slug,
        patch(
            f"{_P}.fetch_pr_view",
            return_value={"headRefName": "dev/T-1", "state": "MERGED"},
        ) as view,
    ):
        yield MagicMock(get_client=get_client, git_dir=git_dir, slug=slug, view=view)


def _assert_no_io(fakes: Any) -> None:
    fakes.get_client.assert_not_called()
    fakes.slug.assert_not_called()
    fakes.view.assert_not_called()


class TestRowEvidence:
    def test_row_pr_url_attributes_without_io(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT, pr_url=_URL_920)
        assert resolve_owned_pr(t, None) == OwnedPr(920, None)
        _assert_no_io(fakes)

    def test_adopted_pr_url_attributes_without_io(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT, adopted_pr_url=_URL_920)
        assert resolve_owned_pr(t, ("other/repo", 5)) == OwnedPr(920, None)
        _assert_no_io(fakes)

    def test_unparseable_row_url_falls_through_to_candidate(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT, pr_url="not-a-pr-url")
        assert resolve_owned_pr(t, ("org/repo", 456)) == OwnedPr(456, "MERGED")

    def test_no_candidate_and_no_row_url_returns_none(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, None) is None
        _assert_no_io(fakes)


class TestVerifiedCandidate:
    def test_matching_slug_and_branch_attributes_with_state(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) == OwnedPr(920, "MERGED")
        assert fakes.view.call_args.args == (_URL_920,)
        assert fakes.view.call_args.kwargs == {"fields": "headRefName,state"}

    def test_slug_compare_is_case_insensitive(self, fakes: Any) -> None:
        fakes.slug.return_value = "ORG/Repo"
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) == OwnedPr(920, "MERGED")

    def test_row_branch_override_is_honoured(self, fakes: Any) -> None:
        fakes.view.return_value = {"headRefName": "custom/x", "state": "OPEN"}
        custom = make_ticket_task(client=_CLIENT, branch="custom/x")
        assert resolve_owned_pr(custom, ("org/repo", 7)) == OwnedPr(7, "OPEN")
        default = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(default, ("org/repo", 7)) is None

    def test_default_branch_no_longer_verifies_with_override(self, fakes: Any) -> None:
        custom = make_ticket_task(client=_CLIENT, branch="custom/x")
        assert resolve_owned_pr(custom, ("org/repo", 7)) is None


class TestFailClosed:
    def test_unknown_client_returns_none(self, fakes: Any) -> None:
        fakes.get_client.side_effect = UnknownClientError(
            "no such client", name=_CLIENT, available=()
        )
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None
        fakes.view.assert_not_called()

    def test_slug_unresolvable_returns_none(self, fakes: Any) -> None:
        fakes.slug.return_value = None
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None
        fakes.view.assert_not_called()

    def test_slug_mismatch_returns_none(self, fakes: Any) -> None:
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("other/repo", 920)) is None
        fakes.view.assert_not_called()

    def test_view_failure_returns_none(self, fakes: Any) -> None:
        fakes.view.return_value = None
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None

    def test_head_ref_mismatch_returns_none(self, fakes: Any) -> None:
        fakes.view.return_value = {"headRefName": "dev/T-2", "state": "MERGED"}
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None

    def test_missing_head_ref_returns_none(self, fakes: Any) -> None:
        fakes.view.return_value = {"state": "MERGED"}
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None

    @pytest.mark.parametrize("state", [None, 7, ["MERGED"]])
    def test_non_str_state_returns_none(self, fakes: Any, state: object) -> None:
        fakes.view.return_value = {"headRefName": "dev/T-1", "state": state}
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None

    def test_missing_state_returns_none(self, fakes: Any) -> None:
        fakes.view.return_value = {"headRefName": "dev/T-1"}
        t = make_ticket_task(client=_CLIENT)
        assert resolve_owned_pr(t, ("org/repo", 920)) is None


@pytest.fixture
def peek_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    redirect_peek_paths(monkeypatch, tmp_path)


def _transcript(tmp_path: Path, middle: list[dict[str, Any]]) -> Path:
    """Age 10 min and idle 6 min at NOW: only the merged-PR rule can STOP."""
    path = tmp_path / "session.jsonl"
    make_transcript(
        path,
        [
            {
                "type": "user",
                "timestamp": "2026-06-20T11:50:00Z",
                "message": {"content": "start"},
            },
            *middle,
            {
                "type": "assistant",
                "timestamp": "2026-06-20T11:54:00Z",
                "message": {"content": [{"type": "text", "text": "working"}]},
            },
        ],
    )
    return path


def _rows(task: Any, transcript: Path, pr_state: str = "MERGED") -> tuple[Any, Any]:
    with (
        patch("cw.queue_peek.rows.load_attention_tasks", return_value=[task]),
        patch("cw.queue_peek.rows.find_transcript_for_ticket", return_value=transcript),
        patch("cw.queue_peek.rows.gh_pr_state", return_value=pr_state) as gh_state,
    ):
        rows = queue_peek.build_peek_rows(None, NOW)
    assert len(rows) == 1
    return rows[0], gh_state


class TestBuildPeekRowsAttribution:
    def test_transcript_mentioning_merged_pr_on_idle_session_is_not_stop(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """A PR link merely read by the session is never its PR (#3988)."""
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use("tu1", "cat issue.md", ts="2026-06-20T11:52:00Z"),
                tool_result_record(f"see {_URL_920}", "tu1"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["pr_state"] is None
        assert row["recommend"] != "STOP"
        assert row["recommend"] == "WAIT"
        gh_state.assert_not_called()
        fakes.view.assert_not_called()

    def test_row_pr_url_attributes_and_merged_stop_fires(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        transcript = _transcript(tmp_path, [])
        task = make_ticket_task(client=_CLIENT, pr_url=_URL_920)
        row, gh_state = _rows(task, transcript)
        assert row["pr"] == 920
        assert row["pr_state"] == "MERGED"
        assert row["recommend"] == "STOP"
        gh_state.assert_called_once_with(920)

    def test_verified_gh_pr_create_attributes_and_merged_stop_fires(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(_URL_456, "tu1"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] == 456
        assert row["pr_state"] == "MERGED"
        assert row["recommend"] == "STOP"
        gh_state.assert_not_called()

    def test_unverified_gh_pr_create_on_other_branch_not_attributed(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        fakes.view.return_value = {"headRefName": "dev/T-9", "state": "MERGED"}
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(_URL_456, "tu1"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["pr_state"] is None
        assert row["recommend"] != "STOP"
        gh_state.assert_not_called()

    def test_sentinel_pr_wins_and_resolver_is_not_called(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        pr = {
            "number": 77,
            "url": "https://github.com/org/repo/pull/77",
            "auto_merge": False,
            "base": "main",
        }
        text = sentinel_text(
            sentinel_payload(status="shipped", stage="stage5_post_create", pr=pr)
        )
        transcript = _transcript(
            tmp_path,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-20T11:52:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                }
            ],
        )
        with patch("cw.queue_peek.rows.resolve_owned_pr") as resolver:
            row, gh_state = _rows(
                make_ticket_task(client=_CLIENT), transcript, pr_state="OPEN"
            )
        resolver.assert_not_called()
        assert row["pr"] == 77
        assert row["pr_state"] == "OPEN"
        gh_state.assert_called_once_with(77)


def _sentinel_record(ts: str, number: int = 77) -> dict[str, Any]:
    """An assistant record whose text is a shipped sentinel naming PR *number*."""
    pr = {
        "number": number,
        "url": f"https://github.com/org/repo/pull/{number}",
        "auto_merge": False,
        "base": "main",
    }
    text = sentinel_text(
        sentinel_payload(status="shipped", stage="stage5_post_create", pr=pr)
    )
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {"content": [{"type": "text", "text": text}]},
    }


def _claim_at(started_at: str) -> None:
    """Record this worker's claim (session abc12345) as starting at *started_at*."""
    write_sessions(locate.CW_STATE, [{"id": "abc12345", "started_at": started_at}])


class TestEvidenceIsOwnedAndFresh:
    """Regression and fail-closed cases for #4151 (see the plan's test list)."""

    def test_idle_session_log_search_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """Required regression: a log search is not a create, so no PR attributes."""
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1",
                    "rg -n 'gh pr create' shipping.log",
                    ts="2026-06-20T11:52:00Z",
                ),
                tool_result_record(_URL_456, "tu1", ts="2026-06-20T11:52:00Z"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["pr_state"] is None
        assert row["recommend"] == "WAIT"
        gh_state.assert_not_called()
        fakes.view.assert_not_called()

    def test_quoted_separator_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """A quoted ``;`` is an argument of ``echo``, so nothing was created."""
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1",
                    f"echo ';' gh pr create {_URL_456}",
                    ts="2026-06-20T11:52:00Z",
                ),
                tool_result_record(
                    f"; gh pr create {_URL_456}", "tu1", ts="2026-06-20T11:52:00Z"
                ),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["recommend"] == "WAIT"
        gh_state.assert_not_called()
        fakes.view.assert_not_called()

    def test_lookup_or_create_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """The lookup succeeded, so bash never ran the create after ``||``."""
        self._assert_skipped_create_is_wait(
            fakes, tmp_path, "gh pr view --json url --jq .url || gh pr create --fill"
        )

    def test_until_loop_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """The condition succeeded at once, so the loop body never ran."""
        self._assert_skipped_create_is_wait(
            fakes,
            tmp_path,
            "until gh pr view --json url --jq .url; do gh pr create --fill; done",
        )

    def test_exit_guard_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """The lookup succeeded, so the script exited before the create."""
        self._assert_skipped_create_is_wait(
            fakes,
            tmp_path,
            "gh pr view --json url --jq .url && exit 0; gh pr create --fill",
        )

    def test_and_or_fallback_printing_merged_pr_is_wait(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """The test failed, so bash skipped the create and ran the fallback."""
        self._assert_skipped_create_is_wait(
            fakes,
            tmp_path,
            '[[ -z "$PR_URL" ]] && gh pr create --fill || echo "$PR_URL"',
        )

    def _assert_skipped_create_is_wait(
        self, fakes: Any, tmp_path: Path, command: str
    ) -> None:
        """An idle row whose *command* skipped its create attributes no PR."""
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use("tu1", command, ts="2026-06-20T11:52:00Z"),
                tool_result_record(_URL_456, "tu1", ts="2026-06-20T11:52:00Z"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["pr_state"] is None
        assert row["recommend"] == "WAIT"
        gh_state.assert_not_called()
        fakes.view.assert_not_called()

    def test_failed_create_naming_merged_pr_is_not_attributed(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(
                    f"Exit code 1\nalready exists:\n{_URL_456}",
                    "tu1",
                    ts="2026-06-20T11:52:00Z",
                    is_error=True,
                ),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["recommend"] != "STOP"
        gh_state.assert_not_called()

    def test_malformed_tool_use_id_still_yields_one_row(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(["tu1"], ["tu1"], ts="2026-06-20T11:52:00Z"),
                tool_result_record(_URL_456, "tu1", ts="2026-06-20T11:52:00Z"),
            ],
        )
        row, _gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] == 456

    def test_create_result_older_than_claim_is_ignored(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """Defect 4: the transcript is newer than the claim, the evidence is not."""
        _claim_at("2026-06-20T11:53:00Z")
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(_URL_456, "tu1", ts="2026-06-20T11:52:00Z"),
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["recommend"] != "STOP"
        gh_state.assert_not_called()

    def test_create_result_after_claim_still_attributes(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        """Control for defect 4: same records, claim before them."""
        _claim_at("2026-06-20T11:50:00Z")
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                tool_result_record(_URL_456, "tu1", ts="2026-06-20T11:52:00Z"),
            ],
        )
        row, _gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] == 456
        assert row["recommend"] == "STOP"

    def test_non_string_create_result_timestamp_is_undated_not_raised(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        _claim_at("2026-06-20T11:50:00Z")
        result = tool_result_record(_URL_456, "tu1")
        result["timestamp"] = 1781956320
        transcript = _transcript(
            tmp_path,
            [
                bash_create_use(
                    "tu1", "gh pr create --fill", ts="2026-06-20T11:52:00Z"
                ),
                result,
            ],
        )
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        assert row["recommend"] != "STOP"
        gh_state.assert_not_called()

    def test_sentinel_older_than_claim_is_dropped(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        _claim_at("2026-06-20T11:53:00Z")
        transcript = _transcript(tmp_path, [_sentinel_record("2026-06-20T11:52:00Z")])
        row, gh_state = _rows(make_ticket_task(client=_CLIENT), transcript)
        assert row["pr"] is None
        gh_state.assert_not_called()

    def test_older_sentinel_does_not_drop_row_pr_url(
        self, peek_env: None, fakes: Any, tmp_path: Path
    ) -> None:
        _claim_at("2026-06-20T11:53:00Z")
        transcript = _transcript(tmp_path, [_sentinel_record("2026-06-20T11:52:00Z")])
        task = make_ticket_task(client=_CLIENT, pr_url=_URL_920)
        row, _gh_state = _rows(task, transcript)
        assert row["pr"] == 920
