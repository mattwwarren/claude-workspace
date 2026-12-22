"""Tests for ``cw.dispatch.branch_freshness``: the REVIEW conflict probe (#1823, #2979).

Real ``git`` repos built in ``tmp_path`` via the shared ``make_git_repo``
fixture, with ``origin`` pointed at the repo itself so ``origin/<default>`` is a
resolvable ref without a network. Only a merge the probe reports as a conflict
is returned; every other state, and every failure, is fail open (no park, never
a raise), because a false positive parks a healthy ticket for an operator.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from cw import merge_probe as probe_mod
from cw._git import run_git
from cw.dispatch import branch_freshness
from cw.dispatch.branch_freshness import (
    _MAX_PROBES_PER_TICK,
    _SWEEP_BUDGET_SECONDS,
    has_conflicting_branch,
    precomputed_branch_conflicts,
    resolve_conflicting_branches,
    row_branch_conflicts,
)
from cw.merge_probe import MergeProbe
from cw.models import (
    DevQueueStore,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
)
from tests._shared.dispatch_fixtures import SWEEP_CLIENT as _CLIENT
from tests._shared.dispatch_fixtures import SWEEP_TICKET as _TICKET
from tests._shared.dispatch_fixtures import sweep_clients as _clients
from tests._shared.dispatch_fixtures import sweep_event as _event
from tests._shared.dispatch_fixtures import sweep_resolve as _sweep
from tests._shared.dispatch_fixtures import sweep_row as _row
from tests._shared.git_repos import (
    DEFAULT_REPO_BRANCH,
    DEFAULT_REPO_BRANCH_ONLY_FILE,
    DEFAULT_REPO_SHARED_FILE,
    behind_default_repo,
    commit_tracked_file,
    conflicting_default_repo,
    git_in,
    seed_default_repo,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import TicketTask


class TestResolveConflictingBranches:
    def test_a_conflicting_branch_is_reported(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        assert _sweep(tmp_path, _row(repo)) == {(_CLIENT, _TICKET)}

    def test_a_behind_branch_with_a_clean_overlapping_merge_is_not(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """The inversion of #1823's overlap rule: same file, textually clean."""
        repo = behind_default_repo(
            make_git_repo,
            "bf-clean-overlap",
            branch_file=DEFAULT_REPO_SHARED_FILE,
            branch_body="ONE\ntwo\nthree\nfour\nfive\n",
            main_body="one\ntwo\nthree\nfour\nFIVE\n",
        )

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    def test_a_behind_branch_with_disjoint_churn_is_not(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = behind_default_repo(
            make_git_repo,
            "bf-disjoint",
            branch_file=DEFAULT_REPO_BRANCH_ONLY_FILE,
            branch_body="branch work\n",
            main_body="main churn\n",
        )

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    def test_an_up_to_date_branch_is_not(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        git_in(repo, "reset", "--hard", "origin/main")

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    def test_a_branch_ahead_only_is_not(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = seed_default_repo(make_git_repo, "bf-ahead")
        git_in(repo, "checkout", "-b", DEFAULT_REPO_BRANCH)
        commit_tracked_file(repo, DEFAULT_REPO_BRANCH_ONLY_FILE, "ahead\n")

        assert _sweep(tmp_path, _row(repo)) == frozenset()


class TestDispatchDrivenRows:
    """A ``None`` ``worktree_path`` resolves to the branch-derived worktree (#2990).

    The derived path is ``worktree_base / slugify_branch("dev/1823")``, which is
    ``tmp_path / "dev-1823"``; ``conflicting_default_repo(make_git_repo,
    "dev-1823")`` builds a real repo there with ``dev/1823`` checked out, so
    the checkout verification passes with no monkeypatching.
    """

    _DERIVED = "dev-1823"

    def test_a_dispatch_row_with_a_probe_reported_conflict_is_reported(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        conflicting_default_repo(make_git_repo, self._DERIVED)

        found = _sweep(tmp_path, _row(None), worktree_base=tmp_path)

        assert found == {(_CLIENT, _TICKET)}

    def test_a_dispatch_row_that_is_merely_behind_is_not_reported(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        behind_default_repo(
            make_git_repo,
            self._DERIVED,
            branch_file=DEFAULT_REPO_SHARED_FILE,
            branch_body="ONE\ntwo\nthree\nfour\nfive\n",
            main_body="one\ntwo\nthree\nfour\nFIVE\n",
        )

        found = _sweep(tmp_path, _row(None), worktree_base=tmp_path)

        assert found == frozenset()

    def test_a_dispatch_row_probe_error_fails_open(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conflicting_default_repo(make_git_repo, self._DERIVED)

        def _raise(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            msg = "git vanished"
            raise OSError(msg)

        monkeypatch.setattr("cw.merge_probe.run_git", _raise)

        found = _sweep(tmp_path, _row(None), worktree_base=tmp_path)

        assert found == frozenset()

    def test_a_derived_checkout_on_another_branch_is_not_probed(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo, self._DERIVED)
        git_in(repo, "checkout", "main")
        calls: list[object] = []
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *a: calls.append(a)
        )

        found = _sweep(tmp_path, _row(None), worktree_base=tmp_path)

        assert found == frozenset()
        assert calls == []

    def test_a_dispatch_row_without_a_derived_worktree_is_skipped_without_a_git_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[object] = []
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *a: calls.append(a)
        )

        found = _sweep(tmp_path, _row(None), worktree_base=tmp_path)

        assert found == frozenset()
        assert calls == []

    @pytest.mark.parametrize(
        ("status", "stage", "ticket_id"),
        [
            pytest.param(QueueItemStatus.PENDING, Stage.REVIEW, _TICKET, id="pending"),
            pytest.param(QueueItemStatus.RUNNING, Stage.PLAN, _TICKET, id="plan-stage"),
            pytest.param(QueueItemStatus.RUNNING, Stage.REVIEW, "999", id="no-event"),
        ],
    )
    def test_candidate_filters_run_before_the_checkout_probe(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: QueueItemStatus,
        stage: Stage,
        ticket_id: str,
    ) -> None:
        conflicting_default_repo(make_git_repo, self._DERIVED)

        def _must_not_run(*_a: object, **_k: object) -> str | None:
            msg = "checkout probed for a row the filters exclude"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.worktree._paths.read_branch", _must_not_run)

        found = _sweep(
            tmp_path,
            _row(None, ticket_id=ticket_id, status=status, stage=stage),
            worktree_base=tmp_path,
        )

        assert found == frozenset()


class TestFailOpen:
    @pytest.mark.parametrize("missing", ["none", "nonexistent"])
    def test_a_missing_worktree_is_skipped_without_a_git_call(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        missing: str,
    ) -> None:
        """No stamped path and no derived worktree (#2990): skipped, no git call.

        ``None`` is a dispatch row whose derived worktree does not exist under
        ``tmp_path``; ``nonexistent`` is a stamped path that is absent.
        """
        calls: list[object] = []
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *a: calls.append(a)
        )
        path = None if missing == "none" else tmp_path / "absent"

        assert _sweep(tmp_path, _row(path)) == frozenset()
        assert calls == []

    def test_a_missing_default_ref_is_not_a_conflict(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = make_git_repo("bf-no-origin")

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(OSError("git vanished"), id="oserror"),
            pytest.param(subprocess.TimeoutExpired(["git"], 10.0), id="timeout"),
        ],
    )
    def test_a_git_failure_is_not_a_conflict(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: BaseException,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        def _raise(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            raise failure

        monkeypatch.setattr("cw.merge_probe.run_git", _raise)

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    def test_an_error_exit_is_not_a_conflict(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        real = run_git

        def _rc2(
            argv: list[str],
            *,
            cwd: Path | None = None,
            timeout: float | None = None,
            **_rest: object,
        ) -> subprocess.CompletedProcess[str]:
            if argv[0] == "merge-tree":
                return subprocess.CompletedProcess(argv, 2, "", "boom")
            return real(argv, cwd=cwd, capture_output=True, timeout=timeout)

        monkeypatch.setattr(probe_mod, "run_git", _rc2)

        assert _sweep(tmp_path, _row(repo)) == frozenset()

    def test_an_unavailable_probe_is_logged_and_does_not_park(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        unavailable = MergeProbe("unavailable", None, (), "git is too old")
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *_a: unavailable
        )

        with caplog.at_level("INFO", logger="cw.dispatch"):
            found = _sweep(tmp_path, _row(repo))

        assert found == frozenset()
        lines = [r.getMessage() for r in caplog.records if "unavailable" in r.message]
        assert lines == [
            f"branch_freshness: probe unavailable for {_CLIENT}/{_TICKET} "
            "(git is too old); it does not park"
        ]

    def test_an_unknown_client_is_skipped(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        found = resolve_conflicting_branches(
            [_event()], DevQueueStore(tasks=[_row(repo)]), {}
        )

        assert found == frozenset()


class TestCandidates:
    @pytest.mark.parametrize(
        ("status", "stage", "ticket_id"),
        [
            pytest.param(QueueItemStatus.PENDING, Stage.REVIEW, _TICKET, id="pending"),
            pytest.param(QueueItemStatus.RUNNING, Stage.PLAN, _TICKET, id="plan-stage"),
            pytest.param(QueueItemStatus.RUNNING, Stage.REVIEW, "999", id="no-event"),
        ],
    )
    def test_only_running_impl_and_review_rows_named_by_an_event_are_probed(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        status: QueueItemStatus,
        stage: Stage,
        ticket_id: str,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        found = _sweep(
            tmp_path, _row(repo, ticket_id=ticket_id, status=status, stage=stage)
        )

        assert found == frozenset()

    def test_a_running_impl_row_is_probed(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        found = _sweep(tmp_path, _row(repo, stage=Stage.IMPL))

        assert found == {(_CLIENT, _TICKET)}

    def test_an_event_without_a_ticket_id_names_nothing(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        blank = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_COMPLETED, payload={}
        )

        assert _sweep(tmp_path, _row(repo), events=[blank]) == frozenset()


class TestBounds:
    @staticmethod
    def _rows(tmp_path: Path, count: int) -> list[TicketTask]:
        rows = []
        for index in range(count):
            path = tmp_path / f"wt-{index}"
            path.mkdir()
            rows.append(_row(path, ticket_id=str(index)))
        return rows

    def test_the_probe_cap_is_enforced_and_logged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        rows = self._rows(tmp_path, _MAX_PROBES_PER_TICK + 5)
        probed: list[Path] = []

        def _conflict(worktree: Path, _base: str) -> MergeProbe:
            probed.append(worktree)
            return MergeProbe("conflict", "a" * 40, ("x",), "")

        monkeypatch.setattr(branch_freshness, "probe_default_merge", _conflict)
        events = [_event(row.ticket_id) for row in rows]

        with caplog.at_level("INFO", logger="cw.dispatch"):
            found = _sweep(tmp_path, *rows, events=events)

        assert len(probed) == _MAX_PROBES_PER_TICK
        assert len(found) == _MAX_PROBES_PER_TICK
        assert any(
            "5 IMPL/REVIEW branch probe(s) skipped" in r.message for r in caplog.records
        )

    def test_the_wall_clock_budget_skips_the_rest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rows = self._rows(tmp_path, 3)
        ticks = iter(
            [0.0, 0.0, _SWEEP_BUDGET_SECONDS + 1.0, _SWEEP_BUDGET_SECONDS + 2.0]
        )
        probed: list[Path] = []

        def _conflict(worktree: Path, _base: str) -> MergeProbe:
            probed.append(worktree)
            return MergeProbe("conflict", "a" * 40, ("x",), "")

        monkeypatch.setattr(branch_freshness, "probe_default_merge", _conflict)

        found = resolve_conflicting_branches(
            [_event(row.ticket_id) for row in rows],
            DevQueueStore(tasks=rows),
            _clients(tmp_path),
            clock=lambda: next(ticks),
        )

        assert probed == [rows[0].worktree_path]
        assert found == {(_CLIENT, rows[0].ticket_id)}


class TestPrecomputedVerdicts:
    def test_no_verdict_outside_the_scope(self) -> None:
        assert has_conflicting_branch(_CLIENT, _TICKET) is False

    def test_a_listed_pair_is_a_conflict_only_inside_the_scope(self) -> None:
        with precomputed_branch_conflicts(frozenset({(_CLIENT, _TICKET)})):
            assert has_conflicting_branch(_CLIENT, _TICKET) is True
            assert has_conflicting_branch(_CLIENT, "other") is False
            assert has_conflicting_branch("other", _TICKET) is False
        assert has_conflicting_branch(_CLIENT, _TICKET) is False

    def test_the_scope_resets_on_an_exception(self) -> None:
        def _boom() -> None:
            with precomputed_branch_conflicts(frozenset({(_CLIENT, _TICKET)})):
                msg = "boom"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError):
            _boom()
        assert has_conflicting_branch(_CLIENT, _TICKET) is False

    def test_nesting_restores_the_outer_verdicts(self) -> None:
        with precomputed_branch_conflicts(frozenset({(_CLIENT, "outer")})):
            with precomputed_branch_conflicts(frozenset({(_CLIENT, "inner")})):
                assert has_conflicting_branch(_CLIENT, "inner") is True
                assert has_conflicting_branch(_CLIENT, "outer") is False
            assert has_conflicting_branch(_CLIENT, "outer") is True


class TestRowBranchConflicts:
    """The single-row probe the Stop hook installs for an IMPL row (#4145)."""

    @pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW])
    def test_a_conflicting_row_is_reported(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, stage: Stage
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        found = row_branch_conflicts(_row(repo, stage=stage), _clients(tmp_path))

        assert found == {(_CLIENT, _TICKET)}

    def test_a_clean_row_is_not(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = seed_default_repo(make_git_repo, "rbc-clean")

        found = row_branch_conflicts(_row(repo, stage=Stage.IMPL), _clients(tmp_path))

        assert found == frozenset()

    @pytest.mark.parametrize(
        ("stage", "status"),
        [
            pytest.param(Stage.PLAN, QueueItemStatus.RUNNING, id="plan"),
            pytest.param(Stage.IMPL, QueueItemStatus.PENDING, id="pending"),
        ],
    )
    def test_an_ungated_row_is_not_probed_or_logged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        stage: Stage,
        status: QueueItemStatus,
    ) -> None:
        calls: list[object] = []
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *a: calls.append(a)
        )

        with caplog.at_level("WARNING", logger="cw.dispatch"):
            found = row_branch_conflicts(
                _row(tmp_path / "absent", stage=stage, status=status),
                _clients(tmp_path),
            )

        assert found == frozenset()
        assert calls == []
        assert caplog.records == []

    def test_no_worktree_is_logged_and_does_not_park(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING", logger="cw.dispatch"):
            found = row_branch_conflicts(
                _row(tmp_path / "absent", stage=Stage.IMPL), _clients(tmp_path)
            )

        assert found == frozenset()
        assert [r.getMessage() for r in caplog.records] == [
            f"branch_freshness: no worktree to probe for {_CLIENT}/{_TICKET}; "
            "it does not park"
        ]

    def test_an_unavailable_probe_is_logged_and_does_not_park(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        unavailable = MergeProbe("unavailable", None, (), "git is too old")
        monkeypatch.setattr(
            branch_freshness, "probe_default_merge", lambda *_a: unavailable
        )

        with caplog.at_level("WARNING", logger="cw.dispatch"):
            found = row_branch_conflicts(
                _row(repo, stage=Stage.IMPL), _clients(tmp_path)
            )

        assert found == frozenset()
        assert [r.getMessage() for r in caplog.records] == [
            f"branch_freshness: probe unavailable for {_CLIENT}/{_TICKET} "
            "(git is too old); it does not park"
        ]
