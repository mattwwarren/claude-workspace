"""``cw.read_only_guard._verify``: the guard around one read-only turn (#4249).

Real git through ``make_git_repo``; violations write to tracked or
non-ignored names so the guard can see them.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.exceptions import CwError
from cw.models import TicketTask
from cw.models.enums import OrchestratorEventType
from cw.read_only_guard import (
    READ_ONLY_ROLE_WROTE,
    SNAPSHOT_FAILED,
    UNVERIFIABLE,
    ReadOnlyTurnRefusedError,
    TurnOwner,
    _restore,
    _verify,
    take_snapshot,
)
from cw.read_only_guard._verify import format_details
from cw.review_findings import ReviewerRunFailure
from tests._shared.git_repos import commit_tracked_file

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
_OWNER = TurnOwner(ticket_id="T-1", client="C-1")
_ROLE = "Code Quality Reviewer"
_EVENT_KEYS = {
    "ticket_id",
    "client",
    "role",
    "head_before",
    "head_after",
    "paths",
    "paths_omitted",
    "ref",
    "reset_requested",
    "why_not",
    "failed_step",
}


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    repo = make_git_repo("wt")
    (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
    commit_tracked_file(repo, "a.py", "x = 1\n")
    return repo


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any], Any]]:
    calls: list[tuple[Any, dict[str, Any], Any]] = []

    def _record(
        event_type: Any, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        calls.append((event_type, payload or {}, kwargs.get("correlation_id")))

    monkeypatch.setattr(_restore, "record_event", _record)
    return calls


def _guarded(repo: Path, turn: Callable[[], object], owner: TurnOwner = _OWNER) -> None:
    guard = owner.guard(repo, _ROLE)
    guard.before()
    try:
        turn()
    finally:
        guard.verify()


class TestVerify:
    def test_a_clean_turn_passes_and_records_nothing(
        self, repo: Path, events: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = take_snapshot
        calls = 0

        def counted(worktree: Path, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return real(worktree, **kwargs)

        monkeypatch.setattr(_verify, "take_snapshot", counted)
        _guarded(repo, lambda: None)
        assert calls == 2
        assert events == []

    def test_a_commit_with_clean_status_is_refused(
        self, repo: Path, events: list[Any]
    ) -> None:
        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            _guarded(repo, lambda: commit_tracked_file(repo, "b.py"))
        assert info.value.reason == READ_ONLY_ROLE_WROTE
        assert re.search(r"head=[0-9a-f]{12} -> [0-9a-f]{12}", info.value.details)
        assert "paths=b.py" in info.value.details
        assert len(events) == 1

    def test_an_edit_to_an_already_dirty_file_is_refused(
        self, repo: Path, events: list[Any]
    ) -> None:
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")

        def _edit() -> None:
            (repo / "a.py").write_text("x = 3\n", encoding="utf-8")

        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            _guarded(repo, _edit)
        assert info.value.details == f"role={_ROLE}; head=unchanged; paths=a.py"
        assert info.value.diff is not None
        assert info.value.diff.describe() == "content changed: a.py"
        # Pre-dirty: preserved, not restored.
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 3\n"
        assert events[0][1]["why_not"] == "before_dirty"

    @pytest.mark.parametrize("failure", ["raises", "fails", "times_out"])
    def test_a_failed_turn_that_wrote_is_refused_and_outranks(
        self, repo: Path, events: list[Any], failure: str
    ) -> None:
        def _turn() -> object:
            (repo / "stray.txt").write_text("x\n", encoding="utf-8")
            if failure == "raises":
                msg = "codex crashed"
                raise OSError(msg)
            return {"returncode": 1, "timed_out": failure == "times_out"}

        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            _guarded(repo, _turn)
        assert info.value.reason == READ_ONLY_ROLE_WROTE
        assert not (repo / "stray.txt").exists()

    def test_an_unreadable_before_state_does_not_launch(
        self, tmp_path: Path, events: list[Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        guard = _OWNER.guard(tmp_path, _ROLE)
        with (
            caplog.at_level(logging.WARNING, logger=_verify.__name__),
            pytest.raises(ReadOnlyTurnRefusedError) as info,
        ):
            guard.before()
        assert guard.snapshot is None
        assert info.value.reason == "codex_error"
        assert info.value.details == SNAPSHOT_FAILED
        assert info.value.snapshot_failed
        assert events == []
        assert any("ticket=T-1 client=C-1" in r.getMessage() for r in caplog.records)

    def test_an_unreadable_after_state_is_unverifiable(
        self, repo: Path, events: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = _OWNER.guard(repo, _ROLE)
        guard.before()

        def _boom(*_a: object, **_k: object) -> object:
            msg = "git gone"
            raise CwError(msg)

        monkeypatch.setattr(_verify, "take_snapshot", _boom)
        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            guard.verify()
        assert info.value.reason == READ_ONLY_ROLE_WROTE
        assert info.value.details == UNVERIFIABLE
        assert info.value.diff is None
        assert events[0][1]["why_not"] == UNVERIFIABLE
        assert events[0][1]["head_after"] == ""

    def test_verify_without_before_is_a_programming_error(self, repo: Path) -> None:
        with pytest.raises(RuntimeError, match="before"):
            _OWNER.guard(repo, _ROLE).verify()

    def test_a_plan_md_change_is_refused_and_never_restored(
        self, repo: Path, events: list[Any]
    ) -> None:
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")

        def _write() -> None:
            (repo / ".cw" / "plan.md").write_text("# rewritten\n", encoding="utf-8")

        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            _guarded(repo, _write)
        assert "paths=.cw/plan.md" in info.value.details
        assert (repo / ".cw" / "plan.md").read_text(encoding="utf-8") == "# rewritten\n"
        assert events[0][1]["why_not"] == "artifact_only"

    def test_an_authored_file_passes_and_another_artifact_is_refused(
        self, repo: Path, events: list[Any]
    ) -> None:
        (repo / ".cw").mkdir()
        authored = frozenset({".cw/plan-draft.md"})
        guard = _OWNER.guard(repo, _ROLE, authored=authored)
        guard.before()
        (repo / ".cw" / "plan-draft.md").write_text("# draft\n", encoding="utf-8")
        guard.verify()
        assert events == []
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")
        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            guard.verify()
        assert "paths=.cw/plan.md" in info.value.details
        # The two after-snapshots agree on what was authored: not "unstable".
        assert events[0][1]["why_not"] == "artifact_only"

    def test_a_draft_write_is_refused_by_default(
        self, repo: Path, events: list[Any]
    ) -> None:
        (repo / ".cw").mkdir()
        refused = _refused(
            repo,
            lambda: (repo / ".cw" / "plan-draft.md").write_text("# d\n", "utf-8"),
        )
        assert "paths=.cw/plan-draft.md" in refused.details

    def test_an_ignored_cache_file_and_other_cw_files_are_not_a_change(
        self, repo: Path, events: list[Any]
    ) -> None:
        def _cache() -> None:
            (repo / ".cw" / "tmp").mkdir(parents=True)
            (repo / ".cw" / "tmp" / "x").write_text("x", encoding="utf-8")
            cache = repo / ".ruff_cache"
            cache.mkdir()
            (cache / ".gitignore").write_text("*\n", encoding="utf-8")
            (cache / "c").write_text("c", encoding="utf-8")

        _guarded(repo, _cache)
        assert events == []


def _stray(repo: Path) -> None:
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")


def _refused(repo: Path, turn: Callable[[], object]) -> ReadOnlyTurnRefusedError:
    with pytest.raises(ReadOnlyTurnRefusedError) as info:
        _guarded(repo, turn)
    return info.value


class TestRestored:
    """#4397 R7: ``restored`` is True only for a verified, complete restore."""

    def test_a_restored_write_says_so(self, repo: Path, events: list[Any]) -> None:
        refused = _refused(repo, lambda: _stray(repo))
        assert refused.restored is True
        assert not (repo / "stray.txt").exists()
        assert events[0][1]["reset_requested"] is True

    def test_a_pre_dirty_tree_is_not_restored(
        self, repo: Path, events: list[Any]
    ) -> None:
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        assert _refused(repo, lambda: _stray(repo)).restored is False
        assert events[0][1]["why_not"] == "before_dirty"

    def test_an_unreadable_after_state_is_not_restored(
        self, repo: Path, events: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = _OWNER.guard(repo, _ROLE)
        guard.before()

        def _boom(*_a: object, **_k: object) -> object:
            msg = "git gone"
            raise CwError(msg)

        monkeypatch.setattr(_verify, "take_snapshot", _boom)
        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            guard.verify()
        assert info.value.restored is False

    def test_a_failed_restore_step_is_not_restored(
        self, repo: Path, events: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            _restore, "_reset", lambda *_a: (None, _restore.STEP_CHECKOUT)
        )
        assert _refused(repo, lambda: _stray(repo)).restored is False
        assert (repo / "stray.txt").exists()

    def test_a_failed_audit_is_not_restored(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "inbox locked"
            raise OSError(msg)

        monkeypatch.setattr(_restore, "record_event", _boom)
        assert _refused(repo, lambda: _stray(repo)).restored is False
        assert (repo / "stray.txt").exists()

    def test_a_changed_ignored_artifact_beside_a_restored_write_is_not_restored(
        self, repo: Path, events: list[Any]
    ) -> None:
        """The git state comes back but ``.cw/plan.md`` keeps the turn's edit."""
        plan = repo / ".cw" / "plan.md"
        plan.parent.mkdir()
        plan.write_text("# plan\n", encoding="utf-8")

        def _both() -> None:
            (repo / "a.py").write_text("x = 9\n", encoding="utf-8")
            plan.write_text("# rewritten\n", encoding="utf-8")

        assert _refused(repo, _both).restored is False
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert plan.read_text(encoding="utf-8") == "# rewritten\n"
        assert events[0][1]["reset_requested"] is True

    def test_the_failure_record_never_serializes_restored(self) -> None:
        failure = ReviewerRunFailure(
            role=_ROLE, reason=READ_ONLY_ROLE_WROTE, restored=True
        )
        assert failure.restored is True
        assert "restored" not in failure.model_dump()
        assert "restored" not in failure.model_dump_json()

    def test_a_failure_is_not_restored_unless_the_guard_says_so(self) -> None:
        failure = ReviewerRunFailure(role=_ROLE, reason=READ_ONLY_ROLE_WROTE)
        assert failure.restored is False


class TestDetails:
    def test_details_cap_paths_and_carry_no_content(
        self, repo: Path, events: list[Any]
    ) -> None:
        def _many() -> None:
            for index in range(12):
                (repo / f"f{index:02d}.txt").write_text("SECRET\n", encoding="utf-8")

        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            _guarded(repo, _many)
        assert info.value.details.endswith("f09.txt (+2 more)")
        assert "SECRET" not in info.value.details
        assert "SECRET" not in str(events)

    def test_a_newline_in_a_file_name_is_escaped(self) -> None:
        details = format_details("r", "a" * 40, "a" * 40, ["bad\nname"])
        assert details == 'role=r; head=unchanged; paths="bad\\nname"'

    def test_no_paths_renders_none(self) -> None:
        assert format_details("r", "", "", []).endswith("paths=none")


class TestEvent:
    def test_payload_has_exactly_the_documented_keys(
        self, repo: Path, events: list[Any]
    ) -> None:
        with pytest.raises(ReadOnlyTurnRefusedError):
            _guarded(repo, lambda: commit_tracked_file(repo, "b.py"))
        assert len(events) == 1
        event_type, payload, correlation = events[0]
        assert event_type is OrchestratorEventType.READ_ONLY_ROLE_REFUSED
        assert set(payload) == _EVENT_KEYS
        assert correlation == "T-1"
        assert payload["role"] == _ROLE
        assert payload["reset_requested"] is True
        assert payload["ref"].startswith("refs/cw/read-only-role-writes/T-1/")

    def test_payload_keys_match_docs_events_md(self) -> None:
        text = (_REPO_ROOT / "docs" / "events.md").read_text(encoding="utf-8")
        section = text.split("### `read_only_role.refused`", 1)[1].split("### ", 1)[0]
        payload_line = next(
            line for line in section.splitlines() if line.startswith("**Payload:**")
        )
        assert set(re.findall(r'"(\w+)":', payload_line)) == _EVENT_KEYS

    def test_paths_are_capped_at_one_hundred(self, events: list[Any]) -> None:
        refusal = _restore.Refusal(ticket_id="T", client="C", role="r")
        paths = [f"p{index:03d}" for index in range(105)]
        assert _restore.record_refusal(
            refusal,
            head_before="",
            head_after="",
            paths=paths,
            ref=None,
            reset_requested=False,
            why_not=None,
            failed_step=None,
        )
        payload = events[0][1]
        assert len(payload["paths"]) == 100
        assert payload["paths_omitted"] == 5

    def test_a_failed_record_is_logged_and_reported(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "inbox locked"
            raise OSError(msg)

        monkeypatch.setattr(_restore, "record_event", _boom)
        refusal = _restore.Refusal(ticket_id="T", client="C", role="r")
        with caplog.at_level(logging.WARNING, logger=_restore.__name__):
            recorded = _restore.record_refusal(
                refusal,
                head_before="",
                head_after="",
                paths=(),
                ref=None,
                reset_requested=False,
                why_not=None,
                failed_step=None,
            )
        assert recorded is False
        assert any("failed to record" in r.getMessage() for r in caplog.records)

    def test_the_warning_line_carries_the_ref(
        self, repo: Path, events: list[Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            caplog.at_level(logging.WARNING, logger=_verify.__name__),
            pytest.raises(ReadOnlyTurnRefusedError),
        ):
            _guarded(repo, lambda: commit_tracked_file(repo, "b.py"))
        lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("read-only role write refused")
        ]
        assert len(lines) == 1
        assert "ref=refs/cw/read-only-role-writes/T-1/" in lines[0]
        assert "reset=True" in lines[0]

    def test_recovery_refs_receive_the_pinned_ref(
        self, repo: Path, events: list[Any]
    ) -> None:
        refs: list[str] = []
        owner = TurnOwner(ticket_id="T-1", client="C-1", recovery_refs=refs)
        with pytest.raises(ReadOnlyTurnRefusedError):
            _guarded(repo, lambda: commit_tracked_file(repo, "b.py"), owner)
        assert refs == [events[0][1]["ref"]]


class TestScratchGuard:
    def test_excluded_files_pass_and_a_stray_file_is_refused(
        self, tmp_path: Path, events: list[Any]
    ) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        guard = _OWNER.scratch_guard(
            scratch, "tracker-courier", exclude=frozenset({"result.json"})
        )
        guard.before()
        (scratch / "result.json").write_text("{}", encoding="utf-8")
        guard.verify()
        assert events == []
        guard.before()
        (scratch / "stray.txt").write_text("x", encoding="utf-8")
        with pytest.raises(ReadOnlyTurnRefusedError) as info:
            guard.verify()
        assert info.value.reason == READ_ONLY_ROLE_WROTE
        assert (
            info.value.details
            == "role=tracker-courier; head=unchanged; paths=stray.txt"
        )
        payload = events[0][1]
        assert payload["head_before"] == payload["head_after"] == ""
        assert payload["why_not"] is None
        assert payload["paths"] == ["stray.txt"]

    def test_an_unreadable_scratch_dir(self, tmp_path: Path, events: list[Any]) -> None:
        scratch = tmp_path / "scratch"
        guard = _OWNER.scratch_guard(scratch, "tracker-courier", exclude=frozenset())
        with pytest.raises(ReadOnlyTurnRefusedError) as before_info:
            guard.before()
        assert before_info.value.snapshot_failed
        scratch.mkdir()
        guard.before()
        scratch.rmdir()
        with pytest.raises(ReadOnlyTurnRefusedError) as after_info:
            guard.verify()
        assert after_info.value.details == UNVERIFIABLE

    def test_verify_without_before_is_a_programming_error(self, tmp_path: Path) -> None:
        guard = _OWNER.scratch_guard(tmp_path, "r", exclude=frozenset())
        with pytest.raises(RuntimeError, match="before"):
            guard.verify()


def test_for_task_reads_ticket_and_client() -> None:
    task = TicketTask(ticket_id="T-9", client="C-9")
    owner = TurnOwner.for_task(task, tolerated=frozenset({"x"}))
    assert (owner.ticket_id, owner.client) == ("T-9", "C-9")
    assert owner.tolerated == {"x"}
