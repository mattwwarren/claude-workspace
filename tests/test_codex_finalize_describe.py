"""The codex FINALIZE turn describes the PR and posts its link (#4604).

The harness is ``test_codex_finalize_run.py``'s: a real sandboxed worktree, a
scripted codex runner and a ``gh`` that remembers the PR body cw wrote. cw creates
the PR with a placeholder, then the turn writes the title and description and
posts the link; these tests cover that hand-off and every way it can fail.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.codex_finalize import _run
from cw.codex_finalize._describe import PR_LINK_RECORD_FAILED
from cw.codex_finalize._prompt import (
    BODY_RELATIVE,
    FINALIZE_AUTHORED_PATHS,
    OVERRIDE_RELATIVE,
    TITLE_RELATIVE,
)
from cw.codex_plan._prompt import CLAIMED_IDS_SECTION
from cw.codex_runner import CodexRunResult
from cw.dev_queue import load_dev_queue
from cw.exceptions import CwError
from cw.models import OrchestratorEventType, Stage
from cw.models.gate_release import GateRelease
from cw.models.posted_comment import ClaimedComment
from cw.read_only_guard import TurnOwner
from cw.review_adjudication import REVIEW_ADJUDICATION_HEADING, Adjudication
from cw.stage_verification.finalize_pr import OVERRIDE_HEADING
from cw.stage_verification.finalize_result import (
    DESCRIPTION_PENDING_MARKER,
    REVIEW_MONITOR_EXCLUDE_MARKER,
    has_pending_description,
)
from cw.stage_verification.finalize_review_artifacts import (
    DESCRIPTION_MARKER_GONE,
    DESCRIPTION_NOT_APPLIED,
)
from tests._review_debt_helpers import write_deferred_findings
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.git_repos import git_in
from tests._tool_fakes import (
    FINALIZE_COMMENT_ID,
    GhReply,
    finalize_document,
    stub_prep_pr_finalize,
)
from tests.test_codex_finalize_monitor_marker import _client
from tests.test_codex_finalize_run import (
    _CLEAN,
    BODY,
    BRANCH,
    PR_NUMBER,
    PR_URL,
    TICKET,
    TITLE,
    Harness,
    _arm_names,
    _assert_block,
    _assert_created_unarmed,
    _events,
    _logged_gate,
    _override_script,
    _pr_list,
    _set_head,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["harness"]

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

_POST_STAGE = "stage5_post_create"
_FULL_TITLE = f"{TITLE} (#{TICKET})"
_PERSON = "## By hand\n\nA person wrote this.\n"
_PENDING = (
    f"Closes #{TICKET}\n\n{REVIEW_MONITOR_EXCLUDE_MARKER}\n\n"
    f"{DESCRIPTION_PENDING_MARKER}\n{_run._PENDING_NOTE}\n"
)
_UNARMED = {"number": PR_NUMBER, "url": PR_URL, "base": "main", "auto_merge": False}
_MERGE_VIEW = ("pr", "view", PR_URL, "--json", "mergeable,mergeStateStatus")
_BODY_VIEW = ("pr", "view", PR_URL, "--json", "body,headRefOid")
_SKIP_LINE = "Post nothing: the link to this pull request is already on the ticket."


def _open(h: Harness, body: str) -> Harness:
    """An open PR whose body is *body*: the reuse path."""
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    h.gh.body = body
    return h


def _posted_url() -> str | None:
    (row,) = [t for t in load_dev_queue().tasks if t.ticket_id == TICKET]
    return row.pr_link_posted_url


def _titles(h: Harness) -> list[str | None]:
    return [
        e.argv[e.argv.index("--title") + 1] if "--title" in e.argv else None
        for e in h.edits()
    ]


def _prompt(h: Harness) -> str:
    (call,) = h.turns
    return str(call["stdin"])


def _defer(summary: str = "Helper swallows the error") -> Adjudication:
    return Adjudication(
        severity="SHOULD_FIX",
        file="src/cw/real.py",
        summary=summary,
        outcome="defer",
        rationale="Out of scope",
    )


def _release(recipe: str, stage: Stage) -> GateRelease:
    return GateRelease(
        recipe=recipe,
        from_stage=stage,
        session_id="s-1",
        predicate_snapshot={"files": 3},
        released_at=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
    )


def _defer_ci(h: Harness) -> Harness:
    h.gates.defer(("lint", ("ci-lint",)))
    return h


# --- the order and the create body ---------------------------------------------


def test_the_pr_is_created_then_described_then_armed(
    harness: Callable[..., Harness],
) -> None:
    h = harness().trace()
    h.turn(during=lambda: h.order.append(f"created={len(h.created())}"))
    assert h.run().status == "shipped"
    assert h.order == [
        "run_approval_fence",
        "run_finalize_quality_gates",
        "probe_default",
        "push_ahead",
        "create_pr_for",
        "turn",
        "created=1",
        "run_review_artifacts",
        "run_approval_fence",
        "check_automerge_allowed",
        "arm",
    ]
    assert PR_URL in _prompt(h)
    assert len(h.runner.calls) == 1
    assert _titles(h) == [_FULL_TITLE]
    assert "Adds the widget." in h.gh.body
    assert not has_pending_description(h.gh.body)


def test_the_create_body_is_a_placeholder_with_every_cw_section(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    write_deferred_findings(h.worktree, _defer())
    _override_script(0, json.dumps({"status": "overridden", "reason": "ok by op"}))
    h.turn(override=f"{OVERRIDE_HEADING}\n\nWaived: ok.\n")
    assert h.run().status == "shipped"
    (created,) = h.created()
    assert has_pending_description(created.body_file)
    for part in (
        f"Closes #{TICKET}",
        REVIEW_MONITOR_EXCLUDE_MARKER,
        REVIEW_ADJUDICATION_HEADING,
        "ok by op",
    ):
        assert part in created.body_file
    (edit,) = h.edits()
    assert "ok by op" not in edit.body_file
    order = [
        f"Closes #{TICKET}",
        REVIEW_MONITOR_EXCLUDE_MARKER,
        "Adds the widget.",
        REVIEW_ADJUDICATION_HEADING,
        "Waived: ok.",
    ]
    assert sorted(order, key=edit.body_file.index) == order


@pytest.mark.parametrize(
    ("subjects", "expected"),
    [
        (("chore: x", "fix(cli): y", "feat(api): z"), "fix(cli): y"),
        (("feat: implement #42", "chore: x"), "feat: implement #42"),
        (
            ("fix: address review feedback for #42",),
            "fix: address review feedback for #42",
        ),
        (("fix(review): codex fix cycle",), "fix(review): codex fix cycle"),
        ((), "chore: description pending"),
    ],
)
def test_the_create_title_comes_from_the_branch_commits(
    harness: Callable[..., Harness], subjects: tuple[str, ...], expected: str
) -> None:
    h = harness()
    git_in(h.worktree, "reset", "--hard", "origin/main")
    for subject in subjects:
        git_in(h.worktree, "commit", "--allow-empty", "-m", subject)
    git_in(h.worktree, "push", "--force", "origin", BRANCH)
    head = h.local_head()
    h.gh.head = head
    h.gh.reply(
        *("pr", "view", PR_URL, "--json"),
        "number,url,headRefName,headRefOid,baseRefName,state",
        stdout=json.dumps(
            {
                "number": PR_NUMBER,
                "url": PR_URL,
                "headRefName": BRANCH,
                "headRefOid": head,
                "baseRefName": "main",
                "state": "OPEN",
            }
        ),
    )
    _set_head(h, headRefOid=head)
    h.turn()
    h.run()
    (created,) = h.created()
    title = created.argv[created.argv.index("--title") + 1]
    assert title == f"{expected} (#{TICKET})"


def test_an_unresolved_fork_point_still_gets_a_title() -> None:
    facts = SimpleNamespace(git={"fork_point": ""})
    run: Any = SimpleNamespace(task=SimpleNamespace(ticket_id="ENG-7"))
    state: Any = SimpleNamespace(facts=facts, head="a" * 40)
    assert _run._create_title(run, state) == "chore: description pending"


# --- failures leave the PR unarmed ---------------------------------------------


@pytest.mark.parametrize("reason", ["plan_missing_context", "validation_failed"])
def test_a_reported_blocker_leaves_the_pr_unarmed(
    harness: Callable[..., Harness], reason: str
) -> None:
    h = harness()
    blocker = {"reason": reason, "details": "gh issue view failed"}
    h.turn(finalize_document(status="blocked", blocker=blocker, posted_comment_ids=[]))
    result = h.run()
    _assert_created_unarmed(h, result, reason)
    assert result.blocker is not None
    assert result.blocker.details == "gh issue view failed"
    assert result.post_failure_reason is None
    assert _posted_url() is None


def test_a_blocked_status_without_a_blocker_is_validation_failed(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(finalize_document(status="blocked"))
    result = h.run()
    _assert_created_unarmed(h, result, "validation_failed")
    assert "blocked with no blocker" in str(result.blocker)


def test_a_blocker_on_a_complete_status_still_blocks(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    blocker = {"reason": "validation_failed", "details": "d"}
    h.turn(finalize_document(blocker=blocker))
    _assert_created_unarmed(h, h.run(), "validation_failed")
    assert _posted_url() is None


@pytest.mark.parametrize(
    ("title", "body", "named"),
    [
        (None, BODY, TITLE_RELATIVE),
        (" \n", BODY, TITLE_RELATIVE),
        (TITLE, None, BODY_RELATIVE),
        (TITLE, " \n", BODY_RELATIVE),
        (TITLE, f"{DESCRIPTION_PENDING_MARKER}\n", BODY_RELATIVE),
        (TITLE, f"{REVIEW_ADJUDICATION_HEADING}\n\nonly this\n", BODY_RELATIVE),
    ],
)
def test_missing_text_blocks_and_keeps_the_report(
    harness: Callable[..., Harness],
    title: str | None,
    body: str | None,
    named: Path,
) -> None:
    h = harness()
    h.turn(title=title, body=body)
    result = h.run()
    _assert_created_unarmed(h, result, "validation_failed")
    assert named.as_posix() in str(result.blocker)
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert _posted_url() == PR_URL


def test_files_left_by_an_earlier_turn_are_never_applied(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    for relative in (TITLE_RELATIVE, BODY_RELATIVE, OVERRIDE_RELATIVE):
        (h.worktree / relative).write_text("stale", encoding="utf-8")
    h.turn(title=None, body=None)
    _assert_created_unarmed(h, h.run(), "validation_failed")
    assert not (h.worktree / OVERRIDE_RELATIVE).exists()


def test_a_refused_turn_keeps_its_report_and_applies_nothing(
    harness: Callable[..., Harness],
) -> None:
    """The comment is on the ticket whatever the read-only guard decides."""
    h = harness()
    stray = h.worktree / "stray.txt"
    h.turn(during=lambda: stray.write_text("x", encoding="utf-8"))
    result = h.run()
    _assert_created_unarmed(h, result, "read_only_role_wrote")
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert _posted_url() == PR_URL
    assert has_pending_description(h.gh.body)


def test_a_guard_that_cannot_read_the_checkout_never_launches(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    with patch(
        "cw.read_only_guard._verify.take_snapshot", side_effect=CwError("unreadable")
    ):
        result = h.run()
    _assert_created_unarmed(h, result, "codex_error")
    assert h.runner.calls == []


def test_the_guard_leaves_only_the_description_files_to_the_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    real = TurnOwner.guard
    with patch.object(TurnOwner, "guard", autospec=True, side_effect=real) as guard:
        assert h.run().status == "shipped"
    (call,) = [c for c in guard.call_args_list if c.args[2] == _run.FINALIZE_ROLE]
    assert call.kwargs["authored"] == FINALIZE_AUTHORED_PATHS


def test_a_write_by_a_launch_that_raised_is_a_refusal_with_no_report(
    harness: Callable[..., Harness],
) -> None:
    h = harness()

    def _raise() -> None:
        (h.worktree / "stray.txt").write_text("x", encoding="utf-8")
        message = "launch died"
        raise OSError(message)

    h.turn(during=_raise)
    result = h.run()
    _assert_created_unarmed(h, result, "read_only_role_wrote")
    assert result.posted_comment_ids == []


def test_a_failed_turn_still_stamps_what_it_posted(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(
        result=CodexRunResult(
            returncode=2,
            stdout="",
            stderr="late crash",
            output_file_content=finalize_document(),
        )
    )
    result = h.run()
    _assert_created_unarmed(h, result, "codex_error")
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert _posted_url() == PR_URL


@pytest.mark.parametrize(
    "failed",
    [
        usage_limit_result(),
        CodexRunResult(returncode=2, stdout="", stderr="boom"),
        CodexRunResult(returncode=0, stdout="", stderr="", output_file_content=None),
    ],
    ids=["usage-limit", "codex-error", "no-document"],
)
def test_a_requeue_after_a_failed_turn_describes_the_same_pr_and_arms(
    harness: Callable[..., Harness], failed: CodexRunResult
) -> None:
    h = harness()
    h.turn(result=failed)
    assert h.run().status == "blocked"
    assert h.arm.calls() == []
    _open(h, h.gh.body).reseed().turn()
    result = h.run()
    assert result.status == "shipped"
    assert len(h.created()) == 1
    assert _titles(h) == [_FULL_TITLE]
    assert "arm-automerge" in _arm_names(h)


# --- the text reaches the PR on every later exit --------------------------------


def test_a_deferred_ci_park_carries_the_description(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = _defer_ci(harness(gates=_logged_gate(tmp_path, "lint")))
    h.turn()
    result = h.run()
    _assert_block(result, "awaiting_ci_evidence", stage=_POST_STAGE)
    assert _titles(h) == [_FULL_TITLE]
    assert h.raw()["pr_info"]["auto_merge"] is False


def test_a_mergeability_block_carries_the_description(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    h.gh.reply(*_MERGE_VIEW, returncode=1)
    result = h.run()
    _assert_block(result, "operator_unavailable", stage=_POST_STAGE)
    assert _titles(h) == [_FULL_TITLE]
    assert h.arm.calls() == []


def test_a_fence_park_after_create_carries_the_text_and_the_unarmed_pr(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    h.set_cw("review converge config", _CLEAN)
    stale = GhReply(1, json.dumps({"reason": "commits_after_clean_round"}), "")
    h.set_cw("review converge verify-tip", [GhReply(0, "{}", ""), stale])
    result = h.run()
    assert result.status == "review_pending_approval"
    assert _titles(h) == [_FULL_TITLE]
    assert h.raw()["pr_info"] == _UNARMED
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]


def test_a_failed_write_on_a_park_keeps_the_park_reason(
    harness: Callable[..., Harness],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = _defer_ci(harness(gates=_logged_gate(tmp_path, "lint")))
    h.turn()
    h.gh.reply("pr", "edit", returncode=1, stderr="boom")
    result = h.run()
    _assert_block(result, "awaiting_ci_evidence", stage=_POST_STAGE)
    assert DESCRIPTION_NOT_APPLIED in result.friction_highlights
    assert "PR description not applied" in caplog.text
    assert len(h.edits()) == 1


@pytest.mark.parametrize("reply", [_BODY_VIEW, ("pr", "edit")])
def test_a_description_that_cannot_be_written_never_arms(
    harness: Callable[..., Harness], reply: tuple[str, ...]
) -> None:
    h = harness()
    h.turn()
    h.gh.reply(*reply, returncode=1)
    result = h.run()
    _assert_block(result, "operator_unavailable", stage=_POST_STAGE)
    assert result.blocker is not None
    assert result.blocker.retry_eligible is True
    assert h.arm.calls() == []
    assert h.raw()["pr_info"] == _UNARMED


# --- another writer replaced the placeholder during the turn ----------------------


def _person_writes(h: Harness) -> Callable[[], None]:
    def _write() -> None:
        h.gh.body = _PERSON

    return _write


@pytest.mark.parametrize("path", ["create", "reuse"])
@pytest.mark.parametrize("opt_in", [False, True])
def test_a_marker_removed_during_the_turn_keeps_the_other_text(
    harness: Callable[..., Harness], path: str, opt_in: bool
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=opt_in)
    if path == "reuse":
        _open(h, _PENDING)
    h.turn(during=_person_writes(h))
    result = h.run()
    assert result.status == "shipped"
    assert DESCRIPTION_MARKER_GONE in result.friction_highlights
    assert _titles(h) == ([] if opt_in else [None])
    assert h.gh.body.endswith(_PERSON)
    assert "arm-automerge" in _arm_names(h)


def test_a_marker_removed_before_a_deferred_park_keeps_the_other_text(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = _defer_ci(harness(gates=_logged_gate(tmp_path, "lint")))
    h.turn(during=_person_writes(h))
    result = h.run()
    _assert_block(result, "awaiting_ci_evidence", stage=_POST_STAGE)
    assert DESCRIPTION_MARKER_GONE in result.friction_highlights
    assert DESCRIPTION_NOT_APPLIED not in result.friction_highlights
    assert _titles(h) == [None]
    assert h.gh.body.endswith(_PERSON)


# --- the reuse path ----------------------------------------------------------------


def test_an_unmarked_reuse_runs_no_turn_and_reports_the_unrecorded_link(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), f"{REVIEW_MONITOR_EXCLUDE_MARKER}\n\n{BODY}")
    result = h.run()
    assert result.status == "shipped"
    assert h.runner.calls == []
    assert h.edits() == []
    assert result.posted_comment_ids == []
    assert result.post_failure_reason == (
        "there is no record the PR link was posted, and no FINALIZE turn ran to post it"
    )


def test_an_unmarked_reuse_with_a_recorded_link_reports_nothing(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(task_updates={"pr_link_posted_url": PR_URL}), BODY)
    assert h.run().post_failure_reason is None


def test_a_merged_pr_reports_the_unposted_link_and_runs_no_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("MERGED"))
    result = h.run()
    assert result.status == "shipped"
    assert h.runner.calls == []
    assert result.post_failure_reason == (
        "the PR link was not posted: the pull request was already merged, so no "
        "FINALIZE turn ran"
    )


def test_a_marked_reuse_carries_the_sections_over_and_skips_the_probe(
    harness: Callable[..., Harness],
) -> None:
    sections = (
        f"\n{REVIEW_ADJUDICATION_HEADING}\n\nold finding\n\n"
        f"{OVERRIDE_HEADING}\n\nold waiver\n"
    )
    h = _open(harness(), _PENDING + sections).trace()
    h.turn()
    result = h.run()
    assert result.status == "shipped"
    assert h.created() == []
    assert "probe_default" not in h.order
    assert _titles(h) == [_FULL_TITLE]
    for kept in ("Adds the widget.", "old finding", "old waiver"):
        assert kept in h.gh.body


def test_a_marked_reuse_whose_turn_fails_reports_the_pr_unarmed(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), _PENDING)
    h.turn(result=CodexRunResult(returncode=2, stdout="", stderr="boom"))
    _assert_block(h.run(), "codex_error", stage=_POST_STAGE)
    assert h.raw()["pr_info"] == _UNARMED
    assert h.arm.calls() == []


def test_a_failed_ci_hold_release_on_a_marked_reuse_applies_the_text_first(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), _PENDING)
    h.turn()
    h.arm = stub_prep_pr_finalize(Path.home(), hold_exit=1)
    assert h.run().status == "blocked"
    assert _titles(h) == [_FULL_TITLE]
    assert "arm-automerge" not in _arm_names(h)


def test_an_override_turn_on_an_unmarked_pr_needs_a_title_but_never_applies_it(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), BODY)
    _override_script(0, json.dumps({"status": "overridden", "reason": "op said"}))
    h.turn(title=None)
    _assert_block(h.run(), "validation_failed", stage=_POST_STAGE)
    assert h.edits() == []


def test_an_override_turn_that_writes_no_section_falls_back_to_the_json(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), BODY)
    _override_script(0, json.dumps({"status": "overridden", "reason": "op said"}))
    h.turn()
    result = h.run()
    assert result.status == "shipped"
    assert _titles(h) == [None]
    assert '"reason": "op said"' in h.gh.body
    # The PR never had the marker, so nothing was dropped at the write.
    assert DESCRIPTION_MARKER_GONE not in result.friction_highlights


def test_an_override_file_with_no_override_is_ignored(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(override=f"{OVERRIDE_HEADING}\n\nInvented waiver.\n")
    assert h.run().status == "shipped"
    assert "Invented waiver" not in h.gh.body


def test_a_blocked_unmarked_reuse_leaves_the_pr_and_its_state_alone(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(), BODY)
    h.gh.reply(*_MERGE_VIEW, returncode=1)
    _assert_block(h.run(), "operator_unavailable", stage=_POST_STAGE)
    assert h.edits() == []
    assert "pr_info" not in h.raw()


def test_a_dropped_monitor_marker_is_written_with_the_description(
    harness: Callable[..., Harness],
) -> None:
    """Someone removed the exclude line but left the description pending."""
    h = harness()

    def _drop() -> None:
        h.gh.body = h.gh.body.replace(f"{REVIEW_MONITOR_EXCLUDE_MARKER}\n\n", "")

    h.turn(during=_drop)
    assert h.run().status == "shipped"
    assert REVIEW_MONITOR_EXCLUDE_MARKER in h.gh.body
    assert not has_pending_description(h.gh.body)


# --- the ticket comment --------------------------------------------------------------


def test_the_prompt_tells_the_session_to_read_and_post(
    harness: Callable[..., Harness],
) -> None:
    claim = ClaimedComment(comment_id="IC_old", session_id="s-0", stage=Stage.REVIEW)
    h = harness(task_updates={"posted_comments": [claim]})
    h.turn()
    h.run()
    prompt = _prompt(h)
    assert "## Posting" in prompt
    assert f"The comment's first line is `PR: {PR_URL}`." in prompt
    assert f"=== BEGIN CW-INJECTED: {CLAIMED_IDS_SECTION} ===" in prompt
    assert '"IC_old"' in prompt
    for relative in (TITLE_RELATIVE, BODY_RELATIVE, OVERRIDE_RELATIVE):
        assert relative.as_posix() in prompt


def test_review_releases_reach_the_prompt_and_plan_releases_do_not(
    harness: Callable[..., Harness],
) -> None:
    releases = [_release("plan-gate", Stage.PLAN), _release("rev-gate", Stage.REVIEW)]
    h = harness(task_updates={"gate_releases": releases})
    h.turn()
    h.run()
    assert "- rev-gate, released 2026-12-28T12:00:00+00:00" in _prompt(h)
    assert "plan-gate" not in _prompt(h)


def test_a_recorded_link_is_not_posted_twice(
    harness: Callable[..., Harness],
) -> None:
    h = _open(harness(task_updates={"pr_link_posted_url": PR_URL}), _PENDING)
    h.turn(finalize_document(posted_comment_ids=[]))
    result = h.run()
    assert result.status == "shipped"
    assert _SKIP_LINE in _prompt(h)
    assert result.post_failure_reason is None


def test_a_link_recorded_for_another_pr_is_posted_again(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"pr_link_posted_url": f"{PR_URL}0"})
    h.turn()
    h.run()
    assert _SKIP_LINE not in _prompt(h)
    assert _posted_url() == PR_URL


def test_a_free_text_ticket_posts_nothing_and_reports_no_failure(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"plan_source": "free_text"})
    h.turn(finalize_document(posted_comment_ids=[]))
    result = h.run()
    assert result.status == "shipped"
    assert "This ticket is free text" in _prompt(h)
    assert result.post_failure_reason is None
    assert _posted_url() is None


def test_a_silent_turn_ships_with_a_post_failure(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(finalize_document(posted_comment_ids=[]))
    result = h.run()
    assert result.status == "shipped"
    assert result.post_failure_reason == (
        "the FINALIZE turn reported neither a comment id nor a post failure"
    )
    assert _posted_url() is None


def test_a_reported_post_failure_never_blocks(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(finalize_document(posted_comment_ids=[], post_failure_reason="gh 502"))
    result = h.run()
    assert result.status == "shipped"
    assert result.post_failure_reason == "gh 502"
    assert _posted_url() is None


@pytest.mark.parametrize("error", [CwError("no row"), OSError("disk"), ValueError("x")])
def test_a_link_that_cannot_be_recorded_still_ships(
    harness: Callable[..., Harness],
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    h = harness()
    h.turn()
    with patch("cw.codex_finalize._describe.record_pr_link_posted", side_effect=error):
        result = h.run()
    assert result.status == "shipped"
    assert PR_LINK_RECORD_FAILED in result.friction_highlights
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert "posted PR link not recorded" in caplog.text
    assert "arm-automerge" in _arm_names(h)
    assert _posted_url() is None


def test_cw_posts_no_link_and_reads_no_snapshot_itself(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    assert h.run().status == "shipped"
    assert h.gh_argvs("issue") == []
    quiet = [
        OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED,
        OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED,
        OrchestratorEventType.REVIEW_VERDICT_COMMENT_POSTED,
    ]
    assert _events(quiet) == []


def test_the_sessions_ticket_submission_is_recorded(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    with patch("cw.codex_finalize._describe.ingest_pending") as ingest:
        h.run()
    (call,) = ingest.call_args_list
    assert call.args == (h.worktree,)
    assert call.kwargs["ticket_id"] == TICKET
    assert call.kwargs["allow_fetch"] is True


# --- the later exits keep the report and the unarmed PR ----------------------------


def test_an_arm_refusal_keeps_the_reported_ids(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    h.arm = stub_prep_pr_finalize(Path.home(), arm_exit=1, arm_gh_stderr="refusing: x")
    result = h.run()
    _assert_block(result, "automerge_not_armed", stage=_POST_STAGE)
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert h.raw()["pr_info"] == _UNARMED


def test_a_verify_block_after_the_arm_reports_the_pr_unarmed(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    _set_head(h, autoMergeRequest=None)
    result = h.run()
    assert result.status == "blocked"
    assert "arm-automerge" in _arm_names(h)
    assert h.raw()["pr_info"]["auto_merge"] is False


def test_a_fault_after_create_keeps_the_ids_and_the_unarmed_pr(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    with patch(
        "cw.codex_finalize._ship.run_review_artifacts", side_effect=OSError("disk")
    ):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "unexpected_error"
    assert result.posted_comment_ids == [FINALIZE_COMMENT_ID]
    assert h.raw()["pr_info"] == _UNARMED


def test_a_fault_before_create_reports_no_pr(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    with patch("cw.codex_finalize._run.probe_default", side_effect=OSError("disk")):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "unexpected_error"
    assert "pr_info" not in h.raw()
