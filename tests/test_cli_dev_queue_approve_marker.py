"""CLI end-to-end: ``cw dev-queue approve`` prints the plan-approved comment.

RFC 0028 D-2 (#4605): ``approve`` records the approval on the row and prints the
audit comment, agent marker included, for the caller to post. It queues nothing
on the outbox and launches no ``gh`` write. ``--post-marker`` is a removed
option that fails before anything is written.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import click
import pytest

from cw.cli.dev_queue._plan_marker import _PLAN_APPROVED_MARKER, _plan_approved_marker
from cw.cli.dev_queue.approve import _bound_fingerprint
from cw.config import dev_queue_file
from cw.events import read_events
from cw.gh import AGENT_COMMENT_MARKER, agent_marked_body
from cw.models import PLAN_APPROVED_FINGERPRINT_KEY, OrchestratorEventType, Stage
from cw.native_daemon import FakeNativeDaemonClient
from tests._cli_review_helpers import _enter_operator_machine
from tests._reconcile_helpers import _mk_routed_session
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.daemon_fakes import _stop_leaves_worker_listed
from tests._shared.outbox_builders import entries_for
from tests._shared.review_builders import (
    _make_finding,
    stub_fetch_plan,
    write_review_verdict_envelope,
)
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    PLAN_PENDING,
    REVIEW_PENDING,
    bound_session_for,
    invoke_dev_queue,
    make_blocked,
    patch_roster,
    queue_row,
    seed_queue,
    write_lane_client,
)
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result

_FP = "a" * 64
_HEAD_SHA = "b" * 40
_HEADING = "Plan-approved comment (audit-only; post it with your tracker's own tool):"


@pytest.fixture(autouse=True)
def _operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    write_lane_client(ACME, tmp_path / "ws")
    patch_roster(monkeypatch, set())
    _enter_operator_machine(monkeypatch, tmp_path)
    # approve_ticket's plan-reviewed check reads the plan-of-record comment;
    # None takes the "re-queue at plan stage" branch without launching gh.
    stub_fetch_plan(
        monkeypatch, None, target="cw.dev_queue.lifecycle.fetch_approved_plan_comment"
    )
    return FakeGhCli().install(monkeypatch)


@pytest.fixture
def gh(_operator: FakeGhCli) -> FakeGhCli:
    return _operator


def _seed_plan(fingerprint: str | None = None) -> None:
    last_result: dict[str, object] = dict(PLAN_PENDING)
    if fingerprint is not None:
        last_result["plan_draft_fingerprint"] = fingerprint
    task = make_blocked(stage=Stage.PLAN)
    seed_queue([task], [bound_session_for(task, last_result=last_result)])


def _seed_plan_with_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FakeNativeDaemonClient:
    """A PLAN row plus a closable routed-result session for the same ticket."""
    daemon = FakeNativeDaemonClient()
    monkeypatch.setattr(
        "cw.cli.routed_orphan_close.get_native_daemon_client", lambda: daemon
    )
    worktree = tmp_path / "wt-orphan"
    orphan = _mk_routed_session(
        "orphan-1", worktree, surface_ref=daemon.seed_live_worker(worktree)
    )
    orphan.client = ACME
    orphan.name = f"{ACME}/auto-dev/{ACME_TICKET}"
    task = make_blocked(stage=Stage.PLAN)
    seed_queue(
        [task], [bound_session_for(task, last_result=dict(PLAN_PENDING)), orphan]
    )
    return daemon


def _approve(*extra: str) -> Result:
    return invoke_dev_queue("approve", ACME_TICKET, "-c", ACME, *extra)


def _printed_comment(fingerprint: str | None) -> str:
    body = agent_marked_body(_plan_approved_marker(fingerprint))
    return f"\n{_HEADING}\n{body}\n"


class TestPlanApprovalPrintsTheComment:
    @pytest.mark.parametrize("system", ["github-issues", "linear"])
    @pytest.mark.parametrize("fingerprint", [None, _FP], ids=["bare", "bound"])
    def test_comment_ends_with_the_agent_marker_and_nothing_is_queued(
        self,
        tmp_path: Path,
        gh: FakeGhCli,
        fingerprint: str | None,
        system: str,
    ) -> None:
        _write_tracker_config(tmp_path / "ws", system)
        _seed_plan(fingerprint)

        result = _approve()

        assert result.exit_code == 0, result.output
        assert result.stdout.endswith(_printed_comment(fingerprint))
        assert result.stdout.rstrip("\n").endswith(AGENT_COMMENT_MARKER)
        assert entries_for(ACME) == []
        assert gh.records == []

    def test_the_row_carries_the_approval(self) -> None:
        _seed_plan(_FP)

        result = _approve()

        assert result.exit_code == 0, result.output
        row = queue_row()
        assert row.plan_approved_at is not None
        assert row.plan_approved_fingerprint == _FP
        assert row.gate_releases == []

    def test_comment_follows_the_resulting_row(self) -> None:
        _seed_plan()

        out = _approve().stdout

        assert out.index("plan not yet quality-reviewed") < out.index("ticket: ")
        assert out.index("ticket: ") < out.index(_HEADING)

    @pytest.mark.usefixtures("instant_routed_roster_polls")
    def test_comment_follows_the_orphan_close_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_plan_with_orphan(tmp_path, monkeypatch)

        result = _approve()

        assert result.exit_code == 0, result.output
        assert "Closed orphaned routed-result session orphan-1" in result.stdout
        assert result.stdout.rstrip().endswith(AGENT_COMMENT_MARKER)

    @pytest.mark.usefixtures("instant_routed_roster_polls")
    def test_a_failed_orphan_close_still_prints_the_comment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        daemon = _seed_plan_with_orphan(tmp_path, monkeypatch)
        _stop_leaves_worker_listed(monkeypatch, daemon)

        result = _approve()

        assert result.exit_code != 0
        assert daemon.stop_calls
        assert "Closed orphaned routed-result session" not in result.stdout
        assert result.stdout.endswith(_printed_comment(None))

    def test_no_tip_names_the_removed_flag(self) -> None:
        _seed_plan()

        assert "--post-marker" not in _approve().output

    def test_malformed_fingerprint_prints_the_bare_marker_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A malformed fingerprint never reaches the comment; the warning reports
        its length, never its value (it could carry ``-->``)."""
        malformed = "x --> <!-- evil"
        _seed_plan(malformed)

        with caplog.at_level(logging.WARNING, logger="cw.dev_queue.approval"):
            result = _approve()

        assert result.exit_code == 0, result.output
        assert result.stdout.endswith(_printed_comment(None))
        assert _PLAN_APPROVED_MARKER in result.stdout
        assert "not a 64-character lowercase hex" in caplog.text
        assert f"got {len(malformed)} characters" in caplog.text
        assert "evil" not in result.output
        assert "evil" not in caplog.text


class TestOtherApprovalsPrintNoComment:
    def test_review_stage(self, gh: FakeGhCli) -> None:
        task = make_blocked(stage=Stage.REVIEW)
        seed_queue([task], [bound_session_for(task, last_result=REVIEW_PENDING)])

        result = _approve()

        assert result.exit_code == 0, result.output
        assert _HEADING not in result.output
        assert AGENT_COMMENT_MARKER not in result.output
        assert entries_for(ACME) == []
        assert gh.records == []

    def test_scope_drift_approval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_head_sha_on_origin",
            lambda *_a, **_kw: (_HEAD_SHA, True),
        )
        task = make_blocked(stage=Stage.IMPL, blocked_reason="plan_scope_drift")
        seed_queue([task])

        result = _approve("--scope-drift", "a.py")

        assert result.exit_code == 0, result.output
        assert _HEADING not in result.output
        assert AGENT_COMMENT_MARKER not in result.output
        assert entries_for(ACME) == []

    def test_must_fix_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = tmp_path / "wt"
        worktree.mkdir()
        write_review_verdict_envelope(
            worktree,
            ticket_id=ACME_TICKET,
            reviewed_sha=_HEAD_SHA,
            must_fix=[_make_finding(file="src/a.py", summary="Bug here")],
        )
        monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: "octocat")
        task = make_blocked(
            stage=Stage.REVIEW,
            blocked_reason="codex_must_fix_findings",
            worktree_path=worktree,
        )
        seed_queue([task])

        result = _approve("--override-must-fix", "--reason", "false positive")

        assert result.exit_code == 0, result.output
        assert _HEADING not in result.output
        assert AGENT_COMMENT_MARKER not in result.output
        assert entries_for(ACME) == []


class TestRemovedPostMarker:
    def test_fails_naming_the_new_behaviour_and_writes_nothing(self) -> None:
        _seed_plan(_FP)
        before = dev_queue_file().read_bytes()

        result = _approve("--post-marker")

        assert result.exit_code == click.UsageError.exit_code
        assert "--post-marker was removed" in result.stderr
        assert "prints the plan-approved comment" in result.stderr
        assert dev_queue_file().read_bytes() == before
        assert read_events(event_types=[OrchestratorEventType.TICKET_APPROVED]) == []
        assert entries_for(ACME) == []

    def test_is_absent_from_help(self) -> None:
        assert "--post-marker" not in invoke_dev_queue("approve", "--help").output


class TestMarkerHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("x --> <!-- evil", None, id="malformed-string"),
            pytest.param("a" * 62, None, id="truncated"),
            pytest.param(None, None, id="none"),
            pytest.param(True, None, id="non-string"),
            pytest.param("b" * 64, "b" * 64, id="well-formed"),
        ],
    )
    def test_bound_fingerprint_guard_holds_independently_of_the_stamp(
        self, raw: str | bool | None, expected: str | None
    ) -> None:
        """#2382 moved the malformed-value rejection upstream into the stamp,
        so this boundary guard is no longer reached by a malformed value
        end-to-end. It still has to hold on its own."""
        assert _bound_fingerprint({PLAN_APPROVED_FINGERPRINT_KEY: raw}) == expected

    @pytest.mark.parametrize(
        ("fingerprint", "expected"),
        [
            pytest.param(_FP, f"<!-- auto-dev-plan-approved: {_FP} -->", id="bound"),
            pytest.param(None, _PLAN_APPROVED_MARKER, id="bare"),
            pytest.param("", _PLAN_APPROVED_MARKER, id="empty"),
            pytest.param("a" * 63, _PLAN_APPROVED_MARKER, id="short"),
            pytest.param("A" * 64, _PLAN_APPROVED_MARKER, id="uppercase"),
            pytest.param("a" * 64 + "\n", _PLAN_APPROVED_MARKER, id="newline"),
            pytest.param("x --> <!-- evil", _PLAN_APPROVED_MARKER, id="malformed"),
        ],
    )
    def test_plan_approved_marker_shapes(
        self, fingerprint: str | None, expected: str
    ) -> None:
        assert _plan_approved_marker(fingerprint) == expected
