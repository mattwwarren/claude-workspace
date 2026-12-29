"""Tests for cw.gh — GitHub CLI helpers."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import MagicMock

import pytest

from cw import gh
from cw.gh import (
    PR_ADOPT_FIELDS,
    GhFailure,
    add_pr_reviewer,
    branch_exists_on_origin,
    branch_head_sha_on_origin,
    check_gh_availability,
    create_pr,
    current_gh_login,
    disarm_pr_auto_merge,
    edit_pr_body,
    fetch_approved_plan_comment,
    fetch_open_pr_heads,
    fetch_pr_changed_files,
    fetch_pr_head,
    fetch_pr_view,
    github_pr_url,
    post_issue_comment,
    pr_exists_for_branch,
    pr_is_merged_for_ticket,
    pr_is_merged_from_state,
    pr_state_is_fresh,
    resolve_merged_via_pr_state,
)
from cw.gh.issues import fetch_issue_author_association
from cw.models import PrState
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.ticket_context import issue_object_json, observed_issue_envelope
from tests._tool_fakes import ARM_VIEW_ARMED, ARM_VIEW_OPEN

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Captured ``gh`` auth-failure stderr (#3041), shared with the debt tests.
_AUTH_STDERR = (
    Path(__file__).parent / "fixtures" / "gh_issue_create_stderr_auth.txt"
).read_bytes()


class TestGithubPrUrl:
    """github_pr_url (GitHub #1927): the single shared PR-URL format, used by
    every WatchedPr producer (webhook, cli, stale_dispatch_park)."""

    def test_builds_expected_url(self) -> None:
        assert github_pr_url("foo/bar", 70) == "https://github.com/foo/bar/pull/70"

    def test_round_trips_through_pr_hydrate_parse_pr_url(self) -> None:
        from cw.pr_hydrate import _parse_pr_url

        assert _parse_pr_url(github_pr_url("acme/widgets", 1234)) == (
            "acme/widgets",
            1234,
        )


def _make_run_result(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> MagicMock:
    result = MagicMock()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


def _make_issue_result(pr_numbers: list[int]) -> Any:
    refs = [{"number": n} for n in pr_numbers]
    import json

    return _make_run_result(0, json.dumps({"closedByPullRequestsReferences": refs}))


def _make_pr_result(state: str) -> Any:
    import json

    return _make_run_result(0, json.dumps({"state": state}))


class TestPrIsMergedForTicket:
    """Tests for pr_is_merged_for_ticket."""

    def test_merged_pr_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Single linked PR with state MERGED → (True, True)."""
        calls: list[list[str]] = []

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            calls.append(args)
            if "issue" in args:
                return _make_issue_result([42])
            return _make_pr_result("MERGED")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is True
        assert gh_available is True

    def test_open_pr_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Single linked PR with state OPEN → (False, True)."""

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([42])
            return _make_pr_result("OPEN")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_no_linked_prs_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue with no linked PRs → (False, True)."""
        import json

        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(
                0, json.dumps({"closedByPullRequestsReferences": []})
            ),
        )
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_gh_not_found_returns_none_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gh binary absent → (None, False)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("gh")),
        )
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is None
        assert gh_available is False

    def test_timeout_on_issue_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TimeoutExpired on issue call → (None, True)."""

        def _raise(*_a: object, **_kw: object) -> None:
            raise subprocess.TimeoutExpired(["gh"], 10)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is None
        assert gh_available is True

    def test_nonzero_exit_on_issue_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-zero returncode from gh issue view → (None, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(1, ""),
        )
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is None
        assert gh_available is True

    def test_malformed_json_issue_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed JSON from gh issue view → (None, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "not json"),
        )
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is None
        assert gh_available is True

    def test_multiple_refs_returns_true_on_first_merged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multiple linked PRs — returns True as soon as one is MERGED."""
        pr_states = {10: "CLOSED", 11: "MERGED", 12: "OPEN"}

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([10, 11, 12])
            pr_num = int(args[args.index("view") + 1])
            return _make_pr_result(pr_states[pr_num])

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is True
        assert gh_available is True

    def test_pr_view_timeout_skips_that_pr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TimeoutExpired on pr view skips that PR; exhausted → (False, True)."""

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([42])
            raise subprocess.TimeoutExpired(["gh"], 10)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_closed_pr_is_not_merged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Linked PR with state CLOSED → (False, True)."""

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([42])
            return _make_pr_result("CLOSED")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_ref_without_number_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A ref dict with no 'number' key is skipped; exhausted → (False, True)."""
        import json

        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(
                0,
                json.dumps({"closedByPullRequestsReferences": [{"number": None}]}),
            ),
        )
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_nonzero_exit_on_pr_view_skips(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-zero returncode from gh pr view skips that PR → (False, True)."""

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([42])
            return _make_run_result(1, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_malformed_json_pr_view_skips(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed JSON from gh pr view skips that PR → (False, True)."""

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            if "issue" in args:
                return _make_issue_result([42])
            return _make_run_result(0, "not json")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487")
        assert merged is False
        assert gh_available is True

    def test_cwd_passed_through_issue_link_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cwd reaches the `gh issue view` subprocess call (#1269)."""
        want_cwd = Path("/some/client/repo")
        captured: list[Path | None] = []

        def _fake_run(args: list[str], **kwargs: Any) -> Any:
            if "issue" in args:
                captured.append(kwargs.get("cwd"))
                return _make_issue_result([42])
            return _make_pr_result("MERGED")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487", cwd=want_cwd)
        assert merged is True
        assert gh_available is True
        assert captured == [want_cwd]

    def test_cwd_passed_through_branch_fallback_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cwd reaches the `gh pr list --head` subprocess call (#1269)."""
        want_cwd = Path("/some/client/repo")
        captured: list[Path | None] = []

        def _fake_run(args: list[str], **kwargs: Any) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")  # not a GitHub issue
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, json.dumps([{"number": 1}]))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket(
            "GEN-403", branch="dev/GEN-403", cwd=want_cwd
        )
        assert merged is True
        assert gh_available is True
        assert captured == [want_cwd]

    # ------------------------------------------------------------------
    # Branch-keyed fallback tests (Linear / issue-link unsupported)
    # ------------------------------------------------------------------

    def test_linear_branch_merged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """(a) Linear: issue rc!=0, branch path finds merged PR -> (True, True)."""
        calls: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            calls.append(list(args))
            if "issue" in args:
                return _make_run_result(1, "")  # Linear ticket: not a GitHub issue
            # gh pr list --head ... --state merged -> one result
            return _make_run_result(0, json.dumps([{"number": 1}]))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is True
        assert gh_available is True

    def test_linear_branch_not_merged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """(b) Linear: issue rc!=0, branch path finds no merged PR -> (False, True)."""

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")
            return _make_run_result(0, json.dumps([]))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is False
        assert gh_available is True

    def test_github_issue_link_primary_branch_not_called(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(c) issue-link finds MERGED -> (True, True), branch path NOT called."""
        calls: list[list[str]] = []
        _branch_called_msg = "branch path must not be called when issue-link succeeds"

        def _fake_run(args: list[str], **_kw: object) -> Any:
            calls.append(list(args))
            if "issue" in args:
                return _make_issue_result([42])
            if "list" in args:
                raise AssertionError(_branch_called_msg)
            return _make_pr_result("MERGED")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("487", branch="dev/487")
        assert merged is True
        assert gh_available is True
        # Verify no "pr list" call was made (only "issue" + "pr view")
        assert not any("list" in call for call in calls)

    def test_linear_branch_gh_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """(d) refs is None, branch path FileNotFoundError -> (None, False)."""

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")  # refs=None
            _msg = "gh"
            raise FileNotFoundError(_msg)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is None
        assert gh_available is False

    def test_linear_branch_transient_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(e) refs is None, branch path rc!=0 (transient) -> (None, True)."""

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")  # refs=None
            return _make_run_result(1, "")  # branch path transient error

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is None
        assert gh_available is True

    def test_linear_branch_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """refs is None, branch path TimeoutExpired -> (None, True)."""

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")  # refs=None
            raise subprocess.TimeoutExpired(["gh"], 10)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is None
        assert gh_available is True

    def test_linear_branch_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """refs is None, branch path returns malformed JSON -> (None, True)."""

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")  # refs=None
            return _make_run_result(0, "not json")  # branch path parse fail

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403", branch="dev/GEN-403")
        assert merged is None
        assert gh_available is True

    def test_no_branch_refs_none_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(f) refs is None, no branch arg -> (None, True) (regression guard)."""

        _no_branch_msg = "branch path must not be called when branch=None"

        def _fake_run(args: list[str], **_kw: object) -> Any:
            if "issue" in args:
                return _make_run_result(1, "")
            raise AssertionError(_no_branch_msg)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        merged, gh_available = pr_is_merged_for_ticket("GEN-403")
        assert merged is None
        assert gh_available is True


class TestPrStateIsFresh:
    """Tests for pr_state_is_fresh (GitHub #975)."""

    def test_fresh_within_window_returns_true(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(hydrated_at=now - timedelta(seconds=10))
        assert pr_state_is_fresh(pr_state, 150, now=now) is True

    def test_stale_beyond_window_returns_false(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(hydrated_at=now - timedelta(seconds=200))
        assert pr_state_is_fresh(pr_state, 150, now=now) is False

    def test_boundary_elapsed_equals_max_age_is_stale(self) -> None:
        """Strict `<`, matching cw.pr_hydrate._throttled -- elapsed == max_age
        is NOT fresh."""
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(hydrated_at=now - timedelta(seconds=150))
        assert pr_state_is_fresh(pr_state, 150, now=now) is False


class TestPrIsMergedFromState:
    """Tests for pr_is_merged_from_state (GitHub #975)."""

    def test_none_pr_state_returns_none(self) -> None:
        assert pr_is_merged_from_state(None, max_age_seconds=150) is None

    def test_fresh_merged_state_returns_true(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(state="MERGED", hydrated_at=now - timedelta(seconds=10))
        assert pr_is_merged_from_state(pr_state, max_age_seconds=150, now=now) is True

    def test_fresh_open_state_returns_false(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(state="OPEN", hydrated_at=now - timedelta(seconds=10))
        assert pr_is_merged_from_state(pr_state, max_age_seconds=150, now=now) is False

    def test_stale_state_returns_none_regardless_of_value(self) -> None:
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        pr_state = PrState(state="MERGED", hydrated_at=now - timedelta(seconds=200))
        assert pr_is_merged_from_state(pr_state, max_age_seconds=150, now=now) is None


class TestResolveMergedViaPrState:
    """Tests for resolve_merged_via_pr_state (GitHub #975)."""

    def test_fresh_merged_skips_gh_fallback(self) -> None:
        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-1",
            client="acme",
            pr_state=PrState(state="MERGED", hydrated_at=now - timedelta(seconds=10)),
        )
        task_by_ticket = {("acme", "T-1"): task}

        def _should_not_be_called() -> tuple[bool | None, bool]:
            msg = "gh_fallback must not be called when state is fresh"
            raise AssertionError(msg)

        result = resolve_merged_via_pr_state(
            "T-1",
            "acme",
            task_by_ticket,
            max_age_seconds=150,
            gh_fallback=_should_not_be_called,
        )
        assert result == (True, True)

    def test_fresh_open_skips_gh_fallback(self) -> None:
        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-2",
            client="acme",
            pr_state=PrState(state="OPEN", hydrated_at=now - timedelta(seconds=10)),
        )
        task_by_ticket = {("acme", "T-2"): task}

        def _should_not_be_called() -> tuple[bool | None, bool]:
            msg = "gh_fallback must not be called when state is fresh"
            raise AssertionError(msg)

        result = resolve_merged_via_pr_state(
            "T-2",
            "acme",
            task_by_ticket,
            max_age_seconds=150,
            gh_fallback=_should_not_be_called,
        )
        assert result == (False, True)

    def test_stale_pr_state_falls_back_to_gh(self) -> None:
        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="T-3",
            client="acme",
            pr_state=PrState(state="MERGED", hydrated_at=now - timedelta(seconds=200)),
        )
        task_by_ticket = {("acme", "T-3"): task}
        calls: list[tuple[()]] = []

        def _fallback() -> tuple[bool | None, bool]:
            calls.append(())
            return None, True

        result = resolve_merged_via_pr_state(
            "T-3",
            "acme",
            task_by_ticket,
            max_age_seconds=150,
            gh_fallback=_fallback,
        )
        assert result == (None, True)
        assert len(calls) == 1

    def test_absent_task_falls_back_to_gh(self) -> None:
        calls: list[tuple[()]] = []

        def _fallback() -> tuple[bool | None, bool]:
            calls.append(())
            return True, True

        result = resolve_merged_via_pr_state(
            "T-4",
            "acme",
            {},
            max_age_seconds=150,
            gh_fallback=_fallback,
        )
        assert result == (True, True)
        assert len(calls) == 1


# Observed ``gh pr list --json number,url`` output, captured read-only and kept
# verbatim (#2740). No OPEN PR existed at capture time, so it was taken with
# ``--state all --limit 2``; ``--state`` filters rows, not the item shape.
_GH_OPEN_PRS_NUMBER_URL = (
    '[{"number":2893,'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/2893"},'
    '{"number":2891,'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/2891"}]'
)


class TestPrExistsForBranch:
    """Tests for pr_exists_for_branch."""

    def test_open_pr_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """gh pr list returns [{"number": 42}] → (True, True), no url."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps([{"number": 42}])),
        )
        lookup = pr_exists_for_branch("dev/497")
        assert lookup.open_pr is True
        assert lookup.gh_available is True
        assert lookup.url is None

    def test_no_pr_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """gh pr list returns [] → (False, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps([])),
        )
        lookup = pr_exists_for_branch("dev/497")
        assert lookup.open_pr is False
        assert lookup.gh_available is True
        assert lookup.url is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TimeoutExpired → (None, True)."""

        def _raise(*_a: object, **_kw: object) -> None:
            raise subprocess.TimeoutExpired(["gh"], 10)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        lookup = pr_exists_for_branch("dev/497")
        assert lookup.open_pr is None
        assert lookup.gh_available is True
        assert lookup.url is None

    def test_nonzero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Non-zero returncode → (None, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(1, ""),
        )
        lookup = pr_exists_for_branch("dev/497")
        assert lookup.open_pr is None
        assert lookup.gh_available is True
        assert lookup.url is None

    def test_bad_json_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unparseable stdout → (None, True), no url."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "not json"),
        )
        assert pr_exists_for_branch("dev/497") == (None, True, None)

    def test_gh_absent_returns_none_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FileNotFoundError → (None, False)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("gh")),
        )
        lookup = pr_exists_for_branch("dev/497")
        assert lookup.open_pr is None
        assert lookup.gh_available is False
        assert lookup.url is None

    def test_open_pr_url_is_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The first open PR's url rides along with the verdict (#2740)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, _GH_OPEN_PRS_NUMBER_URL),
        )
        lookup = pr_exists_for_branch("dev/497")
        assert lookup == (
            True,
            True,
            "https://github.com/mattwwarren/claude-workspace/pull/2893",
        )

    @pytest.mark.parametrize(
        "item",
        [
            pytest.param({"number": 42, "url": ""}, id="empty-url"),
            pytest.param({"number": 42, "url": 42}, id="non-string-url"),
            pytest.param({"number": 42, "url": None}, id="null-url"),
        ],
    )
    def test_unusable_url_still_reports_open_pr(
        self, monkeypatch: pytest.MonkeyPatch, item: dict[str, object]
    ) -> None:
        """A PR without a usable url still gates; the url is just None (#2740)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps([item])),
        )
        assert pr_exists_for_branch("dev/497") == (True, True, None)

    def test_non_dict_item_still_reports_open_pr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unexpected item shape keeps the bool contract; url is None."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps([42])),
        )
        assert pr_exists_for_branch("dev/497") == (True, True, None)

    def test_requests_number_and_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The ``--json`` field list asks gh for the url too (#2740)."""
        argvs: list[list[str]] = []

        def _fake_run(argv: list[str], **_kw: object) -> Any:
            argvs.append(argv)
            return _make_run_result(0, json.dumps([]))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        pr_exists_for_branch("dev/497")
        assert argvs == [
            [
                "gh",
                "pr",
                "list",
                "--head",
                "dev/497",
                "--state",
                "open",
                "--json",
                "number,url",
            ]
        ]

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """cwd reaches the `gh pr list` subprocess call (#1279)."""
        want_cwd = Path("/some/client-a/repo")
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, json.dumps([]))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        pr_exists_for_branch("dev/497", cwd=want_cwd)
        assert captured == [want_cwd]


_GH_BINARY = "gh"


class _RunHelperContract:
    """Error/passthrough contract shared by ``run_issue_view`` and ``run_pr_list``.

    Subclasses set ``_call`` to a zero-argument-beyond-kwargs invoker of the
    helper under test (#2798).
    """

    @staticmethod
    def _call(**kwargs: Any) -> tuple[Any, bool]:
        raise NotImplementedError

    def test_cwd_and_timeout_passed_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, object]] = []

        def _fake_run(_cmd: list[str], **kwargs: object) -> Any:
            seen.append(kwargs)
            return _make_run_result(0, "[]")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        want_cwd = Path("/some/client-a/repo")

        self._call(cwd=want_cwd, timeout=7)

        assert seen[0]["cwd"] == want_cwd
        assert seen[0]["timeout"] == 7
        assert seen[0]["text"] is True
        assert seen[0]["capture_output"] is True

    def test_default_timeout_is_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[dict[str, object]] = []

        def _fake_run(_cmd: list[str], **kwargs: object) -> Any:
            seen.append(kwargs)
            return _make_run_result(0, "[]")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)

        self._call()

        assert seen[0]["timeout"] == gh.FETCH_COMMENTS_TIMEOUT
        assert seen[0]["cwd"] is None

    def test_nonzero_exit_returns_proc(self, monkeypatch: pytest.MonkeyPatch) -> None:
        proc = _make_run_result(returncode=1, stderr="boom")
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: proc)

        got, available = self._call()

        assert got is proc
        assert got.stderr == "boom"
        assert available is True

    def test_gh_missing_returns_none_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> None:
            raise FileNotFoundError(_GH_BINARY)

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert self._call() == (None, False)

    @pytest.mark.parametrize(
        "exc",
        [subprocess.TimeoutExpired(["gh"], 30), PermissionError("gh")],
        ids=["timeout", "oserror"],
    )
    def test_timeout_and_oserror_return_none_available(
        self, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> None:
            raise exc

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert self._call() == (None, True)


class TestRunIssueView(_RunHelperContract):
    """run_issue_view (#2798): policy-free ``gh issue view -R`` runner."""

    @staticmethod
    def _call(**kwargs: Any) -> tuple[Any, bool]:
        return gh.run_issue_view("7", "o/r", fields="state,title,number", **kwargs)

    def test_argv_has_repo_and_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[list[str]] = []
        proc = _make_run_result(0, "{}")

        def _fake_run(cmd: list[str], **_kw: object) -> Any:
            seen.append(cmd)
            return proc

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)

        got, available = self._call()

        assert seen == [
            ["gh", "issue", "view", "7", "-R", "o/r", "--json", "state,title,number"]
        ]
        assert got is proc
        assert available is True


class TestRunFailedJobLog(_RunHelperContract):
    """run_failed_job_log (#2944): ``gh run view --job --log-failed`` runner."""

    @staticmethod
    def _call(**kwargs: Any) -> tuple[Any, bool]:
        return gh.run_failed_job_log("o/r", "40", "121", **kwargs)

    def test_argv_names_repo_run_and_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[list[str]] = []
        proc = _make_run_result(0, "log text")

        def _fake_run(cmd: list[str], **_kw: object) -> Any:
            seen.append(cmd)
            return proc

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)

        got, available = self._call()

        assert seen == [
            ["gh", "run", "view", "40", "-R", "o/r", "--job", "121", "--log-failed"]
        ]
        assert got is proc
        assert available is True


class TestRunPrList(_RunHelperContract):
    """run_pr_list (#2798): policy-free ``gh pr list -R`` runner."""

    @staticmethod
    def _call(**kwargs: Any) -> tuple[Any, bool]:
        return gh.run_pr_list("o/r", fields="number,title,url", **kwargs)

    def _argv(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> list[str]:
        seen: list[list[str]] = []

        def _fake_run(cmd: list[str], **_kw: object) -> Any:
            seen.append(cmd)
            return _make_run_result(0, "[]")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        self._call(**kwargs)
        return seen[0]

    def test_search_form_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        argv = self._argv(monkeypatch, search="#7 in:title,body is:pr is:open")

        assert argv == [
            "gh",
            "pr",
            "list",
            "-R",
            "o/r",
            "--search",
            "#7 in:title,body is:pr is:open",
            "--json",
            "number,title,url",
        ]

    def test_head_form_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        argv = self._argv(monkeypatch, head="auto-dev/GEN-403", state="open")

        assert argv == [
            "gh",
            "pr",
            "list",
            "-R",
            "o/r",
            "--head",
            "auto-dev/GEN-403",
            "--state",
            "open",
            "--json",
            "number,title,url",
        ]

    def test_no_filters_omits_optional_flags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = self._argv(monkeypatch)

        assert argv == [
            "gh",
            "pr",
            "list",
            "-R",
            "o/r",
            "--json",
            "number,title,url",
        ]


# Observed ``gh pr list --head <b> --state all --json number,url,state,mergedAt
# --limit 5`` output, captured read-only and kept verbatim (#2715). The MERGED
# capture is a single-PR branch; the multi-PR capture is a branch with a
# CLOSED-unmerged PR between two MERGED ones (``"mergedAt":null``).
_GH_PRS_MERGED = (
    '[{"mergedAt":"2026-10-18T03:33:58Z","number":2741,"state":"MERGED",'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/2741"}]'
)
_GH_PRS_MIXED = (
    '[{"mergedAt":"2026-08-07T00:08:41Z","number":1688,"state":"MERGED",'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/1688"},'
    '{"mergedAt":null,"number":1666,"state":"CLOSED",'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/1666"},'
    '{"mergedAt":"2026-08-06T14:16:36Z","number":1662,"state":"MERGED",'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/1662"}]'
)
# No OPEN PR existed at capture time: the CLOSED capture above with only its
# ``state`` value changed (gh renders an unmerged PR's mergedAt as null).
_GH_PRS_OPEN = (
    '[{"mergedAt":null,"number":1666,"state":"OPEN",'
    '"url":"https://github.com/mattwwarren/claude-workspace/pull/1666"}]'
)


class TestFetchBranchPrs:
    """fetch_branch_prs (#2715): every PR for a head branch, with its state."""

    def test_argv_cwd_and_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[tuple[list[str], dict[str, object]]] = []

        def _fake_run(cmd: list[str], **kwargs: object) -> Any:
            seen.append((cmd, kwargs))
            return _make_run_result(0, "[]")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        want_cwd = Path("/some/client-a/repo")

        gh.fetch_branch_prs("dev/2715", 7, cwd=want_cwd)

        assert [cmd for cmd, _ in seen] == [
            [
                "gh",
                "pr",
                "list",
                "--head",
                "dev/2715",
                "--state",
                "all",
                "--json",
                "number,url,state,mergedAt",
                "--limit",
                "5",
            ]
        ]
        kwargs = seen[0][1]
        assert kwargs["cwd"] == want_cwd
        assert kwargs["timeout"] == 7

    def test_merged_capture(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, _GH_PRS_MERGED)
        )

        prs, available = gh.fetch_branch_prs("dev/2719")

        assert available is True
        assert prs == [
            gh.BranchPr(
                number=2741,
                url="https://github.com/mattwwarren/claude-workspace/pull/2741",
                state="MERGED",
                merged_at="2026-10-18T03:33:58Z",
            )
        ]

    def test_mixed_capture_keeps_order_and_null_merged_at(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, _GH_PRS_MIXED)
        )

        prs, available = gh.fetch_branch_prs("claude/some-branch")

        assert available is True
        assert prs is not None
        assert [(p.number, p.state, p.merged_at) for p in prs] == [
            (1688, "MERGED", "2026-08-07T00:08:41Z"),
            (1666, "CLOSED", None),
            (1662, "MERGED", "2026-08-06T14:16:36Z"),
        ]

    def test_open_pr_has_no_merged_at(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, _GH_PRS_OPEN)
        )

        prs, available = gh.fetch_branch_prs("dev/1")

        assert available is True
        assert prs is not None
        assert prs[0].state == "OPEN"
        assert prs[0].merged_at is None

    def test_absent_merged_at_key_reads_as_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = '[{"number":1666,"state":"OPEN","url":"https://x/pull/1666"}]'
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, payload)
        )

        prs, available = gh.fetch_branch_prs("dev/1")

        assert available is True
        assert prs is not None
        assert prs[0].merged_at is None

    def test_no_prs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "[]")
        )

        assert gh.fetch_branch_prs("dev/2715") == ([], True)

    @pytest.mark.parametrize(
        "stdout",
        [
            "{ truncated",
            '{"number": 1}',
            '[{"number":1,"state":"OPEN"}]',
            '[{"number":"1","state":"OPEN","url":"u","mergedAt":null}]',
            '[{"number":true,"state":"OPEN","url":"u","mergedAt":null}]',
            '[{"number":1,"state":"OPEN","url":"u","mergedAt":7}]',
            '["not-an-object"]',
        ],
        ids=[
            "malformed-json",
            "non-list",
            "missing-url",
            "str-number",
            "bool-number",
            "int-merged-at",
            "non-object-item",
        ],
    )
    def test_unusable_payload_is_transient(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, stdout)
        )

        assert gh.fetch_branch_prs("dev/1") == (None, True)

    def test_nonzero_exit_is_transient(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))

        assert gh.fetch_branch_prs("dev/1") == (None, True)

    @pytest.mark.parametrize(
        "error",
        [subprocess.TimeoutExpired(["gh"], 15), OSError("boom")],
        ids=["timeout", "oserror"],
    )
    def test_transient_errors(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> None:
            raise error

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert gh.fetch_branch_prs("dev/1") == (None, True)

    def test_gh_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        missing = FileNotFoundError("gh")

        def _raise(*_a: object, **_kw: object) -> None:
            raise missing

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert gh.fetch_branch_prs("dev/1") == (None, False)


class TestBranchExistsOnOrigin:
    """Tests for branch_exists_on_origin / _fetch_branch_exists_on_origin."""

    def test_branch_with_hash_is_percent_encoded_in_the_api_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A '#' in the branch must not truncate the gh api path as a fragment.

        ticket_id feeds the branch name, and some trackers emit `repo#N` ids.
        Unencoded, `refs/heads/dev/redact-api#1` would be sent as
        `refs/heads/dev/redact-api` — a query for the WRONG ref.
        """
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            return _make_run_result(0, "{}")

        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        branch_exists_on_origin("dev/redact-api#1")

        path = seen[0][-1]
        assert path.endswith("refs/heads/dev/redact-api%231")
        assert "#" not in path

    def test_branch_slashes_survive_encoding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """'/' is a real path separator in the refs endpoint — do not encode it."""
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            return _make_run_result(0, "{}")

        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        branch_exists_on_origin("dev/808")

        assert seen[0][-1].endswith("refs/heads/dev/808")

    def test_branch_present_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """returncode 0 → (True, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "{}"),
        )
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is True
        assert gh_available is True

    def test_branch_absent_404_returns_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-zero with HTTP 404 in output → (False, True)."""
        result = _make_run_result(1, "")
        result.stderr = "error: HTTP 404: Not Found"
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: result)
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is False
        assert gh_available is True

    def test_branch_absent_not_found_string(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-zero with '"Not Found"' in output → (False, True)."""
        result = _make_run_result(1, '{"message": "Not Found"}')
        result.stderr = ""
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: result)
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is False
        assert gh_available is True

    def test_unknown_nonzero_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-zero with unrecognized output → transient (None, True)."""
        result = _make_run_result(1, "")
        result.stderr = "some other error"
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: result)
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is None
        assert gh_available is True

    def test_file_not_found_returns_none_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FileNotFoundError (gh absent) → (None, False)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("gh")),
        )
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is None
        assert gh_available is False

    def test_os_error_returns_none_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """OSError (transient) → (None, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("pipe error")),
        )
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is None
        assert gh_available is True

    def test_timeout_returns_none_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TimeoutExpired → (None, True)."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired("gh", 10)
            ),
        )
        exists, gh_available = branch_exists_on_origin("dev/808")
        assert exists is None
        assert gh_available is True

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """cwd reaches the `gh api` refs subprocess call (#1279)."""
        want_cwd = Path("/some/client-a/repo")
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, "{}")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        branch_exists_on_origin("dev/808", cwd=want_cwd)
        assert captured == [want_cwd]


_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"


class TestBranchHeadShaOnOrigin:
    """Tests for branch_head_sha_on_origin / _fetch_branch_head_sha_on_origin
    (#2337): the same refs endpoint as branch_exists_on_origin, returning the
    head commit SHA the scope-drift approval is bound to."""

    def test_success_parses_object_sha_from_jq_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            return _make_run_result(0, f"{_HEAD_SHA}\n")

        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        sha, gh_available = branch_head_sha_on_origin("dev/redact-api#1")

        assert sha == _HEAD_SHA
        assert gh_available is True
        cmd = seen[0]
        assert cmd[:2] == ["gh", "api"]
        assert cmd[2].endswith("refs/heads/dev/redact-api%231")
        assert cmd[cmd.index("--jq") + 1] == ".object.sha"

    def test_404_returns_none_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = _make_run_result(1, "")
        result.stderr = "error: HTTP 404: Not Found"
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: result)
        assert branch_head_sha_on_origin("dev/808") == (None, True)

    def test_non_sha_output_returns_none_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A zero exit whose output is not a commit SHA (e.g. jq's ``null``)
        is not a head the approval can be bound to."""
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "null\n")
        )
        assert branch_head_sha_on_origin("dev/808") == (None, True)

    def test_file_not_found_returns_none_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("gh")),
        )
        assert branch_head_sha_on_origin("dev/808") == (None, False)

    def test_timeout_returns_none_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired("gh", 10)
            ),
        )
        assert branch_head_sha_on_origin("dev/808") == (None, True)

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        want_cwd = Path("/some/client-a/repo")
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, _HEAD_SHA)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        branch_head_sha_on_origin("dev/808", cwd=want_cwd)
        assert captured == [want_cwd]


class TestFetchIssueComments:
    """Tests for the public fetch_issue_comments (#1730).

    Formerly the module-private ``_fetch_issue_comments``; renamed in place so
    the codex review backend can import it without reaching for a private name.
    Behavior is unchanged — these tests pin the contract at the new name.
    """

    def test_fetch_issue_comments_returns_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comments = [{"body": "first"}, {"body": "second"}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps({"comments": comments})),
        )
        assert gh.fetch_issue_comments("1730", timeout=5) == comments

    def test_fetch_issue_comments_returns_none_on_gh_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert gh.fetch_issue_comments("1730", timeout=5) is None

    def test_fetch_issue_comments_returns_none_on_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "not json{{")
        )
        assert gh.fetch_issue_comments("1730", timeout=5) is None


class TestFetchIssueBody:
    """Tests for fetch_issue_body (#2311), shaped after fetch_issue_comments.

    Feeds ``cw dev-queue approve``'s advisory ticket-body drift check, which
    fails open on every ``None`` this returns.
    """

    def test_fetch_issue_body_returns_string(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            calls.append(list(args))
            assert kwargs["cwd"] == Path("/repo")
            return _make_run_result(0, json.dumps({"body": "edited body\n"}))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert (
            gh.fetch_issue_body("2311", timeout=5, cwd=Path("/repo")) == "edited body\n"
        )
        assert calls == [["gh", "issue", "view", "2311", "--json", "body"]]

    def test_fetch_issue_body_returns_none_on_gh_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert gh.fetch_issue_body("2311", timeout=5) is None

    def test_fetch_issue_body_returns_none_on_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "not json{{")
        )
        assert gh.fetch_issue_body("2311", timeout=5) is None

    @pytest.mark.parametrize("payload", [{"body": None}, {}, [], {"body": 7}])
    def test_fetch_issue_body_returns_none_when_body_key_not_a_string(
        self, monkeypatch: pytest.MonkeyPatch, payload: object
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps(payload)),
        )
        assert gh.fetch_issue_body("2311", timeout=5) is None

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("gh"),
            OSError("boom"),
            subprocess.TimeoutExpired(cmd="gh", timeout=5),
        ],
    )
    def test_fetch_issue_body_returns_none_when_gh_cannot_run(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise exc

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert gh.fetch_issue_body("2311", timeout=5) is None


class TestFetchApprovedPlanComment:
    """Tests for fetch_approved_plan_comment."""

    def _make_comments_result(self, comments: Sequence[Mapping[str, object]]) -> Any:
        return _make_run_result(0, json.dumps({"comments": comments}))

    def _make_dispatched_run(
        self,
        comments: Sequence[Mapping[str, object]],
        identity: str | int | BaseException,
        calls: list[list[str]] | None = None,
        kwargs_by_call: list[dict[str, object]] | None = None,
    ) -> Any:
        """Fake ``_sp.run`` that routes by which gh subcommand was invoked.

        The comments-fetch call (``"comments" in args``) returns *comments*.
        The identity-fetch call (``args[:3] == ["gh", "api", "user"]``)
        returns/raises *identity*:
        - str: successful login (used as stdout)
        - int: non-zero returncode (gh api user failed)
        - BaseException instance: raised (FileNotFoundError, TimeoutExpired)

        When *kwargs_by_call* is given, each call's keyword arguments are
        appended to it in order, parallel to *calls*.
        """

        def _fake_run(args: list[str], **_kw: object) -> Any:
            argv = list(args)
            if calls is not None:
                calls.append(argv)
            if kwargs_by_call is not None:
                kwargs_by_call.append(dict(_kw))
            if "comments" in argv:
                return self._make_comments_result(comments)
            if argv[:3] == ["gh", "api", "user"]:
                if isinstance(identity, BaseException):
                    raise identity
                if isinstance(identity, int):
                    return _make_run_result(identity, "")
                return _make_run_result(0, identity)
            msg = f"unexpected _sp.run args: {argv}"
            raise AssertionError(msg)

        return _fake_run

    def test_returns_latest_comment_with_marker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Latest comment carrying <!-- plan-spec-reviewed is returned."""
        plan_body = (
            "## Implementation Plan\n\nDo the thing."
            "\n<!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        )
        comments: list[dict[str, object]] = [
            {"body": "First comment, no marker"},
            {"body": plan_body, "author": {"login": "mattwwarren"}},
        ]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result == plan_body

    def test_fetch_approved_plan_comment_still_works_after_rename(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#1730: the internal call site was updated to the renamed public
        helper — fetch_approved_plan_comment's own behavior is unchanged."""
        plan_body = "Plan.\n<!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        assert fetch_approved_plan_comment("896") == plan_body

    def test_returns_latest_when_multiple_plan_comments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multiple plan comments — latest (last in list) wins."""
        old_plan = "old plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        new_plan = "new plan <!-- plan-spec-reviewed: 2026-01-02 v2 -->"
        comments = [
            {"body": old_plan, "author": {"login": "mattwwarren"}},
            {"body": new_plan, "author": {"login": "mattwwarren"}},
        ]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result == new_plan

    def test_queued_but_undelivered_newer_round_leaves_the_reader_on_the_previous_round(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RFC 0019 R7: round 2 is queued in the outbox, so the thread still
        holds only round 1 and the reader returns it until the drain delivers."""
        round_one = "plan round 1\n<!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [
            {"body": "unrelated chatter", "author": {"login": "someone-else"}},
            {"body": round_one, "author": {"login": "mattwwarren"}},
        ]
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren", calls),
        )

        result = fetch_approved_plan_comment("896")

        assert result == round_one
        assert "round 2" not in (result or "")
        assert any("comments" in argv for argv in calls)

    def test_no_marker_comment_yet_returns_none_so_callers_use_the_plan_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round 1 itself still queued: nothing on the thread, reader says None."""
        comments = [{"body": "chatter", "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )

        assert fetch_approved_plan_comment("896") is None

    def test_no_matching_comments_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Comments with no plan marker → None."""
        comments = [{"body": "just a regular comment"}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: self._make_comments_result(comments),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_comment_missing_body_key_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A comment dict with no 'body' key at all is skipped, not a crash."""
        comments: list[dict[str, Any]] = [{"id": "no-body-field"}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: self._make_comments_result(comments),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_empty_comments_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue with no comments → None."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: self._make_comments_result([]),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_gh_nonzero_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """gh exits non-zero → None."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(1, ""),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_gh_not_found_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FileNotFoundError (gh absent) → None."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("gh")),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TimeoutExpired → None."""

        def _raise(*_a: object, **_kw: object) -> None:
            raise subprocess.TimeoutExpired(["gh"], 30)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_malformed_json_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unparseable JSON response → None."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "not json"),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_passes_ticket_id_to_gh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ticket_id is forwarded as the issue number arg to gh."""
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            captured.append(list(args))
            return self._make_comments_result([])

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        fetch_approved_plan_comment("42")
        assert len(captured) == 1
        assert "42" in captured[0]

    def test_author_match_returns_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Marker comment authored by the trusted identity is returned."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result == plan_body

    def test_author_mismatch_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Marker comment authored by someone else is never trusted."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "attacker"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_author_mismatch_falls_through_to_older_trusted_comment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An untrusted marker comment is skipped, not scan-terminating."""
        old_trusted = "old plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        new_untrusted = "new plan <!-- plan-spec-reviewed: 2026-01-02 v2 -->"
        comments = [
            {"body": old_trusted, "author": {"login": "mattwwarren"}},
            {"body": new_untrusted, "author": {"login": "attacker"}},
        ]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result == old_trusted

    def test_identity_fetch_failure_returns_none_when_marker_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Identity resolution failing (non-zero exit) fails closed."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, 1),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_identity_fetch_not_called_when_no_marker_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No marker-bearing comment → identity lookup is never issued."""
        comments = [{"body": "just a regular comment"}]
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren", calls),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None
        assert len(calls) == 1

    def test_author_field_missing_treated_as_untrusted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Marker comment with no author key at all is skipped, not trusted."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_author_field_non_dict_treated_as_untrusted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed (non-dict) author field is skipped, not a crash."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": "mattwwarren"}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren"),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_identity_gh_not_found_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gh binary vanishing during the identity call fails closed."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, FileNotFoundError("gh")),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_identity_timeout_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Identity call timing out fails closed."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, subprocess.TimeoutExpired(["gh"], 30)),
        )
        result = fetch_approved_plan_comment("896")
        assert result is None

    def test_cwd_scopes_comments_fetch_only(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """cwd reaches the comments fetch; the per-user identity call stays unscoped."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        calls: list[list[str]] = []
        kwargs_by_call: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren", calls, kwargs_by_call),
        )
        result = fetch_approved_plan_comment("896", cwd=tmp_path)
        assert result == plan_body
        assert [c[:3] for c in calls] == [
            ["gh", "issue", "view"],
            ["gh", "api", "user"],
        ]
        assert kwargs_by_call[0]["cwd"] == tmp_path
        # gh api user is per-user, not per-repo (GitHub #1269 R3).
        assert kwargs_by_call[1].get("cwd") is None

    def test_default_cwd_is_ambient_and_argv_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No cwd → ambient CWD (single-client behavior) and unchanged argv."""
        plan_body = "plan <!-- plan-spec-reviewed: 2026-01-01 v1 -->"
        comments = [{"body": plan_body, "author": {"login": "mattwwarren"}}]
        calls: list[list[str]] = []
        kwargs_by_call: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.gh._sp.run",
            self._make_dispatched_run(comments, "mattwwarren", calls, kwargs_by_call),
        )
        result = fetch_approved_plan_comment("896")
        assert result == plan_body
        assert calls[0] == ["gh", "issue", "view", "896", "--json", "comments"]
        assert calls[1][:3] == ["gh", "api", "user"]
        assert kwargs_by_call[0].get("cwd") is None
        assert kwargs_by_call[1].get("cwd") is None

    def test_missing_cwd_dir_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A client repo path that no longer exists fails closed to None."""

        def _raise(args: list[str], **_kw: object) -> Any:
            raise FileNotFoundError(2, "No such file or directory", str(_kw.get("cwd")))

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert fetch_approved_plan_comment("896", cwd=tmp_path / "gone") is None


class TestCurrentGhLogin:
    """Direct tests for current_gh_login (public since #1153)."""

    def test_success_returns_login(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "mattwwarren\n")
        )
        assert current_gh_login(timeout=10) == "mattwwarren"

    def test_gh_not_found_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert current_gh_login(timeout=10) is None


class TestCheckGhAvailability:
    """Direct tests for check_gh_availability (RFC 0011 A5).

    Sibling of TestCurrentGhLogin: mocks the same subprocess seam
    (``cw.gh._sp.run``) and asserts the fail-closed posture — any failure to
    resolve ``gh auth status`` (non-zero exit, missing binary, timeout, or
    OSError) reports the fleet as unavailable.
    """

    def test_success_returncode_zero_returns_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, ""))
        assert check_gh_availability(timeout=10) is True

    def test_failure_returncode_nonzero_returns_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert check_gh_availability(timeout=10) is False

    def test_gh_not_found_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert check_gh_availability(timeout=10) is False

    def test_timeout_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(cmd="gh", timeout=10)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert check_gh_availability(timeout=10) is False

    def test_oserror_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "boom"
            raise OSError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert check_gh_availability(timeout=10) is False


_PR_VIEW_FIELDS = (
    "state,mergeable,mergeStateStatus,statusCheckRollup,"
    "reviewDecision,isDraft,reviewRequests,comments"
)


_PR_ADOPT_FIELDS = (
    "state,isCrossRepository,isDraft,mergeable,mergeStateStatus,"
    "statusCheckRollup,headRefName,headRefOid,baseRefName,url"
)


def _make_pr_view_result(**fields: Any) -> Any:
    """Build a gh pr view --json result with permissive defaults (superset of
    _make_pr_result — do NOT overload the narrow single-field helper)."""
    payload: dict[str, Any] = {
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
        "reviewDecision": "",
        "isDraft": False,
        "reviewRequests": [],
        "comments": [],
    }
    payload.update(fields)
    return _make_run_result(0, json.dumps(payload))


class TestFetchPrView:
    def test_success_returns_parsed_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_pr_view_result(state="OPEN"),
        )
        result = fetch_pr_view("https://github.com/acme/widgets/pull/42")
        assert result is not None
        assert result["state"] == "OPEN"
        assert result["mergeStateStatus"] == "CLEAN"

    def test_argv_carries_exact_field_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            captured.append(list(args))
            return _make_pr_view_result()

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        fetch_pr_view("https://github.com/acme/widgets/pull/42")
        assert len(captured) == 1
        argv = captured[0]
        assert argv[:3] == ["gh", "pr", "view"]
        assert argv[3] == "https://github.com/acme/widgets/pull/42"
        assert "--json" in argv
        assert argv[argv.index("--json") + 1] == _PR_VIEW_FIELDS

    def test_adopt_field_list_is_pinned_and_hydration_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # RFC 0016 R7's exact string, order included; hydration's list is not
        # touched by the adoption constant (R2b).
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            captured.append(list(args))
            return _make_pr_view_result()

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        fetch_pr_view("https://github.com/acme/widgets/pull/42", fields=PR_ADOPT_FIELDS)
        argv = captured[0]
        assert argv[argv.index("--json") + 1] == _PR_ADOPT_FIELDS
        assert PR_ADOPT_FIELDS == _PR_ADOPT_FIELDS
        assert gh._PR_VIEW_FIELDS == _PR_VIEW_FIELDS

    def test_fields_and_cwd_default_to_the_hydration_set_and_no_cwd(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, object]] = []

        def _fake_run(_args: list[str], **kw: object) -> Any:
            seen.append(kw)
            return _make_pr_view_result()

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        fetch_pr_view("https://github.com/acme/widgets/pull/42")
        assert seen[0]["cwd"] is None

    def test_custom_fields_and_cwd_pass_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[list[str], dict[str, object]]] = []

        def _fake_run(args: list[str], **kw: object) -> Any:
            seen.append((list(args), kw))
            return _make_pr_view_result()

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        want = Path("/some/client/repo")
        fetch_pr_view("42", fields="state,headRefName", cwd=want)
        argv, kw = seen[0]
        assert argv[argv.index("--json") + 1] == "state,headRefName"
        assert kw["cwd"] == want

    def test_nonzero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(1, ""),
        )
        assert fetch_pr_view("https://github.com/acme/widgets/pull/42") is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(cmd="gh", timeout=15)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert fetch_pr_view("https://github.com/acme/widgets/pull/42") is None

    def test_malformed_json_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "not json"),
        )
        assert fetch_pr_view("https://github.com/acme/widgets/pull/42") is None

    def test_missing_gh_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert fetch_pr_view("https://github.com/acme/widgets/pull/42") is None

    def test_non_dict_json_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Valid JSON that isn't an object (e.g. a bare array) must not be
        returned as-is — callers assume a dict and would raise AttributeError
        on .get() otherwise, breaking the "None on ANY failure" contract."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, "[1, 2, 3]"),
        )
        assert fetch_pr_view("https://github.com/acme/widgets/pull/42") is None


class TestAddPrReviewer:
    """add_pr_reviewer mirrors post_issue_comment: policy-free, None on failure."""

    _PR_URL = "https://github.com/acme/widgets/pull/42"

    def test_success_returns_completed_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = _make_run_result(0, "")
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: sentinel)
        result = add_pr_reviewer(self._PR_URL, "alice")
        assert result is sentinel

    def test_argv_carries_pr_url_and_reviewer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            captured.append(list(args))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        add_pr_reviewer(self._PR_URL, "org/core")
        assert len(captured) == 1
        argv = captured[0]
        assert argv[:3] == ["gh", "pr", "edit"]
        assert self._PR_URL in argv
        assert argv[argv.index("--add-reviewer") + 1] == "org/core"

    def test_gh_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert add_pr_reviewer(self._PR_URL, "alice") is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(["gh"], 30)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert add_pr_reviewer(self._PR_URL, "alice") is None

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """cwd reaches the `gh pr edit` subprocess call (#1279).

        Cross-repo regression: the kwarg must arrive as the client's repo dir
        regardless of the process CWD — proven by the kwarg reaching _sp.run.
        """
        want_cwd = Path("/some/client-a/repo")
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        add_pr_reviewer(self._PR_URL, "alice", cwd=want_cwd)
        assert captured == [want_cwd]


class TestFetchPrHead:
    """fetch_pr_head: one gh call for head name, oid and armed state (#2771)."""

    _PR_URL = "https://github.com/acme/widgets/pull/42"
    _OID = "a" * 40

    def _view(self, base: str, **extra: object) -> str:
        """An observed ``arm`` read-back shape plus the two head fields."""
        data: dict[str, object] = json.loads(base)
        data.update(
            {
                "headRefName": "dev/42",
                "headRefOid": self._OID,
                "baseRefName": "main",
                "state": "OPEN",
            }
        )
        data.update(extra)
        return json.dumps(data)

    def _stub(self, monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
        calls: list[Any] = []

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            calls.append((list(args), kwargs))
            return result

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        return calls

    def test_unarmed_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._stub(monkeypatch, _make_run_result(0, self._view(ARM_VIEW_OPEN)))

        head = fetch_pr_head(self._PR_URL)

        assert head == gh.PrHead(
            ref_name="dev/42",
            oid=self._OID,
            base_ref_name="main",
            state="OPEN",
            auto_merge_armed=False,
        )
        assert calls[0][0] == [
            "gh",
            "pr",
            "view",
            self._PR_URL,
            "--json",
            "headRefName,headRefOid,baseRefName,state,autoMergeRequest",
        ]

    def test_armed_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stub(monkeypatch, _make_run_result(0, self._view(ARM_VIEW_ARMED)))

        head = fetch_pr_head(self._PR_URL)

        assert head is not None
        assert head.auto_merge_armed is True

    def test_cwd_and_timeout_passed_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._stub(monkeypatch, _make_run_result(0, self._view(ARM_VIEW_OPEN)))
        want_cwd = Path("/some/client/repo")

        fetch_pr_head(self._PR_URL, cwd=want_cwd, timeout=7)

        assert calls[0][1]["cwd"] == want_cwd
        assert calls[0][1]["timeout"] == 7

    @pytest.mark.parametrize(
        "stdout",
        [
            pytest.param(
                json.dumps({"headRefName": "dev/42", "headRefOid": "a" * 40}),
                id="missing-autoMergeRequest",
            ),
            pytest.param(
                json.dumps(
                    {
                        "headRefName": "dev/42",
                        "headRefOid": "a" * 40,
                        "baseRefName": "main",
                        "state": "OPEN",
                        "autoMergeRequest": "SQUASH",
                    }
                ),
                id="autoMergeRequest-not-object",
            ),
            pytest.param(
                json.dumps(
                    {
                        "headRefOid": "a" * 40,
                        "baseRefName": "main",
                        "state": "OPEN",
                        "autoMergeRequest": None,
                    }
                ),
                id="missing-name",
            ),
            pytest.param(
                json.dumps(
                    {
                        "headRefName": "dev/42",
                        "headRefOid": 7,
                        "baseRefName": "main",
                        "state": "OPEN",
                        "autoMergeRequest": None,
                    }
                ),
                id="non-string-oid",
            ),
            pytest.param(
                json.dumps(
                    {
                        "headRefName": "dev/42",
                        "headRefOid": "a" * 40,
                        "state": "OPEN",
                        "autoMergeRequest": None,
                    }
                ),
                id="missing-base",
            ),
            pytest.param(
                json.dumps(
                    {
                        "headRefName": "dev/42",
                        "headRefOid": "a" * 40,
                        "baseRefName": "main",
                        "state": None,
                        "autoMergeRequest": None,
                    }
                ),
                id="null-state",
            ),
            pytest.param("not json", id="bad-json"),
            pytest.param("[]", id="not-an-object"),
        ],
    )
    def test_malformed_response_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        self._stub(monkeypatch, _make_run_result(0, stdout))

        assert fetch_pr_head(self._PR_URL) is None

    def test_nonzero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stub(monkeypatch, _make_run_result(1, self._view(ARM_VIEW_OPEN)))

        assert fetch_pr_head(self._PR_URL) is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(["gh"], 15)

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert fetch_pr_head(self._PR_URL) is None

    def test_os_error_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert fetch_pr_head(self._PR_URL) is None


class TestDisarmPrAutoMerge:
    """disarm_pr_auto_merge: policy-free gh pr merge --disable-auto (#2771)."""

    _PR_URL = "https://github.com/acme/widgets/pull/42"

    def test_argv_cwd_and_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[tuple[list[str], dict[str, object]]] = []
        sentinel = _make_run_result(0, "")

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            captured.append((list(args), kwargs))
            return sentinel

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        want_cwd = Path("/some/client/repo")

        result = disarm_pr_auto_merge(self._PR_URL, cwd=want_cwd, timeout=9)

        assert result is sentinel
        assert captured[0][0] == ["gh", "pr", "merge", self._PR_URL, "--disable-auto"]
        assert captured[0][1]["cwd"] == want_cwd
        assert captured[0][1]["timeout"] == 9

    def test_nonzero_exit_returns_completed_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = _make_run_result(1, "")
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: sentinel)

        assert disarm_pr_auto_merge(self._PR_URL) is sentinel

    def test_os_error_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert disarm_pr_auto_merge(self._PR_URL) is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(["gh"], 30)

        monkeypatch.setattr("cw.gh._sp.run", _raise)

        assert disarm_pr_auto_merge(self._PR_URL) is None


def _raise_timeout(*_a: object, **_kw: object) -> Any:
    raise subprocess.TimeoutExpired(["gh"], 30)


class TestCreatePr:
    """create_pr: policy-free gh pr create with --body-file, never draft (#3062)."""

    def test_argv_cwd_and_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[tuple[list[str], dict[str, object]]] = []
        sentinel = _make_run_result(0, "https://github.com/o/r/pull/9\n")

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            captured.append((list(args), kwargs))
            return sentinel

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        body = Path("/tmp/body.md")
        result = create_pr(
            base="main",
            head="dev/9",
            title="feat: x (#9)",
            body_file=body,
            cwd=Path("/repo"),
            timeout=7,
        )
        assert result is sentinel
        argv, kwargs = captured[0]
        assert argv == [
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            "dev/9",
            "--title",
            "feat: x (#9)",
            "--body-file",
            str(body),
        ]
        assert "--draft" not in argv
        assert kwargs["cwd"] == Path("/repo")
        assert kwargs["timeout"] == 7

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", _raise_timeout)
        assert create_pr(base="m", head="h", title="t", body_file=Path("/b")) is None


class TestEditPrBody:
    """edit_pr_body: policy-free gh pr edit --body-file (#3062)."""

    def test_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []
        sentinel = _make_run_result(0, "")

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            captured.append(list(args))
            return sentinel

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert edit_pr_body("9", body_file=Path("/b")) is sentinel
        assert captured == [["gh", "pr", "edit", "9", "--body-file", "/b"]]

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", _raise_timeout)
        assert edit_pr_body("9", body_file=Path("/b")) is None


class TestFetchOpenPrHeads:
    """fetch_open_pr_heads: fail-closed open-PR inventory (#3062)."""

    def test_author_and_parse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []
        payload = json.dumps(
            [
                {"number": 4, "headRefName": "dev/4", "baseRefName": "main"},
                {"number": 5, "headRefName": "x", "baseRefName": "epic/x"},
            ]
        )

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            captured.append(list(args))
            return _make_run_result(0, payload)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        heads = fetch_open_pr_heads("@me")
        assert heads == [(4, "dev/4", "main"), (5, "x", "epic/x")]
        json_arg = captured[0][captured[0].index("--json") + 1]
        assert json_arg == "number,headRefName,baseRefName"
        assert captured[0][:7] == [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--author",
            "@me",
        ]
        assert "--limit" in captured[0]

    @pytest.mark.parametrize(
        "item",
        [
            {"number": 4, "headRefName": "dev/4"},
            {"number": 4, "headRefName": "dev/4", "baseRefName": None},
            {"number": 4, "headRefName": "dev/4", "baseRefName": 7},
        ],
        ids=["missing", "null", "non-string"],
    )
    def test_a_missing_base_ref_name_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, item: dict[str, object]
    ) -> None:
        """No baseRefName means the base filter cannot run: None, never a guess."""
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda _args, **_kw: _make_run_result(0, json.dumps([item])),
        )
        assert fetch_open_pr_heads("@me") is None

    def test_no_author_lists_every_pr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            captured.append(list(args))
            return _make_run_result(0, "[]")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert fetch_open_pr_heads(None) == []
        assert "--author" not in captured[0]

    @pytest.mark.parametrize(
        "stdout",
        [
            "not json",
            "{}",
            '[{"number": "4", "headRefName": "x"}]',
            '[{"number": 4}]',
            "[1]",
        ],
    )
    def test_malformed_is_none(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, stdout)
        )
        assert fetch_open_pr_heads("@me") is None

    def test_truncated_listing_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.gh.pr_reads import _OPEN_PR_HEADS_LIMIT

        payload = json.dumps(
            [{"number": i, "headRefName": f"b{i}"} for i in range(_OPEN_PR_HEADS_LIMIT)]
        )
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, payload)
        )
        assert fetch_open_pr_heads(None) is None

    def test_nonzero_and_timeout_are_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert fetch_open_pr_heads("@me") is None
        monkeypatch.setattr("cw.gh._sp.run", _raise_timeout)
        assert fetch_open_pr_heads("@me") is None


class TestFetchPrChangedFiles:
    """fetch_pr_changed_files: gh pr diff --name-only, fail closed (#3062)."""

    def test_parses_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kwargs: object) -> Any:
            captured.append(list(args))
            return _make_run_result(0, "a.py\n\nb/c.py\n")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert fetch_pr_changed_files(7) == ["a.py", "b/c.py"]
        assert captured == [["gh", "pr", "diff", "7", "--name-only"]]

    def test_failure_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert fetch_pr_changed_files(7) is None
        monkeypatch.setattr("cw.gh._sp.run", _raise_timeout)
        assert fetch_pr_changed_files(7) is None


class TestPostIssueComment:
    """post_issue_comment: policy-free, None on failure, cwd-scoped (#1279)."""

    def test_success_returns_completed_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = _make_run_result(0, "")
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: sentinel)
        assert post_issue_comment("487", "hi") is sentinel

    def test_argv_carries_ticket_and_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[tuple[list[str], object]] = []

        def _fake_run(args: list[str], **kw: object) -> Any:
            captured.append((list(args), kw.get("input")))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        post_issue_comment("487", "body-text")
        argv, stdin = captured[0]
        assert argv == ["gh", "issue", "comment", "487", "--body-file", "-"]
        # The body travels on stdin (#2810): one argv string is capped at
        # 131,072 bytes, which a 60,000-character multibyte part can exceed.
        assert isinstance(stdin, bytes)
        # The caller's body is posted verbatim as the leading content; #2097
        # appends the provenance marker after it (asserted below).
        assert stdin.decode("utf-8").startswith("body-text")

    def test_no_body_text_appears_on_argv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            captured.append(list(args))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        post_issue_comment("487", "unique-body-text \u2500" * 4)
        assert "--body" not in captured[0]
        assert not any("unique-body-text" in arg for arg in captured[0])

    def _captured_body(
        self, monkeypatch: pytest.MonkeyPatch, *, operator_authored: bool = False
    ) -> str:
        """Post a fixed body and return what reached ``gh`` on stdin (#2097)."""
        captured: list[object] = []

        def _fake_run(args: list[str], **kw: object) -> Any:
            assert args[-2:] == ["--body-file", "-"]
            captured.append(kw.get("input"))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        post_issue_comment("487", "body-text", operator_authored=operator_authored)
        stdin = captured[0]
        assert isinstance(stdin, bytes)
        return stdin.decode("utf-8")

    def test_agent_marker_appended_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every comment through this choke point is marked agent-authored."""
        body = self._captured_body(monkeypatch)
        assert body == f"body-text\n\n{gh.AGENT_COMMENT_MARKER}"
        assert gh.is_agent_authored(body)

    def test_agent_marker_suppressed_for_operator_authored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """operator_authored=True posts the body untouched (#2097)."""
        body = self._captured_body(monkeypatch, operator_authored=True)
        assert body == "body-text"
        assert not gh.is_agent_authored(body)


class TestAgentMarkedBody:
    """agent_marked_body: the exact body post_issue_comment sends (#2810)."""

    def test_appends_the_marker_after_a_blank_line(self) -> None:
        assert gh.agent_marked_body("x") == f"x\n\n{gh.AGENT_COMMENT_MARKER}"

    def test_matches_what_post_issue_comment_sends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[object] = []

        def _fake_run(_args: list[str], **kw: object) -> Any:
            captured.append(kw.get("input"))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        post_issue_comment("487", "findings")
        assert captured == [gh.agent_marked_body("findings").encode("utf-8")]


class TestFetchRepoVisibility:
    """fetch_repo_visibility (#2810), shaped after fetch_issue_body."""

    def test_returns_the_upper_cased_visibility(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def _fake_run(args: list[str], **_kw: object) -> Any:
            calls.append(list(args))
            return _make_run_result(0, '{"visibility":"public"}')

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert gh.fetch_repo_visibility(timeout=5, cwd=None) == "PUBLIC"
        assert calls == [["gh", "repo", "view", "--json", "visibility"]]

    @pytest.mark.parametrize("value", ["PUBLIC", "PRIVATE", "INTERNAL"])
    def test_returns_each_observed_value(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        # Observed shape: `gh repo view --json visibility` -> {"visibility":"PUBLIC"}.
        payload = json.dumps({"visibility": value}, separators=(",", ":"))
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, payload)
        )
        assert gh.fetch_repo_visibility(timeout=5, cwd=None) == value

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, '{"visibility":"PRIVATE"}')

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        assert gh.fetch_repo_visibility(timeout=5, cwd=Path("/repo")) == "PRIVATE"
        assert captured == [Path("/repo")]

    def test_none_on_non_zero_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert gh.fetch_repo_visibility(timeout=5, cwd=None) is None

    @pytest.mark.parametrize(
        "stdout",
        ["not json{{", "[]", '{"visibility": null}', "{}", '{"visibility": ""}'],
    )
    def test_none_on_bad_json(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, stdout)
        )
        assert gh.fetch_repo_visibility(timeout=5, cwd=None) is None

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("gh"),
            OSError("boom"),
            subprocess.TimeoutExpired(cmd="gh", timeout=5),
        ],
    )
    def test_none_when_gh_cannot_run(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise exc

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert gh.fetch_repo_visibility(timeout=5, cwd=None) is None


class TestFetchRepoNameWithOwner:
    """fetch_repo_name_with_owner (#3061), shaped after fetch_repo_visibility."""

    def test_returns_the_slug(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[object] = []

        def _fake_run(argv: list[str], **kwargs: Any) -> Any:
            calls.append((argv, kwargs["cwd"], kwargs["timeout"]))
            return _make_run_result(0, '{"nameWithOwner":"acme/widgets"}')

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        slug = gh.fetch_repo_name_with_owner(timeout=5, cwd=Path("/repo"))
        assert slug == "acme/widgets"
        assert calls == [
            (["gh", "repo", "view", "--json", "nameWithOwner"], Path("/repo"), 5)
        ]

    def test_none_on_non_zero_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert gh.fetch_repo_name_with_owner(timeout=5, cwd=None) is None

    @pytest.mark.parametrize(
        "stdout",
        [
            "not json{{",
            "[]",
            "{}",
            '{"nameWithOwner": null}',
            '{"nameWithOwner": 7}',
            '{"nameWithOwner": ""}',
            '{"nameWithOwner": "no-slash"}',
            '{"nameWithOwner": "a/b/c"}',
            '{"nameWithOwner": "a b/c"}',
        ],
    )
    def test_none_on_bad_output(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, stdout)
        )
        assert gh.fetch_repo_name_with_owner(timeout=5, cwd=None) is None

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("gh"),
            OSError("boom"),
            subprocess.TimeoutExpired(cmd="gh", timeout=5),
        ],
    )
    def test_none_when_gh_cannot_run(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise exc

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert gh.fetch_repo_name_with_owner(timeout=5, cwd=None) is None


class TestIsAgentAuthored:
    """is_agent_authored: the read side of the #2097 provenance marker."""

    def test_true_for_a_marked_body(self) -> None:
        assert gh.is_agent_authored(f"findings\n\n{gh.AGENT_COMMENT_MARKER}")

    def test_false_for_an_operator_comment(self) -> None:
        assert not gh.is_agent_authored("please delete the stale branch")

    def test_marker_is_the_documented_literal(self) -> None:
        """Pinned: the producer skills hard-code this string in their prose."""
        assert gh.AGENT_COMMENT_MARKER == "<!-- cw-agent-authored -->"

    @pytest.mark.parametrize(
        "body",
        [
            "authored by an orchestrator session",
            "Written by an agent",
            "drafted by Claude",
            "relayed on behalf of the operator",
            "relayed by the orchestrator",
            "on behalf of the operator",
            "posted under the operator's account",
            "posted under the operator\u2019s account",
            "relaying the operator's words",
            "Posted under the operator's account but authored by an orchestrator "
            "session relaying the operator's words.",
        ],
    )
    def test_true_for_self_disclosed_non_operator_authorship(self, body: str) -> None:
        """#2617: an unmarked comment that says in its own text it was relayed or
        authored by an agent is agent analysis (fail closed)."""
        assert gh.is_agent_authored(body)

    def test_self_disclosure_is_case_and_wrap_insensitive(self) -> None:
        assert gh.is_agent_authored("AUTHORED   BY\nAN ORCHESTRATOR")
        assert gh.is_agent_authored("relayed on\nbehalf   of the OPERATOR")

    @pytest.mark.parametrize(
        "body",
        [
            "on behalf of the user",
            "the agent said hello",
            "authored by Jane",
            "please delete the stale branch",
            "relayed the message",
            "",
        ],
    )
    def test_false_for_near_misses(self, body: str) -> None:
        """#2617: bare phrases a human or a product ticket plausibly uses stay
        operator-authored."""
        assert not gh.is_agent_authored(body)

    def test_gh_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            msg = "gh"
            raise FileNotFoundError(msg)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert post_issue_comment("487", "hi") is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> Any:
            raise subprocess.TimeoutExpired(["gh"], 30)

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert post_issue_comment("487", "hi") is None

    def test_cwd_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """cwd reaches the `gh issue comment` subprocess call (#1279).

        Cross-repo regression: the kwarg must arrive as the client's repo dir
        regardless of the process CWD — proven by the kwarg reaching _sp.run.
        """
        want_cwd = Path("/some/client-a/repo")
        captured: list[object] = []

        def _fake_run(*_a: object, **kwargs: object) -> Any:
            captured.append(kwargs.get("cwd"))
            return _make_run_result(0, "")

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        post_issue_comment("487", "hi", cwd=want_cwd)
        assert captured == [want_cwd]


class TestCreateIssue:
    """Tests for create_issue (and _attach_milestone, exercised through it)."""

    def test_writes_the_body_to_a_temp_file_not_the_argv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bodies never ride argv: RFC titles carry em-dashes and ampersands."""
        calls: list[list[str]] = []
        seen: dict[str, object] = {}

        # The PATCH echoes the updated issue back; _attach_milestone reads the
        # milestone off it to confirm the change actually stuck (see below).
        attached = b'{"number": 42, "milestone": {"number": 11}}'

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            calls.append(cmd)
            if "--body-file" in cmd:
                body_file = Path(cmd[cmd.index("--body-file") + 1])
                seen["body"] = body_file.read_text(encoding="utf-8")
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            return subprocess.CompletedProcess(cmd, 0, attached, b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue(
            "RFC 0011 A1 — park class",
            "## Context\n\nBody & more.",
            labels=["feature"],
            milestone=11,
        )

        assert result.number == 42
        assert result.failure is None
        assert "--body" not in calls[0]  # only --body-file
        assert seen["body"] == "## Context\n\nBody & more."

    def test_attaches_the_milestone_by_id_not_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`gh issue create -m` resolves a milestone BY NAME, so the id cannot ride it.

        Passing str(11) there would hunt for a milestone *titled* "11". The id goes
        through the REST endpoint instead, as a typed (-F) field so it lands as a
        JSON number rather than the string "11".
        """
        calls: list[list[str]] = []

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            calls.append(cmd)
            if "--body-file" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            return subprocess.CompletedProcess(
                cmd, 0, b'{"number": 42, "milestone": {"number": 11}}', b""
            )

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.create_issue("t", "b", labels=[], milestone=11).number == 42

        create, attach = calls
        assert "--milestone" not in create  # the id must NOT ride `gh issue create`
        assert attach[:2] == ["gh", "api"]
        assert "repos/{owner}/{repo}/issues/42" in attach
        assert "-X" in attach
        assert attach[attach.index("-X") + 1] == "PATCH"
        assert "-F" in attach
        assert attach[attach.index("-F") + 1] == "milestone=11"

    def test_returns_none_when_the_milestone_attach_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A created issue with no milestone is a half-applied buildout — report it."""

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "--body-file" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: HTTP 422")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=11)
        assert result.number is None
        assert result.failure is GhFailure.MILESTONE

    def test_catches_a_silently_dropped_milestone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 200 whose echoed issue has NO milestone is a silent drop, not a success.

        GitHub: "without push access to the repository, milestone changes are
        silently dropped." Exit-code-only would report success and leave the issue
        off the milestone — a half-applied buildout that apply_plan could not see.
        """

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "--body-file" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            # 200 OK, but the milestone never applied.
            return subprocess.CompletedProcess(
                cmd, 0, b'{"number": 42, "milestone": null}', b""
            )

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=11)
        assert result.number is None
        assert result.failure is GhFailure.MILESTONE

    def test_returns_none_when_gh_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", _AUTH_STDERR)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=1)
        assert result.number is None
        assert result.failure is GhFailure.AUTH

    # Why: no text=True — gh emits UTF-8; decoding via the platform locale would
    # mangle em-dashes in RFC titles, so these fakes hand back raw bytes instead.
    def test_returns_none_when_the_create_call_times_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=1)
        assert result.number is None
        assert result.failure is GhFailure.NETWORK

    def test_returns_none_when_the_create_call_stdout_has_no_issue_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"no url here\n", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=1)
        assert result.number is None
        assert result.failure is GhFailure.OTHER

    def test_returns_none_when_the_attach_call_times_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "--body-file" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=11)
        assert result.number is None
        assert result.failure is GhFailure.MILESTONE

    def test_returns_none_when_the_attach_response_is_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "--body-file" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, b"https://github.com/o/r/issues/42\n", b""
                )
            return subprocess.CompletedProcess(cmd, 0, b"not json", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        result = gh.create_issue("t", "b", labels=[], milestone=11)
        assert result.number is None
        assert result.failure is GhFailure.MILESTONE


class TestUpdateIssueBody:
    """Tests for update_issue_body."""

    def test_writes_the_body_to_a_temp_file_and_returns_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, object] = {}

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            body_file = Path(cmd[cmd.index("--body-file") + 1])
            seen["body"] = body_file.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.update_issue_body(42, "new body & stuff") is True
        assert seen["body"] == "new body & stuff"

    def test_returns_false_when_gh_exits_nonzero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: HTTP 404")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.update_issue_body(42, "body") is False

    def test_returns_false_on_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.update_issue_body(42, "body") is False


class TestCreateMilestone:
    """Tests for create_milestone."""

    def test_returns_the_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b'{"number": 11}', b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.create_milestone("v1.20.0 — Availability & Counterparty") == 11

    def test_returns_none_on_nonzero_exit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: HTTP 422")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.create_milestone("t") is None

    def test_returns_none_on_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.create_milestone("t") is None

    def test_returns_none_on_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"not json", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.create_milestone("t") is None


class TestFindMilestone:
    """Tests for find_milestone."""

    def test_returns_the_number_and_ok_true_when_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = b'{"number": 11, "title": "v1.20.0 milestone"}\n'

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.find_milestone("v1.20.0 milestone") == (11, True)

    def test_asks_for_closed_milestones_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ?state=all, GitHub lists only OPEN milestones (documented default).

        A finished sprint's milestone is CLOSED. If find_milestone can't see it, a
        re-run of apply_plan reads "no such milestone", creates a duplicate under
        the same title, and orphans every issue filed under the first one.
        """
        seen: list[list[str]] = []

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        gh.find_milestone("v1.20.0 milestone")

        assert "repos/{owner}/{repo}/milestones?state=all&per_page=100" in seen[0]

    def test_returns_none_true_on_a_genuine_miss(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The call succeeded; no milestone with this title exists yet."""

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            payload = b'{"number": 3, "title": "unrelated milestone"}\n'
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.find_milestone("v1.20.0 milestone") == (None, True)

    def test_returns_none_false_when_the_gh_call_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-zero gh exit must be distinguishable from a genuine miss — reading
        it as "doesn't exist" would make apply_plan re-file a duplicate milestone
        on a re-run after a transient failure."""

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: rate limited")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.find_milestone("v1.20.0 milestone") == (None, False)

    def test_returns_none_false_on_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.find_milestone("v1.20.0 milestone") == (None, False)

    def test_skips_an_unparseable_jq_line_and_still_finds_a_later_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One malformed line in the --jq stream must not abort the scan — a
        later, well-formed line with the matching title still resolves."""
        payload = b"not json\n" + b'{"number": 11, "title": "v1.20.0 milestone"}\n'

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.find_milestone("v1.20.0 milestone") == (11, True)


class TestMilestoneIssueTitles:
    """Tests for milestone_issue_titles."""

    def test_maps_title_to_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Why: the em-dash is non-ASCII, so this cannot be a bytes literal — `gh`
        # emits UTF-8 and the helper must decode it, so encode the fixture the same way.
        payload = '[{"number": 1155, "title": "RFC 0011 A1 — park class"}]'.encode()

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == (
            {"RFC 0011 A1 — park class": 1155},
            True,
        )

    def test_returns_none_false_when_the_gh_call_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: not authenticated")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == (None, False)

    def test_returns_none_false_on_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == (None, False)

    def test_returns_none_false_on_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"not json", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == (None, False)

    def test_returns_none_false_when_the_payload_is_not_a_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b'{"not": "a list"}', b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == (None, False)

    def test_a_milestone_with_no_issues_returns_an_empty_dict_not_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A milestone that exists but has nothing filed under it yet is
        ``({}, True)`` — NOT ``(None, True)``. Conflating the two would make
        apply_plan treat a genuinely-empty milestone as a failed lookup."""

        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"[]", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.milestone_issue_titles(11) == ({}, True)


class TestLatestReleaseTag:
    """Tests for latest_release_tag."""

    def test_returns_the_tag_and_ok_true_on_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"v1.20.0\n", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.latest_release_tag() == ("v1.20.0", True)

    def test_returns_none_false_when_the_gh_call_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"gh: no releases found")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.latest_release_tag() == (None, False)

    def test_returns_none_false_on_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.latest_release_tag() == (None, False)

    def test_returns_none_false_on_empty_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"\n", b"")

        monkeypatch.setattr(gh._sp, "run", fake_run)
        assert gh.latest_release_tag() == (None, False)


class TestFetchRequiredFailingChecks:
    """fetch_required_failing_checks: None is unknown, [] is none failing (R5)."""

    _PR_URL = "https://github.com/acme/widgets/pull/42"
    _FIXTURES = Path(__file__).parent / "fixtures"

    def _stub(self, monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
        calls: list[Any] = []

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            calls.append((list(args), kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        return calls

    def _capture(self, name: str) -> str:
        return (self._FIXTURES / name).read_text()

    def test_failing_capture_returns_one_failing_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._stub(
            monkeypatch,
            _make_run_result(
                0, self._capture("gh_pr_checks_required_2777_failing.json")
            ),
        )

        checks = gh.fetch_required_failing_checks(self._PR_URL)

        assert checks == [
            gh.RequiredCheck(
                name="test (macos-latest, 3.13)",
                workflow="CI",
                link=(
                    "https://github.com/mattwwarren/claude-workspace/actions/"
                    "runs/40207931633/job/121212784827"
                ),
            )
        ]
        assert calls[0][0] == [
            "gh",
            "pr",
            "checks",
            self._PR_URL,
            "--required",
            "--json",
            "name,workflow,bucket,state,link",
        ]

    def test_green_capture_is_an_empty_list_not_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub(
            monkeypatch,
            _make_run_result(0, self._capture("gh_pr_checks_required_2986_green.json")),
        )

        checks = gh.fetch_required_failing_checks(self._PR_URL)

        assert checks is not None
        assert checks == []

    @pytest.mark.parametrize("rc", [0, 1, 8])
    def test_tolerated_exit_codes_with_a_json_list(
        self, monkeypatch: pytest.MonkeyPatch, rc: int
    ) -> None:
        self._stub(
            monkeypatch,
            _make_run_result(
                rc, self._capture("gh_pr_checks_required_2777_failing.json")
            ),
        )

        checks = gh.fetch_required_failing_checks(self._PR_URL)

        assert checks is not None
        assert [c.name for c in checks] == ["test (macos-latest, 3.13)"]

    def test_no_required_checks_capture_is_none_failing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Deferred Premise 1: gh errors (rc 1, empty stdout) when none is required."""
        cap = json.loads(self._capture("gh_pr_checks_required_none.json"))
        self._stub(
            monkeypatch,
            _make_run_result(cap["returncode"], cap["stdout"], cap["stderr"]),
        )

        assert gh.fetch_required_failing_checks(self._PR_URL) == []

    def test_no_checks_at_all_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stub(
            monkeypatch,
            _make_run_result(1, "", "no checks reported on the 'dev/9' branch\n"),
        )

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    @pytest.mark.parametrize(
        "stdout",
        ["", "   \n", "null", "{}", "not json", '{"bucket": "fail"}'],
    )
    def test_unparseable_or_non_list_stdout_is_none(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        self._stub(monkeypatch, _make_run_result(0, stdout))

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    def test_exit_code_outside_tolerated_set_is_none_even_with_empty_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub(monkeypatch, _make_run_result(4, "[]"))

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    def test_nonzero_exit_with_no_json_is_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub(monkeypatch, _make_run_result(1, "", "HTTP 502"))

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    @pytest.mark.parametrize(
        "entry",
        [
            "not-an-object",
            {"bucket": "fail"},
            {"name": "x"},
            {"name": 3, "bucket": "fail"},
            {"name": "x", "bucket": None},
        ],
    )
    def test_any_malformed_entry_returns_none_not_a_shortened_list(
        self, monkeypatch: pytest.MonkeyPatch, entry: object
    ) -> None:
        good = {"name": "ok", "bucket": "pass", "workflow": "CI", "link": "u"}
        self._stub(monkeypatch, _make_run_result(0, json.dumps([good, entry])))

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    @pytest.mark.parametrize(
        "exc",
        [subprocess.TimeoutExpired("gh", 1), OSError("boom"), FileNotFoundError("gh")],
    )
    def test_spawn_failures_are_none(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        self._stub(monkeypatch, exc)

        assert gh.fetch_required_failing_checks(self._PR_URL) is None

    def test_cancel_and_pending_buckets_are_not_failing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rows = [
            {"name": "a", "bucket": "cancel", "workflow": "CI", "link": "l"},
            {"name": "b", "bucket": "pending", "workflow": "CI", "link": "l"},
            {"name": "c", "bucket": "skipping", "workflow": "CI", "link": "l"},
        ]
        self._stub(monkeypatch, _make_run_result(0, json.dumps(rows)))

        assert gh.fetch_required_failing_checks(self._PR_URL) == []

    def test_missing_optional_workflow_and_link_default_to_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub(
            monkeypatch,
            _make_run_result(0, json.dumps([{"name": "a", "bucket": "fail"}])),
        )

        assert gh.fetch_required_failing_checks(self._PR_URL) == [
            gh.RequiredCheck(name="a", workflow="", link="")
        ]

    def test_names_are_exported_from_the_package(self) -> None:
        for name in (
            "RequiredCheck",
            "_parse_required_checks",
            "fetch_required_failing_checks",
        ):
            assert name in gh.__all__

    def _names(self, checks: list[gh.RequiredCheck] | None) -> list[str]:
        assert checks is not None
        return [check.name for check in checks]

    @pytest.mark.parametrize(
        ("result", "none_reported"),
        [
            (_make_run_result(1, "", "no checks reported on the 'dev/9' branch"), True),
            (
                _make_run_result(4, "", "no checks reported on the 'dev/9' branch"),
                False,
            ),
            (_make_run_result(1, "", "HTTP 502"), False),
            (_make_run_result(0, "not json"), False),
            (_make_run_result(0, '[{"name": "x"}]'), False),
            (FileNotFoundError("gh"), False),
        ],
    )
    def test_read_tells_no_checks_reported_from_unreadable(
        self, monkeypatch: pytest.MonkeyPatch, result: Any, none_reported: bool
    ) -> None:
        self._stub(monkeypatch, result)

        assert gh.read_required_checks(self._PR_URL) == (
            None,
            None,
            None,
            none_reported,
        )

    def test_read_of_a_pr_with_none_required_is_three_empty_lists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cap = json.loads(self._capture("gh_pr_checks_required_none.json"))
        self._stub(
            monkeypatch,
            _make_run_result(cap["returncode"], cap["stdout"], cap["stderr"]),
        )

        assert gh.read_required_checks(self._PR_URL) == ([], [], [], False)

    @pytest.mark.parametrize(
        ("buckets", "failing", "pending", "cancelled"),
        [
            (("pass", "pass", "pass"), [], [], []),
            (("skipping", "pass", "pass"), [], [], []),
            (("fail", "pass", "pass"), [0], [], []),
            (("pass", "pending", "pending"), [], [1, 2], []),
            (("pass", "pass", "cancel"), [], [], [2]),
            (("cancel", "pending", "fail"), [2], [1], [0]),
        ],
    )
    def test_read_groups_checks_by_state_in_one_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        buckets: tuple[str, ...],
        failing: list[int],
        pending: list[int],
        cancelled: list[int],
    ) -> None:
        rows = json.loads(self._capture("gh_pr_checks_required_2986_green.json"))
        for row, bucket in zip(rows, buckets, strict=True):
            row["bucket"] = bucket
        calls = self._stub(monkeypatch, _make_run_result(8, json.dumps(rows)))

        read = gh.read_required_checks(self._PR_URL)

        names = [row["name"] for row in rows]
        assert self._names(read.failing) == [names[i] for i in failing]
        assert self._names(read.pending) == [names[i] for i in pending]
        assert self._names(read.cancelled) == [names[i] for i in cancelled]
        assert read.none_reported is False
        assert len(calls) == 1


class TestFetchIssueSnapshot:
    """Tests for fetch_issue_snapshot (RFC 0019 R17): one gh call for the envelope."""

    def test_returns_envelope_and_asserts_argv_and_cwd(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []
        envelope = observed_issue_envelope()

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            calls.append(list(args))
            assert kwargs["cwd"] == Path("/repo")
            return _make_run_result(0, json.dumps(envelope))

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        result = gh.fetch_issue_snapshot("2633", timeout=5, cwd=Path("/repo"))
        assert result == envelope
        assert calls == [
            ["gh", "issue", "view", "2633", "--json", "title,body,url,comments"]
        ]

    def test_returns_none_on_gh_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(1, ""))
        assert gh.fetch_issue_snapshot("2633", timeout=5) is None

    def test_returns_none_on_malformed_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run", lambda *_a, **_kw: _make_run_result(0, "not json{{")
        )
        assert gh.fetch_issue_snapshot("2633", timeout=5) is None

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {"title": 1, "body": "b", "url": "u", "comments": []},
            {"title": "t", "body": None, "url": "u", "comments": []},
            {"title": "t", "body": "b", "url": "u", "comments": "nope"},
        ],
    )
    def test_returns_none_on_wrong_field_types(
        self, monkeypatch: pytest.MonkeyPatch, payload: object
    ) -> None:
        monkeypatch.setattr(
            "cw.gh._sp.run",
            lambda *_a, **_kw: _make_run_result(0, json.dumps(payload)),
        )
        assert gh.fetch_issue_snapshot("2633", timeout=5) is None

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("gh"),
            OSError("boom"),
            subprocess.TimeoutExpired(cmd="gh", timeout=5),
        ],
    )
    def test_returns_none_when_gh_cannot_run(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        def _raise(*_a: object, **_kw: object) -> None:
            raise exc

        monkeypatch.setattr("cw.gh._sp.run", _raise)
        assert gh.fetch_issue_snapshot("2633", timeout=5) is None


class TestFetchIssueAuthorAssociation:
    """fetch_issue_author_association: one ``gh api`` read, retried once."""

    _ARGV: ClassVar[list[str]] = ["gh", "api", "repos/{owner}/{repo}/issues/2633"]

    def _run(
        self, monkeypatch: pytest.MonkeyPatch, *outcomes: str | int | BaseException
    ) -> tuple[str | None, list[tuple[list[str], object, object]]]:
        """The result and calls when each launch in turn gives one of *outcomes*."""
        calls: list[tuple[list[str], object, object]] = []
        pending = list(outcomes)

        def _fake_run(args: list[str], **kwargs: object) -> Any:
            calls.append((list(args), kwargs["cwd"], kwargs["timeout"]))
            outcome = pending.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, int):
                return _make_run_result(outcome, "")
            return _make_run_result(0, outcome)

        monkeypatch.setattr("cw.gh._sp.run", _fake_run)
        value = fetch_issue_author_association("2633", 5, cwd=Path("/repo"))
        return value, calls

    def test_success_is_one_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        value, calls = self._run(monkeypatch, issue_object_json("MEMBER"))
        assert value == "MEMBER"
        assert calls == [(self._ARGV, Path("/repo"), 5)]

    @pytest.mark.parametrize(
        "failure",
        [
            1,
            "not json{{",
            "[]",
            issue_object_json(None),
            json.dumps({"author_association": 3}),
            FileNotFoundError("gh"),
            OSError("boom"),
            subprocess.TimeoutExpired(cmd="gh", timeout=5),
        ],
        ids=["exit", "json", "list", "absent", "type", "missing", "oserror", "timeout"],
    )
    def test_a_failure_is_retried_once(
        self, monkeypatch: pytest.MonkeyPatch, failure: str | int | BaseException
    ) -> None:
        value, calls = self._run(monkeypatch, failure, issue_object_json("OWNER"))
        assert (value, len(calls)) == ("OWNER", 2)
        value, calls = self._run(monkeypatch, failure, failure, issue_object_json())
        assert (value, len(calls)) == (None, 2)
