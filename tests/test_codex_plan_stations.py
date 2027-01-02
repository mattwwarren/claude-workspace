"""Tests for cw.codex_plan._stations: review stations and markers (#3060 R1)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
    PLAN_UNSOUND_BLOCKER_REASON,
)
from cw.codex_plan._plan_record import PLAN_SPEC_FRICTION_PREFIX, SpecRecord
from cw.codex_plan._prompt import render_blocking_posting
from cw.codex_plan._result import (
    PLAN_SOUNDNESS_MARKER_VERSION,
    PLAN_SPEC_MARKER_VERSION,
)
from cw.codex_plan._soundness_schema import PLAN_SOUNDNESS_OUTPUT_SCHEMA
from cw.codex_plan._stations import (
    PLAN_REVIEWER,
    PLAN_REVIEWER_OUTPUT_INSTRUCTIONS,
    PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS,
    PLAN_SOUNDNESS_REVIEWER,
    PLAN_STATIONS,
    STATION_BLOCK_REASONS,
    StationBlock,
    _reviewer_record,
    build_station_prompt,
    run_plan_stations,
    stamp_markers,
)
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import (
    CODEX_ERROR,
    CODEX_MODEL_CAPACITY,
    PLAN_REVIEWER_ROLE,
    PLAN_SOUNDNESS_REVIEWER_ROLE,
    PLAN_STATION_AGENT_FILES,
)
from cw.codex_runner import CodexRunResult
from cw.codex_usage import UsageAccumulator
from cw.dev_queue.lifecycle import (
    _PLAN_SOUNDNESS_MARKER,
    _PLAN_SPEC_MARKER,
    _plan_body_signoff_ok,
)
from cw.exceptions import CwError
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models.usage import UsageStage
from cw.plan_ledger import FindingStatusReport
from cw.plan_review import (
    PLAN_LEDGER_OUTPUT_INSTRUCTIONS,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    STATION_OUTPUT_INSTRUCTIONS,
    VerdictReason,
)
from cw.plan_review._plan_assess import assess_finding
from cw.plan_review._plan_rules import (
    ABSENCE_RULE_IDS,
    PLAN_RULE_LIST_VERSION,
    PLAN_RULES,
)
from cw.plan_review._plan_schema import (
    PLAN_REVIEWER_OUTPUT_SCHEMA,
    PlanFinding,
    PlanStationDocument,
    parse_plan_reviewer_output,
)
from cw.read_only_guard import READ_ONLY_ROLE_WROTE
from cw.read_only_guard import _verify as guard_verify
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE, CW_POSTS_RULE
from tests._codex_review_helpers import (
    TEST_OWNER,
    _finding_payload,
    _populate_global_agents_dir,
    guard_repo,
    switch_branch_write,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.stage_ownership import architecture_pair
from tests._shared.workflow_text import _REPO_ROOT, _section_between
from tests._tool_fakes import (
    ScriptedCodexRunner,
    station_findings_doc,
    stdin_contains,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.codex_plan._stations import ReviewerGate, StationsOutcome

_PLAN = "## Summary\n\nThe plan.\n\n**Scope tier:** small\n"
_TODAY = date(2026, 11, 10)


def _stations(
    runner: ScriptedCodexRunner,
    worktree: Path,
    *,
    binding: bool = True,
    posts: TurnLog | None = None,
) -> StationsOutcome:
    return run_plan_stations(
        runner=runner,
        # A test that built its own repo keeps it; a bare directory gets one.
        worktree=worktree if (worktree / ".git").exists() else guard_repo(worktree),
        plan_text=_PLAN,
        model="gpt-plan",
        reasoning_effort="high",
        session_id="sess-st",
        binding=binding,
        github=True,
        owner=TEST_OWNER,
        report_posts=(posts or TurnLog()).add,
    )


def _runner(reviewer: CodexRunResult, soundness: CodexRunResult) -> ScriptedCodexRunner:
    return (
        ScriptedCodexRunner()
        .add(stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"), soundness)
        .add(stdin_contains(f"You are the {PLAN_REVIEWER}"), reviewer)
    )


def _clean(role: str) -> CodexRunResult:
    return station_findings_doc(role)


def _stray(repo: Path) -> None:
    (repo / "stray.txt").write_text("wrote\n", encoding="utf-8")


def _writing_reviewer(
    write: Callable[[], None], reply: CodexRunResult | None = None
) -> ScriptedCodexRunner:
    """A Plan Reviewer turn that writes, then a clean Soundness station."""

    def _reviewer(_argv: list[str], _stdin: str | None) -> CodexRunResult:
        write()
        return reply or _clean(PLAN_REVIEWER)

    return (
        ScriptedCodexRunner()
        .add(
            stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        .add(stdin_contains(f"You are the {PLAN_REVIEWER}"), _reviewer)
    )


class TestVerdicts:
    def test_both_clean_is_clean_and_markers_stamp(self, tmp_path: Path) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.clean
        assert len(runner.calls) == 2
        stamped = stamp_markers(_PLAN, today=_TODAY)
        assert _plan_body_signoff_ok(stamped)
        lines = stamped.splitlines()
        assert lines[0] == (
            f"{_PLAN_SPEC_MARKER}: 2026-11-10 {PLAN_SPEC_MARKER_VERSION} -->"
        )
        assert lines[1] == (
            f"{_PLAN_SOUNDNESS_MARKER}: 2026-11-10 {PLAN_SOUNDNESS_MARKER_VERSION} -->"
        )

    def test_blocking_reviewer_parks_and_skips_soundness(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unreviewable"
        assert outcome.block.retry_eligible is False
        assert "MUST_FIX finding from Plan Reviewer" in outcome.block.details
        assert len(runner.calls) == 1

    def test_blocking_soundness_reviewer_parks_unsound(self, tmp_path: Path) -> None:
        runner = _runner(
            _clean(PLAN_REVIEWER),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="MUST_FIX"),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unsound"
        assert "MUST_FIX" in outcome.block.details

    def test_a_must_fix_block_carries_its_role_and_lines(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER, severity="MUST_FIX", severities=["SHOULD_FIX"]
            ),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        block = _stations(runner, tmp_path).block
        assert block is not None
        assert block.role == PLAN_REVIEWER
        (line,) = block.must_fix
        assert line.startswith(f"- {PLAN_REVIEWER} [MUST_FIX] ")
        assert line in block.details

    @pytest.mark.parametrize("status", ["degraded", "failed"])
    def test_a_non_must_fix_block_carries_no_role(
        self, tmp_path: Path, status: str
    ) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, status=status, detail="x"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        block = _stations(runner, tmp_path).block
        assert block is not None
        assert block.role is None
        assert block.must_fix == ()

    def test_should_fix_only_is_clean(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.clean
        assert any("SHOULD_FIX" in line for line in outcome.findings)

    @pytest.mark.parametrize("status", ["degraded", "failed"])
    def test_degraded_or_failed_is_not_clean(self, tmp_path: Path, status: str) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, status=status, detail="no ticket"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unreviewable"
        assert status in outcome.block.details
        assert outcome.block.retry_eligible is False

    def test_rejected_item_is_not_clean(self, tmp_path: Path) -> None:
        bad = station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="BOGUS")
        runner = _runner(_clean(PLAN_REVIEWER), bad)
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unsound"
        assert "failed validation" in outcome.block.details

    def test_capacity_failure_is_the_only_retryable_one(self, tmp_path: Path) -> None:
        capacity = CodexRunResult(
            returncode=1,
            stdout=(
                '{"type":"turn.failed","error":{"message":'
                '"Selected model is at capacity. Please try a different model."}}\n'
            ),
            stderr="",
        )
        runner = _runner(capacity, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == CODEX_MODEL_CAPACITY
        assert outcome.block.retry_eligible is True

    def test_a_binding_usage_limit_is_retryable_under_its_own_reason(
        self, tmp_path: Path
    ) -> None:
        """#4171: the station blocks ``codex_usage_limit``, codex's message kept."""
        runner = _runner(usage_limit_result(), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "codex_usage_limit"
        assert outcome.block.retry_eligible is True
        assert outcome.block.details == (
            f"{PLAN_REVIEWER} station failed: codex_usage_limit ({USAGE_LIMIT_MESSAGE})"
        )

    def test_an_advisory_usage_limit_does_not_block(self, tmp_path: Path) -> None:
        runner = _runner(usage_limit_result(), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.block is None
        assert len(runner.calls) == 2

    def test_other_failure_is_codex_error(self, tmp_path: Path) -> None:
        crash = CodexRunResult(returncode=2, stdout="", stderr="boom")
        runner = _runner(crash, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == "codex_error"
        assert outcome.block.retry_eligible is False

    def test_a_station_that_writes_blocks_a_binding_run(self, tmp_path: Path) -> None:
        """#4249: a guard refusal stops a binding run, restored or not."""
        repo = guard_repo(tmp_path)
        runner = _writing_reviewer(lambda: _stray(repo))

        outcome = _stations(runner, tmp_path)

        assert outcome.block is not None
        assert outcome.block.reason == READ_ONLY_ROLE_WROTE
        assert outcome.block.retry_eligible is False
        assert "stray.txt" in outcome.block.details
        assert outcome.restored_roles == ()
        assert len(runner.calls) == 1
        assert not (repo / "stray.txt").exists()

    def test_a_restored_advisory_write_runs_the_next_station(
        self, tmp_path: Path
    ) -> None:
        """#4397 R7: a verified restore keeps the park; its output is discarded."""
        repo = guard_repo(tmp_path)
        runner = _writing_reviewer(
            lambda: _stray(repo),
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
        )

        outcome = _stations(runner, tmp_path, binding=False)

        assert outcome.block is None
        assert outcome.restored_roles == (PLAN_REVIEWER,)
        assert outcome.reviewer_findings == ()
        assert outcome.unusable is None
        (line,) = outcome.findings
        assert line.startswith(f"- role={PLAN_REVIEWER};")
        assert "stray.txt" in line
        assert len(runner.calls) == 2
        assert not (repo / "stray.txt").exists()

    @pytest.mark.parametrize("binding", [True, False])
    def test_a_non_restorable_write_blocks_and_stops(
        self, tmp_path: Path, binding: bool
    ) -> None:
        repo = guard_repo(tmp_path)
        runner = _writing_reviewer(lambda: switch_branch_write(repo))

        outcome = _stations(runner, tmp_path, binding=binding)

        assert outcome.block is not None
        assert outcome.block.reason == READ_ONLY_ROLE_WROTE
        assert outcome.block.restored is False
        assert outcome.restored_roles == ()
        assert len(runner.calls) == 1

    def test_a_failed_before_snapshot_keeps_the_advisory_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No turn launches, so nothing was written and nothing blocks."""

        def _boom(*_a: object, **_k: object) -> object:
            msg = "git gone"
            raise CwError(msg)

        repo = guard_repo(tmp_path)
        monkeypatch.setattr(guard_verify, "take_snapshot", _boom)
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))

        outcome = _stations(runner, repo, binding=False)

        assert outcome.block is None
        assert outcome.restored_roles == ()
        assert outcome.unusable is None
        assert len(outcome.findings) == 2
        assert all("codex_error" in line for line in outcome.findings)
        assert runner.calls == []

    @pytest.mark.parametrize(
        ("reply", "unusable"),
        [
            (
                CodexRunResult(
                    returncode=0, stdout="", stderr="", output_file_content="prose"
                ),
                VerdictReason.REVIEWER_OUTPUT_UNPARSEABLE,
            ),
            (
                station_findings_doc(PLAN_REVIEWER, status="degraded", detail="x"),
                VerdictReason.REVIEWER_NOT_OK,
            ),
            (
                station_findings_doc(PLAN_SOUNDNESS_REVIEWER),
                VerdictReason.REVIEWER_NOT_OK,
            ),
            (
                station_findings_doc(PLAN_REVIEWER, severity="BOGUS"),
                VerdictReason.REVIEWER_NOT_OK,
            ),
            (CodexRunResult(returncode=2, stdout="", stderr="boom"), None),
            (usage_limit_result(), None),
            (station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"), None),
        ],
        ids=[
            "unparseable",
            "degraded",
            "wrong-role",
            "rejected-item",
            "crash",
            "usage-limit",
            "ok",
        ],
    )
    def test_the_reviewer_output_is_classified_as_unusable(
        self, tmp_path: Path, reply: CodexRunResult, unusable: VerdictReason | None
    ) -> None:
        runner = _runner(reply, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.unusable is unusable
        assert outcome.block is None
        assert len(runner.calls) == 2

    def test_no_document_and_no_failure_is_not_ok(self) -> None:
        assert _reviewer_record([], [], []).unusable is VerdictReason.REVIEWER_NOT_OK

    def test_advisory_runs_both_and_never_blocks(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="MUST_FIX"),
        )
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.block is None
        assert len(runner.calls) == 2
        assert len(outcome.findings) == 2

    def test_advisory_mixed_severities_list_each_finding_once(
        self, tmp_path: Path
    ) -> None:
        """#3527: a MUST_FIX restatement is never re-appended beside SHOULD_FIX."""
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER, severity="MUST_FIX", severities=("SHOULD_FIX",)
            ),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )

        outcome = _stations(runner, tmp_path, binding=False)

        assert outcome.block is None
        assert len(outcome.findings) == 2
        must_fix = [f for f in outcome.findings if "MUST_FIX finding from" in f]
        assert len(must_fix) == 1
        assert not any("MUST_FIX findings:" in f for f in outcome.findings)

    def test_advisory_degraded_status_with_findings_keeps_its_detail(
        self, tmp_path: Path
    ) -> None:
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER,
                severity="SHOULD_FIX",
                status="degraded",
                detail="ticket unreadable",
            ),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )

        outcome = _stations(runner, tmp_path, binding=False)

        assert outcome.block is None
        assert any(
            "returned status degraded: ticket unreadable" in f for f in outcome.findings
        )
        assert any("SHOULD_FIX finding from" in f for f in outcome.findings)

    def test_advisory_failure_detail_is_preserved(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER, status="failed", detail="station unavailable"
            ),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.block is None
        assert any("station unavailable" in finding for finding in outcome.findings)
        assert len(runner.calls) == 2

    def test_advisory_missing_document_detail_is_preserved(
        self, tmp_path: Path
    ) -> None:
        missing = CodexRunResult(returncode=0, stdout="", stderr="")
        runner = _runner(missing, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.block is None
        assert any(
            "Plan Reviewer station failed" in finding for finding in outcome.findings
        )
        assert len(runner.calls) == 2


class TestStationNames:
    def test_the_station_order_is_an_explicit_declaration(self) -> None:
        """#3484: order and names no longer derive from mapping insertion order."""
        assert PLAN_STATIONS == ("Plan Reviewer", "Plan Soundness Reviewer")
        assert PLAN_STATIONS == (PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER)
        assert PLAN_REVIEWER is PLAN_REVIEWER_ROLE
        assert PLAN_SOUNDNESS_REVIEWER is PLAN_SOUNDNESS_REVIEWER_ROLE
        assert set(PLAN_STATION_AGENT_FILES) == set(PLAN_STATIONS)

    def test_the_block_reasons_are_the_vocab_constants(self) -> None:
        """#3499: no inline reason literals."""
        assert {
            PLAN_REVIEWER: PLAN_UNREVIEWABLE_BLOCKER_REASON,
            PLAN_SOUNDNESS_REVIEWER: PLAN_UNSOUND_BLOCKER_REASON,
        } == STATION_BLOCK_REASONS


class TestLaunch:
    def test_station_argv_inherits_policy_with_no_timeout(self, tmp_path: Path) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, tmp_path)
        for call in runner.calls:
            argv = call["argv"]
            assert isinstance(argv, list)
            assert not any(a.startswith("approval_policy=") for a in argv)
            assert "--sandbox" not in argv
            assert call["timeout"] is None
            assert argv[-2:] == ["-m", "gpt-plan"]

    def test_prompt_never_asks_for_a_marker(self) -> None:
        prompt = build_station_prompt(PLAN_REVIEWER, "SPEC TEXT", _PLAN, posting="")
        assert "SPEC TEXT" in prompt
        assert _PLAN.rstrip() in prompt
        assert "plan-spec-reviewed" not in prompt
        assert "marker" not in STATION_OUTPUT_INSTRUCTIONS.lower()

    def test_prompt_tells_the_station_not_to_write(self) -> None:
        # #4253: cw passes no --sandbox, so the prompt states the rule.
        prompt = build_station_prompt(PLAN_REVIEWER, "SPEC TEXT", _PLAN, posting="")
        assert "Do not write; cw verifies and refuses any change." in prompt
        assert "read-only" not in prompt

    @pytest.mark.parametrize(
        ("role", "output_instructions"),
        [
            (PLAN_REVIEWER, PLAN_REVIEWER_OUTPUT_INSTRUCTIONS),
            (PLAN_SOUNDNESS_REVIEWER, PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS),
        ],
    )
    def test_prompt_ends_with_the_stations_own_posting_rules(
        self, role: str, output_instructions: str
    ) -> None:
        """#4601: a station posts its own MUST_FIX findings; cw posts none."""
        posting = render_blocking_posting("T-1", "acme", role, github=True)
        prompt = build_station_prompt(role, "SPEC TEXT", _PLAN, posting=posting)
        assert CW_POSTS_RULE not in prompt
        assert prompt.count(CODEX_SESSION_POSTS_RULE) == 1
        assert prompt.endswith(f"{output_instructions}\n\n{posting.rstrip()}\n")
        assert '--header "## Blocking Review Findings"' in posting
        assert f'--subheading "### {role}"' in posting
        assert "Only if your document has a MUST_FIX finding" in posting

    def test_each_station_is_launched_with_its_posting_section(
        self, tmp_path: Path
    ) -> None:
        """cw posts no blocking finding, so the launch must carry this."""
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, tmp_path)
        roles = (PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER)
        for call, role in zip(runner.calls, roles, strict=True):
            posting = render_blocking_posting(
                TEST_OWNER.ticket_id, TEST_OWNER.client, role, github=True
            )
            assert posting.rstrip() in str(call["stdin"])

    def test_no_posting_section_means_no_post_rule(self) -> None:
        prompt = build_station_prompt(PLAN_REVIEWER, "SPEC TEXT", _PLAN, posting="")
        assert CODEX_SESSION_POSTS_RULE not in prompt
        assert prompt.endswith(PLAN_REVIEWER_OUTPUT_INSTRUCTIONS)

    def test_missing_spec_is_named(self) -> None:
        prompt = build_station_prompt(PLAN_REVIEWER, "  ", _PLAN, posting="")
        assert "no agent specification was found" in prompt


class TestSpecResolution:
    def test_stations_receive_current_architecture_instruction(
        self, tmp_path: Path
    ) -> None:
        repo = guard_repo(tmp_path)
        agents = repo / ".claude" / "agents"
        agents.mkdir(parents=True)
        for filename in PLAN_STATION_AGENT_FILES.values():
            source = _REPO_ROOT / ".claude" / "agents" / filename
            (agents / filename).write_bytes(source.read_bytes())
        architecture = repo / "ARCHITECTURE.md"
        architecture.write_bytes((_REPO_ROOT / architecture.name).read_bytes())

        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, repo)
        for call, role in zip(runner.calls, PLAN_STATIONS, strict=True):
            spec = _section_between(
                str(call["stdin"]), "## Agent Specification", "## Plan Under Review"
            )
            assert (agents / PLAN_STATION_AGENT_FILES[role]).read_text().strip() in spec
            assert "ARCHITECTURE.md" in spec
            assert "Read the *current* §7/§8" in spec
        architecture_pair(architecture)

    def test_repo_spec_wins(self, tmp_path: Path) -> None:
        agents = guard_repo(tmp_path) / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "plan-reviewer.md").write_text("REPO REVIEWER SPEC", encoding="utf-8")
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, tmp_path)
        stdin = str(runner.calls[0]["stdin"])
        assert "REPO REVIEWER SPEC" in stdin

    def test_global_spec_is_the_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        global_dir = tmp_path / "global-agents"
        _populate_global_agents_dir(
            global_dir,
            plan_reviewer="GLOBAL REVIEWER",
            plan_soundness_reviewer="GLOBAL SOUNDNESS",
        )
        monkeypatch.setattr(
            "cw.codex_review._context._agent_spec._GLOBAL_AGENTS_DIR", global_dir
        )
        worktree = tmp_path / "wt"
        worktree.mkdir()
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, worktree)
        assert "GLOBAL REVIEWER" in str(runner.calls[0]["stdin"])
        assert "GLOBAL SOUNDNESS" in str(runner.calls[1]["stdin"])
        assert set(PLAN_STATION_AGENT_FILES) == {PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER}


class TestUsageRecording:
    """#3063: station turns record as PLAN_STATION under their real role names."""

    def test_each_station_records_under_its_role_name(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        acc = UsageAccumulator("sess-st", "T-st", {})
        scripted = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        recorder = acc.recording_runner(UsageStage.PLAN, scripted)

        with caplog.at_level("WARNING", logger="cw.codex_usage"):
            run_plan_stations(
                runner=recorder,
                worktree=guard_repo(tmp_path),
                plan_text=_PLAN,
                model="gpt-plan",
                reasoning_effort="high",
                session_id="sess-st",
                binding=True,
                github=True,
                owner=TEST_OWNER,
                report_posts=TurnLog().add,
            )

        # The scripted stations return no usage, so each completed turn warns
        # with its real role name and the PLAN_STATION stage.
        usage_messages = [
            r.getMessage() for r in caplog.records if r.name == "cw.codex_usage"
        ]
        assert len(usage_messages) == 2
        for role in (PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER):
            assert any(f"role={role} " in m for m in usage_messages)
        assert all("stage=plan_station" in m for m in usage_messages)
        snapshot = acc.snapshot()
        assert snapshot is not None
        assert snapshot.usage.unavailable_turns == 2


# --- #4246: the Plan Reviewer rule classifier ----------------------------------

_REJECT_HEADER = "**Reject (MUST_FIX) if:**"
_INLINE_REJECT = "**Reject (MUST_FIX) if** "
#: The digest of the rule table per list version; a table edit needs a new one.
_PINNED_DIGESTS = {
    1: "06b653137fc74211418d2a52c3f92be5a3a00e5be6e6e5d7a7daf4850d9fde3d",
    2: "3979505806cda04ed9d02d670a04aba74d6d46676fd2e4b0e99e0fbd871fdc1b",
}
_ABSENCE_IDS = {
    "C1.4",
    "C1.8",
    "C1.9",
    "C1.10",
    "C2.1",
    "C2.2",
    "C3.1",
    "C4.1",
    "C4.3",
}
_RULE_PLAN = "## Touch-point Contract\n\nThe plan calls the existing helper here.\n"
_QUOTE = "The plan calls the existing helper"
_EMPTY_SHA = hashlib.sha256(b"").hexdigest()


def _reject_bullets(text: str) -> dict[str, tuple[str, str]]:
    """``{C<check>.<n>: (check, bullet)}`` from the spec's reject lists."""
    rules: dict[str, tuple[str, str]] = {}
    for check in ("1", "2", "3", "4"):
        end = f"### Check {int(check) + 1}"
        section = _section_between(text, f"### Check {check}", end)
        lines = section.split(_REJECT_HEADER, 1)[1].lstrip("\n").splitlines()
        bullets = []
        for line in lines:
            if not line.startswith("- "):
                break
            bullets.append(line.removeprefix("- "))
        for index, bullet in enumerate(bullets, 1):
            rules[f"C{check}.{index}"] = (check, bullet)
    check_5 = _section_between(text, "### Check 5")
    (inline,) = [ln for ln in check_5.splitlines() if ln.startswith(_INLINE_REJECT)]
    rules["C5.1"] = ("5", inline.removeprefix(_INLINE_REJECT))
    return rules


def _plan_fields(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "check": "1",
        "category": "Other",
        "rule_id": "C1.1",
        "rule_evidence": _QUOTE,
        "kind": "gap",
    }
    return {**fields, **overrides}


def _finding(**overrides: object) -> PlanFinding:
    return PlanFinding.model_validate(
        {**_finding_payload(), **_plan_fields(), **overrides}
    )


def _assess(**overrides: object) -> tuple[str, str]:
    assessment = assess_finding(_finding(**overrides), _RULE_PLAN)
    return assessment.reason, assessment.effective_severity


def _reviewer(**plan_fields: object) -> CodexRunResult:
    """A Plan Reviewer MUST_FIX carrying *plan_fields* over the defaults."""
    return station_findings_doc(
        PLAN_REVIEWER, severity="MUST_FIX", plan_fields=_plan_fields(**plan_fields)
    )


def _rewrite_findings(
    reply: CodexRunResult,
    rewrite: Callable[[list[dict[str, object]]], list[object]],
) -> CodexRunResult:
    """*reply* with its findings replaced by ``rewrite(findings)``."""
    assert reply.output_file_content is not None
    document = json.loads(reply.output_file_content)
    document["findings"] = rewrite(document["findings"])
    return dataclasses.replace(reply, output_file_content=json.dumps(document))


def _downgrades(outcome: StationsOutcome) -> list[str]:
    return [
        t
        for t in outcome.friction()
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]


def _bundle_files(pattern: str) -> list[Path]:
    return sorted(diagnostics_bundle_dir("sess-st").glob(pattern))


def _object_nodes(node: object) -> list[dict[str, object]]:
    if isinstance(node, list):
        return [found for item in node for found in _object_nodes(item)]
    if not isinstance(node, dict):
        return []
    own = [node] if node.get("type") == "object" else []
    return own + [found for value in node.values() for found in _object_nodes(value)]


class TestPlanRuleTable:
    def test_table_matches_the_repo_reviewer_spec_one_to_one(self) -> None:
        spec = (_REPO_ROOT / ".claude/agents/plan-reviewer.md").read_text(
            encoding="utf-8"
        )
        expected = _reject_bullets(spec)
        assert len(expected) == 21
        table = {
            key: (rule.check, rule.bullet_prefix) for key, rule in PLAN_RULES.items()
        }
        assert table == expected

    def test_table_digest_is_pinned_to_the_list_version(self) -> None:
        table = {
            key: [rule.check, rule.bullet_prefix] for key, rule in PLAN_RULES.items()
        }
        digest = hashlib.sha256(
            json.dumps(table, sort_keys=True).encode("utf-8")
        ).hexdigest()
        assert digest == _PINNED_DIGESTS[PLAN_RULE_LIST_VERSION]

    def test_absence_rules_are_the_declared_set(self) -> None:
        assert set(ABSENCE_RULE_IDS) == _ABSENCE_IDS
        assert set(PLAN_RULES) >= _ABSENCE_IDS


class TestPlanReviewerSchema:
    def test_the_plan_schema_is_strict_mode_compatible(self) -> None:
        nodes = _object_nodes(PLAN_REVIEWER_OUTPUT_SCHEMA)
        assert nodes
        for node in nodes:
            properties = node["properties"]
            assert isinstance(properties, dict)
            assert node["additionalProperties"] is False
            assert node["required"] == list(properties)
        assert "default" not in json.dumps(PLAN_REVIEWER_OUTPUT_SCHEMA)
        finding = PLAN_REVIEWER_OUTPUT_SCHEMA["$defs"]["PlanFinding"]["properties"]
        assert finding["rule_id"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
        assert finding["rule_evidence"]["type"] == "string"
        assert "anyOf" not in finding["rule_evidence"]
        assert finding["check"]["enum"] == ["1", "2", "3", "4", "5"]
        assert finding["category"]["enum"] == ["Citation", "Format-Only", "Other"]
        assert finding["kind"]["enum"] == ["gap", "decision"]
        for key in ("check", "category", "kind"):
            assert finding[key]["type"] == "string"
            assert "anyOf" not in finding[key]
        assert "escalation" not in finding
        assert "no_diff_anchor" not in finding

    def test_only_the_plan_reviewer_gets_the_plan_schema(self, tmp_path: Path) -> None:
        schemas: dict[str, dict[str, object]] = {}

        def _reply(role: str) -> Callable[[list[str], str | None], CodexRunResult]:
            def _read(argv: list[str], _stdin: str | None) -> CodexRunResult:
                path = argv[argv.index("--output-schema") + 1]
                schemas[role] = json.loads(Path(path).read_text(encoding="utf-8"))
                return _clean(role)

            return _read

        runner = (
            ScriptedCodexRunner()
            .add(
                stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"),
                _reply(PLAN_SOUNDNESS_REVIEWER),
            )
            .add(stdin_contains(f"You are the {PLAN_REVIEWER}"), _reply(PLAN_REVIEWER))
        )
        assert _stations(runner, tmp_path).clean
        reviewer_defs = schemas[PLAN_REVIEWER]["$defs"]
        soundness_defs = schemas[PLAN_SOUNDNESS_REVIEWER]["$defs"]
        assert isinstance(reviewer_defs, dict)
        assert isinstance(soundness_defs, dict)
        assert "PlanFinding" in reviewer_defs
        assert "Finding" not in reviewer_defs
        assert "Finding" in soundness_defs
        assert "PlanFinding" not in soundness_defs
        soundness_props = schemas[PLAN_SOUNDNESS_REVIEWER]["properties"]
        reviewer_props = schemas[PLAN_REVIEWER]["properties"]
        assert isinstance(soundness_props, dict)
        assert isinstance(reviewer_props, dict)
        assert {"verdict", "degraded_causes"} <= set(soundness_props)
        assert "verdict" not in reviewer_props
        assert "degraded_causes" not in reviewer_props

    def test_only_the_plan_reviewer_prompt_lists_the_closed_rules(self) -> None:
        reviewer = build_station_prompt(PLAN_REVIEWER, "SPEC", _PLAN, posting="")
        soundness = build_station_prompt(
            PLAN_SOUNDNESS_REVIEWER, "SPEC", _PLAN, posting=""
        )
        for rule_id, rule in PLAN_RULES.items():
            assert f"\n- {rule_id}: {rule.bullet_prefix}\n" in reviewer
        assert "authoritative" in reviewer
        assert "so Check 5 is N/A." in reviewer
        assert "C1.1" not in soundness
        assert soundness.endswith(PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS)
        assert "degraded_causes" not in reviewer
        assert "verdict (MUST_FIX" in soundness

    def test_null_findings_parse_to_an_empty_document(self) -> None:
        content = json.dumps(
            {
                "reviewer_role": PLAN_REVIEWER,
                "status": "ok",
                "detail": "checked every section",
                "findings": None,
            }
        )
        parsed = parse_plan_reviewer_output(content)
        assert parsed is not None
        document, rejected = parsed
        assert document.findings == []
        assert getattr(document, "plan_findings", None) == []
        assert rejected == []

    @pytest.mark.parametrize(
        "content",
        [None, "not json", "[]", '{"findings": {}}'],
        ids=["no-output", "undecodable", "not-an-object", "findings-not-a-list"],
    )
    def test_unusable_output_parses_to_none(self, content: str | None) -> None:
        assert parse_plan_reviewer_output(content) is None

    def test_a_non_json_reply_blocks_the_station(self, tmp_path: Path) -> None:
        garbled = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content="not json"
        )
        runner = _runner(garbled, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.details.startswith(f"{PLAN_REVIEWER} station failed:")
        assert outcome.assessments == ()
        assert len(runner.calls) == 1

    def test_a_non_dict_item_is_rejected_and_keeps_alignment(self) -> None:
        reply = _rewrite_findings(
            station_findings_doc(
                PLAN_REVIEWER,
                severity="MUST_FIX",
                severities=("SHOULD_FIX",),
                plan_fields=_plan_fields(),
            ),
            lambda items: [
                {**items[0], "rule_id": "ARCH-0"},
                "not a finding",
                {**items[1], "rule_id": "ARCH-2"},
            ],
        )
        parsed = parse_plan_reviewer_output(reply.output_file_content)
        assert parsed is not None
        document, rejected = parsed
        assert isinstance(document, PlanStationDocument)
        assert len(rejected) == 1
        assert [f.severity for f in document.findings] == ["MUST_FIX", "SHOULD_FIX"]
        assert [(p.severity, p.rule_id) for p in document.plan_findings] == [
            ("MUST_FIX", "ARCH-0"),
            ("SHOULD_FIX", "ARCH-2"),
        ]


class TestRuleBoundary:
    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"rule_id": None}, "missing"),
            ({"rule_id": ""}, "missing"),
            ({"rule_id": "   "}, "missing"),
            ({"rule_id": " C1.1 "}, "ok"),
            ({"rule_id": 5}, "missing"),
            ({"check": "  "}, "wrong_check"),
        ],
    )
    def test_null_missing_blank_and_padded_inputs_normalize(
        self, overrides: dict[str, object], reason: str
    ) -> None:
        assert _assess(**overrides)[0] == reason

    @pytest.mark.parametrize("evidence", [None, "", "    ", "x" * 19])
    def test_rule_evidence_below_the_minimum_is_no_evidence(
        self, evidence: object
    ) -> None:
        assert _assess(rule_evidence=evidence, rule_id="C1.4") == (
            "no_evidence",
            "SHOULD_FIX",
        )

    def test_twenty_chars_pass_for_an_absence_rule(self) -> None:
        assert _assess(rule_evidence="x" * 20, rule_id="C1.4") == ("ok", "MUST_FIX")

    @pytest.mark.parametrize(
        ("evidence", "reason"),
        [
            ("the plan never says anything like this", "no_evidence"),
            ("QQQQQQQQQQcalls the ex", "ok"),
            ("QQQQQQQQQQQcalls the e", "no_evidence"),
            # No raw run of 12 characters occurs in the plan: only whitespace
            # normalization can match it.
            ("The plan\ncalls the\nexisting\nhelper", "ok"),
        ],
        ids=["no-quote", "12-chars", "11-chars", "rewrapped"],
    )
    def test_present_content_rules_need_a_verbatim_plan_quote(
        self, evidence: str, reason: str
    ) -> None:
        assert _assess(rule_evidence=evidence)[0] == reason

    def test_a_quote_matches_a_line_wrapped_plan(self) -> None:
        plan = _RULE_PLAN.replace(_QUOTE, "The plan\ncalls the\nexisting\nhelper")
        finding = _finding(rule_evidence=_QUOTE)
        assert assess_finding(finding, plan).reason == "ok"

    def test_absence_rules_need_only_the_length_test(self) -> None:
        for rule_id in sorted(ABSENCE_RULE_IDS):
            check = PLAN_RULES[rule_id].check
            evidence = "no such section is present anywhere"
            assert _assess(rule_id=rule_id, check=check, rule_evidence=evidence) == (
                "ok",
                "MUST_FIX",
            )

    @pytest.mark.parametrize(
        ("check", "category", "reason"),
        [
            ("5", "Other", "exempt_citation"),
            ("5", "Citation", "exempt_citation"),
            ("1", "Citation", "exempt_citation"),
            ("2", "Citation", "missing"),
        ],
    )
    def test_citation_exemption_covers_check_5_and_check_1_citation_only(
        self, check: str, category: str, reason: str
    ) -> None:
        assert _assess(check=check, category=category, rule_id=None)[0] == reason

    @pytest.mark.parametrize("severity", ["SHOULD_FIX", "DEBT", "NIT", "PRINCIPLE"])
    def test_only_must_fix_is_downgraded(self, severity: str) -> None:
        assert _assess(severity=severity, rule_id=None) == ("not_must_fix", severity)

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("decision", "decision"),
            ("gap", "gap"),
            (None, "gap"),
            ("", "gap"),
            ("maybe", "gap"),
        ],
    )
    def test_kind_normalizes_to_gap_unless_decision(
        self, kind: object, expected: str
    ) -> None:
        assert assess_finding(_finding(kind=kind), _RULE_PLAN).kind == expected


class TestRecordOnly:
    def test_a_soundness_must_fix_without_a_rule_is_never_classified(
        self, tmp_path: Path
    ) -> None:
        runner = _runner(
            _clean(PLAN_REVIEWER),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="MUST_FIX"),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        assert outcome.block.reason == PLAN_UNSOUND_BLOCKER_REASON
        assert outcome.assessments == ()
        assert _downgrades(outcome) == []

    def test_a_check_5_citation_without_a_rule_is_not_remapped(
        self, tmp_path: Path
    ) -> None:
        reviewer = _reviewer(
            check="5",
            category="Citation",
            rule_id=None,
            rule_evidence="quote 'use redis' is unmatched at line 3",
        )
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        (assessment,) = outcome.assessments
        assert assessment.reason == "exempt_citation"
        assert assessment.effective_severity == "MUST_FIX"
        assert outcome.block is not None

    def test_a_wrong_role_rule_id_is_recorded_as_a_downgrade(
        self, tmp_path: Path
    ) -> None:
        reviewer = _reviewer(rule_id="ARCH-2")
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        assert outcome.block is not None
        assert outcome.block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
        assert outcome.assessments[0].reason == "unknown"
        assert _downgrades(outcome) == [
            "plan rule downgrade: Plan Reviewer finding=0 check=1 "
            "rule=ARCH-2 reason=unknown MUST_FIX->SHOULD_FIX"
        ]

    def test_a_valid_id_from_the_wrong_check_is_recorded_as_a_downgrade(
        self, tmp_path: Path
    ) -> None:
        reviewer = _reviewer(rule_id="C1.1", check="2")
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        assert outcome.assessments[0].reason == "wrong_check"
        (token,) = _downgrades(outcome)
        assert "check=2 rule=C1.1 reason=wrong_check" in token

    def test_a_correctly_mapped_rejection_keeps_must_fix(self, tmp_path: Path) -> None:
        reviewer = _reviewer(rule_evidence="quoted: **Scope tier:** small")
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        (assessment,) = outcome.assessments
        assert assessment.reason == "ok"
        assert assessment.effective_severity == "MUST_FIX"
        assert _downgrades(outcome) == []
        assert outcome.block is not None

    @pytest.mark.parametrize("binding", [True, False])
    def test_the_block_is_identical_with_and_without_downgrades(
        self, tmp_path: Path, binding: bool
    ) -> None:
        downgraded = _stations(
            _runner(_reviewer(rule_id="ARCH-2"), _clean(PLAN_SOUNDNESS_REVIEWER)),
            tmp_path,
            binding=binding,
        )
        kept = _stations(
            _runner(
                _reviewer(rule_evidence="quoted: **Scope tier:** small"),
                _clean(PLAN_SOUNDNESS_REVIEWER),
            ),
            tmp_path,
            binding=binding,
        )
        assert _downgrades(downgraded)
        assert not _downgrades(kept)
        assert downgraded.block == kept.block
        assert downgraded.findings == kept.findings

    def test_downgrade_tokens_never_carry_model_text(self, tmp_path: Path) -> None:
        reviewer = _reviewer(rule_id="this plan omits the contract", check="one")
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        (token,) = _downgrades(outcome)
        assert "check=one rule=other reason=unknown" in token
        assert "omits" not in token
        assert "finding from" not in " ".join(outcome.friction())

    def test_a_rejected_plan_item_still_blocks_and_keeps_alignment(
        self, tmp_path: Path
    ) -> None:
        reviewer = _rewrite_findings(
            station_findings_doc(
                PLAN_REVIEWER,
                severity="MUST_FIX",
                severities=("BOGUS", "MUST_FIX"),
                plan_fields=_plan_fields(),
            ),
            lambda items: [
                {**item, "rule_id": f"ARCH-{index}"} for index, item in enumerate(items)
            ],
        )
        outcome = _stations(
            _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        assert outcome.block is not None
        assert "failed validation" in outcome.block.details
        assert [
            (a.finding_index, a.severity, a.reason) for a in outcome.assessments
        ] == [
            (0, "MUST_FIX", "unknown"),
            (1, "MUST_FIX", "unknown"),
        ]
        assert [a.rule_id for a in outcome.assessments] == ["ARCH-0", "ARCH-2"]

    def test_a_non_string_rule_id_never_reaches_the_shared_finding(
        self, tmp_path: Path
    ) -> None:
        outcome = _stations(
            _runner(_reviewer(rule_id=5), _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        assert outcome.block is not None
        assert outcome.block.must_fix
        assert "failed validation" not in outcome.block.details
        assert outcome.assessments[0].reason == "missing"


class TestSpecRecords:
    def test_repo_spec_hash_and_source_are_recorded(self, tmp_path: Path) -> None:
        agents = guard_repo(tmp_path) / ".claude" / "agents"
        agents.mkdir(parents=True)
        text = "REPO REVIEWER SPEC\n"
        (agents / "plan-reviewer.md").write_text(text, encoding="utf-8")
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert outcome.spec_records[0] == SpecRecord(PLAN_REVIEWER, "repo", digest)
        assert (
            f"{PLAN_SPEC_FRICTION_PREFIX}Plan Reviewer source=repo sha256={digest[:12]}"
            in outcome.friction()
        )

    def test_global_spec_hash_and_source_are_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        global_dir = tmp_path / "global-agents"
        _populate_global_agents_dir(global_dir, plan_reviewer="GLOBAL REVIEWER")
        monkeypatch.setattr(
            "cw.codex_review._context._agent_spec._GLOBAL_AGENTS_DIR", global_dir
        )
        worktree = tmp_path / "wt"
        worktree.mkdir()
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, worktree)
        digest = hashlib.sha256(b"GLOBAL REVIEWER").hexdigest()
        assert outcome.spec_records[0] == SpecRecord(PLAN_REVIEWER, "global", digest)
        assert outcome.spec_records[1].source == "none"

    def test_an_absent_spec_records_the_empty_hash(self, tmp_path: Path) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, tmp_path)
        assert outcome.spec_records == (
            SpecRecord(PLAN_REVIEWER, "none", _EMPTY_SHA),
            SpecRecord(PLAN_SOUNDNESS_REVIEWER, "none", _EMPTY_SHA),
        )
        assert outcome.friction() == [
            f"{PLAN_SPEC_FRICTION_PREFIX}{role} source=none sha256={_EMPTY_SHA[:12]}"
            for role in PLAN_STATIONS
        ]

    def test_a_skipped_station_records_no_spec(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path)
        assert [r.role for r in outcome.spec_records] == [PLAN_REVIEWER]


class TestClassificationSidecar:
    def test_the_sidecar_records_each_classification(self, tmp_path: Path) -> None:
        reply = _reviewer(rule_id="ARCH-2", kind="decision")
        assert reply.output_file_content is not None
        doc = json.loads(reply.output_file_content)
        second = {**doc["findings"][0], "severity": "SHOULD_FIX", "kind": "maybe"}
        doc["findings"].append(second)
        reviewer = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content=json.dumps(doc)
        )
        _stations(_runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path)
        (path,) = _bundle_files("plan-reviewer-classification-*.json")
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "rule_list_version": 2,
            "role": PLAN_REVIEWER,
            "spec_source": "none",
            "spec_sha256": _EMPTY_SHA,
            "plan_sha256": hashlib.sha256(_PLAN.encode("utf-8")).hexdigest(),
            "findings": [
                {
                    "finding_index": 0,
                    "severity": "MUST_FIX",
                    "effective_severity": "SHOULD_FIX",
                    "reason": "unknown",
                    "check": "1",
                    "category": "Other",
                    "rule_id": "ARCH-2",
                    "kind": "decision",
                },
                {
                    "finding_index": 1,
                    "severity": "SHOULD_FIX",
                    "effective_severity": "SHOULD_FIX",
                    "reason": "not_must_fix",
                    "check": "1",
                    "category": "Other",
                    "rule_id": "ARCH-2",
                    "kind": "gap",
                },
            ],
        }

    def test_the_role_document_carries_the_plan_fields(self, tmp_path: Path) -> None:
        reviewer = _reviewer(rule_id="ARCH-2")
        _stations(_runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path)
        (path,) = _bundle_files("plan-reviewer-document-*.json")
        document = json.loads(path.read_text(encoding="utf-8"))
        (finding,) = document["plan_findings"]
        assert finding["rule_id"] == "ARCH-2"
        assert finding["rule_evidence"] == _QUOTE
        assert "rule_id" not in document["findings"][0]

    def test_the_soundness_station_writes_no_sidecar(self, tmp_path: Path) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _stations(runner, tmp_path)
        assert _bundle_files("plan-soundness-reviewer-classification-*.json") == []
        (path,) = _bundle_files("plan-soundness-reviewer-document-*.json")
        assert "plan_findings" not in json.loads(path.read_text(encoding="utf-8"))

    def test_a_sidecar_write_failure_never_blocks(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        with (
            patch(
                "cw.codex_plan._plan_record.atomic_write_text",
                side_effect=OSError("disk full"),
            ),
            caplog.at_level("WARNING", logger="cw.codex_plan._plan_record"),
        ):
            outcome = _stations(runner, tmp_path)
        assert outcome.clean
        assert any(
            "classification sidecar persist failed" in r.getMessage()
            for r in caplog.records
        )
        assert _bundle_files("plan-reviewer-classification-*.json") == []


class TestReviewerRecord:
    """The Plan Reviewer's typed findings for the findings ledger (#4245)."""

    @pytest.mark.parametrize("binding", [True, False])
    def test_only_the_plan_reviewers_findings_are_carried(
        self, tmp_path: Path, binding: bool
    ) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="SHOULD_FIX"),
        )
        outcome = _stations(runner, tmp_path, binding=binding)
        (finding,) = outcome.reviewer_findings
        assert finding.summary == f"SHOULD_FIX finding from {PLAN_REVIEWER}"
        assert outcome.plan_reviewed is True

    def test_a_binding_must_fix_return_carries_the_fields(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path)
        assert outcome.block is not None
        (finding,) = outcome.reviewer_findings
        assert finding.severity == "MUST_FIX"
        assert outcome.plan_reviewed is True

    def test_degraded_keeps_findings_but_is_not_reviewed(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="NIT", status="degraded"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path, binding=False)
        assert len(outcome.reviewer_findings) == 1
        assert outcome.plan_reviewed is False

    def test_a_rejected_item_is_not_reviewed(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severities=["NIT", "BOGUS"]),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path, binding=False)
        assert len(outcome.reviewer_findings) == 1
        assert outcome.plan_reviewed is False

    def test_a_wrong_role_is_not_recorded(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="NIT"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _stations(runner, tmp_path, binding=False)
        assert outcome.reviewer_findings == ()
        assert outcome.plan_reviewed is False

    def test_a_failed_turn_is_not_recorded(self, tmp_path: Path) -> None:
        crash = CodexRunResult(returncode=2, stdout="", stderr="boom")
        outcome = _stations(
            _runner(crash, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path, binding=False
        )
        assert outcome.reviewer_findings == ()
        assert outcome.plan_reviewed is False

    def test_carrying_keeps_this_runs_reviewer_fields(self, tmp_path: Path) -> None:
        prior = _stations(
            _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path
        )
        current = _stations(
            _runner(
                station_findings_doc(PLAN_REVIEWER, severity="NIT", status="degraded"),
                _clean(PLAN_SOUNDNESS_REVIEWER),
            ),
            tmp_path,
            binding=False,
        )
        carried = current.carrying(prior)
        assert carried.reviewer_findings == current.reviewer_findings
        assert carried.plan_reviewed is False
        assert carried.spec_records == (*prior.spec_records, *current.spec_records)


class TestPostReports:
    """#4601: what each station posted reaches the run's log."""

    def test_both_stations_reports_are_collected(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER, document_fields={"posted_comment_ids": ["IC_1"]}
            ),
            station_findings_doc(
                PLAN_SOUNDNESS_REVIEWER,
                document_fields={
                    "posted_comment_ids": ["IC_2"],
                    "post_failure_reason": "no network",
                },
            ),
        )
        posts = TurnLog()
        _stations(runner, tmp_path, binding=False, posts=posts)
        assert posts.ids == ["IC_1", "IC_2"]
        assert posts.failures == ["no network"]

    def test_a_blocking_station_still_reports_its_post(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(
                PLAN_REVIEWER,
                severity="MUST_FIX",
                document_fields={"posted_comment_ids": ["IC_1"]},
            ),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        posts = TurnLog()
        outcome = _stations(runner, tmp_path, posts=posts)
        assert outcome.block is not None
        assert posts.ids == ["IC_1"]
        assert posts.failures == []

    @pytest.mark.parametrize("binding", [True, False])
    @pytest.mark.parametrize("role", PLAN_STATIONS)
    def test_a_silent_must_fix_station_is_a_post_failure(
        self, tmp_path: Path, role: str, *, binding: bool
    ) -> None:
        replies = {station: _clean(station) for station in PLAN_STATIONS}
        replies[role] = station_findings_doc(role, severity="MUST_FIX")
        runner = _runner(replies[PLAN_REVIEWER], replies[PLAN_SOUNDNESS_REVIEWER])
        posts = TurnLog()
        outcome = _stations(runner, tmp_path, binding=binding, posts=posts)
        assert posts.failures == [
            f"the {role} turn reported neither a comment id nor a post failure"
        ]
        assert outcome.clean is not binding

    def test_a_silent_station_with_no_must_fix_is_no_failure(
        self, tmp_path: Path
    ) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="SHOULD_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        posts = TurnLog()
        _stations(runner, tmp_path, posts=posts)
        assert posts.ids == []
        assert posts.failures == []


def _soundness(**document_fields: object) -> CodexRunResult:
    return station_findings_doc(
        PLAN_SOUNDNESS_REVIEWER,
        status="degraded",
        detail="no ARCHITECTURE.md to check the plan against",
        document_fields={"verdict": "NO_ISSUES", **document_fields},
    )


_MISSING_ARCHITECTURE = {
    "degraded_causes": [{"kind": "missing_document", "document": "ARCHITECTURE.md"}]
}


class TestOptionalDocumentWaiver:
    @pytest.mark.parametrize("binding", [True, False])
    def test_an_absent_document_passes_with_one_token(
        self, make_git_repo: Callable[[str], Path], binding: bool
    ) -> None:
        repo = make_git_repo(f"waiver-absent-{binding}")
        runner = _runner(_clean(PLAN_REVIEWER), _soundness(**_MISSING_ARCHITECTURE))
        outcome = _stations(runner, repo, binding=binding)
        assert outcome.block is None
        assert outcome.waived_documents == ("ARCHITECTURE.md",)
        tokens = [t for t in outcome.friction() if "soundness degraded" in t]
        assert tokens == [
            "plan soundness degraded passed (optional document missing): "
            "ARCHITECTURE.md"
        ]
        assert not any("returned status degraded" in line for line in outcome.findings)

    def test_a_present_document_without_sections_blocks_when_binding(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("waiver-present")
        (repo / "ARCHITECTURE.md").write_text("no sections\n")
        runner = _runner(_clean(PLAN_REVIEWER), _soundness(**_MISSING_ARCHITECTURE))
        outcome = _stations(runner, repo, binding=True)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unsound"
        assert outcome.waived_documents == ()
        assert not any("soundness degraded" in t for t in outcome.friction())

    def test_advisory_keeps_the_degraded_line_when_not_waived(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("waiver-advisory-block")
        (repo / "ARCHITECTURE.md").write_text("no sections\n")
        runner = _runner(_clean(PLAN_REVIEWER), _soundness(**_MISSING_ARCHITECTURE))
        outcome = _stations(runner, repo, binding=False)
        assert outcome.block is None
        assert any("returned status degraded" in line for line in outcome.findings)
        assert outcome.waived_documents == ()

    def test_a_risk_verdict_blocks_when_binding(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("waiver-risk")
        runner = _runner(
            _clean(PLAN_REVIEWER),
            _soundness(**_MISSING_ARCHITECTURE, verdict="RISK"),
        )
        outcome = _stations(runner, repo, binding=True)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unsound"

    def test_a_degraded_plan_reviewer_still_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("waiver-reviewer")
        reviewer = station_findings_doc(
            PLAN_REVIEWER,
            status="degraded",
            detail="could not read the plan",
            document_fields=_MISSING_ARCHITECTURE,
        )
        runner = _runner(reviewer, _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _stations(runner, repo, binding=True)
        assert outcome.block is not None
        assert outcome.block.reason == "plan_unreviewable"
        assert outcome.waived_documents == ()

    def test_carrying_merges_the_waived_documents(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("waiver-carry")
        runner = _runner(_clean(PLAN_REVIEWER), _soundness(**_MISSING_ARCHITECTURE))
        current = _stations(runner, repo, binding=True)
        prior = dataclasses.replace(current, waived_documents=("CLAUDE.md",))
        carried = current.carrying(prior)
        assert carried.waived_documents == ("CLAUDE.md", "ARCHITECTURE.md")


# --- #4254: the ledgered Plan Reviewer ----------------------------------------


def _statuses_doc(
    statuses: object, *, severity: str | None = None, **plan_fields: object
) -> CodexRunResult:
    return station_findings_doc(
        PLAN_REVIEWER,
        severity=severity,
        plan_fields=plan_fields or None,
        document_fields={"statuses": statuses},
    )


def _gated_stations(
    runner: ScriptedCodexRunner,
    worktree: Path,
    gate: ReviewerGate | None,
    *,
    binding: bool = True,
    context: str = "",
) -> StationsOutcome:
    return run_plan_stations(
        runner=runner,
        worktree=worktree if (worktree / ".git").exists() else guard_repo(worktree),
        plan_text=_PLAN,
        model="gpt-plan",
        reasoning_effort="high",
        session_id="sess-st",
        binding=binding,
        github=True,
        owner=TEST_OWNER,
        report_posts=TurnLog().add,
        reviewer_context=context,
        reviewer_gate=gate,
    )


def _gate_block(reason: str, *, retry_eligible: bool = False) -> StationBlock:
    return StationBlock(
        reason, f"gate says {reason}", retry_eligible=retry_eligible, role=PLAN_REVIEWER
    )


class TestLedgerSchema:
    def test_statuses_is_a_nullable_array_of_strict_entries(self) -> None:
        statuses = PLAN_REVIEWER_OUTPUT_SCHEMA["properties"]["statuses"]
        assert statuses["anyOf"][1] == {"type": "null"}
        assert statuses["anyOf"][0]["type"] == "array"
        assert statuses["anyOf"][0]["items"] == {"$ref": "#/$defs/PlanStatusEntry"}
        assert "statuses" in PLAN_REVIEWER_OUTPUT_SCHEMA["required"]
        entry = PLAN_REVIEWER_OUTPUT_SCHEMA["$defs"]["PlanStatusEntry"]
        assert entry["properties"]["status"]["enum"] == [
            "open",
            "resolved",
            "reopened",
        ]
        assert entry["properties"]["id"]["type"] == "string"
        assert entry["required"] == ["id", "status", "cause"]
        assert entry["properties"]["cause"]["anyOf"] == [
            {"type": "string"},
            {"type": "null"},
        ]

    def test_a_finding_cause_is_string_or_null_and_required(self) -> None:
        finding = PLAN_REVIEWER_OUTPUT_SCHEMA["$defs"]["PlanFinding"]
        assert finding["properties"]["cause"]["anyOf"] == [
            {"type": "string"},
            {"type": "null"},
        ]
        assert "cause" in finding["required"]

    def test_the_soundness_station_has_no_statuses(self) -> None:
        assert "statuses" not in PLAN_SOUNDNESS_OUTPUT_SCHEMA["properties"]


class TestStatusParser:
    def test_statuses_and_causes_are_read(self) -> None:
        reply = _statuses_doc(
            [
                {"id": "PF-1", "status": "open", "cause": None},
                {"id": "PF-2", "status": "reopened", "cause": "section edited"},
            ],
            severity="SHOULD_FIX",
            cause="the heading was edited",
        )
        parsed = parse_plan_reviewer_output(reply.output_file_content)
        assert parsed is not None
        document, rejected = parsed
        assert isinstance(document, PlanStationDocument)
        assert rejected == []
        assert [(s.id, s.status, s.cause) for s in document.statuses] == [
            ("PF-1", "open", None),
            ("PF-2", "reopened", "section edited"),
        ]
        assert [p.cause for p in document.plan_findings] == ["the heading was edited"]

    @pytest.mark.parametrize("statuses", [None, "absent"], ids=["null", "absent"])
    def test_null_or_absent_statuses_are_empty(self, statuses: object) -> None:
        reply = _statuses_doc(statuses)
        content = reply.output_file_content
        assert content is not None
        if statuses == "absent":
            payload = json.loads(content)
            del payload["statuses"]
            content = json.dumps(payload)
        parsed = parse_plan_reviewer_output(content)
        assert parsed is not None
        document, _rejected = parsed
        assert isinstance(document, PlanStationDocument)
        assert document.statuses == []

    @pytest.mark.parametrize(
        "statuses",
        ["resolved", {"id": "PF-1"}, 3],
        ids=["string", "object", "number"],
    )
    def test_a_non_list_statuses_gives_none(self, statuses: object) -> None:
        reply = _statuses_doc(statuses)
        assert parse_plan_reviewer_output(reply.output_file_content) is None

    def test_an_invalid_entry_gives_none(self) -> None:
        reply = _statuses_doc([{"status": "open"}])
        assert parse_plan_reviewer_output(reply.output_file_content) is None

    def test_a_non_string_cause_reads_as_none(self, tmp_path: Path) -> None:
        reply = _statuses_doc([], severity="SHOULD_FIX", cause=7)
        outcome = _stations(
            _runner(reply, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path, binding=False
        )
        assert outcome.causes == (None,)

    def test_the_outcome_carries_statuses_and_one_cause_per_finding(
        self, tmp_path: Path
    ) -> None:
        reply = _statuses_doc(
            [{"id": "PF-9", "status": "resolved", "cause": None}],
            severity="SHOULD_FIX",
            cause="a change broke it",
        )
        outcome = _stations(
            _runner(reply, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path, binding=False
        )
        assert outcome.statuses == (FindingStatusReport("PF-9", "resolved", None),)
        assert outcome.causes == ("a change broke it",)

    def test_a_failed_reviewer_carries_no_statuses(self, tmp_path: Path) -> None:
        crash = CodexRunResult(returncode=2, stdout="", stderr="boom")
        outcome = _stations(
            _runner(crash, _clean(PLAN_SOUNDNESS_REVIEWER)), tmp_path, binding=False
        )
        assert outcome.statuses == ()
        assert outcome.causes == ()


class TestReviewerContext:
    def test_the_context_sits_between_the_plan_and_the_output_rules(self) -> None:
        context = "## Findings Ledger\n\n### Open findings\n\n(none)"
        prompt = build_station_prompt(
            PLAN_REVIEWER, "SPEC", _PLAN, context=context, posting=""
        )
        assert (
            prompt.index("## Plan Under Review")
            < prompt.index("## Findings Ledger")
            < prompt.index("## Output")
        )
        assert f"{context}\n\n{PLAN_REVIEWER_OUTPUT_INSTRUCTIONS}" in prompt
        assert prompt.endswith(PLAN_REVIEWER_OUTPUT_INSTRUCTIONS)

    def test_the_soundness_prompt_ignores_the_context(self) -> None:
        with_context = build_station_prompt(
            PLAN_SOUNDNESS_REVIEWER,
            "SPEC",
            _PLAN,
            context="## Findings Ledger",
            posting="",
        )
        assert with_context == build_station_prompt(
            PLAN_SOUNDNESS_REVIEWER, "SPEC", _PLAN, posting=""
        )
        assert "Findings Ledger" not in with_context

    @pytest.mark.parametrize("context", ["", "  \n"])
    def test_an_empty_context_leaves_the_prompt_unchanged(self, context: str) -> None:
        assert build_station_prompt(
            PLAN_REVIEWER, "SPEC", _PLAN, context=context, posting=""
        ) == build_station_prompt(PLAN_REVIEWER, "SPEC", _PLAN, posting="")

    def test_the_reviewer_instructions_end_with_the_ledger_instructions(self) -> None:
        assert PLAN_REVIEWER_OUTPUT_INSTRUCTIONS.endswith(
            "\n\n" + PLAN_LEDGER_OUTPUT_INSTRUCTIONS
        )
        assert PLAN_LEDGER_OUTPUT_INSTRUCTIONS not in STATION_OUTPUT_INSTRUCTIONS
        assert "statuses" not in PLAN_SOUNDNESS_OUTPUT_INSTRUCTIONS

    def test_only_the_reviewer_launch_carries_the_context(self, tmp_path: Path) -> None:
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        _gated_stations(runner, tmp_path, None, context="## Findings Ledger\nLEDGER")
        reviewer_stdin, soundness_stdin = (str(c["stdin"]) for c in runner.calls)
        assert "## Findings Ledger\nLEDGER" in reviewer_stdin
        assert "LEDGER" not in soundness_stdin


class TestReviewerGate:
    def test_the_gate_replaces_the_severity_block(self, tmp_path: Path) -> None:
        """A MUST_FIX with a gate that returns None runs Soundness."""
        seen: list[StationsOutcome] = []

        def gate(outcome: StationsOutcome) -> StationBlock | None:
            seen.append(outcome)
            return None

        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _gated_stations(runner, tmp_path, gate)
        assert outcome.block is None
        assert len(runner.calls) == 2
        (reviewer_view,) = seen
        assert reviewer_view.block is None
        assert reviewer_view.plan_reviewed is True
        (finding,) = reviewer_view.reviewer_findings
        assert finding.severity == "MUST_FIX"

    def test_a_soundness_must_fix_still_blocks_at_once(self, tmp_path: Path) -> None:
        runner = _runner(
            _clean(PLAN_REVIEWER),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER, severity="MUST_FIX"),
        )
        outcome = _gated_stations(runner, tmp_path, lambda _o: None)
        assert outcome.block is not None
        assert outcome.block.reason == PLAN_UNSOUND_BLOCKER_REASON

    def test_the_gate_is_not_called_for_the_soundness_station(
        self, tmp_path: Path
    ) -> None:
        calls: list[StationsOutcome] = []

        def gate(outcome: StationsOutcome) -> StationBlock | None:
            calls.append(outcome)
            return None

        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        assert _gated_stations(runner, tmp_path, gate).clean
        assert len(calls) == 1

    def test_a_gate_block_stops_a_binding_run(self, tmp_path: Path) -> None:
        verdict = _gate_block(PLAN_UNREVIEWABLE_BLOCKER_REASON)
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _gated_stations(runner, tmp_path, lambda _o: verdict)
        assert outcome.block == verdict
        assert len(runner.calls) == 1

    @pytest.mark.parametrize("reason", [PLAN_UNREVIEWABLE_BLOCKER_REASON, CODEX_ERROR])
    def test_a_gate_block_never_stops_an_advisory_run(
        self, tmp_path: Path, reason: str
    ) -> None:
        """#4397: only a write that was not restored stops an advisory run."""
        verdict = _gate_block(reason)
        runner = _runner(_clean(PLAN_REVIEWER), _clean(PLAN_SOUNDNESS_REVIEWER))
        outcome = _gated_stations(runner, tmp_path, lambda _o: verdict, binding=False)
        assert outcome.block is None
        assert outcome.findings == (f"- gate says {reason}",)
        assert len(runner.calls) == 2

    def test_the_gate_sees_statuses_and_causes(self, tmp_path: Path) -> None:
        seen: list[StationsOutcome] = []

        def gate(outcome: StationsOutcome) -> StationBlock | None:
            seen.append(outcome)
            return None

        reply = _statuses_doc(
            [{"id": "PF-1", "status": "resolved", "cause": None}],
            severity="SHOULD_FIX",
            cause="changed it",
        )
        runner = _runner(reply, _clean(PLAN_SOUNDNESS_REVIEWER))
        _gated_stations(runner, tmp_path, gate)
        (view,) = seen
        assert view.statuses == (FindingStatusReport("PF-1", "resolved", None),)
        assert view.causes == ("changed it",)

    def test_a_structural_block_wins_over_a_gate_verdict(self, tmp_path: Path) -> None:
        degraded = station_findings_doc(
            PLAN_REVIEWER, status="degraded", detail="could not read"
        )
        runner = _runner(degraded, _clean(PLAN_SOUNDNESS_REVIEWER))
        verdict = _gate_block(PLAN_REVIEW_DEADLOCK_BLOCKER_REASON)
        outcome = _gated_stations(runner, tmp_path, lambda _o: verdict)
        assert outcome.block is not None
        assert outcome.block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
        assert "returned status degraded" in outcome.block.details
        assert len(runner.calls) == 1

    def test_a_gate_codex_error_wins_over_a_structural_block(
        self, tmp_path: Path
    ) -> None:
        """A binding run keeps an untrusted-ledger block instead of losing it."""
        degraded = station_findings_doc(
            PLAN_REVIEWER, status="degraded", detail="could not read"
        )
        runner = _runner(degraded, _clean(PLAN_SOUNDNESS_REVIEWER))
        error = _gate_block(CODEX_ERROR)
        outcome = _gated_stations(runner, tmp_path, lambda _o: error)
        assert outcome.block == error
        assert len(runner.calls) == 1

    def test_an_advisory_clean_gate_runs_both_stations(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _gated_stations(runner, tmp_path, lambda _o: None, binding=False)
        assert outcome.block is None
        assert len(runner.calls) == 2
        assert any("MUST_FIX finding from" in line for line in outcome.findings)

    def test_without_a_gate_a_must_fix_still_blocks(self, tmp_path: Path) -> None:
        runner = _runner(
            station_findings_doc(PLAN_REVIEWER, severity="MUST_FIX"),
            _clean(PLAN_SOUNDNESS_REVIEWER),
        )
        outcome = _gated_stations(runner, tmp_path, None)
        assert outcome.block is not None
        assert outcome.block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
        assert len(runner.calls) == 1
