"""The IMPL merge-conflict cause and completion refusal (#4145).

Real ``git`` repos built by the shared self-origin fixtures
(``tests/_shared/git_repos.py``): ``origin`` points at the repo itself, so
``origin/main`` resolves with no network, and ``dev/1823`` is checked out. The
probe is only faked where a case needs a shape real git cannot cheaply build
(an unavailable probe, more than fifty conflicted paths).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.context_queue_metadata import MERGE_CONFLICT_KEY
from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION, requeue_ticket
from cw.dispatch import apply_staged_decision
from cw.dispatch.branch_freshness import (
    precomputed_branch_conflicts,
    row_branch_conflicts,
)
from cw.merge_probe import MergeProbe
from cw.models import ClientConfig, QueueItemStatus, Stage, TicketTask
from cw.native_daemon import FakeNativeDaemonClient
from cw.stage_verification import impl_merge_conflict
from cw.stage_verification.impl_merge_conflict import (
    impl_completion_refusal,
    with_merge_conflict,
)
from cw.stage_verification.spawn_queue_metadata import queue_metadata_for_spawn
from tests._reconcile_helpers import _stage_complete_payload
from tests._shared.git_repos import (
    DEFAULT_REPO_BRANCH,
    DEFAULT_REPO_BRANCH_ONLY_FILE,
    DEFAULT_REPO_SHARED_FILE,
    behind_default_repo,
    conflicting_default_repo,
    git_in,
    seed_default_repo,
)
from tests._shared.workflow_text import _REPO_ROOT
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    make_task,
    patch_roster,
    queue_row,
    seed_queue,
    write_lane_client,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_BASE = "main"
_SHA = "b" * 40
_SECRET_PATH = "a/sk-" + "A" * 24 + ".txt"
_LOGGER = "cw.stage_verification.impl_merge_conflict"


def _impl_row(**overrides: Any) -> TicketTask:
    fields: dict[str, Any] = {
        "ticket_id": "T-4145",
        "client": "test",
        "stage": Stage.IMPL,
    }
    fields.update(overrides)
    return TicketTask(**fields)


def _value(task: TicketTask | None, worktree: Path) -> object:
    metadata = with_merge_conflict({}, task, worktree=worktree, base_branch=_BASE)
    assert MERGE_CONFLICT_KEY in metadata
    return metadata[MERGE_CONFLICT_KEY]


def _fake_probe(monkeypatch: pytest.MonkeyPatch, probe: MergeProbe) -> None:
    monkeypatch.setattr(impl_merge_conflict, "probe_default_merge", lambda *_a: probe)


def _result(**overrides: Any) -> AutoDevResult:
    payload = {**_stage_complete_payload(), "ticket_id": "T-4145", **overrides}
    return AutoDevResult.model_validate(payload)


def _write_context(worktree: Path, base: str | None = _BASE) -> None:
    claude = worktree / ".claude"
    claude.mkdir(exist_ok=True)
    body = '{"session_id": "s1"}' if base is None else f'{{"base_branch": "{base}"}}'
    (claude / "cw-context.json").write_text(body, encoding="utf-8")


class TestWithMergeConflict:
    @pytest.mark.parametrize(
        "high_water", [Stage.IMPL, Stage.REVIEW, Stage.FINALIZE], ids=str
    )
    def test_a_conflicting_impl_row_carries_the_files(
        self, make_git_repo: Callable[..., Path], high_water: Stage
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        base_sha = git_in(repo, "rev-parse", "origin/main")

        value = _value(_impl_row(stage_high_water=high_water), repo)

        assert value == {
            "base": _BASE,
            "base_sha": base_sha,
            "conflicted_files": [DEFAULT_REPO_SHARED_FILE],
            "omitted": 0,
        }

    def test_a_branch_with_no_commits_of_its_own_is_null(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = seed_default_repo(make_git_repo, "fresh")
        git_in(repo, "checkout", "-b", DEFAULT_REPO_BRANCH)
        git_in(repo, "checkout", "main")
        (repo / DEFAULT_REPO_SHARED_FILE).write_text("MAIN\n", encoding="utf-8")
        git_in(repo, "commit", "-am", "main moves")
        git_in(repo, "fetch", "origin", "main")
        git_in(repo, "checkout", DEFAULT_REPO_BRANCH)

        assert _value(_impl_row(), repo) is None

    @pytest.mark.parametrize("stage", [Stage.PLAN, Stage.REVIEW, Stage.FINALIZE])
    def test_a_non_impl_row_is_null_without_a_probe(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        stage: Stage,
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        calls: list[object] = []
        monkeypatch.setattr(
            impl_merge_conflict, "probe_default_merge", lambda *a: calls.append(a)
        )

        assert _value(_impl_row(stage=stage), repo) is None
        assert calls == []

    def test_no_task_is_null(self, make_git_repo: Callable[..., Path]) -> None:
        repo = conflicting_default_repo(make_git_repo)

        assert _value(None, repo) is None

    @pytest.mark.parametrize("shape", ["clean", "behind"])
    def test_a_clean_or_behind_branch_is_null(
        self, make_git_repo: Callable[..., Path], shape: str
    ) -> None:
        if shape == "clean":
            repo = seed_default_repo(make_git_repo, "clean")
        else:
            repo = behind_default_repo(
                make_git_repo,
                "behind",
                branch_file=DEFAULT_REPO_BRANCH_ONLY_FILE,
                branch_body="branch work\n",
                main_body="main churn\n",
            )

        assert _value(_impl_row(), repo) is None

    def test_an_unavailable_probe_is_null_and_logged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _fake_probe(monkeypatch, MergeProbe("unavailable", None, (), "git too old"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            value = _value(_impl_row(), tmp_path)

        assert value is None
        assert [r.getMessage() for r in caplog.records] == [
            "merge_conflict_probe_unavailable: ticket=T-4145 base=main "
            "detail=git too old; queue_metadata.merge_conflict is null"
        ]

    def test_the_list_is_capped_and_redacted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        files = tuple(sorted([_SECRET_PATH, *(f"f{n:02}.py" for n in range(54))]))
        _fake_probe(monkeypatch, MergeProbe("conflict", _SHA, files, ""))

        value = _value(_impl_row(), tmp_path)

        assert isinstance(value, dict)
        listed = value["conflicted_files"]
        assert len(listed) == 50
        assert value["omitted"] == 5
        assert all("AAAA" not in path for path in listed)
        assert listed[0] == "a/<redacted>.txt"

    def test_the_composer_adds_the_key(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)

        metadata = queue_metadata_for_spawn(
            _impl_row(), worktree=repo, base_branch=_BASE
        )

        value = metadata[MERGE_CONFLICT_KEY]
        assert isinstance(value, dict)
        assert value["conflicted_files"] == [DEFAULT_REPO_SHARED_FILE]


class TestImplCompletionRefusal:
    def test_a_conflicting_stage_complete_is_refused(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        _write_context(repo)

        refusal = impl_completion_refusal(_result(), repo)

        assert refusal == (
            "cw result emit refused stage_complete at stage2_impl: merging "
            "origin/main into this branch conflicts in 1 file(s): shared.txt. "
            "Run `git fetch origin main`, merge origin/main (or finish the merge "
            "already in progress), resolve every conflict, commit, push and emit "
            "again. If it cannot be resolved, emit status blocked with "
            "blocker.reason impl_failed naming the files."
        )

    def test_at_most_twenty_paths_are_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_context(tmp_path)
        files = tuple(f"f{n:02}.py" for n in range(23))
        _fake_probe(monkeypatch, MergeProbe("conflict", _SHA, files, ""))

        refusal = impl_completion_refusal(_result(), tmp_path)

        assert refusal is not None
        named = ", ".join(files[:20])
        assert f"conflicts in 23 file(s): {named} (+3 more). Run" in refusal

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param(
                {
                    "status": "blocked",
                    "blocker": {
                        "stage": "s2",
                        "reason": "impl_failed",
                        "details": "conflict",
                    },
                },
                id="blocked",
            ),
            pytest.param({"stage_reached": "stage3_review"}, id="non-impl"),
        ],
    )
    def test_other_payloads_are_never_probed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        overrides: dict[str, Any],
    ) -> None:
        _write_context(tmp_path)
        calls: list[object] = []
        monkeypatch.setattr(
            impl_merge_conflict, "probe_default_merge", lambda *a: calls.append(a)
        )

        assert impl_completion_refusal(_result(**overrides), tmp_path) is None
        assert calls == []

    def test_a_resolved_merge_is_accepted(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        _write_context(repo)
        git_in(repo, "merge", "-s", "ours", "origin/main", "-m", "resolve")

        assert impl_completion_refusal(_result(), repo) is None

    @pytest.mark.parametrize(
        ("setup", "reason"),
        [
            pytest.param("no-worktree", "session has no worktree", id="no-worktree"),
            pytest.param(
                "no-base", "cw-context.json names no base branch", id="no-base"
            ),
            pytest.param("unavailable", "git too old", id="unavailable"),
        ],
    )
    def test_a_skipped_check_accepts_and_logs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        setup: str,
        reason: str,
    ) -> None:
        _write_context(tmp_path, None if setup == "no-base" else _BASE)
        _fake_probe(monkeypatch, MergeProbe("unavailable", None, (), "git too old"))
        worktree = None if setup == "no-worktree" else tmp_path

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            refusal = impl_completion_refusal(_result(), worktree)

        assert refusal is None
        assert [r.getMessage() for r in caplog.records] == [
            f"impl_completion_merge_check_skipped: ticket=T-4145 reason={reason}; "
            "stage_complete accepted unchecked"
        ]


class TestParkedRowRedispatch:
    """An IMPL park's ordinary re-dispatch receives the cause (#4145)."""

    @pytest.fixture(autouse=True)
    def _client(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write_lane_client(ACME, tmp_path / "ws")
        patch_roster(monkeypatch, set())

    def _park(self, repo: Path, tmp_path: Path) -> TicketTask:
        task = make_task(
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
            session_id="sess-1",
            worktree_path=repo,
        )
        seed_queue([task], [bound_session_for(task)])
        clients = {
            ACME: ClientConfig(
                name=ACME, workspace_path=tmp_path / "ws", default_branch=_BASE
            )
        }
        last_result = {**_stage_complete_payload(), "ticket_id": ACME_TICKET}
        with precomputed_branch_conflicts(row_branch_conflicts(task, clients)):
            apply_staged_decision(task, "stage_complete", last_result, clients)
        seed_queue([task], [bound_session_for(task)])
        return task

    def test_a_plain_requeue_spawns_with_the_files(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        parked = self._park(repo, tmp_path)
        assert (parked.status, parked.stage, parked.disposition) == (
            QueueItemStatus.BLOCKED_ON_USER,
            Stage.IMPL,
            BRANCH_STALENESS_GATE_DISPOSITION,
        )

        requeue_ticket(ACME_TICKET, ACME, native_daemon=FakeNativeDaemonClient())

        row = queue_row()
        assert (row.status, row.stage) == (QueueItemStatus.PENDING, Stage.IMPL)
        metadata = queue_metadata_for_spawn(row, worktree=repo, base_branch=_BASE)
        value = metadata[MERGE_CONFLICT_KEY]
        assert isinstance(value, dict)
        assert value["conflicted_files"] == [DEFAULT_REPO_SHARED_FILE]

    def test_a_hand_merge_is_released_to_review(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = conflicting_default_repo(make_git_repo)
        self._park(repo, tmp_path)

        requeue_ticket(
            ACME_TICKET, ACME, "review", native_daemon=FakeNativeDaemonClient()
        )

        row = queue_row()
        assert (row.status, row.stage) == (QueueItemStatus.PENDING, Stage.REVIEW)


def test_the_impl_stage_doc_names_the_key() -> None:
    doc = (_REPO_ROOT / ".claude" / "commands" / "auto-dev-impl.md").read_text(
        encoding="utf-8"
    )
    start = doc.index("<!-- el: impl.merge-conflict -->")
    section = doc[start : doc.index("<!-- el", start + 1)]

    assert "queue_metadata.merge_conflict" in section
    assert "cw worktree merge-probe --base <base>" in doc
