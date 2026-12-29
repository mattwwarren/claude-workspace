"""Tests for cw.codex_plan._post: the plan and park comment post (#3060 R9)."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from datetime import date
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._approval import APPROVAL_LINE, has_approval_token
from cw.codex_plan._post import (
    ASSOCIATION_UNKNOWN_HINT,
    PARK_HEADER,
    CommentNotes,
    PlanCommentKind,
    post_plan_comment,
    render_park_comment,
)
from cw.codex_plan._result import stamp_plan_result
from cw.codex_plan._stations import stamp_markers
from cw.dev_queue.lifecycle import _plan_body_signoff_ok
from cw.events import read_events
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import OrchestratorEventType
from cw.models.client import OutboxConfig
from cw.outbox_producer import content_marker
from cw.tracker_post import PART_TEXT_CHARS
from tests._backend_mcp_helpers import codex_tracker_client
from tests._shared.outbox_builders import entries_for
from tests._shared.session_seeding import _make_ticket_task
from tests._tool_fakes import plan_sentinel

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.models import ClientConfig

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

_TICKET = "GEN-7"
_DAY = date(2026, 1, 2)
_PLAN = "## Summary\n\nThe plan.\n\n**Scope tier:** small\n"
_EVENT_TYPES = [
    OrchestratorEventType.REVIEW_VERDICT_COMMENT_POSTED,
    OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED,
    OrchestratorEventType.REVIEW_VERDICT_COMMENT_UNVERIFIED,
]


def _result(tmp_path: Path, **overrides: Any) -> AutoDevResult:
    block = extract_block(plan_sentinel(**overrides))
    assert block is not None
    return stamp_plan_result(json.loads(block), ticket_id=_TICKET, worktree=tmp_path)


def _events() -> list[dict[str, Any]]:
    return [
        {"type": event.type.value, **event.payload}
        for event in read_events(event_types=_EVENT_TYPES)
    ]


def _worktree(tmp_path: Path) -> Path:
    worktree = tmp_path / "wt"
    (worktree / ".cw").mkdir(parents=True, exist_ok=True)
    return worktree


def _post(
    client: ClientConfig,
    worktree: Path,
    text: str,
    *,
    kind: PlanCommentKind = "plan",
    artifact: str = "plan.md",
) -> None:
    artifact_path = worktree / ".cw" / artifact
    artifact_path.write_text(text, encoding="utf-8")
    post_plan_comment(
        task=_make_ticket_task(ticket_id=_TICKET, client=client.name),
        client=client,
        worktree=worktree,
        sid="sess-p",
        text=text,
        artifact_path=artifact_path,
        kind=kind,
    )


def _no_gh(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Make any ``gh`` launch fail the test; the enqueue never shells out."""
    launches: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if argv[0] == "gh":
            launches.append(argv)
        return subprocess.CompletedProcess(argv, 128, b"", b"")

    monkeypatch.setattr("cw.gh._sp.run", _run)
    return launches


class TestEnqueue:
    def test_stamped_plan_enqueues_with_the_plan_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        launches = _no_gh(monkeypatch)
        stamped = stamp_markers(_PLAN, today=_DAY)
        _post(client, worktree, stamped)
        (produced,) = entries_for(client.name, ticket=_TICKET)
        assert produced.entry.producer == "codex-plan"
        assert produced.entry.marker == content_marker("plan", "".join(produced.parts))
        assert produced.entry.operator_authored is False
        (body,) = produced.parts
        assert _plan_body_signoff_ok(body)
        assert AGENT_COMMENT_MARKER not in body
        assert launches == []
        assert _events() == []

    def test_park_enqueues_with_the_park_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        launches = _no_gh(monkeypatch)
        text = f"{PARK_HEADER}\n\nNo open ambiguities or premises.\n"
        _post(client, worktree, text, kind="park", artifact="plan-draft.md")
        (produced,) = entries_for(client.name, ticket=_TICKET)
        assert produced.entry.producer == "codex-plan"
        assert produced.entry.marker == content_marker("park", "".join(produced.parts))
        assert launches == []

    def test_the_prefix_separates_a_plan_from_a_park_of_the_same_text(
        self, tmp_path: Path
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        _post(client, worktree, _PLAN)
        _post(client, worktree, _PLAN, kind="park")
        plan, park = entries_for(client.name, ticket=_TICKET)
        assert plan.entry.marker.startswith("plan-")
        assert park.entry.marker.startswith("park-")
        assert plan.entry.marker.split("-", 1)[1] == park.entry.marker.split("-", 1)[1]
        assert _events() == []

    def test_blocking_enqueues_with_the_blocking_marker(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        text = "## Blocking Review Findings\n\n### Plan Reviewer — MUST_FIX\n\n- x\n"
        _post(client, worktree, text, kind="blocking", artifact="plan-draft.md")
        (produced,) = entries_for(client.name, ticket=_TICKET)
        assert produced.entry.marker == content_marker(
            "blocking", "".join(produced.parts)
        )
        assert not produced.entry.marker.startswith("plan-")

    def test_long_plan_splits_with_markers_in_part_one_only(
        self, tmp_path: Path
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        long_plan = _PLAN + "\n".join(f"- line {i} " + "w" * 80 for i in range(1500))
        stamped = stamp_markers(long_plan, today=_DAY)
        assert len(stamped) > PART_TEXT_CHARS
        _post(client, worktree, stamped)
        (produced,) = entries_for(client.name, ticket=_TICKET)
        parts = produced.parts
        assert len(parts) > 1
        assert "(part 1 of " in parts[0]
        assert _plan_body_signoff_ok(parts[0])
        assert all("plan-spec-reviewed" not in part for part in parts[1:])
        assert all(AGENT_COMMENT_MARKER not in part for part in parts)

    def test_unplannable_text_is_skipped(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch(
            "cw.codex_stage_post.plan_prose_parts", side_effect=ValueError("no plan")
        ):
            _post(client, worktree, _PLAN)
        (event,) = _events()
        assert event["type"] == "review.verdict_comment_skipped"
        assert event["reason"] == "plan_refused"
        assert event["kind"] == "plan"
        assert entries_for(client.name) == []

    def test_a_raised_fault_is_caught(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch("cw.codex_stage_post.enqueue_prose", side_effect=OSError("disk")):
            _post(client, worktree, _PLAN)
        assert _events() == []

    def test_an_enqueue_failure_is_skipped_with_a_null_entry_id(
        self, tmp_path: Path
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch("cw.outbox_producer.enqueue", side_effect=OSError("disk")):
            _post(client, worktree, _PLAN)
        (event,) = _events()
        assert event["type"] == "review.verdict_comment_skipped"
        assert event["reason"] == "outbox_enqueue_failed"
        assert event["entry_id"] is None
        assert event["tracker"] == "github-issues"
        assert event["session_id"] == "sess-p"
        assert event["artifact_path"] == str(worktree / ".cw" / "plan.md")

    def test_a_duplicate_is_skipped_as_already_posted(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        _post(client, worktree, _PLAN)
        _post(client, worktree, _PLAN)
        (produced,) = entries_for(client.name, ticket=_TICKET)
        (event,) = _events()
        assert event["reason"] == "already_posted"
        assert event["entry_id"] == produced.entry.id

    def test_an_enabled_false_client_still_enqueues(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path).model_copy(
            update={"outbox": OutboxConfig(enabled=False)}
        )
        _post(client, _worktree(tmp_path), _PLAN)
        assert len(entries_for(client.name, ticket=_TICKET)) == 1
        assert _events() == []


class TestParkComment:
    def test_ambiguity_park_for_small_plan_does_not_request_approval(
        self, tmp_path: Path
    ) -> None:
        result = _result(
            tmp_path,
            tier="small",
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Which store?"}],
            next_actions=["user_resolve_ambiguities"],
            plan_draft_fingerprint=None,
        )
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT BODY",
            approved_fingerprint=None,
            advisory_findings=[],
        )
        assert "### How to answer" in text
        assert "### Approval requested" not in text

    def test_a_capped_park_carries_its_note_after_the_items(
        self, tmp_path: Path
    ) -> None:
        result = _result(
            tmp_path,
            tier="small",
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Which store?"}],
            next_actions=["user_resolve_ambiguities"],
            plan_draft_fingerprint=None,
        )
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT BODY",
            approved_fingerprint=None,
            advisory_findings=[],
            note="The round cap (2) is reached.",
        )
        items = text.index("1. Which store?")
        note = text.index("### Round blocked\n\nThe round cap (2) is reached.")
        assert items < note < text.index("### How to answer")

    def test_ambiguities_park_comment(self, tmp_path: Path) -> None:
        result = _result(
            tmp_path,
            tier="large",
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Which store?", "recommendation": "(a)"}],
            premises=[{"claim": "The API is stable"}],
            next_actions=["user_resolve_ambiguities"],
            plan_draft_fingerprint=None,
        )
        result = result.model_copy(update={"plan_draft_fingerprint": "d" * 64})
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT BODY",
            approved_fingerprint="e" * 64,
            advisory_findings=["- Plan Reviewer [SHOULD_FIX] tighten it"],
        )
        assert text.startswith(PARK_HEADER)
        assert "1. Which store?" in text
        assert "   - recommendation: (a)" in text
        assert "2. The API is stable" in text
        assert "### How to answer" in text
        assert f"cw dev-queue resolve {_TICKET} -c acme" in text
        assert "### Advisory plan-review findings" in text
        assert "### Approval requested" in text
        assert "d" * 64 in text
        assert "e" * 64 in text
        assert "### Draft plan (unreviewed — context only)\n\nDRAFT BODY" in text
        assert "auto-dev-preflight-resolutions" not in text

    def test_a_park_comment_lists_open_findings_after_the_advisory_section(
        self, tmp_path: Path
    ) -> None:
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        open_line = "- PF-1-a [MUST_FIX gap] Missing test — it breaks (fix: add it)"
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=["- Plan Reviewer [SHOULD_FIX] tighten it"],
            open_findings=[open_line, "- PF-1-b [SHOULD_FIX gap] Second"],
        )
        header = "### Findings still open on the ledger\n\n"
        assert f"{header}{open_line}\n- PF-1-b [SHOULD_FIX gap] Second" in text
        assert (
            text.index("### Advisory plan-review findings")
            < text.index(header)
            < text.index("### Approval requested")
            < text.index("### Draft plan")
        )

    def test_a_park_comment_without_open_findings_has_no_ledger_section(
        self, tmp_path: Path
    ) -> None:
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=[],
        )
        assert "Findings still open on the ledger" not in text
        assert "Advisory run failures" not in text

    def test_a_park_comment_lists_advisory_failures_before_the_approval(
        self, tmp_path: Path
    ) -> None:
        """#4397 R2."""
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        failures = ["- plan_ledger_not_recorded: OSError", "- second"]
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=["- Plan Reviewer [SHOULD_FIX] tighten it"],
            open_findings=["- PF-1-b [SHOULD_FIX gap] Second"],
            advisory_failures=failures,
        )
        section = "### Advisory run failures\n\n" + "\n".join(failures) + "\n\n"
        assert section in text
        assert (
            text.index("### Findings still open on the ledger")
            < text.index(section)
            < text.index("### Approval requested")
        )

    def test_approval_park_without_items(self, tmp_path: Path) -> None:
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=[],
            mismatch=True,
        )
        assert "No open ambiguities or premises." in text
        assert "### How to answer" not in text
        assert "fingerprint mismatch" in text
        assert "approved fingerprint: `none`" in text

    def test_approval_section_names_the_token_and_the_operator_ids(
        self, tmp_path: Path
    ) -> None:
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=[],
        )
        section = text.split("### Approval requested", 1)[1]
        assert APPROVAL_LINE in section
        assert "bindings.tickets.operator_ids" in section
        assert "operator-authority alternate" in section
        assert "not available on the codex PLAN lane" not in section

    def _park(self, tmp_path: Path, notes: CommentNotes, status: str) -> str:
        items = status != "plan_pending_approval"
        result = _result(
            tmp_path,
            tier="large",
            status=status,
            ambiguities=[{"question": "Which store?"}] if items else [],
            next_actions=["user_resolve_ambiguities" if items else "user_approve_plan"],
        )
        return render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=[],
            comments=notes,
        )

    @pytest.mark.parametrize("need_snapshot", [True, False], ids=["other", "github"])
    def test_how_to_answer_says_which_comments_close_an_item(
        self, tmp_path: Path, need_snapshot: bool
    ) -> None:
        notes = CommentNotes(comments_need_snapshot=need_snapshot)
        text = self._park(tmp_path, notes, "ambiguities_pending_resolution")
        section = text.split("### How to answer", 1)[1].split("###", 1)[0]
        assert f"`cw dev-queue resolve {_TICKET} -c acme`" in section
        assert ("no snapshot on the row no comment closes" in section) is need_snapshot
        assert ("owner, member or collaborator" in section) is not need_snapshot
        assert ("binds whoever wrote it" in section) is need_snapshot
        assert "The dev-queue row wins point by point over either." in section
        assert ASSOCIATION_UNKNOWN_HINT not in section
        hinted = dataclasses.replace(notes, body_association_unknown=True)
        text = self._park(tmp_path, hinted, "ambiguities_pending_resolution")
        assert (
            "The ticket body's Pre-flight Resolutions section did not bind: "
            f"{ASSOCIATION_UNKNOWN_HINT}." in text
        )
        assert "auto-dev-preflight-resolutions" not in text

    def test_no_operator_ids_offers_no_comment_approval(self, tmp_path: Path) -> None:
        notes = CommentNotes(comment_path=False, unbound_reason="no_operator_ids")
        section = self._park(tmp_path, notes, "plan_pending_approval").split(
            "### Approval requested", 1
        )[1]
        assert APPROVAL_LINE not in section
        assert "A comment approval counts" not in section
        assert (
            "`bindings.tickets.operator_ids` is empty, so no comment can approve; "
            f"run `cw dev-queue approve {_TICKET} -c acme`." in section
        )

    def test_an_unbound_token_comment_is_explained(self, tmp_path: Path) -> None:
        notes = CommentNotes(unbound_reason="author_not_operator")
        section = self._park(tmp_path, notes, "plan_pending_approval").split(
            "### Approval requested", 1
        )[1]
        assert APPROVAL_LINE in section
        assert (
            "A comment carrying the approval token did not bind: "
            "`author_not_operator`. Check `bindings.tickets.operator_ids`, or run "
            f"`cw dev-queue approve {_TICKET} -c acme`." in section
        )

    def test_the_park_text_never_carries_the_token_as_its_own_line(
        self, tmp_path: Path
    ) -> None:
        """A park that quoted the bare token would approve itself on resume."""
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        text = render_park_comment(
            ticket_id=_TICKET,
            client_name="acme",
            result=result,
            draft_body="DRAFT",
            approved_fingerprint=None,
            advisory_findings=[],
        )
        assert all(line.strip() != APPROVAL_LINE for line in text.splitlines())
        assert has_approval_token(text) is False

    def test_park_post_names_the_draft(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch("cw.outbox_producer.enqueue", side_effect=OSError("disk")):
            _post(
                client,
                worktree,
                "## Pending Verification Scan\n",
                kind="park",
                artifact="plan-draft.md",
            )
        (event,) = _events()
        assert event["artifact_path"] == str(worktree / ".cw" / "plan-draft.md")

    def test_absent_artifact_is_null(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch("cw.outbox_producer.enqueue", side_effect=OSError("disk")):
            post_plan_comment(
                task=_make_ticket_task(ticket_id=_TICKET, client=client.name),
                client=client,
                worktree=worktree,
                sid="sess-p",
                text=_PLAN,
                artifact_path=worktree / ".cw" / "missing.md",
                kind="plan",
            )
        (event,) = _events()
        assert event["artifact_path"] is None

    def test_free_standing_artifact_path_null(self, tmp_path: Path) -> None:
        client = codex_tracker_client(tmp_path)
        worktree = _worktree(tmp_path)
        with patch("cw.outbox_producer.enqueue", side_effect=OSError("disk")):
            post_plan_comment(
                task=_make_ticket_task(ticket_id=_TICKET, client=client.name),
                client=client,
                worktree=worktree,
                sid="sess-p",
                text=_PLAN,
                artifact_path=None,
                kind="plan",
            )
        (event,) = _events()
        assert event["artifact_path"] is None
