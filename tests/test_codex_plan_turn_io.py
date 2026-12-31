"""``cw.codex_plan._turn_io``: a PLAN turn's files and post report (#4601).

The end-to-end cases (which exits restore the draft, what the result carries)
are in ``tests/test_codex_plan_run.py``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._draft_store import pre_turn_draft_path, save_pre_turn_draft
from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._resume import source_park
from cw.codex_plan._run import _McpTarget, _Round, _Run
from cw.codex_plan._turn_io import (
    APPROVAL_WITH_QUESTIONS_PREFIX,
    APPROVED_DRAFT_COMPLETED,
    DRAFT_NOT_PERSISTED_PREFIX,
    QUESTIONS_MISMATCH_PREFIX,
    SNAPSHOT_NOT_REFRESHED,
    DraftTurn,
    TurnLog,
    adopt_draft,
    complete_approved_draft,
    draft_turn,
    post_turn_state,
    reconcile_questions,
    snapshot_context,
    tracker_state,
)
from cw.config import get_client
from cw.models import Stage
from cw.models.bindings import Bindings
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    LeadingBlock,
    render_leading_block,
)
from cw.plan_questions import PLAN_QUESTIONS_RELATIVE_PATH
from cw.stage_verification.plan_gates import CODEX_PLAN_GATE_FAILED, GateFailure
from tests._shared.bindings_builders import bindings_linear_mcp
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._ticket_view_helpers import (
    ACME,
    install_acme_client,
    make_task,
    seed_queue,
)
from tests._tool_fakes import ScriptedCodexRunner, plan_sentinel

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from cw.codex_plan._turn_io import TrackerState
    from cw.ticket_snapshot import SnapshotComment, TicketSnapshot

_CLIENT = "acme"
_TICKET = "ACM-1"
_BODY = "## Summary\n\nThe plan.\n"
_OLD = b"## Summary\n\nThe old plan.\n"
_BOOK = LeadingBlock(scan_round=2)
_MARKER = "<!-- plan-spec-reviewed: 2020-01-01 v2 -->\n"


def _open(
    worktree: Path, log: TurnLog | None = None
) -> AbstractContextManager[DraftTurn]:
    return draft_turn(worktree, client=_CLIENT, ticket_id=_TICKET, log=log or TurnLog())


def _draft(worktree: Path, content: bytes | str | None = None) -> Path:
    path = worktree / PLAN_DRAFT_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        raw = content if isinstance(content, bytes) else content.encode("utf-8")
        path.write_bytes(raw)
    return path


def _record() -> Path:
    return pre_turn_draft_path(_CLIENT, _TICKET)


class TestDraftTurn:
    def test_the_prior_draft_is_back_unless_the_turn_is_kept(
        self, tmp_path: Path
    ) -> None:
        path = _draft(tmp_path, _OLD)
        with _open(tmp_path):
            assert _record().exists()
            path.write_text("half an edit", encoding="utf-8")
        assert path.read_bytes() == _OLD
        assert not _record().exists()

    def test_an_exception_restores_the_prior_draft(self, tmp_path: Path) -> None:
        path = _draft(tmp_path, _OLD)

        def turn() -> None:
            message = "boom"
            with _open(tmp_path):
                path.unlink()
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match="boom"):
            turn()
        assert path.read_bytes() == _OLD
        assert not _record().exists()

    def test_a_first_draft_is_removed(self, tmp_path: Path) -> None:
        path = _draft(tmp_path)
        with _open(tmp_path):
            path.write_text(_BODY, encoding="utf-8")
        assert not path.exists()

    def test_keep_leaves_the_new_file_and_drops_the_record_at_once(
        self, tmp_path: Path
    ) -> None:
        path = _draft(tmp_path, _OLD)
        with _open(tmp_path) as turn:
            path.write_text(_BODY, encoding="utf-8")
            turn.keep()
            assert not _record().exists()
        assert path.read_text(encoding="utf-8") == _BODY

    @pytest.mark.parametrize("keep", [True, False])
    def test_a_nested_turn_leaves_the_outer_record_alone(
        self, tmp_path: Path, keep: bool
    ) -> None:
        path = _draft(tmp_path, _OLD)
        with _open(tmp_path):
            recorded = _record().read_bytes()
            path.write_text(_BODY, encoding="utf-8")
            with _open(tmp_path) as inner:
                assert _record().read_bytes() == recorded
                path.write_text("inner", encoding="utf-8")
                if keep:
                    inner.keep()
            assert _record().read_bytes() == recorded
            assert path.read_text(encoding="utf-8") == ("inner" if keep else _BODY)
        assert path.read_bytes() == _OLD
        assert not _record().exists()

    def test_an_unwritable_record_is_friction_and_the_turn_runs(
        self, tmp_path: Path
    ) -> None:
        path = _draft(tmp_path, _OLD)
        log = TurnLog()
        with (
            patch(
                "cw.codex_plan._turn_io.save_pre_turn_draft",
                side_effect=OSError("disk full"),
            ),
            _open(tmp_path, log),
        ):
            path.write_text(_BODY, encoding="utf-8")
        assert path.read_bytes() == _OLD
        assert log.friction == [f"{DRAFT_NOT_PERSISTED_PREFIX}OSError"]

    @pytest.mark.parametrize("before", [_OLD, None], ids=["draft", "no-draft"])
    def test_bytes_written_during_a_rejected_turn_are_backed_up(
        self, tmp_path: Path, before: bytes | None
    ) -> None:
        """An operator edit made while the turn ran is not lost (#4601)."""
        path = _draft(tmp_path, before)
        with _open(tmp_path):
            path.write_text("an operator edit", encoding="utf-8")
        assert (path.read_bytes() if path.exists() else None) == before
        backups = list(path.parent.glob(f"{path.name}.bak-*"))
        assert [backup.read_bytes() for backup in backups] == [b"an operator edit"]

    def test_an_untouched_draft_is_not_rewritten(self, tmp_path: Path) -> None:
        """An unwritable ``.cw/`` must not replace the turn's own blocker (#4601)."""
        path = _draft(tmp_path, _OLD)
        denied = PermissionError("read-only directory")
        with (
            patch("cw.codex_plan._turn_io.atomic_write_bytes", side_effect=denied),
            patch("cw.codex_plan._draft_store.atomic_write_bytes", side_effect=denied),
            patch("cw.codex_plan._turn_io.save_pre_turn_draft", return_value=False),
            _open(tmp_path),
        ):
            pass
        assert path.read_bytes() == _OLD
        assert list(path.parent.glob(f"{path.name}.bak-*")) == []

    def test_a_record_the_turn_does_not_own_survives(self, tmp_path: Path) -> None:
        save_pre_turn_draft(
            client=_CLIENT, ticket_id=_TICKET, worktree=tmp_path, content=b"outer"
        )
        with _open(tmp_path) as turn:
            turn.keep()
        assert _record().exists()


def _adopt(
    worktree: Path, content: bytes | str | None, *, require_change: bool = False
) -> str | None:
    """Adopt *content* as a turn's edit of the draft already on disk."""
    path = _draft(worktree)
    with _open(worktree) as turn:
        if content is None:
            path.unlink(missing_ok=True)
        else:
            _draft(worktree, content)
        body = adopt_draft(worktree, turn, book=_BOOK, require_change=require_change)
        if body is not None:
            turn.keep()
        return body


class TestAdoptDraft:
    @pytest.mark.parametrize(
        "content",
        [None, "", " \n", b"# plan \xff\xfe\n", _MARKER, render_leading_block(_BOOK)],
        ids=["missing", "empty", "blank", "not-utf8", "marker-only", "block-only"],
    )
    def test_no_plan_is_none(self, tmp_path: Path, content: bytes | str | None) -> None:
        _draft(tmp_path, _OLD)
        assert _adopt(tmp_path, content) is None
        assert _draft(tmp_path).read_bytes() == _OLD

    @pytest.mark.parametrize(
        "content",
        [
            _OLD.decode(),
            render_leading_block(LeadingBlock(scan_round=9)) + _OLD.decode(),
            _MARKER + _OLD.decode(),
        ],
        ids=["identical", "leading-block", "marker"],
    )
    def test_a_required_change_is_a_change_of_the_body(
        self, tmp_path: Path, content: str
    ) -> None:
        _draft(tmp_path, _OLD)
        assert _adopt(tmp_path, content, require_change=True) is None
        assert _adopt(tmp_path, content) == _OLD.decode()

    def test_a_changed_body_satisfies_a_required_change(self, tmp_path: Path) -> None:
        _draft(tmp_path, _OLD)
        assert _adopt(tmp_path, _BODY, require_change=True) == _BODY

    def test_adoption_writes_cws_block_and_backs_up_the_pre_turn_draft(
        self, tmp_path: Path
    ) -> None:
        path = _draft(tmp_path, _OLD)
        edited = render_leading_block(LeadingBlock(scan_round=9)) + _MARKER + _BODY
        assert _adopt(tmp_path, edited) == _BODY
        assert path.read_text(encoding="utf-8") == render_leading_block(_BOOK) + _BODY
        backups = list(path.parent.glob(f"{path.name}.bak-*"))
        assert [backup.read_bytes() for backup in backups] == [_OLD]

    def test_an_empty_prior_draft_does_not_stop_adoption(self, tmp_path: Path) -> None:
        path = _draft(tmp_path, b"")
        assert _adopt(tmp_path, _BODY) == _BODY
        assert path.read_text(encoding="utf-8") == render_leading_block(_BOOK) + _BODY


def _result(**overrides: Any) -> AutoDevResult:
    block = extract_block(plan_sentinel(**overrides))
    assert block is not None
    return AutoDevResult.model_validate(json.loads(block))


class TestTurnLog:
    def test_the_reports_are_merged_in_order_without_repeats(self) -> None:
        result = _result(friction_highlights=["model"]).model_copy(
            update={"posted_comment_ids": ["a"], "post_failure_reason": "first"}
        )
        log = TurnLog()
        log.add(["b", "a"], "second", None)
        log.add(["c", "b"], "first", "")
        log.note("cw note")
        stamped = log.stamp(result)
        assert stamped.posted_comment_ids == ["a", "b", "c"]
        assert stamped.post_failure_reason == "first; second"
        assert stamped.friction_highlights == ["model", "cw note"]

    def test_an_empty_log_reports_nothing(self) -> None:
        stamped = TurnLog().stamp(_result())
        assert stamped.posted_comment_ids == []
        assert stamped.post_failure_reason is None


_ASKED = {"question": "Which store?"}
_OTHER = {"question": "Which cache?"}
_PREMISE = {"claim": "The API is stable"}


def _pending(*questions: dict[str, str]) -> AutoDevResult:
    return _result(
        status="ambiguities_pending_resolution",
        ambiguities=list(questions),
        next_actions=["user_resolve_ambiguities"],
    )


def _questions(worktree: Path, text: str) -> None:
    path = worktree / PLAN_QUESTIONS_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _listed(
    worktree: Path,
    ambiguities: list[dict[str, str]],
    premises: list[dict[str, str]] | None = None,
) -> None:
    lists = {"ambiguities": ambiguities, "premises": premises or []}
    _questions(worktree, json.dumps(lists))


class TestReconcileQuestions:
    def test_equal_lists_leave_the_result_alone(self, tmp_path: Path) -> None:
        result = _pending(_ASKED)
        _listed(tmp_path, [_ASKED])
        assert reconcile_questions(tmp_path, result) is result

    def test_a_mismatch_takes_the_files_lists(self, tmp_path: Path) -> None:
        _listed(tmp_path, [_OTHER, _ASKED])
        reconciled = reconcile_questions(tmp_path, _pending(_ASKED))
        assert isinstance(reconciled, AutoDevResult)
        assert reconciled.ambiguities == [_OTHER, _ASKED]
        (token,) = reconciled.friction_highlights
        assert token.startswith(f"{QUESTIONS_MISMATCH_PREFIX}ambiguities ")

    @pytest.mark.parametrize("text", ["{", "[]", '{"ambiguities": []}'])
    def test_an_unusable_file_is_a_gate_failure(
        self, tmp_path: Path, text: str
    ) -> None:
        _questions(tmp_path, text)
        failure = reconcile_questions(tmp_path, _pending(_ASKED))
        assert isinstance(failure, GateFailure)
        assert failure.reason == CODEX_PLAN_GATE_FAILED
        assert failure.details.startswith("gate plan_questions: ")

    def test_a_pending_status_with_no_item_in_the_file_is_a_gate_failure(
        self, tmp_path: Path
    ) -> None:
        """A missing file reads as two empty lists: the comment asked nothing."""
        failure = reconcile_questions(tmp_path, _pending(_ASKED))
        assert isinstance(failure, GateFailure)
        assert "ambiguities_pending_resolution" in failure.details

    @pytest.mark.parametrize("repeated", [False, True], ids=["file-only", "both"])
    @pytest.mark.parametrize("kind", ["ambiguities", "premises"])
    def test_a_complete_plan_with_questions_in_the_file_is_a_gate_failure(
        self, tmp_path: Path, kind: str, repeated: bool
    ) -> None:
        """Posted questions block a completion claim, repeated in it or not."""
        item = _ASKED if kind == "ambiguities" else _PREMISE
        if kind == "ambiguities":
            _listed(tmp_path, [item])
        else:
            _listed(tmp_path, [], [item])
        result = _result(**{kind: [item]}) if repeated else _result()
        failure = reconcile_questions(tmp_path, result)
        assert isinstance(failure, GateFailure)
        assert failure.details == (
            "gate plan_questions: .cw/plan-questions.json lists questions beside a "
            "stage_complete sentinel"
        )


class TestApprovalBesideQuestions:
    """A request for approval cannot stand beside a question the file lists."""

    @pytest.mark.parametrize("repeated", [False, True], ids=["file-only", "both"])
    @pytest.mark.parametrize(
        ("ambiguities", "premises", "status", "actions"),
        [
            (
                [_ASKED],
                [],
                "ambiguities_pending_resolution",
                ["user_resolve_ambiguities"],
            ),
            (
                [],
                [_PREMISE],
                "premises_pending_verification",
                ["user_verify_premises"],
            ),
            (
                [_ASKED],
                [_PREMISE],
                "premises_pending_verification",
                ["user_verify_premises", "user_resolve_ambiguities"],
            ),
        ],
        ids=["ambiguity", "premise", "both-kinds"],
    )
    @pytest.mark.parametrize(
        "approval", ["plan_pending_approval", "review_pending_approval"]
    )
    def test_the_status_follows_the_open_items(
        self,
        tmp_path: Path,
        approval: str,
        ambiguities: list[dict[str, str]],
        premises: list[dict[str, str]],
        status: str,
        actions: list[str],
        repeated: bool,
    ) -> None:
        _listed(tmp_path, ambiguities, premises)
        lists: dict[str, Any] = (
            {"ambiguities": ambiguities, "premises": premises} if repeated else {}
        )
        asked = _result(status=approval, next_actions=["user_approve_plan"], **lists)
        reconciled = reconcile_questions(tmp_path, asked)
        assert isinstance(reconciled, AutoDevResult)
        assert reconciled.status == status
        assert reconciled.next_actions == actions
        assert reconciled.ambiguities == ambiguities
        assert reconciled.premises == premises
        token = f"{APPROVAL_WITH_QUESTIONS_PREFIX}{status}"
        assert [t for t in reconciled.friction_highlights if t.startswith(token)]

    def test_an_approval_with_no_question_stands(self, tmp_path: Path) -> None:
        asked = _result(
            status="plan_pending_approval", next_actions=["user_approve_plan"]
        )
        assert reconcile_questions(tmp_path, asked) is asked


class TestCompleteApprovedDraft:
    def test_a_request_for_approval_is_read_as_complete(self) -> None:
        asked = _result(
            status="plan_pending_approval",
            next_actions=["user_approve_plan"],
            friction_highlights=["model"],
        )
        completed = complete_approved_draft(asked)
        assert completed.status == "stage_complete"
        assert completed.next_actions == []
        assert completed.friction_highlights == ["model", APPROVED_DRAFT_COMPLETED]
        AutoDevResult.model_validate(completed.model_dump(mode="json"))

    @pytest.mark.parametrize(
        "open_items", [{"ambiguities": [_ASKED]}, {"premises": [_PREMISE]}]
    )
    def test_open_items_keep_the_request(
        self, open_items: dict[str, list[dict[str, str]]]
    ) -> None:
        asked = _result(
            status="plan_pending_approval", next_actions=["user_approve_plan"]
        ).model_copy(update=open_items)
        assert complete_approved_draft(asked) is asked

    @pytest.mark.parametrize("result", [_result(), _pending(_ASKED)])
    def test_any_other_status_is_left_alone(self, result: AutoDevResult) -> None:
        assert complete_approved_draft(result) is result


# --- the ticket after the turn --------------------------------------------------

_LAUNCHED = datetime(2026, 11, 18, 12, 0, 0, 500_000, tzinfo=UTC)
_BEFORE = "2026-11-18T11:00:00Z"
_LATER = "2026-11-18T13:00:00Z"


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    """A PLAN run of the queued ``ACM-1`` row, with no turn launched."""
    install_acme_client(tmp_path, monkeypatch)
    task = make_task(stage=Stage.PLAN)
    seed_queue([task])
    return _Run(
        runner=ScriptedCodexRunner(),
        task=task,
        client=get_client(ACME),
        worktree=tmp_path,
        sid="sid",
        sess_name="acme/plan",
        model=None,
        reasoning_effort=None,
    )


def _park(comment_id: str, item: str, created_at: str) -> SnapshotComment:
    body = f"{PARK_HEADER}\n\n1. {item}\n"
    return make_comment(
        comment_id, body=body, created_at=created_at, agent_authored=True
    )


_ANSWERED = _park("old", "Which store?", _BEFORE)
_OWN = _park("new", "Which cache?", _LATER)


def _after(
    run: _Run,
    snapshot: TicketSnapshot | None,
    *,
    server: str | None,
    posted: tuple[str, ...] = (),
    before_comments: tuple[SnapshotComment, ...] = (_ANSWERED,),
) -> tuple[TrackerState, TrackerState]:
    """The state before the turn, and the one after it when *snapshot* is read."""
    target = _McpTarget(server)
    ctx = snapshot_context(run, target)
    before = tracker_state(make_snapshot_from(list(before_comments)), ctx, run.task)
    round_ = _Round(state=before, resume=None, target=target)
    with patch("cw.codex_plan._turn_io.tracker_snapshot", return_value=snapshot):
        return before, post_turn_state(run, round_, posted, _LAUNCHED)


@pytest.mark.parametrize("server", [None, "linear"])
def test_the_turns_own_park_is_never_the_one_it_answered(
    run: _Run, server: str | None
) -> None:
    snapshot = make_snapshot_from([_ANSWERED, _OWN], fetched_at=_LAUNCHED)
    _, after = _after(run, snapshot, server=server)
    assert after.park.ordinal == 1
    assert after.park.item_block(1) == "1. Which store?"
    assert run.posts.friction == []


def test_a_reported_id_is_left_out_whatever_the_tracker_clock_says(run: _Run) -> None:
    own = _park("new", "Which cache?", _BEFORE)
    snapshot = make_snapshot_from([_ANSWERED, own], fetched_at=_LAUNCHED)
    _, after = _after(run, snapshot, server="linear", posted=("new",))
    assert after.park.ordinal == 1
    assert after.park.item_block(1) == "1. Which store?"


@pytest.mark.parametrize("server", [None, "linear"])
def test_with_no_snapshot_the_pre_turn_state_stands(
    run: _Run, server: str | None
) -> None:
    before, after = _after(run, None, server=server)
    assert after is before
    assert run.posts.friction == ([] if server is None else [SNAPSHOT_NOT_REFRESHED])


@pytest.mark.parametrize(
    ("age", "expected"),
    [(timedelta(0), []), (timedelta(seconds=1), [SNAPSHOT_NOT_REFRESHED])],
)
def test_a_snapshot_the_turn_did_not_refresh_is_friction_off_github(
    run: _Run, age: timedelta, expected: list[str]
) -> None:
    """Recorded times are whole seconds, so the launch second itself is fresh."""
    fetched = _LAUNCHED.replace(microsecond=0) - age
    _after(run, make_snapshot_from([_ANSWERED], fetched_at=fetched), server="linear")
    assert run.posts.friction == expected


_RESOLUTIONS = "1: blue\n<!-- auto-dev-preflight-resolutions -->"


@pytest.mark.parametrize(
    ("reported", "github_binds", "linear_binds"),
    [
        ((), True, True),
        (("IC_own",), False, False),
        # Not a node id: on GitHub it cannot be matched, so it holds every grant.
        (("https://example.test/comment/1",), False, True),
    ],
    ids=["none", "node-id", "url"],
)
@pytest.mark.parametrize("server", [None, "linear"])
def test_a_reported_comment_is_claimed_in_the_post_turn_observation(
    run: _Run,
    server: str | None,
    reported: tuple[str, ...],
    github_binds: bool,
    linear_binds: bool,
) -> None:
    """A turn cannot cite its own comment as an operator answer (#4601)."""
    tracker = "github-issues" if server is None else "linear"
    _write_tracker_config(run.client.workspace_path, tracker)
    answer = make_comment("IC_own", body=_RESOLUTIONS, created_at=_LATER)
    snapshot = make_snapshot_from([answer], fetched_at=_LAUNCHED)
    run.posts.add(reported)
    _, after = _after(run, snapshot, server=server)
    bound = [c["id"] for c in after.observation.resolutions_comments]
    binds = github_binds if server is None else linear_binds
    assert bound == (["IC_own"] if binds else [])


_PRIOR = make_comment("IC_prior", body=_RESOLUTIONS, created_at=_BEFORE)
_URL = "https://example.test/comment/1"


def _bound_ids(state: TrackerState) -> list[object]:
    return [c["id"] for c in state.observation.resolutions_comments]


@pytest.mark.parametrize(
    "reported",
    [("IC_prior",), ("IC_own",), (_URL,)],
    ids=["the-bound-comments-id", "own-id", "url"],
)
@pytest.mark.parametrize("server", [None, "linear"])
def test_a_reported_claim_never_unbinds_what_bound_before_the_turn(
    run: _Run, server: str | None, reported: tuple[str, ...]
) -> None:
    """It may still keep the turn's own comment from binding (#4601)."""
    tracker = "github-issues" if server is None else "linear"
    _write_tracker_config(run.client.workspace_path, tracker)
    own = make_comment("IC_own", body=_RESOLUTIONS, created_at=_LATER)
    snapshot = make_snapshot_from([_PRIOR, own], fetched_at=_LAUNCHED)
    run.posts.add(reported)
    _, after = _after(run, snapshot, server=server, before_comments=(_PRIOR,))
    # Off GitHub an id names one comment; on GitHub an unmatched URL holds all.
    own_excluded = reported == ("IC_own",) or (server is None and reported == (_URL,))
    expected = ["IC_prior"] if own_excluded else ["IC_prior", "IC_own"]
    assert _bound_ids(after) == expected
    if not after.observation.held:
        assert after.source.current == f"comment:{expected[-1]}"


@pytest.mark.parametrize("server", [None, "linear"])
def test_a_resolution_deleted_during_the_turn_stays_gone(
    run: _Run, server: str | None
) -> None:
    snapshot = make_snapshot_from([_ANSWERED], fetched_at=_LAUNCHED)
    run.posts.add((_URL,))
    _, after = _after(run, snapshot, server=server, before_comments=(_PRIOR,))
    assert _bound_ids(after) == []


@pytest.mark.parametrize(
    ("newer", "parks"), [(False, False), (True, True)], ids=["bound", "new-mid-turn"]
)
def test_a_reported_url_parks_a_resume_only_for_a_comment_it_holds(
    run: _Run, newer: bool, parks: bool
) -> None:
    """A binding with no system is off GitHub to PLAN, yet the hold applies."""
    tickets = bindings_linear_mcp().tickets
    assert tickets is not None
    bindings = Bindings(tickets=tickets.model_copy(update={"system": None}))
    client = run.client.model_copy(update={"bindings": bindings})
    run = replace(run, client=client)
    applied = make_comment("IC_applied", body=_RESOLUTIONS, created_at=_BEFORE)
    fresh = make_comment("IC_fresh", body=_RESOLUTIONS, created_at=_LATER)
    comments = (applied, _PRIOR, *((fresh,) if newer else ()))
    snapshot = make_snapshot_from(list(comments), fetched_at=_LAUNCHED)
    run.posts.add((_URL,))
    run.book.update(applied="comment:IC_applied")
    _, after = _after(run, snapshot, server="linear", before_comments=(applied, _PRIOR))
    assert after.observation.held
    assert _bound_ids(after) == ["IC_applied", "IC_prior"]
    assert (source_park(run, after) is not None) is parks
