"""Tests for cw.codex_plan._revise: the Step 1f.4 revision turn (#3464, #4254)."""

from __future__ import annotations

import json
import re
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.atomic import atomic_write_bytes, atomic_write_text
from cw.codex_plan._draft_store import pre_turn_draft_path
from cw.codex_plan._exits import _Exit
from cw.codex_plan._plan_record import PLAN_SPEC_FRICTION_PREFIX
from cw.codex_plan._reemit import REEMIT_HEADER
from cw.codex_plan._result import (
    PLAN_MD_RELATIVE_PATH,
    STAGE_PLAN_REVIEWED,
    draft_body,
)
from cw.codex_plan._revise import (
    CONFORMANCE_HEADING,
    REVISION_HEADER,
    RevisionOutcome,
    check_working_plan,
    render_revision_prompt,
)
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_plan._turn_io import DRAFT_NOT_RESTORED_PREFIX as DRAFT_NOT_RESTORED
from cw.codex_review import CODEX_MODEL_CAPACITY
from cw.codex_runner import CodexRunResult
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import (
    compute_plan_draft_fingerprint,
)
from cw.plan_review import PLAN_RULE_DOWNGRADE_FRICTION_PREFIX
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE, CW_POSTS_RULE
from tests._review_convergence_helpers import codex_audit_fixture
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.plan_round_harness import (
    MUST_FIX as _MUST_FIX,
)
from tests._shared.plan_round_harness import (
    PLAN,
    REVISED,
    conforming,
    document,
    redispatch,
    snapshot,
    take,
)
from tests._shared.plan_round_harness import (
    clean as _clean,
)
from tests._shared.plan_round_harness import (
    errored as _errored,
)
from tests._shared.plan_round_harness import (
    ledger as _ledger,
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
from tests._shared.review_builders import reviewer_reply
from tests._tool_fakes import (
    plan_sentinel,
    plan_turn_result,
    revise_turn_result,
    station_findings_doc,
    stdin_contains,
)
from tests.test_codex_plan_run import (
    PLAN_TURN,
    TICKET,
    Harness,
    add_turn,
    harness,
)

_RESULT = "cw.codex_plan._result"
_STORE = "cw.codex_plan._draft_store"

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._run import _Run
    from tests._tool_fakes import CodexAnswer, CodexReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

if TYPE_CHECKING:
    pass

_MISMATCH = "plan_approval_fingerprint_mismatch"
_CAPACITY = CodexRunResult(1, codex_audit_fixture("capacity_turn_failed.jsonl"), "")


def test_a_revision_that_clears_the_finding_completes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.status == "stage_complete"
    plan = (h.worktree / PLAN_MD_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "Add the revised widget." in plan
    (call,) = _revision_calls(h)
    stdin = str(call["stdin"])
    assert "[MUST_FIX]" in stdin
    assert "## Current draft" in stdin
    assert "byte-for-byte" in stdin
    assert PLAN_TURN not in stdin
    assert len(h.plan_calls) == 1


def test_a_persisting_must_fix_blocks_and_cw_posts_nothing(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    still_open = reviewer_reply(default_status="open")
    _stations(h, reviewer=[_must_fix(), still_open, still_open, still_open])
    for index in range(3):
        revised = PLAN.replace("Add the widget.", f"Add widget take {index}.")
        _revision(h, revise_turn_result(revised), times=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_unconverged"
    assert result.blocker.details.startswith(
        "plan review unresolved after 3 revisions:\n- Plan Reviewer [MUST_FIX] PF-"
    )
    assert len(_revision_calls(h)) == 3
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(
        h.draft_path().read_text(encoding="utf-8")
    )
    assert "Add widget take 2." in h.draft_path().read_text(encoding="utf-8")
    assert f"blocking findings posted: {PLAN_REVIEWER}" in result.friction_highlights
    assert h.entries() == []
    assert _errored()[-1]["error_kind"] == "plan_review_unconverged"
    assert _errored()[-1]["stage"] == "s1_plan_reviewed"


def test_a_soundness_must_fix_blocks_at_once_with_no_revision(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_clean()], soundness=_must_fix(PLAN_SOUNDNESS_REVIEWER))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unsound"
    assert _revision_calls(h) == []
    assert PLAN_SOUNDNESS_REVIEWER in result.blocker.details
    assert h.entries() == []
    assert _errored()[-1]["error_kind"] == "plan_unsound"


@pytest.mark.parametrize("status", ["failed", "degraded"])
def test_a_non_must_fix_block_takes_no_revision_and_posts_nothing(
    harness: Callable[..., Harness], status: str
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[station_findings_doc(PLAN_REVIEWER, status=status)])
    result = h.run()
    assert result.blocker is not None
    assert _revision_calls(h) == []
    assert h.entries() == []


@pytest.mark.parametrize(
    "reply",
    [
        revise_turn_result(PLAN.replace("## Non-Goals", "## Goals")),
        revise_turn_result(REVISED, returncode=3),
        replace(revise_turn_result(REVISED), result=CodexRunResult(0, "", "")),
    ],
    ids=["missing-heading", "exit", "no-document"],
)
def test_an_invalid_revision_keeps_the_draft(
    harness: Callable[..., Harness], reply: CodexReply
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)
    assert _errored()[-1]["error_kind"] == "plan_revision_failed"


@pytest.mark.parametrize(
    "reply",
    [revise_turn_result(None), revise_turn_result(PLAN), revise_turn_result("")],
    ids=["untouched", "unchanged", "empty"],
)
def test_a_revision_that_changes_nothing_is_a_missing_artifact(
    harness: Callable[..., Harness], reply: CodexReply
) -> None:
    """#4601: the plan is the file, so an unchanged one is not a revision."""
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)
    assert _errored()[-1]["error_kind"] == "codex_plan_artifact_missing"


@pytest.mark.parametrize("evidence", [None, "   "], ids=["one-missing", "blank"])
def test_a_partly_disputed_unchanged_draft_is_a_missing_artifact(
    harness: Callable[..., Harness], evidence: str | None
) -> None:
    """#4601: only a dispute of every asked finding may leave the draft as it is."""

    def reply(_argv: list[str], stdin: str | None) -> CodexAnswer:
        ids = re.findall(r"\[MUST_FIX\] (PF-\S+)", stdin or "")
        assert len(ids) == 2
        disputes = [{"id": ids[0], "evidence": "the plan already says so"}]
        if evidence is not None:
            disputes.append({"id": ids[1], "evidence": evidence})
        return revise_turn_result(PLAN, disputes=disputes)

    h = harness()
    add_turn(h.runner, PLAN)
    two = document(_must_fix())
    second = dict(two["findings"][0], summary="Another gap")
    two["findings"].append(second)
    _stations(
        h,
        reviewer=[CodexRunResult(0, "", "", output_file_content=json.dumps(two))],
    )
    _revision(h, reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_artifact_missing"


@pytest.mark.parametrize("written", [REVISED, None], ids=["wrote", "wrote-nothing"])
@pytest.mark.parametrize("reason", ["plan_missing_context", "plan_draft_unwritable"])
def test_a_revision_blocker_blocks_with_its_own_reason(
    harness: Callable[..., Harness], reason: str, written: str | None
) -> None:
    """#4601: the blocker is checked before the draft, so none is not missing."""
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    blocker = {"reason": reason, "details": "read-only file system"}
    _revision(h, revise_turn_result(written, blocker=blocker))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert result.blocker.details == "read-only file system"
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)


#: The MUST_FIX station these runs script reports no post of its own.
_SILENT_STATION = (
    "the Plan Reviewer turn reported neither a comment id nor a post failure"
)


@pytest.mark.parametrize(
    ("ids", "failure"),
    [
        (
            [],
            f"{_SILENT_STATION}; "
            "the revision turn reported neither a comment id nor a post failure",
        ),
        (["IC_rev"], _SILENT_STATION),
    ],
    ids=["silent", "reported"],
)
def test_an_accepted_revision_must_report_its_post(
    harness: Callable[..., Harness], ids: list[str], failure: str
) -> None:
    """#4601: else the scan's comment id would hide an unposted revision."""
    h = harness()
    sentinel = plan_sentinel(tier="small", ticket_id=TICKET)
    h.runner.add(
        stdin_contains(PLAN_TURN),
        plan_turn_result(PLAN, sentinel, posted_comment_ids=["IC_scan"]),
    )
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revision(h, revise_turn_result(REVISED, posted_comment_ids=ids))
    result = h.run()
    assert result.status == "stage_complete"
    assert result.posted_comment_ids == ["IC_scan", *ids]
    assert result.post_failure_reason == failure


@pytest.mark.parametrize(
    "rejected",
    [
        # A tier line that disagrees with the sentinel: the gate itself refuses.
        PLAN.replace("small", "large"),
        # No tier line: the re-emit is tried, and leaves the draft as it was.
        PLAN.replace("**Scope tier:** small", ""),
    ],
    ids=["gate", "re-emit"],
)
def test_a_revised_tier_mismatch_fails_gate_set_b(
    harness: Callable[..., Harness], rejected: str
) -> None:
    """#4601: the reviewed draft is put back, so no rejected text is resumed."""
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(rejected))
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(None))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason in {
        "codex_plan_gate_failed",
        "codex_plan_artifact_missing",
    }
    draft = h.draft_path().read_bytes()
    assert draft.endswith(PLAN.encode())
    assert b"large" not in draft
    fingerprint = compute_plan_draft_fingerprint(draft.decode())
    assert result.plan_draft_fingerprint == fingerprint


def test_a_rollback_that_fails_is_redone_by_the_next_dispatch(
    harness: Callable[..., Harness],
) -> None:
    """#4601: the reviewed draft's record stays until the draft is back on disk."""
    h = harness()
    add_turn(h.runner, PLAN, times=1)
    _stations(h, reviewer=[_must_fix()])
    revised = False

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        nonlocal revised
        revised = True
        return revise_turn_result(PLAN.replace("small", "large"))

    def refusing(write: Callable[..., None]) -> Callable[..., None]:
        def _write(path: Path, data: str | bytes, **kwargs: object) -> None:
            text = data.decode() if isinstance(data, bytes) else data
            if revised and path.name == "plan-draft.md" and text.endswith(PLAN):
                message = "read-only file system"
                raise OSError(message)
            write(path, data, **kwargs)

        return _write

    _revision(h, reply)
    with (
        patch(f"{_RESULT}.atomic_write_text", refusing(atomic_write_text)),
        patch(f"{_STORE}.atomic_write_bytes", refusing(atomic_write_bytes)),
    ):
        first = h.run()
    assert first.status == "blocked"
    assert first.plan_draft_fingerprint is None
    assert [t for t in first.friction_highlights if t.startswith(DRAFT_NOT_RESTORED)]
    assert b"large" in h.draft_path().read_bytes()
    assert pre_turn_draft_path("test", TICKET).exists()

    redispatch(h)
    h.runner.add(stdin_contains(PLAN_TURN), plan_turn_result(None, "", returncode=2))
    h.run()
    resumed = str(h.plan_calls[-1]["stdin"])
    assert "**Scope tier:** small" in resumed
    assert "**Scope tier:** large" not in resumed
    assert h.draft_path().read_text(encoding="utf-8").endswith(PLAN)


def test_a_revised_large_plan_parks_for_fresh_approval(
    harness: Callable[..., Harness],
) -> None:
    large = PLAN.replace("small", "large")
    approval = {
        "plan_approved_at": datetime(2026, 11, 10, tzinfo=UTC),
        "plan_approved_fingerprint": compute_plan_draft_fingerprint(large),
    }
    h = harness(task_updates=approval)
    add_turn(h.runner, large, tier="large")
    _stations(h, reviewer=[_must_fix(), _clean(), _clean()])
    _revision(h, revise_turn_result(REVISED.replace("small", "large")))
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    assert [f for f in result.friction_highlights if f.startswith(_MISMATCH)]


def test_a_capacity_failure_in_the_revision_is_retryable(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, _CAPACITY)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MODEL_CAPACITY
    assert result.blocker.retry_eligible is True


def test_a_usage_limit_in_the_revision_blocks_as_such(
    harness: Callable[..., Harness],
) -> None:
    """#4171: the revision turn's usage limit, with codex's message."""
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, usage_limit_result())
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_usage_limit"
    assert result.blocker.retry_eligible is True
    assert result.blocker.details.startswith(
        f"the plan revision turn hit a codex usage limit: {USAGE_LIMIT_MESSAGE}"
    )


def test_row_resolutions_are_injected_into_the_revision(
    harness: Callable[..., Harness],
) -> None:
    row = OperatorResolution(
        text="use redis",
        recorded_at=datetime(2026, 11, 9, tzinfo=UTC),
        actor="o",
        round=1,
    )
    h = harness(task_updates={"operator_resolutions": [row]})
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    _revision(h, revise_turn_result(REVISED))
    h.run()
    (call,) = _revision_calls(h)
    assert "- Round 1: use redis" in str(call["stdin"])


_HARDENING = "R1: use sqlite\n<!-- auto-dev-preflight-resolutions -->"


@pytest.mark.parametrize("conforms", [True, False], ids=["conforms", "omits"])
@pytest.mark.parametrize("with_row", [True, False], ids=["row", "hardening-only"])
def test_the_ticket_resolutions_are_injected_into_a_findings_revision(
    harness: Callable[..., Harness], with_row: bool, conforms: bool
) -> None:
    row = OperatorResolution(
        text="use redis",
        recorded_at=datetime(2026, 11, 9, tzinfo=UTC),
        actor="o",
        round=1,
    )
    h = harness(task_updates={"operator_resolutions": [row] if with_row else []})
    snapshot(h, [("IC_A", _HARDENING, "2026-11-10T00:00:00Z")])
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply()])
    # A revision under resolutions needs the conformance section.
    _revision(h, revise_turn_result(conforming(REVISED) if conforms else REVISED))
    result = h.run()
    (call,) = _revision_calls(h)
    stdin = str(call["stdin"])
    assert "## Binding Pre-flight Resolutions" in stdin
    assert "R1: use sqlite" in stdin
    assert ("- Round 1: use redis" in stdin) is with_row
    assert result.status == ("stage_complete" if conforms else "blocked")


# --- #4246: station records ride every exit of the cycle ----------------------


def _spec_roles(result: AutoDevResult) -> list[str]:
    """The role of each ``plan spec:`` token, in order."""
    return [
        token.removeprefix(PLAN_SPEC_FRICTION_PREFIX).split(" source=")[0]
        for token in result.friction_highlights
        if token.startswith(PLAN_SPEC_FRICTION_PREFIX)
    ]


def _downgrade_tokens(result: AutoDevResult) -> list[str]:
    return [
        token
        for token in result.friction_highlights
        if token.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]


def _gap_with_downgrade() -> CodexRunResult:
    """A mapped gap drives revision while a separate finding tests friction."""
    doc = document(_must_fix())
    unmapped = document(station_findings_doc(PLAN_REVIEWER, severity=_MUST_FIX))
    finding = unmapped["findings"][0]
    finding["summary"] = "Unmapped concern about the widget"
    doc["findings"].append(finding)
    return CodexRunResult(0, "", "", output_file_content=json.dumps(doc))


def test_a_revision_keeps_the_first_rounds_records(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_gap_with_downgrade(), reviewer_reply()])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.status == "stage_complete"
    assert len(_downgrade_tokens(result)) == 1
    assert _spec_roles(result) == [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER]


def test_a_persisting_must_fix_records_both_rounds(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    still_open = reviewer_reply(default_status="open", severity=_MUST_FIX)
    _stations(h, reviewer=[_gap_with_downgrade(), still_open, still_open, still_open])
    for index in range(3):
        _revision(h, revise_turn_result(take(index)), times=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_review_unconverged"
    assert len(_downgrade_tokens(result)) == 4
    assert _spec_roles(result) == [PLAN_REVIEWER]


def _soundness_block(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_clean()], soundness=_must_fix(PLAN_SOUNDNESS_REVIEWER))
    return nullcontext()


def _capacity(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_gap_with_downgrade()])
    _revision(h, _CAPACITY)
    return nullcontext()


def _invalid_revision(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_gap_with_downgrade()])
    _revision(h, revise_turn_result(""))
    return nullcontext()


def _gate_failure(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_gap_with_downgrade()])
    _revision(h, revise_turn_result(PLAN.replace("small", "large")))
    return nullcontext()


def _refused_revision(run: _Run, *_args: object, **_kwargs: object) -> RevisionOutcome:
    exit_ = run.blocked(STAGE_PLAN_REVIEWED, "codex_error", "argv refused")
    return RevisionOutcome(None, "the revision turn could not launch", exit=exit_)


def _launch_refused(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_gap_with_downgrade()])
    return patch("cw.codex_plan._rounds.revise_plan", side_effect=_refused_revision)


def _refused_reemit(run: _Run, *_args: object, **_kwargs: object) -> _Exit:
    return run.blocked(STAGE_PLAN_REVIEWED, "codex_error", "re-emit refused")


def _reemit_exit(h: Harness) -> AbstractContextManager[object]:
    _stations(h, reviewer=[_gap_with_downgrade()])
    _revision(h, revise_turn_result(REVISED))
    return patch("cw.codex_plan._rounds.repair_gate_set_b", side_effect=_refused_reemit)


@pytest.mark.parametrize(
    ("script", "downgrades", "roles"),
    [
        (_soundness_block, 0, [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER]),
        (_capacity, 1, [PLAN_REVIEWER]),
        (_invalid_revision, 1, [PLAN_REVIEWER]),
        (_gate_failure, 1, [PLAN_REVIEWER]),
        (_launch_refused, 1, [PLAN_REVIEWER]),
        (_reemit_exit, 1, [PLAN_REVIEWER]),
    ],
    ids=[
        "soundness",
        "capacity",
        "invalid-revision",
        "gate-b",
        "revision-exit",
        "reemit-exit",
    ],
)
def test_every_revision_exit_carries_the_records(
    harness: Callable[..., Harness],
    script: Callable[[Harness], AbstractContextManager[object]],
    downgrades: int,
    roles: list[str],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    with script(h):
        result = h.run()
    assert result.blocker is not None
    assert len(_downgrade_tokens(result)) == downgrades
    assert _spec_roles(result) == roles


def test_a_revised_large_plan_park_carries_the_prior_records(
    harness: Callable[..., Harness],
) -> None:
    large = PLAN.replace("small", "large")
    approval = {
        "plan_approved_at": datetime(2026, 11, 10, tzinfo=UTC),
        "plan_approved_fingerprint": compute_plan_draft_fingerprint(large),
    }
    h = harness(task_updates=approval)
    add_turn(h.runner, large, tier="large")
    _stations(h, reviewer=[_gap_with_downgrade(), _clean(), _clean()])
    _revision(h, revise_turn_result(REVISED.replace("small", "large")))
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert len(_downgrade_tokens(result)) == 1
    assert _spec_roles(result) == [PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER]


class TestWorkingPlan:
    def test_accepts_a_valid_revision(self) -> None:
        assert check_working_plan(PLAN, REVISED, resolutions=False) is None

    @pytest.mark.parametrize(
        ("revised", "why"),
        [
            ("   ", "the revision is empty"),
            ("<!-- plan-stage-scan-round: 0 -->\n" + PLAN, "plan-stage- line"),
            (PLAN.replace("## Patterns Found", "## Patterns"), "missing ## Patterns"),
            (PLAN.replace("X holds", "Y holds"), "Self-Verified Premises entries"),
        ],
    )
    def test_rejects(self, revised: str, why: str) -> None:
        rejection = check_working_plan(PLAN, revised, resolutions=False)
        assert rejection is not None
        assert why in rejection

    def test_an_accumulator_section_the_prior_carried_must_stay(self) -> None:
        prior = PLAN + "\n## Settled Plan Items\n\n- A1 — Which?\n"
        assert check_working_plan(prior, PLAN, resolutions=False) == (
            "missing ## Settled Plan Items"
        )

    def test_a_resolutions_revision_needs_the_conformance_section(self) -> None:
        assert check_working_plan(PLAN, PLAN, resolutions=True) == (
            f"missing {CONFORMANCE_HEADING}"
        )
        misplaced = PLAN.replace(
            "## Patterns Found", f"{CONFORMANCE_HEADING}\n\n- R1\n\n## Patterns Found"
        )
        rejection = check_working_plan(PLAN, misplaced, resolutions=True)
        assert rejection is not None
        assert "is not immediately before ## Ambiguities" in rejection
        placed = PLAN.replace(
            "## Ambiguities", f"{CONFORMANCE_HEADING}\n\n- R1\n\n## Ambiguities"
        )
        assert check_working_plan(PLAN, placed, resolutions=True) is None

    def test_the_prompt_carries_the_resolutions_and_findings(self) -> None:
        prompt = render_revision_prompt(
            ticket_id=TICKET,
            client_name="test",
            body=PLAN,
            github=True,
            findings=["- finding"],
            resolutions="- Round 1: X",
        )
        assert prompt.startswith(REVISION_HEADER)
        assert "## Binding Pre-flight Resolutions\n\n- Round 1: X" in prompt
        assert "## Review findings to address (MUST_FIX)\n\n- finding" in prompt
        assert "disputes: a list of {id, evidence}" in prompt
        assert PLAN_TURN not in prompt

    def test_a_prompt_without_findings_offers_no_dispute(self) -> None:
        prompt = render_revision_prompt(
            ticket_id=TICKET,
            client_name="test",
            body=PLAN,
            github=True,
            resolutions="- Round 1: X",
        )
        assert "plan_markdown" not in prompt
        assert "disputes" not in prompt

    @pytest.mark.parametrize("findings", [(), ("- finding",)])
    def test_the_prompt_says_the_session_posts(self, findings: tuple[str, ...]) -> None:
        prompt = render_revision_prompt(
            ticket_id=TICKET,
            client_name="test",
            body=PLAN,
            github=True,
            findings=list(findings),
            resolutions="- Round 1: X",
        )
        assert CW_POSTS_RULE not in prompt
        assert prompt.count(CODEX_SESSION_POSTS_RULE) == 1
        assert f"cw plan-comment {TICKET} -c test --plan-only" in prompt
        assert "Edit .cw/plan-draft.md in place." in prompt


def test_a_revision_records_both_rounds(harness: Callable[..., Harness]) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix(), reviewer_reply(severity="NIT")])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.status == "stage_complete"
    ledger = _ledger()
    assert ledger.round == 2
    assert [f.original_severity for f in ledger.findings] == [_MUST_FIX, "NIT"]
    assert [f.raised_round for f in ledger.findings] == [1, 2]
    assert ledger.covers(compute_plan_draft_fingerprint(draft_body(REVISED)))


def test_an_untrusted_ledger_on_a_must_fix_round_starts_no_revision(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"plan_ledger_digest": "a" * 64})
    add_turn(h.runner, PLAN)
    _stations(h, reviewer=[_must_fix()])
    _revision(h, revise_turn_result(REVISED))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.details == "plan ledger untrusted: missing"
    assert _revision_calls(h) == []
