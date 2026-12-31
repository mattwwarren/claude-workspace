"""Tests for cw.codex_plan._run: the codex PLAN stage end to end (#3060).

Every run goes through the ``cw codex run --stage plan`` driver core
(``run_codex_plan_stage``) against a ``ScriptedCodexRunner`` and a scripted
``gh``: no real ``codex`` or ``gh`` runs, and the worktree is a ``tmp_path``
git repo with ``.cw/`` excluded.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from freezegun import freeze_time

from cw.auto_dev_result import AutoDevResult
from cw.bindings_block import render_bindings_block
from cw.blocked_result import UNEXPECTED_ERROR
from cw.cli import main
from cw.codex_driver import run_codex_plan_stage
from cw.codex_plan._draft_store import pre_turn_draft_path, save_pre_turn_draft
from cw.codex_plan._plan_record import PLAN_SPEC_FRICTION_PREFIX
from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._prompt import COMMENTS_GRANT_NOTHING_RULE, TICKET_TEXT_MAX_CHARS
from cw.codex_plan._result import PLAN_MD_RELATIVE_PATH
from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._settle import (
    DEFERRED_STUB,
    park_state,
    validate_settlements,
)
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_review import _CODEX_PLAN_BLOCKED_NEXT_ACTIONS
from cw.codex_runner import CodexRunResult
from cw.config import load_state, state_dir
from cw.contract_manifest import RenderError
from cw.dev_queue import load_dev_queue
from cw.dev_queue.lifecycle import _plan_body_signoff_ok
from cw.dispatch import apply_staged_decision
from cw.dispatch.routing.plan_post import approval_breadcrumbs
from cw.events import read_events
from cw.exceptions import CwError, LockTimeoutError
from cw.executor import CodexExecutor
from cw.models import (
    CODEX_BACKEND,
    ClientConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    StageExecutorConfig,
    TicketTask,
)
from cw.models.bindings import Bindings
from cw.models.bindings import Harness as BindingsHarness
from cw.models.operator_resolution import OperatorResolution
from cw.models.orchestrator_config.stage import ModelPrice
from cw.models.posted_comment import ClaimedComment
from cw.models.usage import UsageStage, UsageState, UsageUnavailableReason
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH, compute_plan_draft_fingerprint
from cw.plan_ledger import PlanLedger, read_ledger
from cw.plan_review import (
    ADVISORY_UNUSABLE_PREFIX,
    PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
)
from cw.plan_review._plan_rules import PLAN_RULE_LIST_VERSION
from cw.stage_verification.posted_text import WITHHELD
from cw.ticket_snapshot import SnapshotRefusedError
from cw.tracker import TRACKER_GITHUB_ISSUES, TRACKER_LINEAR
from tests._backend_mcp_helpers import (
    McpStage,
    codex_tracker_client,
    stage_mcp_config,
)
from tests._codex_review_helpers import (
    exclude_cw_dir,
    seed_codex_stage_run,
    switch_branch_write,
)
from tests._git_sandbox import git
from tests._shared.bindings_builders import LINEAR_RENAMED_TOOLS, bindings_linear_mcp
from tests._shared.cli_preflight import (
    _write_project_config_yaml,
    _write_tracker_config,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.outbox_builders import entries_for
from tests._shared.plan_park_builders import settlement_claim
from tests._shared.secret_cut_cases import CUT_LEAK_MARKER, CUT_SECRET_CASES
from tests._shared.ticket_context import (
    issue_api_args,
    issue_envelope_json,
    issue_object_json,
    make_comment,
    make_snapshot_from,
)
from tests._tool_fakes import (
    CodexAnswer,
    CodexReply,
    FakeGhCli,
    ScriptedCodexRunner,
    WritingReply,
    codex_usage_stdout,
    plan_sentinel,
    plan_turn_result,
    revise_turn_result,
    station_findings_doc,
    stdin_contains,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from tests._shared.outbox_builders import ProducedEntry

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

TICKET = "42"
#: Where the park/complete helpers live (split out of ``_run`` in #3464).
_EXITS = "cw.codex_plan._exits"
SID = "sess-1"
NOW = "2026-11-10 12:00:00"
STARTED_AT = "2026-11-10T12:00:00Z"
PLAN_TURN = "Codex PLAN addendum"
OPERATOR_MARKER = "<!-- auto-dev-preflight-resolutions -->"

SMALL_PLAN = (
    "## Summary\n\nAdd the widget.\n\n**Scope tier:** small\n\n"
    "## Files Modified\n\n- src/cw/widget.py\n\n"
    "## Adopted Assumptions\n\n1. **Widgets are blue.** Adopted.\n"
)
LARGE_PLAN = SMALL_PLAN.replace("small", "large")
# The widget plans list the implementation file without its matching test.
MISSING_TEST_RULE = {
    "check": "2",
    "rule_id": "C2.1",
    "rule_evidence": "Files Modified lists src/cw/widget.py without a test file.",
}

_STAGE_EVENTS = [
    OrchestratorEventType.STAGE_ENTERED,
    OrchestratorEventType.STAGE_ERRORED,
    OrchestratorEventType.SESSION_COMPLETED,
]


@dataclass
class Harness:
    """One seeded PLAN run: worktree, scripted codex and gh, and the client."""

    worktree: Path
    runner: ScriptedCodexRunner
    gh: FakeGhCli
    client: ClientConfig | None = None
    comments: list[dict[str, object]] = field(default_factory=list)

    def run(self) -> AutoDevResult:
        if self.client is None:
            run_codex_plan_stage(
                ticket_id=TICKET,
                session_id=SID,
                wall_clock_budget_seconds=None,
                runner=self.runner,
            )
        else:
            with patch("cw.codex_driver.get_client", return_value=self.client):
                run_codex_plan_stage(
                    ticket_id=TICKET,
                    session_id=SID,
                    wall_clock_budget_seconds=None,
                    runner=self.runner,
                )
        return persisted_result()

    @property
    def plan_calls(self) -> list[dict[str, object]]:
        return [c for c in self.runner.calls if PLAN_TURN in str(c["stdin"])]

    def entries(self) -> list[ProducedEntry]:
        """Every outbox entry the run enqueued for the ticket: cw posts none (#4601).

        No ``gh issue comment`` launch may appear either: checked on every read.
        """
        assert not [
            r for r in self.gh.records if list(r.argv[1:3]) == ["issue", "comment"]
        ]
        return entries_for("test", ticket=TICKET)

    def plan_md(self) -> str:
        return (self.worktree / PLAN_MD_RELATIVE_PATH).read_text(encoding="utf-8")

    def draft_path(self) -> Path:
        return self.worktree / PLAN_DRAFT_RELATIVE_PATH


def persisted_result() -> AutoDevResult:
    session = load_state().sessions[0]
    assert session.last_result is not None
    return AutoDevResult.model_validate(session.last_result)


def stage_events() -> list[tuple[str, dict[str, Any], str | None]]:
    return [
        (e.type.value, e.payload, e.correlation_id)
        for e in read_events(event_types=_STAGE_EVENTS)
    ]


def plan_comment_text(h: Harness, *flags: str) -> str:
    """What ``cw plan-comment`` prints in the run's worktree, as a turn runs it."""
    lookup = (
        contextlib.nullcontext()
        if h.client is None
        else patch("cw.cli._context_client.get_client", return_value=h.client)
    )
    found = patch("cw.cli.plan_comment.resolve_task_worktree", return_value=h.worktree)
    with lookup, found, contextlib.chdir(h.worktree):
        printed = CliRunner().invoke(
            main, ["plan-comment", TICKET, "-c", "test", *flags]
        )
    assert printed.exit_code == 0, printed.output
    return printed.stdout


def park_text(h: Harness, *flags: str) -> str:
    """:func:`plan_comment_text`, which must be a park."""
    text = plan_comment_text(h, *flags)
    assert text.startswith(PARK_HEADER)
    return text


def script_gh(
    gh: FakeGhCli, comments: list[dict[str, object]] | None = None
) -> FakeGhCli:
    gh.reply("issue", "view", TICKET, "--json", "body", stdout='{"body": "BODY"}')
    gh.reply(
        "issue",
        "view",
        TICKET,
        "--json",
        "comments",
        stdout=json.dumps({"comments": comments or []}),
    )
    return gh


def add_turn(
    runner: ScriptedCodexRunner,
    plan: str = SMALL_PLAN,
    *,
    tier: str = "small",
    times: int | None = None,
    **sentinel: Any,
) -> ScriptedCodexRunner:
    return runner.add(
        stdin_contains(PLAN_TURN),
        plan_turn_result(plan, plan_sentinel(tier=tier, ticket_id=TICKET, **sentinel)),
        times=times,
    )


def _failed_revision(runner: ScriptedCodexRunner) -> ScriptedCodexRunner:
    """A Plan Reviewer revision whose text fails the Working-plan rule (#3464)."""
    text = SMALL_PLAN.replace("Add the widget.", "Add a widget.")
    return runner.add(stdin_contains(REVISION_HEADER), revise_turn_result(text))


def add_stations(
    runner: ScriptedCodexRunner,
    *,
    reviewer: CodexReply | None = None,
    soundness: CodexReply | None = None,
) -> ScriptedCodexRunner:
    runner.add(
        stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"),
        soundness or station_findings_doc(PLAN_SOUNDNESS_REVIEWER),
    )
    return runner.add(
        stdin_contains(f"You are the {PLAN_REVIEWER}"),
        reviewer or station_findings_doc(PLAN_REVIEWER),
    )


@pytest.fixture
def harness(
    tmp_config_dir: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Harness]:
    """Build a seeded PLAN run; *task_updates* reach the row."""

    def _build(
        *,
        task_updates: Mapping[str, object] | None = None,
        comments: list[dict[str, object]] | None = None,
    ) -> Harness:
        worktree = make_git_repo("wt-plan")
        exclude_cw_dir(worktree)
        seed_codex_stage_run(
            worktree=worktree,
            stage=Stage.PLAN,
            ticket_id=TICKET,
            session_id=SID,
            task_updates=task_updates,
        )
        gh = script_gh(FakeGhCli().install(monkeypatch), comments)
        return Harness(worktree=worktree, runner=ScriptedCodexRunner(), gh=gh)

    del tmp_config_dir
    return _build


# --- completing and pass-through exits ---------------------------------------


@freeze_time(NOW)
def test_small_stage_complete_writes_the_marked_plan(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    assert result.stage_reached == "stage1_plan"
    assert result.ticket_id == TICKET
    plan = h.plan_md()
    assert _plan_body_signoff_ok(plan)
    assert plan.splitlines()[0] == "<!-- plan-spec-reviewed: 2026-11-10 v2 -->"
    assert "Add the widget." in plan
    assert not h.draft_path().exists()
    assert result.plan_draft_fingerprint is not None


@freeze_time(NOW)
def test_a_complete_run_posts_nothing_from_cw_and_reports_the_turns_post(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    reply = plan_turn_result(
        SMALL_PLAN,
        plan_sentinel(ticket_id=TICKET),
        posted_comment_ids=["IC_plan"],
    )
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), reply))
    result = h.run()
    assert result.status == "stage_complete"
    assert h.entries() == []
    assert result.posted_comment_ids == ["IC_plan"]
    assert result.post_failure_reason is None


@freeze_time(NOW)
def test_a_model_written_sign_off_marker_is_discarded(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    forged = "<!-- plan-spec-reviewed: 2020-01-01 v2 -->\n"
    add_stations(add_turn(h.runner, plan=forged + SMALL_PLAN))
    h.run()
    assert "2020-01-01" not in h.plan_md()
    assert h.plan_md().count("plan-spec-reviewed") == 1


@freeze_time(NOW)
def test_small_complete_records_the_stage_events(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    h.run()
    session_name = load_state().sessions[0].name
    assert stage_events() == [
        (
            "stage.entered",
            {
                "session_id": SID,
                "ticket_id": TICKET,
                "client": "test",
                "stage": "s1_plan_generated",
                "prev_stage": "s0_intake",
                "started_at": STARTED_AT,
            },
            TICKET,
        ),
        (
            "stage.entered",
            {
                "session_id": SID,
                "ticket_id": TICKET,
                "client": "test",
                "stage": "s1_plan_reviewed",
                "prev_stage": "s1_plan_generated",
                "started_at": STARTED_AT,
            },
            TICKET,
        ),
        (
            "session.completed",
            {"session_id": SID, "ticket_id": TICKET, "session_name": session_name},
            TICKET,
        ),
    ]


def test_the_turn_is_read_only_with_no_timeout(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = uuid.UUID("12345678123456781234567812345678")
    monkeypatch.setattr("cw.codex_plan._run.uuid.uuid4", lambda: fixed)
    h = harness()
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    argv = call["argv"]
    assert isinstance(argv, list)
    assert not any(a.startswith("approval_policy=") for a in argv)
    assert "--sandbox" not in argv
    assert not any(a.startswith("approval_policy=") for a in argv)
    assert call["timeout"] is None
    assert call["cwd"] == h.worktree
    scratch = state_dir() / "codex-review" / fixed.hex
    assert argv[argv.index("-o") + 1] == str(scratch / "plan-output.json")
    assert not scratch.exists()
    assert not any("enabled_tools" in a for a in argv)


def test_malformed_result_is_blocked_at_stage1_plan(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        CodexRunResult(returncode=0, stdout="", stderr="", output_file_content="{"),
    )
    result = h.run()
    assert result.status == "blocked"
    assert result.stage_reached == "stage1_plan"
    assert result.blocker is not None
    assert result.blocker.reason == "no_result_emitted"
    assert result.next_actions == _CODEX_PLAN_BLOCKED_NEXT_ACTIONS
    kinds = [(t, p.get("stage"), p.get("error_kind")) for t, p, _ in stage_events()]
    assert kinds[0] == ("stage.errored", "s1_plan_generated", "no_result_emitted")


def test_invalid_sentinel_is_validation_failed(harness: Callable[..., Harness]) -> None:
    h = harness()
    h.runner.add(stdin_contains(PLAN_TURN), plan_turn_result(SMALL_PLAN, "nope"))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "validation_failed"
    assert result.blocker.retry_eligible is False


def test_a_park_exit_keeps_the_draft_and_posts_nothing_from_cw(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(
            h.runner,
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert result.ambiguities == [{"question": "Blue or red?"}]
    assert h.draft_path().is_file()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert result.plan_draft_fingerprint is not None
    assert h.entries() == []
    assert "1. Blue or red?" in park_text(h)
    kinds = [(t, p.get("stage")) for t, p, _ in stage_events()]
    assert ("stage.errored", "s1_plan_generated") not in kinds


def test_a_pending_approval_park_posts_nothing_from_cw(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(
            h.runner,
            plan=LARGE_PLAN,
            tier="large",
            status="plan_pending_approval",
            next_actions=["user_decide_plan_approval"],
        )
    )
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert h.entries() == []
    assert "### Approval requested" in park_text(h)


def _spec_roles(result: AutoDevResult) -> list[str]:
    """The role of each ``plan spec:`` friction token, in order (#4246)."""
    return [
        token.removeprefix(PLAN_SPEC_FRICTION_PREFIX).split(" source=")[0]
        for token in result.friction_highlights
        if token.startswith(PLAN_SPEC_FRICTION_PREFIX)
    ]


def test_a_park_exit_records_specs_and_downgrades(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(
            h.runner,
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        ),
        reviewer=station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
    )
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert _spec_roles(result) == [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER]
    downgrades = [
        t
        for t in result.friction_highlights
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]
    assert downgrades == [
        f"{PLAN_RULE_DOWNGRADE_FRICTION_PREFIX}Plan Reviewer finding=0 check=none "
        "rule=none reason=missing MUST_FIX->SHOULD_FIX"
    ]


@freeze_time(NOW)
def test_a_completing_exit_records_each_station_spec(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    assert _spec_roles(result) == [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER]
    assert not [
        t
        for t in result.friction_highlights
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]


def test_park_completes_with_null_fingerprint_when_draft_write_fails(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(
        h.runner,
        plan=LARGE_PLAN,
        tier="large",
        status="plan_pending_approval",
        next_actions=["user_decide_plan_approval"],
    )
    add_stations(h.runner)
    with patch(f"{_EXITS}.write_plan_draft", side_effect=OSError("read-only")):
        result = h.run()
    assert result.status == "plan_pending_approval"
    assert result.plan_draft_fingerprint is None


_OLD_PLAN = "## Summary\n\nOld plan.\n\n**Scope tier:** small\n"


def _seed_plan_md(h: Harness, data: bytes) -> Path:
    path = h.worktree / PLAN_MD_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _plan_md_backups(h: Harness) -> list[Path]:
    path = h.worktree / PLAN_MD_RELATIVE_PATH
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def _replaced_tokens(result: AutoDevResult) -> list[str]:
    return [f for f in result.friction_highlights if f.startswith("plan_md_replaced: ")]


def test_an_existing_plan_is_replaced_backed_up_and_audited(
    harness: Callable[..., Harness],
) -> None:
    """#3498: a completing run after a regress replaces the stale plan."""
    h = harness()
    plan_md_path = _seed_plan_md(h, _OLD_PLAN.encode())
    add_stations(add_turn(h.runner))

    result = h.run()

    assert result.status == "stage_complete"
    new_text = plan_md_path.read_text(encoding="utf-8")
    assert _plan_body_signoff_ok(new_text)
    (backup,) = _plan_md_backups(h)
    assert backup.read_text(encoding="utf-8") == _OLD_PLAN
    old_fp = compute_plan_draft_fingerprint(_OLD_PLAN)
    new_fp = compute_plan_draft_fingerprint(new_text)
    assert _replaced_tokens(result) == [
        f"plan_md_replaced: old={old_fp} new={new_fp} backup=ok"
    ]


def test_an_unreadable_existing_plan_is_still_replaced(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    plan_md_path = _seed_plan_md(h, b"\xff\xfe")
    add_stations(add_turn(h.runner))

    result = h.run()

    assert result.status == "stage_complete"
    assert _plan_body_signoff_ok(plan_md_path.read_text(encoding="utf-8"))
    (token,) = _replaced_tokens(result)
    assert token.startswith("plan_md_replaced: old=unreadable new=")
    assert token.endswith(" backup=ok")


def test_a_station_block_leaves_an_existing_plan_untouched(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    plan_md_path = _seed_plan_md(h, _OLD_PLAN.encode())
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(
            PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
        ),
    )
    _failed_revision(h.runner)

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert plan_md_path.read_bytes() == _OLD_PLAN.encode()
    assert _plan_md_backups(h) == []


def test_a_park_leaves_an_existing_plan_untouched(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    plan_md_path = _seed_plan_md(h, _OLD_PLAN.encode())
    add_stations(
        add_turn(
            h.runner,
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )

    result = h.run()

    assert result.status == "ambiguities_pending_resolution"
    assert plan_md_path.read_bytes() == _OLD_PLAN.encode()
    assert _plan_md_backups(h) == []
    assert _replaced_tokens(result) == []


def test_backup_failure_is_reported_and_does_not_block_replacement(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    plan_md_path = _seed_plan_md(h, _OLD_PLAN.encode())
    add_stations(add_turn(h.runner))

    def _fail(*_args: object, **_kwargs: object) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr("cw.atomic.shutil.copy2", _fail)

    result = h.run()

    assert result.status == "stage_complete"
    assert _plan_body_signoff_ok(plan_md_path.read_text(encoding="utf-8"))
    assert _plan_md_backups(h) == []
    (token,) = _replaced_tokens(result)
    assert token.endswith(" backup=failed")


def test_a_failed_readback_after_replacement_keeps_the_backup(
    harness: Callable[..., Harness],
) -> None:
    """The post-write readback fails after replacement; the backup recovers it."""
    h = harness()
    _seed_plan_md(h, _OLD_PLAN.encode())
    add_stations(add_turn(h.runner))
    checks = iter([True, False])

    with patch(f"{_EXITS}._plan_body_signoff_ok", side_effect=lambda _t: next(checks)):
        result = h.run()

    assert result.blocker is not None
    (backup,) = _plan_md_backups(h)
    assert backup.read_text(encoding="utf-8") == _OLD_PLAN


def test_no_op_passes_through_and_leaves_no_draft(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, status="no_op")
    result = h.run()
    assert result.status == "no_op"
    assert not h.draft_path().exists()
    assert h.entries() == []
    assert entries_for("test") == []
    assert len(h.runner.calls) == 1


def test_model_blocked_passes_through(harness: Callable[..., Harness]) -> None:
    h = harness()
    blocker = {"stage": "stage1_plan", "reason": "plan_ambiguous", "details": "x"}
    add_turn(h.runner, status="blocked", blocker=blocker)
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "plan_ambiguous"
    errored = [p for t, p, _ in stage_events() if t == "stage.errored"]
    assert [p["error_kind"] for p in errored] == ["plan_ambiguous"]
    assert h.entries() == []
    assert entries_for("test") == []


# --- plan decisions ----------------------------------------------------------


def test_plan_decisions_are_recorded_on_the_row(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    result = h.run()
    (task,) = load_dev_queue().tasks
    assert any("Widgets are blue" in c.text for c in task.operator_constraints)
    assert not any(
        f.startswith("plan_decisions_not_recorded") for f in result.friction_highlights
    )


def test_a_recorder_failure_is_a_friction_token(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(
        f"{_EXITS}.record_plan_constraints",
        side_effect=CwError("row not at plan"),
    ):
        result = h.run()
    assert result.status == "stage_complete"
    assert "plan_decisions_not_recorded: row not at plan" in result.friction_highlights


def test_an_unrecorded_cap_is_a_friction_token(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    outcome = {
        "recorded": [],
        "duplicates": 0,
        "unrecorded": [("adopted_assumption", "x")],
        "unrecorded_reason": "cap reached",
    }
    with patch(f"{_EXITS}.record_plan_constraints", return_value=outcome):
        result = h.run()
    assert "plan_decisions_not_recorded: cap reached" in result.friction_highlights


# --- failure paths -----------------------------------------------------------


def test_a_blocking_station_parks_and_keeps_the_draft(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(
            PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
        ),
    )
    _failed_revision(h.runner)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert "MUST_FIX" in result.blocker.details
    assert h.draft_path().is_file()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    events = [(t, p.get("stage"), p.get("error_kind")) for t, p, _ in stage_events()]
    assert events[:2] == [
        ("stage.entered", "s1_plan_generated", None),
        ("stage.errored", "s1_plan_reviewed", "plan_revision_failed"),
    ]


def _on_disk_fingerprint(h: Harness) -> str:
    return compute_plan_draft_fingerprint(h.draft_path().read_text(encoding="utf-8"))


def test_a_station_block_fingerprint_is_the_on_disk_draft(
    harness: Callable[..., Harness],
) -> None:
    """#3526: the blocked fingerprint is read from disk, never re-derived."""
    h = harness()
    leading = (
        "<!-- plan-stage-scan-round: 2 -->\n<!-- plan-stage-settled: A1: ADOPTED -->\n"
    )
    h.draft_path().parent.mkdir(parents=True, exist_ok=True)
    h.draft_path().write_text(leading + "old body\n", encoding="utf-8")
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(
            PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
        ),
    )
    _failed_revision(h.runner)

    result = h.run()

    assert result.blocker is not None
    assert h.draft_path().read_text(encoding="utf-8").startswith(leading)
    assert result.plan_draft_fingerprint == _on_disk_fingerprint(h)


def test_a_stamped_marker_failure_fingerprint_is_the_on_disk_draft(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(f"{_EXITS}._plan_body_signoff_ok", return_value=False):
        result = h.run()
    assert result.blocker is not None
    assert "stamped plan does not carry" in result.blocker.details
    assert result.plan_draft_fingerprint == _on_disk_fingerprint(h)


def test_a_post_write_marker_failure_fingerprint_is_the_on_disk_draft(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    checks = iter([True, False])
    with patch(f"{_EXITS}._plan_body_signoff_ok", side_effect=lambda _t: next(checks)):
        result = h.run()
    assert result.blocker is not None
    assert result.plan_draft_fingerprint == _on_disk_fingerprint(h)


def test_a_completing_draft_write_failure_has_no_fingerprint(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(f"{_EXITS}.write_plan_draft", side_effect=OSError("ro")):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"
    assert result.plan_draft_fingerprint is None


def test_a_gate_failure_blocks_at_generated(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_turn(h.runner, plan="## Summary\n\nNo tier, no files.\n")
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_gate_failed"
    errored = [p for t, p, _ in stage_events() if t == "stage.errored"]
    assert errored[0]["stage"] == "s1_plan_generated"
    assert errored[0]["error_kind"] == "codex_plan_gate_failed"


def test_an_empty_plan_is_artifact_missing(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_turn(h.runner, plan="   ")
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"


def test_a_plan_write_failure_is_artifact_missing(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(f"{_EXITS}.write_plan_md", side_effect=OSError("ro")):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"
    assert result.plan_draft_fingerprint == _on_disk_fingerprint(h)
    errored = [p for t, p, _ in stage_events() if t == "stage.errored"]
    assert errored[0]["stage"] == "s1_plan_reviewed"


def test_an_unmarked_written_plan_is_artifact_missing(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(f"{_EXITS}.stamp_markers", side_effect=lambda text, **_: text):
        result = h.run()
    assert result.blocker is not None
    assert "sign-off markers" in result.blocker.details


def test_a_plan_failing_post_write_verification_is_preserved_on_disk(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    checks = iter([True, False])
    with patch(f"{_EXITS}._plan_body_signoff_ok", side_effect=lambda _t: next(checks)):
        result = h.run()
    assert result.blocker is not None
    assert "does not carry both sign-off markers" in result.blocker.details
    assert (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


def test_a_plan_replaced_after_the_failed_verification_is_left_alone(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    plan_md_path = h.worktree / PLAN_MD_RELATIVE_PATH
    calls = iter([True, False])

    def _verify(_text: str) -> bool:
        ok = next(calls)
        if not ok:
            plan_md_path.write_text("another run's plan", encoding="utf-8")
        return ok

    with patch(f"{_EXITS}._plan_body_signoff_ok", side_effect=_verify):
        result = h.run()
    assert result.blocker is not None
    assert plan_md_path.read_text(encoding="utf-8") == "another run's plan"


def test_a_failed_invalid_plan_is_not_deleted(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    checks = iter([True, False])
    with (
        patch(
            f"{_EXITS}._plan_body_signoff_ok",
            side_effect=lambda _t: next(checks),
        ),
        caplog.at_level("WARNING"),
    ):
        result = h.run()
    assert result.blocker is not None
    assert (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert "invalid artifact cleanup failed" not in caplog.text


def test_an_unexpected_error_completes_and_reverts_the_row(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner)
    with patch(f"{_EXITS}.run_plan_stations", side_effect=OSError("boom")):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == UNEXPECTED_ERROR
    assert result.stage_reached == "stage1_plan"
    assert result.next_actions == _CODEX_PLAN_BLOCKED_NEXT_ACTIONS
    (task,) = load_dev_queue().tasks
    assert task.status is QueueItemStatus.PENDING
    assert not [t for t, _, _ in stage_events() if t == "stage.errored"]


def test_an_event_write_failure_is_swallowed(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch("cw.codex_review_signals.record_event", side_effect=OSError("disk")):
        result = h.run()
    assert result.status == "stage_complete"


def test_prefetch_failure_is_plan_missing_context(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.gh.reply("issue", "view", TICKET, "--json", "body", returncode=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert result.blocker.retry_eligible is True
    assert h.runner.calls == []


def test_no_docs_root_is_plan_missing_context(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "cw.codex_plan._prompt._packaged_commands_dir", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "cw.codex_plan._prompt._checkout_commands_dir", lambda *_a, **_k: None
    )
    h = harness()
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert result.blocker.retry_eligible is False
    assert h.runner.calls == []


def test_a_render_error_is_plan_missing_context(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    with patch(
        "cw.codex_plan._run.render_plan_prompt", side_effect=RenderError("bad doc")
    ):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert "bad doc" in result.blocker.details
    assert h.runner.calls == []


def test_model_capacity_is_the_only_retryable_turn_failure(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    capacity = CodexRunResult(
        returncode=1,
        stdout=(
            '{"type":"turn.failed","error":{"message":'
            '"Selected model is at capacity. Please try a different model."}}\n'
        ),
        stderr="",
    )
    h.runner.add(stdin_contains(PLAN_TURN), capacity)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_model_capacity"
    assert result.blocker.retry_eligible is True


def test_a_nonzero_turn_is_codex_error(harness: Callable[..., Harness]) -> None:
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN), CodexRunResult(returncode=2, stdout="", stderr="x")
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    first = stage_events()[0]
    assert (first[0], first[1]["stage"]) == ("stage.errored", "s1_plan_generated")


def test_a_usage_limit_turn_is_retryable_with_its_message(
    harness: Callable[..., Harness],
) -> None:
    """#4171: the PLAN turn's usage limit blocks as such, with codex's message."""
    h = harness()
    h.runner.add(stdin_contains(PLAN_TURN), usage_limit_result())
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_usage_limit"
    assert result.blocker.retry_eligible is True
    assert result.blocker.details.startswith(
        f"the PLAN turn hit a codex usage limit: {USAGE_LIMIT_MESSAGE}"
    )


def test_a_secret_on_the_plan_turn_stderr_is_redacted(
    harness: Callable[..., Harness],
) -> None:
    """#4171: the PLAN stderr tail is redacted like the other stages'."""
    h = harness()
    stderr = "password = hunter2hunter2"
    h.runner.add(stdin_contains(PLAN_TURN), CodexRunResult(2, "", stderr))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert "hunter2" not in result.blocker.details


@pytest.mark.parametrize(
    ("secret", "marker"),
    [
        pytest.param("password = synthetic-pw", WITHHELD, id="spaced-assignment"),
        *CUT_SECRET_CASES,
    ],
)
def test_a_nonzero_turn_redacts_secrets_in_the_blocker_details(
    harness: Callable[..., Harness], secret: str, marker: str
) -> None:
    # The fake runner leaves stderr raw, exercising the shared turn classifier.
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        CodexRunResult(returncode=2, stdout="", stderr=secret),
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert "synthetic-pw" not in result.blocker.details
    assert CUT_LEAK_MARKER not in result.blocker.details
    assert marker in result.blocker.details


def test_an_approval_sentinel_beside_file_questions_parks_on_them(
    harness: Callable[..., Harness],
) -> None:
    """#4601: a small plan's approval would advance past the posted questions."""
    h = harness()
    asked = {"question": "Which store?"}
    sentinel = plan_sentinel(
        tier="small",
        ticket_id=TICKET,
        status="plan_pending_approval",
        next_actions=["user_approve_plan"],
    )
    h.runner.add(
        stdin_contains(PLAN_TURN),
        plan_turn_result(
            SMALL_PLAN, sentinel, questions={"ambiguities": [asked], "premises": []}
        ),
    )
    add_stations(h.runner)
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert result.ambiguities == [asked]
    (task,) = load_dev_queue().tasks
    client = ClientConfig(name="test", workspace_path=h.worktree)
    apply_staged_decision(
        task, result.status, result.model_dump(mode="json"), {"test": client}
    )
    assert task.stage == Stage.PLAN
    assert task.status == QueueItemStatus.BLOCKED_ON_USER


# --- tracker paths -----------------------------------------------------------


def _other_tracker(
    h: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    servers: dict[str, str] | None,
    tracker: str = TRACKER_LINEAR,
    mcp: McpStage = "enabled",
) -> None:
    client = codex_tracker_client(tmp_path, servers)
    h.client = client.model_copy(update={"name": "test"})
    _write_tracker_config(client.workspace_path, tracker)
    stage_mcp_config(monkeypatch, tmp_path, "codex", mcp)


@pytest.mark.parametrize(
    ("servers", "tracker", "mcp"),
    [
        (None, TRACKER_LINEAR, "enabled"),
        ({"opencode": "linear"}, TRACKER_LINEAR, "enabled"),
        ({"codex": "bad.name"}, TRACKER_LINEAR, "enabled"),
        ({"codex": "linear"}, TRACKER_LINEAR, "absent"),
        ({"codex": "linear"}, TRACKER_LINEAR, "disabled"),
    ],
    ids=[
        "gate-unset",
        "codex-absent",
        "invalid-name",
        "mcp-absent",
        "mcp-disabled",
    ],
)
def test_non_github_tracker_backstop_blocks(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: dict[str, str] | None,
    tracker: str,
    mcp: McpStage,
) -> None:
    h = harness()
    _other_tracker(h, tmp_path, monkeypatch, servers=servers, tracker=tracker, mcp=mcp)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "tracker_mcp_unavailable_pre_dispatch"
    assert result.blocker.retry_eligible is False
    assert h.runner.calls == []


def _assert_no_mcp_override(call: dict[str, object]) -> None:
    """The turn loads the developer's own MCP servers and tools (#4594)."""
    argv = call["argv"]
    assert isinstance(argv, list)
    assert not any("mcp_servers" in a or a.startswith("apps.") for a in argv)


def test_a_tracker_cw_lists_no_tools_for_still_launches(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4594: a configured server is enough; cw needs no tool names for it."""
    h = harness()
    _other_tracker(
        h, tmp_path, monkeypatch, servers={"codex": "linear"}, tracker="jira"
    )
    add_stations(add_turn(h.runner))
    h.runner.add(
        lambda argv, _stdin: "--skip-git-repo-check" in argv,
        CodexRunResult(returncode=1, stdout="", stderr="post refused"),
    )
    h.run()
    (call,) = h.plan_calls
    _assert_no_mcp_override(call)


def test_unknown_mcp_state_fails_open(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness()
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"}, mcp="missing")
    add_stations(add_turn(h.runner))
    h.runner.add(
        lambda argv, _stdin: "--skip-git-repo-check" in argv,
        CodexRunResult(returncode=1, stdout="", stderr="post refused"),
    )
    result = h.run()
    assert result.status == "stage_complete"
    (call,) = h.plan_calls
    _assert_no_mcp_override(call)
    assert "=== BEGIN CW-INJECTED: Ticket ===" not in str(call["stdin"])
    assert not [r for r in h.gh.records if "view" in r.argv]


def test_bound_renamed_tools_reach_the_plan_prompt_not_the_argv(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3703: the turn is told a tickets binding's tool names in its prompt."""
    h = harness()
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
    assert h.client is not None
    h.client = h.client.model_copy(
        update={"bindings": bindings_linear_mcp(tools=LINEAR_RENAMED_TOOLS)}
    )
    add_stations(add_turn(h.runner))
    h.runner.add(
        lambda argv, _stdin: "--skip-git-repo-check" in argv,
        CodexRunResult(returncode=1, stdout="", stderr="post refused"),
    )
    h.run()
    (call,) = h.plan_calls
    _assert_no_mcp_override(call)
    prompt = str(call["stdin"])
    assert "(tool `linear_get_issue`)" in prompt
    assert "(tool `linear_list_comments`)" in prompt
    assert "(tool `get_issue`)" not in prompt


def test_github_tracker_with_codex_mcp_binding_uses_the_gh_path(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness()
    _other_tracker(
        h,
        tmp_path,
        monkeypatch,
        servers={"codex": "linear"},
        tracker=TRACKER_GITHUB_ISSUES,
    )
    assert h.client is not None
    h.client = h.client.model_copy(
        update={
            "bindings": Bindings.model_validate(
                {
                    "tickets": {
                        "system": TRACKER_GITHUB_ISSUES,
                        "mcp": {
                            "codex": {
                                "server": "linear",
                                "tools": {
                                    "get": "github_get_issue",
                                    "list_comments": "github_list_comments",
                                },
                            }
                        },
                    }
                }
            )
        }
    )
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    argv = call["argv"]
    assert isinstance(argv, list)
    assert not any("enabled_tools" in a for a in argv)
    assert [r for r in h.gh.records if r.argv[-1] == "body"]


def test_legacy_gate_on_github_tracker_stays_on_github_path(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover tracker_mcp_gate on a GitHub client is inert, not a block (#3703)."""
    h = harness()
    _other_tracker(
        h,
        tmp_path,
        monkeypatch,
        servers={"codex": "linear"},
        tracker=TRACKER_GITHUB_ISSUES,
    )
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    (call,) = h.plan_calls
    argv = call["argv"]
    assert isinstance(argv, list)
    assert not any("enabled_tools" in a for a in argv)


def test_legacy_gate_on_linear_tracker_targets_codex_mcp(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness()
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
    add_stations(add_turn(h.runner))
    h.runner.add(
        lambda argv, _stdin: "--skip-git-repo-check" in argv,
        CodexRunResult(returncode=1, stdout="", stderr="post refused"),
    )
    h.run()
    (call,) = h.plan_calls
    _assert_no_mcp_override(call)
    assert not [r for r in h.gh.records if r.argv[-1] == "body"]


_CLAIMED_ID = "8c5f2c1e-4b0a-4b7a-9a3e-2f1d6c0e9b11"


@pytest.mark.parametrize("claimed", [(_CLAIMED_ID,), ()], ids=["claimed", "none"])
def test_linear_plan_prompt_names_the_claimed_comment_ids(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claimed: tuple[str, ...],
) -> None:
    """Off GitHub the turn reads comments itself, so cw lists the claims (#4598)."""
    claims = [
        ClaimedComment(comment_id=i, session_id="sess-poster", stage=Stage.PLAN)
        for i in claimed
    ]
    h = harness(task_updates={"posted_comments": claims})
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
    add_stations(add_turn(h.runner))
    h.runner.add(
        lambda argv, _stdin: "--skip-git-repo-check" in argv,
        CodexRunResult(returncode=1, stdout="", stderr="post refused"),
    )
    h.run()
    (call,) = h.plan_calls
    prompt = str(call["stdin"])
    present = bool(claimed)
    assert ("=== BEGIN CW-INJECTED: Reported comment ids ===" in prompt) is present
    assert (f'- "{_CLAIMED_ID}"' in prompt) is present
    assert ("counts as agent analysis for grants" in prompt) is present
    assert ("cannot resolve or answer an item, or approve" in prompt) is present


@pytest.mark.parametrize("tracker", [TRACKER_GITHUB_ISSUES, None, ""])
def test_github_and_unset_launch_with_no_mcp_tool(
    harness: Callable[..., Harness], tracker: str | None
) -> None:
    h = harness()
    if tracker == "":
        _write_project_config_yaml(
            h.worktree, 'tracking:\n  primary:\n    system: ""\n'
        )
    elif tracker is not None:
        _write_tracker_config(h.worktree, tracker)
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    argv = call["argv"]
    assert isinstance(argv, list)
    assert not any("enabled_tools" in a for a in argv)
    assert "=== BEGIN CW-INJECTED: Ticket ===" not in str(call["stdin"])


@pytest.mark.parametrize("tracker", [None, ""])
def test_an_unset_tracker_prompt_reads_and_posts_on_github(
    harness: Callable[..., Harness], tracker: str | None
) -> None:
    """One read path, one snapshot submission, no instruction to block (#4601)."""
    h = harness()
    if tracker == "":
        _write_project_config_yaml(
            h.worktree, 'tracking:\n  primary:\n    system: ""\n'
        )
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    prompt = str(call["stdin"])
    assert "Tracker unknown" not in prompt
    assert f"`gh issue view {TICKET} --json title,body,comments,url`" in prompt
    assert "When the tracker is GitHub, or unset:" in prompt
    assert f'cw post-comment {TICKET} -c test --body-file "$body"\n' in prompt
    assert "On a tracker other than GitHub, and on an unset one" in prompt
    assert (
        "on any tracker other than GitHub, and on an unset one, add `--from-json -`"
        in prompt
    )


def _preflight_context_block(h: Harness, stage: Stage) -> str:
    """The ``bindings_block`` codex pre-flight writes into ``cw-context.json``.

    The optional-binary guard hides ``codex``, so nothing launches.
    """
    executor = CodexExecutor(config=StageExecutorConfig(backend=CODEX_BACKEND))
    executor.spawn(
        stage=stage,
        task=TicketTask(ticket_id=TICKET, client="test", stage=stage),
        worktree=h.worktree,
        client=ClientConfig(name="test", workspace_path=h.worktree),
    )
    context = h.worktree / ".claude" / "cw-context.json"
    return str(json.loads(context.read_text(encoding="utf-8"))["bindings_block"])


def test_an_unset_tracker_context_block_is_the_plan_prompts(
    harness: Callable[..., Harness],
) -> None:
    """The turn reads both, so neither may say to block while the other reads."""
    h = harness()
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    block = _preflight_context_block(h, Stage.PLAN)
    assert "Tracker unknown" not in block
    assert block in str(call["stdin"])


def test_an_unset_tracker_impl_context_block_reads_through_gh(
    harness: Callable[..., Harness],
) -> None:
    """#4602: codex IMPL reads an unset tracker on GitHub, as codex PLAN does."""
    block = _preflight_context_block(harness(), Stage.IMPL)
    assert block == render_bindings_block(
        Bindings(), BindingsHarness.CODEX, ticket_id=TICKET, unset_reads_gh=True
    )


def test_an_unset_tracker_review_context_block_reads_through_gh(
    harness: Callable[..., Harness],
) -> None:
    """#4603: a codex REVIEW session reads an unset tracker on GitHub too."""
    block = _preflight_context_block(harness(), Stage.REVIEW)
    assert block == render_bindings_block(
        Bindings(), BindingsHarness.CODEX, ticket_id=TICKET, unset_reads_gh=True
    )


def test_an_unset_tracker_finalize_context_block_is_unchanged(
    harness: Callable[..., Harness],
) -> None:
    block = _preflight_context_block(harness(), Stage.FINALIZE)
    assert block == render_bindings_block(
        Bindings(), BindingsHarness.CODEX, ticket_id=TICKET
    )


# --- run-time delivery of operator resolutions --------------------------------


def test_row_delivered_resolutions_are_read_from_cw_context(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    context = h.worktree / ".claude" / "cw-context.json"
    context.parent.mkdir(parents=True, exist_ok=True)
    context.write_text(
        json.dumps({"queue_metadata": {"operator_resolutions": "1. Use blue."}}),
        encoding="utf-8",
    )
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    (call,) = h.plan_calls
    assert ".claude/cw-context.json" in str(call["stdin"])


_HARDENING = f"## Pre-flight Resolutions\n\n1. Use blue.\n\n{OPERATOR_MARKER}"
_ROW = OperatorResolution(
    text="use red", recorded_at=datetime(2026, 11, 9, tzinfo=UTC), actor="o", round=1
)
_UNREAD_LINE = (
    "preflight-resolutions-unread: no ticket snapshot; no ticket comment or body "
    "section binds this turn"
)


def _resolutions_section(h: Harness) -> str:
    """What binds, from the one scan prompt's section, which a fixed rule ends."""
    (call,) = h.plan_calls
    name = "CW-INJECTED: Binding pre-flight resolutions ==="
    section = str(call["stdin"]).split(f"=== BEGIN {name}\n", 1)[1]
    text = section.split(f"\n=== END {name}", 1)[0]
    rule = f"\n\n{COMMENTS_GRANT_NOTHING_RULE}"
    assert text.endswith(rule)
    return text.removesuffix(rule)


def _hardened(
    h: Harness,
    *,
    comment: str | None = _HARDENING,
    body: str = "BODY",
    comment_association: str = "OWNER",
    recorded: bool = True,
) -> Harness:
    """A GitHub ticket whose snapshot and prefetch carry *comment* and *body*."""
    envelope = json.loads(
        issue_envelope_json(
            [("IC_A", comment, "2026-11-10T00:00:00Z")] if comment else [], body=body
        )
    )
    for entry in envelope["comments"]:
        entry["authorAssociation"] = comment_association
    view = ("issue", "view", TICKET, "--json")
    h.gh.reply(*view, "body", stdout=json.dumps({"body": body}))
    comments = json.dumps({"comments": envelope["comments"]})
    h.gh.reply(*view, "comments", stdout=comments)
    if recorded:
        h.gh.reply(*view, "title,body,url,comments", stdout=json.dumps(envelope))
        h.gh.reply(*issue_api_args(TICKET), stdout=issue_object_json())
    return h


@pytest.mark.parametrize("rows", [[], [_ROW]], ids=["alone", "with-a-row"])
def test_comment_channel_resolutions_reach_the_prompt(
    harness: Callable[..., Harness], rows: list[OperatorResolution]
) -> None:
    h = _hardened(harness(task_updates={"operator_resolutions": rows}))
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    section = _resolutions_section(h)
    assert section.startswith(_HARDENING)
    assert ("- Round 1: use red" in section) is bool(rows)
    assert ("win point by point" in section) is bool(rows)


def test_a_trusted_body_section_reaches_the_prompt(
    harness: Callable[..., Harness],
) -> None:
    h = _hardened(harness(), body=f"# T\n\n{_HARDENING}\n\ntail")
    add_stations(add_turn(h.runner))
    h.run()
    assert _resolutions_section(h) == _HARDENING


def test_an_untrusted_author_binds_nothing_and_says_so(
    harness: Callable[..., Harness],
) -> None:
    h = _hardened(harness(), comment_association="NONE")
    add_stations(add_turn(h.runner))
    result = h.run()
    assert _resolutions_section(h) == "None: no pre-flight resolution binds this turn."
    assert (
        "preflight-resolutions-unbound: IC_A reason=author_untrusted"
        in result.friction_highlights
    )


@pytest.mark.parametrize("rows", [[], [_ROW]], ids=["alone", "with-a-row"])
def test_an_unread_snapshot_without_a_marker_scans_and_says_nothing_was_read(
    harness: Callable[..., Harness], rows: list[OperatorResolution]
) -> None:
    h = harness(task_updates={"operator_resolutions": rows})
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    unread = (
        "cw could not read a ticket snapshot: no ticket comment or body section binds "
        "this turn."
    )
    expected = f"- Round 1: use red\n\n{unread}" if rows else unread
    assert _resolutions_section(h) == expected
    assert _UNREAD_LINE in result.friction_highlights


@pytest.mark.parametrize("rows", [[], [_ROW]], ids=["alone", "with-a-row"])
@pytest.mark.parametrize("where", ["comment", "body", "dropped-comment"])
def test_an_unrecorded_snapshot_of_a_marked_ticket_parks(
    harness: Callable[..., Harness], where: str, rows: list[OperatorResolution]
) -> None:
    """The marker counts wherever it is, a comment the size cap drops included."""
    h = harness(task_updates={"operator_resolutions": rows})
    if where == "body":
        _hardened(h, comment=None, body=_HARDENING, recorded=False)
    else:
        size = TICKET_TEXT_MAX_CHARS if where == "dropped-comment" else 0
        _hardened(h, comment=_HARDENING + "x" * size, recorded=False)
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert result.blocker.retry_eligible is True
    assert "could not record a ticket snapshot" in result.blocker.details
    assert "ticket snapshot not recorded" in result.blocker.details
    assert h.runner.calls == []
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert not h.draft_path().exists()


_PRICE = ModelPrice(
    input_usd_per_mtok=1.0, cached_input_usd_per_mtok=0.5, output_usd_per_mtok=2.0
)
_USAGE_STDOUT = codex_usage_stdout(input_tokens=1000, output_tokens=100)


def _priced_config() -> StageExecutorConfig:
    return StageExecutorConfig(
        backend="codex", model="gpt-x", model_prices={"gpt-x": _PRICE}
    )


def _with_usage(reply: CodexAnswer) -> CodexAnswer:
    if isinstance(reply, WritingReply):
        return replace(reply, result=replace(reply.result, stdout=_USAGE_STDOUT))
    return replace(reply, stdout=_USAGE_STDOUT)


@freeze_time(NOW)
def test_recorded_usage_is_persisted_by_stage_and_model(
    harness: Callable[..., Harness],
) -> None:
    """#3063: the PLAN turn and both stations record under the configured model."""
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        _with_usage(
            plan_turn_result(SMALL_PLAN, plan_sentinel(tier="small", ticket_id=TICKET))
        ),
    )
    add_stations(
        h.runner,
        reviewer=_with_usage(station_findings_doc(PLAN_REVIEWER)),
        soundness=_with_usage(station_findings_doc(PLAN_SOUNDNESS_REVIEWER)),
    )
    with patch(
        "cw.codex_driver.resolve_executor_config", return_value=_priced_config()
    ):
        result = h.run()

    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.state is UsageState.RECORDED
    assert set(session.usage.by_stage) == {UsageStage.PLAN, UsageStage.PLAN_STATION}
    assert session.usage.by_stage[UsageStage.PLAN_STATION].turns == 2
    assert list(session.usage.by_model) == ["gpt-x"]
    assert session.cost_breakdown == pytest.approx({"gpt-x": 3 * 0.0012})
    assert not [
        f for f in result.friction_highlights if f.startswith("usage_unavailable")
    ]


@freeze_time(NOW)
def test_no_price_map_records_tokens_without_a_cost_breakdown(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        _with_usage(
            plan_turn_result(SMALL_PLAN, plan_sentinel(tier="small", ticket_id=TICKET))
        ),
    )
    add_stations(
        h.runner,
        reviewer=_with_usage(station_findings_doc(PLAN_REVIEWER)),
        soundness=_with_usage(station_findings_doc(PLAN_SOUNDNESS_REVIEWER)),
    )
    h.run()

    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.state is UsageState.RECORDED
    assert session.cost_breakdown is None


@freeze_time(NOW)
def test_a_turn_without_usage_is_unavailable_with_a_friction_token(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with caplog.at_level("WARNING", logger="cw.codex_usage"):
        result = h.run()

    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.state is UsageState.UNAVAILABLE
    assert session.usage.unavailable_reason is UsageUnavailableReason.NO_OUTPUT
    assert [m for m in caplog.messages if "role=plan " in m]
    assert any(f.startswith("usage_unavailable: ") for f in result.friction_highlights)


# --- the read-only turn guard (#4249) ----------------------------------------


def _writing(repo: Path, reply: CodexAnswer) -> Callable[..., CodexAnswer]:
    def _reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        (repo / "stray.txt").write_text("wrote\n", encoding="utf-8")
        return reply

    return _reply


def _refusal_events() -> list[tuple[dict[str, Any], str | None]]:
    return [
        (e.payload, e.correlation_id)
        for e in read_events(event_types=[OrchestratorEventType.READ_ONLY_ROLE_REFUSED])
    ]


def test_a_plan_turn_that_writes_blocks_and_is_restored(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    reply = plan_turn_result(SMALL_PLAN, plan_sentinel(tier="small", ticket_id=TICKET))
    h.runner.add(stdin_contains(PLAN_TURN), _writing(h.worktree, reply))

    result = h.run()

    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "read_only_role_wrote"
    assert result.blocker.retry_eligible is False
    assert "stray.txt" in result.blocker.details
    assert not (h.worktree / "stray.txt").exists()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    [(payload, correlation)] = _refusal_events()
    assert correlation == TICKET
    assert payload["role"] == "codex-plan"


_PARK_TURN: dict[str, Any] = {
    "status": "ambiguities_pending_resolution",
    "ambiguities": [{"question": "Blue or red?"}],
    "next_actions": ["user_resolve_ambiguities"],
}
_RESTORED_TOKEN = f"{PLAN_STATION_WRITE_RESTORED_PREFIX}{PLAN_REVIEWER}"


def _switching(repo: Path, reply: CodexAnswer) -> Callable[..., CodexAnswer]:
    """A station whose write the guard cannot restore."""

    def _reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        switch_branch_write(repo)
        return reply

    return _reply


def test_an_advisory_station_write_that_is_restored_keeps_the_park(
    harness: Callable[..., Harness],
) -> None:
    """#4397 R7: restored, so the run parks and records the reverted write."""
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=_writing(h.worktree, station_findings_doc(PLAN_REVIEWER)),
    )

    result = h.run()

    assert result.status == "ambiguities_pending_resolution"
    assert result.friction_highlights.count(_RESTORED_TOKEN) == 1
    assert not (h.worktree / "stray.txt").exists()
    [(payload, correlation)] = _refusal_events()
    assert correlation == TICKET
    assert payload["role"] == PLAN_REVIEWER


def test_an_advisory_station_write_that_is_not_restored_blocks_the_park(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=_switching(h.worktree, station_findings_doc(PLAN_REVIEWER)),
    )

    result = h.run()

    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "read_only_role_wrote"
    assert result.blocker.retry_eligible is False
    assert _RESTORED_TOKEN not in result.friction_highlights
    assert h.entries() == []
    [(payload, correlation)] = _refusal_events()
    assert correlation == TICKET
    assert payload["role"] == PLAN_REVIEWER


def test_a_restored_write_is_still_recorded_when_soundness_then_blocks(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=_writing(h.worktree, station_findings_doc(PLAN_REVIEWER)),
        soundness=_switching(h.worktree, station_findings_doc(PLAN_SOUNDNESS_REVIEWER)),
    )

    result = h.run()

    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "read_only_role_wrote"
    assert result.friction_highlights.count(_RESTORED_TOKEN) == 1
    assert h.entries() == []


# --- findings ledger (#4245) -------------------------------------------------

_UNTRUSTED_DIGEST = "a" * 64
_STUB_PLAN = SMALL_PLAN + f"\n## Deferred Premises\n\n- X holds — {DEFERRED_STUB}\n"


def _ledger_row() -> TicketTask:
    (task,) = [t for t in load_dev_queue().tasks if t.ticket_id == TICKET]
    return task


def _ledger() -> PlanLedger:
    ledger = read_ledger(_ledger_row())
    assert ledger is not None
    return ledger


def _not_recorded(result: AutoDevResult) -> list[str]:
    return [
        t
        for t in result.friction_highlights
        if t.startswith(PLAN_LEDGER_NOT_RECORDED_PREFIX)
    ]


def _write_fails(*_args: object, **_kwargs: object) -> str:
    msg = "disk full"
    raise OSError(msg)


def _lock_times_out(*_args: object, **_kwargs: object) -> None:
    msg = "dev_queue lock timed out"
    raise LockTimeoutError(
        msg, lock_name="dev_queue", lock_path=state_dir() / "q.lock", waited_s=1.0
    )


@freeze_time(NOW)
def test_a_completing_run_records_and_completes_the_ledger(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
    )
    result = h.run()
    assert result.status == "stage_complete"
    assert _ledger_row().plan_ledger_digest is not None
    ledger = _ledger()
    assert ledger.completed
    assert ledger.reviewed
    (finding,) = ledger.findings
    assert finding.station == PLAN_REVIEWER
    assert not _not_recorded(result)


def test_a_park_records_the_reviewer_findings(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
        soundness=station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="NIT"),
    )
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert result.plan_draft_fingerprint is not None
    ledger = _ledger()
    assert ledger.covers(result.plan_draft_fingerprint)
    assert not ledger.completed
    assert [f.station for f in ledger.findings] == [PLAN_REVIEWER]


def test_a_failed_reviewer_turn_writes_no_ledger(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=CodexRunResult(returncode=2, stdout="", stderr="boom"),
    )
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert _ledger_row().plan_ledger_digest is None
    assert not _not_recorded(result)


def test_a_park_records_the_p2_classification(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner, **_PARK_TURN),
        reviewer=station_findings_doc(
            PLAN_REVIEWER, severity="MUST_FIX", plan_fields={"kind": "decision"}
        ),
    )
    h.run()
    (finding,) = _ledger().findings
    assert finding.kind == "decision"
    assert finding.original_severity == "MUST_FIX"
    assert finding.effective_severity == "SHOULD_FIX"
    assert finding.rule_list_version == PLAN_RULE_LIST_VERSION


def test_a_binding_must_fix_run_records_its_findings(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(
            PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
        ),
    )
    _failed_revision(h.runner)
    result = h.run()
    assert result.blocker is not None
    ledger = _ledger()
    (finding,) = ledger.findings
    assert finding.original_severity == "MUST_FIX"
    assert not ledger.completed


@pytest.mark.parametrize(
    ("turn", "status", "reason"),
    [
        (_PARK_TURN, "ambiguities_pending_resolution", None),
        ({"plan": _STUB_PLAN}, "blocked", "deferred_stub_unresolved"),
    ],
    ids=["park", "stub-blocked"],
)
def test_an_untrusted_ledger_keeps_an_advisory_park(
    harness: Callable[..., Harness],
    turn: dict[str, Any],
    status: str,
    reason: str | None,
) -> None:
    """#4397 R1, R2: noted in the friction."""
    h = harness(task_updates={"plan_ledger_digest": _UNTRUSTED_DIGEST})
    add_stations(add_turn(h.runner, **turn))
    result = h.run()
    assert result.status == status
    assert (result.blocker.reason if result.blocker else None) == reason
    tokens = [
        f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}LedgerUntrustedError",
        f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}LedgerUntrustedError",
    ]
    assert [t for t in result.friction_highlights if t in tokens] == tokens
    assert _ledger_row().plan_ledger_digest == _UNTRUSTED_DIGEST


def test_an_untrusted_ledger_blocks_a_completing_run(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"plan_ledger_digest": _UNTRUSTED_DIGEST})
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    assert result.blocker.details == "plan ledger untrusted: missing"
    assert _ledger_row().plan_ledger_digest == _UNTRUSTED_DIGEST
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    errored = [p for t, p, _ in stage_events() if t == "stage.errored"]
    assert len(errored) == 1
    assert h.entries() == []


@freeze_time(NOW)
def test_a_binding_ledger_over_a_cap_is_not_recorded_and_blocks(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding review the ledger refuses fails the stage (#4254 R7)."""
    monkeypatch.setattr("cw.plan_ledger._models.MAX_LEDGER_FINDINGS", 0)
    h = harness()
    add_stations(
        add_turn(h.runner),
        reviewer=station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
    )
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    assert result.blocker.details == "plan ledger not recorded: LedgerRefusedError"
    assert _not_recorded(result) == [
        f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}LedgerRefusedError"
    ]
    assert _ledger_row().plan_ledger_digest is None
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


@freeze_time(NOW)
@pytest.mark.parametrize(
    ("target", "fault", "name"),
    [
        ("cw.plan_ledger._record.write_ledger", _write_fails, "OSError"),
        ("cw.plan_ledger._record.dev_queue_lock", _lock_times_out, "LockTimeoutError"),
    ],
    ids=["write", "lock"],
)
def test_a_failed_binding_ledger_write_blocks_codex_error(
    harness: Callable[..., Harness],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    fault: Callable[..., object],
    name: str,
) -> None:
    monkeypatch.setattr(target, fault)
    h = harness()
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    assert _not_recorded(result) == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}{name}"]
    assert _ledger_row().plan_ledger_digest is None
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


@freeze_time(NOW)
def test_a_failed_advisory_ledger_write_is_a_friction_token(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cw.plan_ledger._record.write_ledger", _write_fails)
    h = harness()
    add_stations(add_turn(h.runner, **_PARK_TURN))
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    token = f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError"
    assert _not_recorded(result) == [token]


_UNPARSEABLE = CodexRunResult(
    returncode=0, stdout="", stderr="", output_file_content="prose"
)


def test_an_unusable_advisory_review_is_recorded_like_the_claude_lane(
    harness: Callable[..., Harness],
) -> None:
    """#4397 R4."""
    h = harness()
    add_stations(add_turn(h.runner, **_PARK_TURN), reviewer=_UNPARSEABLE)
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    token = f"{ADVISORY_UNUSABLE_PREFIX}reviewer_output_unparseable"
    assert result.friction_highlights.count(token) == 1


def test_an_unusable_binding_review_has_no_advisory_token(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner), reviewer=_UNPARSEABLE)
    result = h.run()
    assert result.status == "blocked"
    assert not [
        t for t in result.friction_highlights if t.startswith(ADVISORY_UNUSABLE_PREFIX)
    ]


@freeze_time(NOW)
def test_a_failed_lineage_close_still_publishes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(f"{_EXITS}.complete_lineage", side_effect=OSError("disk full")):
        result = h.run()
    assert result.status == "stage_complete"
    assert _plan_body_signoff_ok(h.plan_md())
    assert _not_recorded(result) == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError"]
    assert not _ledger().completed


def test_a_stale_approval_is_not_covered(harness: Callable[..., Harness]) -> None:
    h = harness(task_updates={"plan_approved_fingerprint": "b" * 64})
    add_stations(
        add_turn(
            h.runner,
            plan=LARGE_PLAN,
            tier="large",
            status="plan_pending_approval",
            next_actions=["user_decide_plan_approval"],
        )
    )
    result = h.run()
    assert result.status == "plan_pending_approval"
    row = _ledger_row()
    assert row.plan_approved_fingerprint is not None
    ledger = _ledger()
    assert ledger.reviewed
    assert not ledger.covers(row.plan_approved_fingerprint)


def test_a_nonzero_turn_keeps_a_long_single_line_cause(
    harness: Callable[..., Harness],
) -> None:
    # The PLAN blocker keeps the 500-character tail; the 120-character posted-text
    # line cap used to cut this cause to its first 120 characters (#4043).
    cause = "cause-" + "q" * 300 + "-end"
    h = harness()
    h.runner.add(
        stdin_contains(PLAN_TURN),
        CodexRunResult(returncode=2, stdout="", stderr=cause),
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert cause in result.blocker.details


# --- the turn's own files and posts (#4601) -----------------------------------

_OLD_DRAFT = "## Summary\n\nAn earlier draft.\n"
_QUESTIONS_PATH = ".cw/plan-questions.json"


def _old_draft(h: Harness, text: str = _OLD_DRAFT) -> None:
    h.draft_path().parent.mkdir(parents=True, exist_ok=True)
    h.draft_path().write_text(text, encoding="utf-8")


def _scan_reply(
    plan: str | None = SMALL_PLAN,
    *,
    returncode: int = 0,
    posted: tuple[str, ...] = (),
    failure: str | None = None,
    questions: Mapping[str, object] | str | None = None,
    **sentinel: Any,
) -> WritingReply:
    return plan_turn_result(
        plan,
        plan_sentinel(ticket_id=TICKET, **sentinel),
        returncode=returncode,
        posted_comment_ids=posted,
        post_failure_reason=failure,
        questions=questions,
    )


def _blocked_reason(result: AutoDevResult) -> str:
    assert result.status == "blocked"
    assert result.blocker is not None
    return result.blocker.reason


def test_a_parked_runs_posted_questions_match_the_resolve_numbers(
    harness: Callable[..., Harness],
) -> None:
    """The comment the turn prints is numbered as cw reads the answers."""
    h = harness()
    parked = _scan_reply(
        status="premises_pending_verification",
        ambiguities=[{"question": "Blue or red?"}],
        premises=[{"claim": "The API is stable"}],
        next_actions=["user_verify_premises", "user_resolve_ambiguities"],
    )
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), parked))
    result = h.run()
    assert result.status == "premises_pending_verification"
    posted = make_comment("p1", body=park_text(h), agent_authored=True)
    park = park_state(make_snapshot_from([posted]))
    assert park.ordinal == 1
    first, second = park.item_block(1), park.item_block(2)
    assert first is not None
    assert result.ambiguities[0]["question"] in first
    assert second is not None
    assert result.premises[0]["claim"] in second
    outcome = validate_settlements(
        [
            settlement_claim("A1", "ADOPTED", "row:1"),
            settlement_claim("P2", "CONFIRMED", "row:1"),
        ],
        park=park,
        settled=(),
        sources={"row:1": "1: blue\n2: yes"},
    )
    assert outcome.settled_entries() == ("A1: ADOPTED", "P2: CONFIRMED")


def test_every_turns_post_report_reaches_the_result(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    must_fix = station_findings_doc(
        PLAN_REVIEWER,
        severity="MUST_FIX",
        plan_fields=MISSING_TEST_RULE,
        document_fields={
            "posted_comment_ids": ["IC_review", "IC_plan"],
            "post_failure_reason": "gh: 502",
        },
    )
    add_stations(
        h.runner.add(stdin_contains(PLAN_TURN), _scan_reply(posted=("IC_plan",))),
        reviewer=must_fix,
    )
    h.runner.add(
        stdin_contains(REVISION_HEADER),
        revise_turn_result(None, post_failure_reason="gh: 403"),
    )
    result = h.run()
    assert _blocked_reason(result) == "codex_plan_artifact_missing"
    assert result.posted_comment_ids == ["IC_plan", "IC_review"]
    assert result.post_failure_reason == "gh: 502; gh: 403"
    assert h.entries() == []


def test_a_silent_scan_is_named_though_a_station_posted(
    harness: Callable[..., Harness],
) -> None:
    """A station's comment id must not hide that the plan was never posted."""
    h = harness()
    must_fix = station_findings_doc(
        PLAN_REVIEWER,
        severity="MUST_FIX",
        plan_fields=MISSING_TEST_RULE,
        document_fields={"posted_comment_ids": ["IC_review"]},
    )
    add_stations(
        add_turn(
            h.runner,
            plan=LARGE_PLAN,
            tier="large",
            status="plan_pending_approval",
            next_actions=["user_decide_plan_approval"],
        ),
        reviewer=must_fix,
    )
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert result.posted_comment_ids == ["IC_review"]
    assert result.post_failure_reason == (
        "the PLAN turn reported neither a comment id nor a post failure"
    )
    [task] = load_dev_queue().tasks
    breadcrumb = approval_breadcrumbs(task, result.model_dump(mode="json"), {})
    assert breadcrumb == f"plan is not on the ticket: {h.draft_path()}"


def test_a_silent_station_is_named_though_the_scan_posted(
    harness: Callable[..., Harness],
) -> None:
    """cw posts no findings, so a station that says nothing lost its own."""
    h = harness()
    parked = _scan_reply(
        LARGE_PLAN,
        tier="large",
        posted=("IC_plan",),
        status="plan_pending_approval",
        next_actions=["user_decide_plan_approval"],
    )
    must_fix = station_findings_doc(
        PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
    )
    add_stations(
        h.runner.add(stdin_contains(PLAN_TURN), parked),
        reviewer=must_fix,
    )
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert result.posted_comment_ids == ["IC_plan"]
    assert result.post_failure_reason == (
        "the Plan Reviewer turn reported neither a comment id nor a post failure"
    )
    [task] = load_dev_queue().tasks
    breadcrumb = approval_breadcrumbs(task, result.model_dump(mode="json"), {})
    assert breadcrumb == f"plan is not on the ticket: {h.draft_path()}"


def test_a_failed_post_leaves_the_status_alone(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    reply = _scan_reply(failure="gh: could not create the comment")
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), reply))
    result = h.run()
    assert result.status == "stage_complete"
    assert result.posted_comment_ids == []
    assert result.post_failure_reason == "gh: could not create the comment"


@pytest.mark.parametrize("sentinel_tier", ["small", "bogus"], ids=["valid", "invalid"])
def test_a_failed_scan_turn_keeps_its_post_report(
    harness: Callable[..., Harness], sentinel_tier: str
) -> None:
    """A turn that posted and then exited nonzero still posted (#4601)."""
    h = harness()
    reply = _scan_reply(
        returncode=1, posted=("IC_plan",), failure="gh: 502", tier=sentinel_tier
    )
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert _blocked_reason(result) == "codex_error"
    assert result.posted_comment_ids == ["IC_plan"]
    assert result.post_failure_reason == "gh: 502"


def test_an_unexpected_error_keeps_the_post_report(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.runner.add(stdin_contains(PLAN_TURN), _scan_reply(posted=("IC_plan",)))
    with patch(f"{_EXITS}.run_plan_stations", side_effect=OSError("boom")):
        result = h.run()
    assert _blocked_reason(result) == UNEXPECTED_ERROR
    assert result.posted_comment_ids == ["IC_plan"]


def test_a_later_station_fault_keeps_the_earlier_stations_report(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    scan = _scan_reply(
        LARGE_PLAN,
        tier="large",
        posted=("IC_plan",),
        status="plan_pending_approval",
        next_actions=["user_decide_plan_approval"],
    )
    reviewer = station_findings_doc(
        PLAN_REVIEWER,
        document_fields={
            "posted_comment_ids": ["IC_review"],
            "post_failure_reason": "gh: 502",
        },
    )

    def fault(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        msg = "no scratch directory"
        raise OSError(msg)

    add_stations(
        h.runner.add(stdin_contains(PLAN_TURN), scan),
        reviewer=reviewer,
        soundness=fault,
    )
    result = h.run()
    assert _blocked_reason(result) == UNEXPECTED_ERROR
    assert result.posted_comment_ids == ["IC_plan", "IC_review"]
    assert result.post_failure_reason == "gh: 502"


def _station_report(role: str) -> CodexRunResult:
    """A blocking station reply that says what it posted."""
    return station_findings_doc(
        role,
        severity="MUST_FIX",
        plan_fields=MISSING_TEST_RULE if role == PLAN_REVIEWER else None,
        document_fields={
            "posted_comment_ids": ["IC_station"],
            "post_failure_reason": "gh: 502",
        },
    )


def _run_with_station(
    h: Harness, role: str, reply: CodexReply, *, scan: tuple[str, ...] = ("IC_plan",)
) -> AutoDevResult:
    reviewer = reply if role == PLAN_REVIEWER else None
    soundness = reply if role == PLAN_SOUNDNESS_REVIEWER else None
    add_stations(
        h.runner.add(stdin_contains(PLAN_TURN), _scan_reply(posted=scan)),
        reviewer=reviewer,
        soundness=soundness,
    )
    return h.run()


@pytest.mark.parametrize("role", [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER])
def test_a_failed_station_turn_keeps_its_post_report(
    harness: Callable[..., Harness], role: str
) -> None:
    """It posted, then exited nonzero: reported, and its findings not accepted."""
    h = harness()
    failed = replace(_station_report(role), returncode=1)
    result = _run_with_station(h, role, failed)
    assert _blocked_reason(result) == "codex_error"
    assert result.blocker is not None
    assert f"finding from {role}" not in result.blocker.details
    assert result.posted_comment_ids == ["IC_plan", "IC_station"]
    assert result.post_failure_reason == "gh: 502"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


@pytest.mark.parametrize("output", [None, "not json"])
def test_a_failed_station_turn_with_no_valid_document_reports_nothing(
    harness: Callable[..., Harness], output: str | None
) -> None:
    h = harness()
    failed = replace(
        _station_report(PLAN_REVIEWER), returncode=1, output_file_content=output
    )
    result = _run_with_station(h, PLAN_REVIEWER, failed)
    assert _blocked_reason(result) == "codex_error"
    assert result.posted_comment_ids == ["IC_plan"]
    assert result.post_failure_reason is None


def test_a_refused_station_turns_report_is_not_read(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    reply = _writing(h.worktree, _station_report(PLAN_REVIEWER))
    result = _run_with_station(h, PLAN_REVIEWER, reply)
    assert _blocked_reason(result) == "read_only_role_wrote"
    assert result.posted_comment_ids == ["IC_plan"]


@pytest.mark.parametrize(
    "posted",
    [f"https://github.com/o/r/issues/{TICKET}#issuecomment-1", "IC_A"],
    ids=["url", "the-binding-comments-id"],
)
def test_a_reported_id_never_strips_a_bound_resolution_from_the_revision(
    harness: Callable[..., Harness], posted: str
) -> None:
    """The scan's own report cannot drop what bound before it launched (#4601)."""
    h = _hardened(harness())
    must_fix = station_findings_doc(
        PLAN_REVIEWER, severity="MUST_FIX", plan_fields=MISSING_TEST_RULE
    )
    scan = _scan_reply(posted=(posted,))
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), scan), reviewer=must_fix)
    _failed_revision(h.runner)
    h.run()
    (revision,) = [
        call for call in h.runner.calls if REVISION_HEADER in str(call["stdin"])
    ]
    assert _HARDENING in str(revision["stdin"])


def test_a_bad_sentinel_keeps_the_post_report(harness: Callable[..., Harness]) -> None:
    h = harness()
    reply = plan_turn_result(SMALL_PLAN, "garbage", posted_comment_ids=["IC_plan"])
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert _blocked_reason(result) == "validation_failed"
    assert result.posted_comment_ids == ["IC_plan"]


@pytest.mark.parametrize("plan", [None, "", _OLD_DRAFT])
def test_a_fresh_scan_that_writes_no_new_plan_blocks(
    harness: Callable[..., Harness], plan: str | None
) -> None:
    """A draft beside a finished plan.md is not a resume, so it must change."""
    h = harness()
    _old_draft(h)
    (h.worktree / PLAN_MD_RELATIVE_PATH).write_text("old plan\n", encoding="utf-8")
    h.runner.add(stdin_contains(PLAN_TURN), _scan_reply(plan))
    result = h.run()
    assert _blocked_reason(result) == "codex_plan_artifact_missing"
    assert h.draft_path().read_text(encoding="utf-8") == _OLD_DRAFT


def test_a_completion_claim_with_posted_questions_publishes_nothing(
    harness: Callable[..., Harness],
) -> None:
    """The sentinel and the questions file agree, and the claim still blocks."""
    h = harness()
    reply = _scan_reply(ambiguities=[{"question": "Blue or red?"}])
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), reply))
    result = h.run()
    assert _blocked_reason(result) == "codex_plan_gate_failed"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


_TRACKED = "tracked.txt"
_TRACKED_TEXT = "committed\n"


def _tracked_edit(h: Harness) -> None:
    (h.worktree / _TRACKED).write_text("wrote\n", encoding="utf-8")


def _plan_md_write(h: Harness) -> None:
    path = h.worktree / PLAN_MD_RELATIVE_PATH
    path.write_text("a plan the turn may not write\n", encoding="utf-8")


def _head_move(h: Harness) -> None:
    git(h.worktree, "commit", "-q", "--allow-empty", "-m", "the turn's commit")


@pytest.mark.parametrize("write", [_tracked_edit, _plan_md_write, _head_move])
def test_the_guard_still_refuses_every_other_write(
    harness: Callable[..., Harness], write: Callable[[Harness], None]
) -> None:
    """Only the draft and the questions file are the turn's to write."""
    h = harness()
    tracked = h.worktree / _TRACKED
    tracked.write_text(_TRACKED_TEXT, encoding="utf-8")
    git(h.worktree, "add", _TRACKED)
    git(h.worktree, "commit", "-q", "-m", "a tracked file")
    _old_draft(h)
    before = git(h.worktree, "rev-parse", "HEAD")
    during: list[str] = []

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        write(h)
        during.append(git(h.worktree, "rev-parse", "HEAD"))
        return _scan_reply()

    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert _blocked_reason(result) == "read_only_role_wrote"
    assert h.draft_path().read_text(encoding="utf-8") == _OLD_DRAFT
    assert tracked.read_text(encoding="utf-8") == _TRACKED_TEXT
    (moved,) = during
    assert (moved != before) is (write is _head_move)


_NO_DOCUMENT = CodexRunResult(returncode=0, stdout="", stderr="")


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        pytest.param(_scan_reply(returncode=2), "codex_error", id="exit"),
        pytest.param(
            replace(
                _scan_reply(), result=replace(_scan_reply().result, timed_out=True)
            ),
            "codex_error",
            id="timed-out",
        ),
        pytest.param(
            replace(_scan_reply(), result=_NO_DOCUMENT),
            "no_result_emitted",
            id="no-document",
        ),
        pytest.param(
            _scan_reply(LARGE_PLAN), "codex_plan_gate_failed", id="gate-set-b"
        ),
        pytest.param(
            _scan_reply(questions={"ambiguities": "none"}),
            "codex_plan_gate_failed",
            id="questions-file",
        ),
        *(
            pytest.param(
                _scan_reply(
                    status="blocked",
                    blocker={
                        "stage": "stage1_plan",
                        "reason": reason,
                        "details": "the tool failed",
                    },
                ),
                reason,
                id=reason,
            )
            for reason in ("plan_missing_context", "plan_draft_unwritable")
        ),
    ],
)
def test_a_scan_cw_does_not_accept_puts_the_draft_back(
    harness: Callable[..., Harness], reply: WritingReply, reason: str
) -> None:
    h = harness()
    _old_draft(h)
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert _blocked_reason(result) == reason
    assert h.draft_path().read_text(encoding="utf-8") == _OLD_DRAFT
    assert not pre_turn_draft_path("test", TICKET).exists()


@pytest.mark.parametrize("reason", ["plan_missing_context", "plan_draft_unwritable"])
def test_a_blocked_scan_that_wrote_no_draft_keeps_its_reason(
    harness: Callable[..., Harness], reason: str
) -> None:
    """#4601: the blocker is checked before the draft, so none is not missing.

    A fresh run: a resumed one may leave its draft alone, so it cannot tell.
    """
    h = harness()
    blocker = {"stage": "stage1_plan", "reason": reason, "details": "the tool failed"}
    reply = _scan_reply(None, status="blocked", blocker=blocker)
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert _blocked_reason(result) == reason
    assert not h.draft_path().exists()


@pytest.mark.parametrize("reason", ["plan_missing_context", "plan_draft_unwritable"])
def test_a_blocked_scan_takes_cws_block_contract(
    harness: Callable[..., Harness], reason: str
) -> None:
    """#4601: the next action and the retry flag are cw's, not the turn's."""
    h = harness()
    blocker = {
        "stage": "stage1_plan",
        "reason": reason,
        "details": "the tool failed",
        "retry_eligible": True,
        "retry_delay_seconds": 60,
    }
    reply = _scan_reply(
        None,
        status="blocked",
        blocker=blocker,
        next_actions=[],
        posted=("IC_1",),
        failure="post refused",
    )
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert result.next_actions == ["user_resolve_codex_plan_failure"]
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert result.blocker.details == "the tool failed"
    assert result.blocker.retry_eligible is False
    assert result.blocker.retry_delay_seconds is None
    assert result.posted_comment_ids == ["IC_1"]
    assert result.post_failure_reason == "post refused"


def test_questions_that_differ_from_the_sentinel_are_the_files(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    asked = {"ambiguities": [{"question": "Round or square?"}], "premises": []}
    parked = _scan_reply(questions=asked, **_PARK_TURN)
    add_stations(h.runner.add(stdin_contains(PLAN_TURN), parked))
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    assert result.ambiguities == asked["ambiguities"]
    assert any(
        token.startswith("plan questions mismatch: ambiguities")
        for token in result.friction_highlights
    )


def test_an_unreadable_questions_file_names_its_gate(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    reply = _scan_reply(questions="[]")
    h.runner.add(stdin_contains(PLAN_TURN), reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_gate_failed"
    assert "gate plan_questions" in result.blocker.details


def test_a_stale_questions_file_is_gone_before_the_scan(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    path = h.worktree / _QUESTIONS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"ambiguities": [{"question": "Old?"}], "premises": []}', "utf-8")
    seen: list[bool] = []

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        seen.append(path.exists())
        return _scan_reply()

    add_stations(h.runner.add(stdin_contains(PLAN_TURN), reply))
    assert h.run().status == "stage_complete"
    assert seen == [False]


def test_an_interrupted_turns_draft_is_restored_before_it_is_read(
    harness: Callable[..., Harness],
) -> None:
    """The killed turn left its own text and bookkeeping in the draft."""
    h = harness()
    saved = "<!-- plan-stage-scan-round: 1 -->\n" + _OLD_DRAFT
    save_pre_turn_draft(
        client="test",
        ticket_id=TICKET,
        worktree=h.worktree,
        content=saved.encode("utf-8"),
    )
    _old_draft(h, "<!-- plan-stage-scan-round: 9 -->\nhalf an edit\n")
    h.runner.add(stdin_contains(PLAN_TURN), _scan_reply(returncode=2))
    h.run()
    (call,) = h.plan_calls
    assert "An earlier draft." in str(call["stdin"])
    assert "half an edit" not in str(call["stdin"])
    assert "scan round: 1 " in str(call["stdin"])
    assert h.draft_path().read_text(encoding="utf-8") == saved
    assert not pre_turn_draft_path("test", TICKET).exists()


def test_an_unreadable_interrupted_record_blocks_and_names_it(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    record = pre_turn_draft_path("test", TICKET)
    record.parent.mkdir(parents=True)
    record.write_text("{", encoding="utf-8")
    result = h.run()
    assert _blocked_reason(result) == "agent_block"
    assert result.blocker is not None
    assert str(record) in result.blocker.details
    assert h.runner.calls == []
    assert record.exists()


def test_a_draft_cw_cannot_rewrite_blocks_and_is_put_back(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _old_draft(h)
    h.runner.add(stdin_contains(PLAN_TURN), _scan_reply())
    with patch(
        "cw.codex_plan._turn_io.write_plan_draft", side_effect=OSError("disk full")
    ):
        result = h.run()
    assert _blocked_reason(result) == "codex_plan_artifact_missing"
    assert result.blocker is not None
    assert "could not be rewritten (OSError)" in result.blocker.details
    assert h.draft_path().read_text(encoding="utf-8") == _OLD_DRAFT


def test_a_ticket_id_with_no_record_path_still_runs(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_stations(add_turn(h.runner))
    with patch(
        "cw.codex_plan._run.restore_interrupted_draft",
        side_effect=SnapshotRefusedError("ticket id is not a safe identifier"),
    ):
        assert h.run().status == "stage_complete"
