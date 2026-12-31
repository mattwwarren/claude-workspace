"""The codex PLAN format re-emit flow (#4247, RFC 0024 D-P8).

A plan that fails only a named mechanical format gate gets one read-only
re-emit turn per dispatch; every gate reruns on the result. Unit-level pins of
the pure helpers live in ``test_stage_verification_plan_gates.py``.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.codex_plan import (
    CODEX_PLAN_ARTIFACT_MISSING,
    CODEX_PLAN_GATE_FAILED,
    PLAN_PENDING_APPROVAL,
)
from cw.codex_plan._reemit import REEMIT_HEADER, render_reemit_prompt
from cw.codex_plan._settle import DEFERRED_STUB
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_review import CODEX_MODEL_CAPACITY
from cw.codex_runner import CodexRunResult
from cw.config import load_state
from cw.dev_queue import load_dev_queue
from cw.dispatch import apply_staged_decision
from cw.models import ClientConfig, Stage
from cw.models.usage import UsageStage
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE, CW_POSTS_RULE
from cw.stage_verification.plan_gates import (
    SCOPE_TIER_LINE_GATE,
    FormatDefects,
    check_scope_tier,
    reemit_rejection,
)
from tests._review_convergence_helpers import codex_audit_fixture
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.plan_round_harness import (
    PLAN,
    REVISED,
)
from tests._shared.plan_round_harness import (
    clean as _clean,
)
from tests._shared.plan_round_harness import (
    must_fix as _must_fix,
)
from tests._shared.plan_round_harness import (
    revision as _revision,
)
from tests._shared.plan_round_harness import (
    revision_calls as _revision_calls,
)
from tests._shared.plan_round_harness import (
    stations as _stations,
)
from tests._tool_fakes import (
    WritingReply,
    plan_sentinel,
    plan_turn_result,
    revise_turn_result,
    stdin_contains,
)
from tests.test_codex_plan_run import (
    LARGE_PLAN,
    PLAN_TURN,
    SMALL_PLAN,
    TICKET,
    _other_tracker,
    _priced_config,
    _with_usage,
    add_stations,
    add_turn,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests._tool_fakes import CodexReply
    from tests.test_codex_plan_run import Harness

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

NO_TIER_SMALL = SMALL_PLAN.replace("**Scope tier:** small\n\n", "")
NO_TIER_LARGE = LARGE_PLAN.replace("**Scope tier:** large\n\n", "")
NO_TIER_PLAN = PLAN.replace("**Scope tier:** small\n\n", "")
REVISED_NO_TIER = REVISED.replace("**Scope tier:** small\n\n", "")
#: The two review stations' prompt headers. The scan prompt also says "You are
#: the ..." in its bindings text, so a bare prefix matches it too.
_STATION_HEADERS = (
    f"You are the {PLAN_REVIEWER}",
    f"You are the {PLAN_SOUNDNESS_REVIEWER}",
)


def _reemit_calls(h: Harness) -> list[dict[str, object]]:
    return [c for c in h.runner.calls if REEMIT_HEADER in str(c["stdin"])]


def _is_station(call: dict[str, object]) -> bool:
    return any(header in str(call["stdin"]) for header in _STATION_HEADERS)


def _station_calls(h: Harness) -> list[dict[str, object]]:
    return [c for c in h.runner.calls if _is_station(c)]


_CAPACITY = CodexRunResult(1, codex_audit_fixture("capacity_turn_failed.jsonl"), "")


def _timed_out(reply: WritingReply) -> WritingReply:
    return replace(reply, result=replace(reply.result, timed_out=True))


def _reemit_reply(h: Harness, text: str, *, returncode: int = 0) -> None:
    h.runner.add(
        stdin_contains(REEMIT_HEADER),
        revise_turn_result(text, returncode=returncode),
    )


def _friction(result_friction: list[str]) -> list[str]:
    return [f for f in result_friction if f.startswith("plan_format_reemit: ")]


def test_a_missing_tier_line_is_re_emitted_and_completes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    _reemit_reply(h, SMALL_PLAN)
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_reemit_calls(h)) == 1
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=scope_tier_line"
    ]
    assert "**Scope tier:** small" in h.plan_md()


def test_a_misformatted_files_heading_is_re_emitted(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, SMALL_PLAN.replace("## Files Modified", "### Files Modified"))
    _reemit_reply(h, SMALL_PLAN)
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_reemit_calls(h)) == 1
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=files_modified_heading"
    ]


def test_the_re_emit_turn_is_read_only_and_names_the_fix(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    _reemit_reply(h, SMALL_PLAN)
    add_stations(h.runner)
    h.run()
    (call,) = _reemit_calls(h)
    stdin = str(call["stdin"])
    assert "## Fix" in stdin
    assert "**Scope tier:** small" in stdin
    assert PLAN_TURN not in stdin
    argv = call["argv"]
    assert isinstance(argv, list)
    assert "--sandbox" not in argv
    assert not any(a.startswith("approval_policy=") for a in argv)


@pytest.mark.parametrize(
    ("tier_lines", "reply_tier_lines"),
    [
        (
            "**Scope tier**: small (3 files)\n**Scope tier:** small\n",
            "**Scope tier:** small (3 files)\n",
        ),
        (
            "**Scope tier:** small - 3 files\n**Scope tier:** small\n"
            "Scope tier: small (4 files)\n",
            "**Scope tier:** small - 3 files\nScope tier: small (4 files)\n",
        ),
    ],
)
def test_the_tier_bullet_requires_every_parenthetical_to_survive(
    tier_lines: str, reply_tier_lines: str
) -> None:
    files = "\n## Files Modified\n\n- src/cw/x.py\n"
    original = tier_lines + files
    reply = reply_tier_lines + files
    defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
    prompt = render_reemit_prompt(
        ticket_id=TICKET,
        client_name="test",
        text=original,
        defects=defects,
        github=True,
    )
    assert (
        "Every parenthetical on a tier line in the current plan must remain on a "
        "tier line, copied unchanged."
    ) in prompt
    assert "do not remove the line carrying the parenthetical" in prompt
    assert reemit_rejection(original, reply, defects) is None
    assert check_scope_tier(reply, "small") is None


def test_the_re_emit_prompt_says_the_session_posts() -> None:
    defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
    prompt = render_reemit_prompt(
        ticket_id=TICKET,
        client_name="test",
        text=NO_TIER_SMALL,
        defects=defects,
        github=True,
    )
    assert CW_POSTS_RULE not in prompt
    assert prompt.count(CODEX_SESSION_POSTS_RULE) == 1
    assert f"cw plan-comment {TICKET} -c test --plan-only" in prompt


def test_every_gate_reruns_after_the_re_emit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    _reemit_reply(h, SMALL_PLAN)
    add_stations(h.runner)
    h.run()
    calls = h.runner.calls
    reemit_at = next(i for i, c in enumerate(calls) if REEMIT_HEADER in str(c["stdin"]))
    station_at = [i for i, c in enumerate(calls) if _is_station(c)]
    assert station_at
    assert min(station_at) > reemit_at


def test_a_re_emitted_large_plan_still_needs_approval(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_LARGE, tier="large")
    _reemit_reply(h, LARGE_PLAN)
    add_stations(h.runner)
    result = h.run()
    assert result.status == PLAN_PENDING_APPROVAL
    assert len(_reemit_calls(h)) == 1


def test_a_re_emitted_plan_still_fails_the_stub_check(
    harness: Callable[..., Harness],
) -> None:
    stub = f"\n## Deferred Premises\n\n- X — {DEFERRED_STUB}\n"
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL + stub, tier="small")
    _reemit_reply(h, SMALL_PLAN + stub)
    add_stations(h.runner)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "deferred_stub_unresolved"
    assert len(_reemit_calls(h)) == 1


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        pytest.param(
            SMALL_PLAN.replace("## Files Modified\n\n- src/cw/widget.py\n\n", ""),
            CODEX_PLAN_GATE_FAILED,
            id="no-files-section",
        ),
        pytest.param(
            SMALL_PLAN.replace("- src/cw/widget.py", "- the widget module"),
            CODEX_PLAN_GATE_FAILED,
            id="path-less-files-section",
        ),
        pytest.param(
            SMALL_PLAN.replace("**Scope tier:** small", "**Scope tier:** large"),
            CODEX_PLAN_GATE_FAILED,
            id="tier-mismatch",
        ),
        pytest.param(
            SMALL_PLAN.replace("**Scope tier:** small", "**Tier:** large"),
            CODEX_PLAN_GATE_FAILED,
            id="other-tier-declared-loosely",
        ),
        pytest.param("", CODEX_PLAN_ARTIFACT_MISSING, id="empty-plan"),
    ],
)
def test_gates_not_on_the_list_get_no_re_emit(
    harness: Callable[..., Harness], plan: str, reason: str
) -> None:
    h = harness()
    add_turn(h.runner, plan, tier="small")
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert _reemit_calls(h) == []


@pytest.mark.parametrize(
    ("turn", "reason"),
    [
        pytest.param(
            CodexRunResult(returncode=0, stdout="", stderr="", output_file_content="{"),
            "no_result_emitted",
            id="no-result",
        ),
        pytest.param(
            plan_turn_result(NO_TIER_SMALL, "nope"),
            "validation_failed",
            id="invalid-sentinel",
        ),
    ],
)
def test_a_sentinel_failure_gets_no_re_emit(
    harness: Callable[..., Harness], turn: CodexReply, reason: str
) -> None:
    h = harness()
    h.runner.add(stdin_contains(PLAN_TURN), turn)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert _reemit_calls(h) == []


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(
            revise_turn_result(SMALL_PLAN.replace("Add the widget.", "Add a gadget.")),
            id="changed-assertion",
        ),
        pytest.param(revise_turn_result("", returncode=3), id="exit-3"),
        pytest.param(
            revise_turn_result(SMALL_PLAN.replace("widget.py", "gadget.py")),
            id="changed-files",
        ),
        pytest.param(
            revise_turn_result(
                SMALL_PLAN.replace("**Scope tier:** small", "**Scope tier:** large")
            ),
            id="flipped-tier",
        ),
        pytest.param(_timed_out(revise_turn_result(SMALL_PLAN)), id="timed-out"),
        pytest.param(
            CodexRunResult(returncode=0, stdout="", stderr="", output_file_content="{"),
            id="bad-document",
        ),
    ],
)
def test_an_unusable_re_emit_keeps_the_original_block(
    harness: Callable[..., Harness], reply: CodexReply
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    h.runner.add(stdin_contains(REEMIT_HEADER), reply)
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_PLAN_GATE_FAILED
    assert "scope_tier_line" in result.blocker.details
    assert "found 0" in result.blocker.details
    assert len(_reemit_calls(h)) == 1
    assert _station_calls(h) == []
    assert not (h.worktree / ".cw" / "plan.md").exists()
    assert any(
        f.startswith("plan_format_reemit: not applied")
        for f in result.friction_highlights
    )


@pytest.mark.parametrize("text", ["", NO_TIER_SMALL, None])
def test_a_re_emit_that_changes_nothing_is_a_missing_artifact(
    harness: Callable[..., Harness], text: str | None
) -> None:
    """#4601: the prior draft is back on disk and the block names the turn."""
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(text))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_PLAN_ARTIFACT_MISSING
    assert "the format re-emit turn left .cw/plan-draft.md" in result.blocker.details
    assert _station_calls(h) == []


def test_a_heading_re_emit_that_changes_nothing_is_a_missing_artifact(
    harness: Callable[..., Harness],
) -> None:
    """#4601: ``artifact_missing`` survives ``repair_revision_headings``."""
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED.replace("## Non-Goals", "## Non-goals")))
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(None))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_PLAN_ARTIFACT_MISSING
    assert "the format re-emit turn" in result.blocker.details
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)


def test_a_capacity_failure_in_the_re_emit_is_retryable(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    h.runner.add(stdin_contains(REEMIT_HEADER), _CAPACITY)
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MODEL_CAPACITY
    assert result.blocker.retry_eligible is True
    assert result.blocker.details.startswith(
        "the format re-emit turn hit a model capacity limit: Selected model"
    )


def test_a_usage_limit_in_the_re_emit_blocks_as_such(
    harness: Callable[..., Harness],
) -> None:
    """#4171: the re-emit turn's usage limit, with codex's message."""
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    h.runner.add(stdin_contains(REEMIT_HEADER), usage_limit_result())
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_usage_limit"
    assert result.blocker.retry_eligible is True
    assert result.blocker.details.startswith(
        f"the format re-emit turn hit a codex usage limit: {USAGE_LIMIT_MESSAGE}"
    )


def test_a_second_re_emit_is_refused(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_PLAN, tier="small")
    _reemit_reply(h, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED_NO_TIER))
    result = h.run()
    assert len(_reemit_calls(h)) == 1
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_PLAN_GATE_FAILED


def test_a_revision_missing_its_tier_line_is_re_emitted(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    _revision(h, revise_turn_result(REVISED_NO_TIER))
    _reemit_reply(h, REVISED)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_reemit_calls(h)) == 1
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=scope_tier_line"
    ]


def test_a_re_emit_that_puts_the_reviewed_plan_back_is_no_revision(
    harness: Callable[..., Harness],
) -> None:
    """#4601: the unchanged check runs on the text left after the format repair."""
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    _revision(h, revise_turn_result(NO_TIER_PLAN))
    _reemit_reply(h, PLAN)
    result = h.run()
    assert len(_reemit_calls(h)) == 1
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_PLAN_ARTIFACT_MISSING
    reviewers = [
        c for c in h.runner.calls if f"You are the {PLAN_REVIEWER}" in str(c["stdin"])
    ]
    assert len(reviewers) == 1
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)


def test_a_revision_with_a_misformatted_heading_is_re_emitted(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    _revision(h, revise_turn_result(REVISED.replace("## Non-Goals", "## Non-goals")))
    _reemit_reply(h, REVISED)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_reemit_calls(h)) == 1
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=working_plan_heading"
    ]


def test_a_revision_with_both_defects_uses_one_re_emit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    revision = REVISED_NO_TIER.replace("## Non-Goals", "## Non-goals")
    _revision(h, revise_turn_result(revision))
    _reemit_reply(h, REVISED)
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_reemit_calls(h)) == 1
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=scope_tier_line,working_plan_heading"
    ]


def test_a_revision_carrying_a_marker_line_is_still_re_emitted(
    harness: Callable[..., Harness],
) -> None:
    """Both sides of the comparison are cleaned, so a reply that drops the marker
    line cw strips anyway is not a content change."""
    marked = REVISED.replace("## Non-Goals", "## Non-goals") + (
        "<!-- plan-spec-reviewed: 2026-11-10 v2 -->\n"
    )
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    _revision(h, revise_turn_result(marked))
    _reemit_reply(h, REVISED)
    result = h.run()
    assert result.status == "stage_complete"
    assert _friction(result.friction_highlights) == [
        "plan_format_reemit: applied gates=working_plan_heading"
    ]


def test_a_station_revision_cannot_spend_a_second_re_emit(
    harness: Callable[..., Harness],
) -> None:
    """The scan spends the budget; a misformatted revision heading then keeps the
    block the revision would have had."""
    h = harness()
    add_turn(h.runner, NO_TIER_PLAN, tier="small")
    _reemit_reply(h, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED.replace("## Non-Goals", "## Non-goals")))
    result = h.run()
    assert len(_reemit_calls(h)) == 1
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert f"blocking findings posted: {PLAN_REVIEWER}" in result.friction_highlights


def test_a_refused_revision_re_emit_keeps_the_original_exit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED.replace("## Non-Goals", "## Non-goals")))
    _reemit_reply(h, REVISED.replace("Add the revised widget.", "Add a gadget."))
    result = h.run()
    assert len(_reemit_calls(h)) == 1
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert f"blocking findings posted: {PLAN_REVIEWER}" in result.friction_highlights
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(PLAN)
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)
    assert h.entries() == []


def test_a_revision_missing_a_section_gets_no_re_emit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED.replace("## Non-Goals\n\n- none\n\n", "")))
    result = h.run()
    assert result.status == "blocked"
    assert len(_revision_calls(h)) == 1
    assert _reemit_calls(h) == []


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_with_usage(revise_turn_result(SMALL_PLAN)), id="applied"),
        pytest.param(_with_usage(revise_turn_result("", returncode=3)), id="rejected"),
    ],
)
def test_re_emit_tokens_are_recorded(
    harness: Callable[..., Harness], reply: CodexReply
) -> None:
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        _with_usage(
            plan_turn_result(
                NO_TIER_SMALL, plan_sentinel(tier="small", ticket_id=TICKET)
            )
        ),
    )
    h.runner.add(stdin_contains(REEMIT_HEADER), reply)
    add_stations(h.runner)
    with patch(
        "cw.codex_driver.resolve_executor_config", return_value=_priced_config()
    ):
        h.run()
    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.by_stage[UsageStage.PLAN].turns == 2


def test_a_re_emitted_run_is_not_charged_unproductive(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, NO_TIER_SMALL, tier="small")
    _reemit_reply(h, SMALL_PLAN)
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    (task,) = load_dev_queue().tasks
    client = ClientConfig(name="test", workspace_path=h.worktree)
    apply_staged_decision(
        task, result.status, result.model_dump(mode="json"), {"test": client}
    )
    assert task.stage == Stage.IMPL
    assert task.unproductive_attempts == 0


#: A ``cw post-comment`` line that posts to the ticket itself, not to part files.
_DIRECT_POST = re.compile(r'^cw post-comment .*--body-file "\$body"$', re.MULTILINE)
_EMIT_ONLY = '--body-file "$body" --emit-only --out-dir "$out"'


def test_an_mcp_target_with_no_tracker_system_never_posts_to_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4601: the read and every posting turn follow the target, not the label."""
    h = harness()
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"}, tracker="")
    add_turn(h.runner, PLAN, tier="small")
    _stations(h, reviewer=[_must_fix(), _clean()])
    _revision(h, revise_turn_result(REVISED_NO_TIER))
    _reemit_reply(h, REVISED)
    h.run()
    prompts = [str(call["stdin"]) for call in h.runner.calls]
    assert len(_revision_calls(h)) == 1
    assert len(_reemit_calls(h)) == 1
    assert len(_station_calls(h)) == 3
    assert len(prompts) == 6
    assert [bool(_DIRECT_POST.search(prompt)) for prompt in prompts] == [False] * 6
    assert [_EMIT_ONLY in prompt for prompt in prompts] == [True] * 6
    scan = prompts[0]
    read_item = re.search(r"^4\. Read the ticket .*$", scan, re.MULTILINE)
    assert read_item is not None
    assert "gh issue view" not in read_item.group()
    assert f"gh issue view {TICKET}" not in scan
    assert "No shell command reaches this tracker." in scan
