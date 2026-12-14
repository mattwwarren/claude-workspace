"""Guard tests: the create-path gate-not-run classifier (#3380, #4049, #4267).

On the finalize create path, a `/prep-pr` Step 7 quality gate, a project
ship-it pre-PR gate (Step 8) or a create-path push that ran as a gate job and
was not run, before a PR exists, is promoted to the top-level
`blocker.reason: "gate_not_run"` park the reuse path emits. A stored
`gate_timeout` row still routes the same way. The decision is made from what
happened, never from the shape of the text `/prep-pr` returned (#4049), and
only on a clean worktree. Pure-markdown assertions over the finalize command,
its appendix and `/prep-pr`, a real-git check of the classifier's dirty-tree
command, and a routing check that the no-PR sentinel parks at FINALIZE
without regressing or charging an attempt.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

from cw.auto_dev_result import (
    FINALIZE_REGRESS_CAP,
    GATE_NOT_RUN_BLOCKER_REASON,
    GATE_TIMEOUT_BLOCKER_REASON,
    AutoDevResult,
)
from cw.claim_evidence import extract_claim_evidence, is_unproductive
from cw.dev_queue import GATE_NOT_RUN_DISPOSITION, GATE_TIMEOUT_DISPOSITION
from cw.dev_queue.park_guidance import PARK_GUIDANCE
from cw.models import QueueItemStatus, Stage, TicketTask
from tests import _git_sandbox
from tests._shared.git_repos import commit_tracked_file
from tests._shared.session_seeding import _make_ticket_task, _route_blocked
from tests._shared.workflow_text import (
    _appendix,
    _cmd,
    _section_between,
    _template_for,
)

_CLASSIFIER_TAG = "<!-- el: finalize.create-path-gate-not-run-classifier -->"
_UNAVAILABILITY_END = "<!-- el-end: finalize.unavailability-classifier -->"
_REVERIFY_TAG = "<!-- el: finalize.main-session-re-verification -->"
_DENIED_ARM_LEAD = "**Classifier-denied arm — checked first.**"
_NOT_RUN_HEADING = "## Step 4c.6 reuse-path gate not run"
_CREATE_SUBHEADING = "### Create path variant (#3380)"
_STATE_FILE = ".claude/prep-pr-state.json"
_REUSE_PR_URL = "https://github.com/acme/repo/pull/77"
GATE_NOT_RUN_PARK_GUIDANCE = PARK_GUIDANCE[GATE_NOT_RUN_DISPOSITION]


def _finalize_raw() -> str:
    return _cmd("auto-dev-finalize.md", raw=True)


def _classifier_paragraph() -> str:
    raw = _finalize_raw()
    start = raw.index(_CLASSIFIER_TAG)
    return raw[start : raw.index("\n\n", start)]


def _not_run_section() -> str:
    return _section_between(_appendix("finalize"), _NOT_RUN_HEADING)


def _create_template() -> dict[str, object]:
    parsed: dict[str, object] = json.loads(_template_for(_not_run_section(), fence=1))
    return parsed


def _dirty_probe_argv() -> list[str]:
    match = re.search(r"`(git status --porcelain [^`]+)`", _classifier_paragraph())
    assert match is not None
    return shlex.split(match.group(1))


class TestClassifierParagraph:
    def test_tag_is_unranged_and_appears_once(self) -> None:
        raw = _finalize_raw()
        assert raw.count(_CLASSIFIER_TAG) == 1
        assert "el-begin: finalize.create-path-gate-not-run-classifier" not in raw
        assert "el-end: finalize.create-path-gate-not-run-classifier" not in raw

    def test_sits_between_unavailability_and_reverification(self) -> None:
        raw = _finalize_raw()
        assert (
            raw.index(_UNAVAILABILITY_END)
            < raw.index(_CLASSIFIER_TAG)
            < raw.index(_REVERIFY_TAG)
        )
        assert f"{_UNAVAILABILITY_END}\n{_CLASSIFIER_TAG}\n" in raw

    def test_decides_from_what_happened(self) -> None:
        paragraph = _classifier_paragraph()
        assert "outermost block" not in paragraph
        for token in (
            "decide from what actually happened",
            "never from the shape of the text",
            "a `/prep-pr` Step 7 quality gate",
            "a command a project ship-it runs as a pre-PR gate in `/prep-pr` Step 8",
            "the `/prep-pr` Step 1 sync-with-base push",
            "the ship-it Step 2 push",
            "the Step 4c.2 pushes",
            "`CW_GATE_JOB_NOT_RUN`",
            "three calls for it errored in a row",
            "A fallback push cut off that way is not covered",
            "is still behind `HEAD`",
            "no gate ran to completion and failed",
            "the not-run job is what stopped the run",
            "never as `gate_not_run`",
            "`gh pr list --head <branch-name> --state open --json number`",
            "a reworded block and plain prose are the same stop",
            "Gate output text is never the key",
            "A gate that completed and failed is never `gate_not_run`",
            "the findings comment is not posted",
            "the not-run job is still what stopped it: promote",
            "retry a failed `gh pr list` once",
            "if the retry fails too, or on any other output, do not promote",
            "what its exit codes and results mean is the project ship-it's to say",
        ):
            assert token in paragraph, token
        assert "gate_timeout" not in paragraph
        assert "foreground ceiling" not in paragraph

    def test_names_the_dirty_tree_probe_and_fallback(self) -> None:
        paragraph = _classifier_paragraph()
        assert (
            "`git status --porcelain -- . ':(exclude).claude/prep-pr-state.json'`"
        ) in paragraph
        assert "falls back to `agent_block`" in paragraph
        assert "untracked `.claude/` file the repo does not ignore" in paragraph
        assert "`dirty-worktree`" in paragraph

    def test_defers_denial_and_runs_no_verify_merge_or_pr(self) -> None:
        paragraph = _classifier_paragraph()
        for token in (
            "classifier-denial phrase",
            "`arm-automerge blocked by the auto-mode permission classifier`",
            "defers to the denied-arm check in Step 4c",
            "skip the verify-script gate and Step 4c.5",
            "run no `gh pr merge`",
            "record no gate-pass",
            "no PR exists",
            "`HEAD_SHA=$(git rev-parse HEAD)`",
            'subsection "Create path variant"',
        ):
            assert token in paragraph, token

    def test_denied_arm_order_paragraph_places_the_classifier(self) -> None:
        raw = _finalize_raw()
        start = raw.index(_DENIED_ARM_LEAD)
        bullet = raw[start : raw.index("\n", start)]
        order = bullet[bullet.index("Order of evaluation:") :]
        assert "Create-path gate-not-run classifier" in order
        assert "before (3) and (4)" in order
        assert "before the verify gate" in order


class TestDirtyTreeProbe:
    """The doc's probe agrees with `prep_pr_state._worktree_state`."""

    def _probe(self, repo: Path) -> str:
        # The regex in _dirty_probe_argv already anchors the leading
        # `git status --porcelain`; drop the `git` word for the sandbox runner.
        return _git_sandbox.run(*_dirty_probe_argv()[1:], cwd=repo).stdout

    def test_lone_state_file_is_clean(self, make_git_repo: Callable[..., Path]) -> None:
        repo = make_git_repo("probe-state")
        (repo / ".claude").mkdir()
        (repo / _STATE_FILE).write_text("{}\n", encoding="utf-8")
        assert self._probe(repo) == ""

    def test_untracked_claude_scratch_file_is_dirty(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("probe-scratch")
        (repo / ".claude").mkdir()
        (repo / _STATE_FILE).write_text("{}\n", encoding="utf-8")
        (repo / ".claude" / "scratch.md").write_text("x\n", encoding="utf-8")
        assert self._probe(repo) != ""

    def test_modified_tracked_file_is_dirty(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("probe-tracked")
        commit_tracked_file(repo, "mod.py")
        (repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
        assert self._probe(repo) != ""


class TestCreatePathSentinel:
    def _result(self) -> AutoDevResult:
        return AutoDevResult.model_validate_json(
            _template_for(_not_run_section(), fence=1)
        )

    def test_subsection_is_inside_the_sliced_section(self) -> None:
        section = _not_run_section()
        assert _CREATE_SUBHEADING in section
        assert section.index("```json\n") < section.index(_CREATE_SUBHEADING)

    def test_template_is_a_no_pr_blocked_gate_not_run(self) -> None:
        result = self._result()
        assert result.status == "blocked"
        assert result.pr is None
        assert result.stage_reached == "stage4b_pr_create"
        assert result.blocker is not None
        assert result.blocker.stage == "stage4b_pr_create"
        assert result.blocker.reason == GATE_NOT_RUN_BLOCKER_REASON
        assert result.blocker.retry_eligible is False
        assert "pr_info" not in _create_template()

    def test_details_and_message(self) -> None:
        result = self._result()
        assert result.blocker is not None
        assert result.blocker.details.startswith("Step 4c create path")
        assert "<gate source>" in result.blocker.details
        assert "not a gate failure" in result.blocker.details
        assert "foreground ceiling" not in result.blocker.details
        assert result.blocker.message == (
            "create-path gate was not run; not a gate failure; no PR exists"
        )
        assert "create_path_gate_not_run: <gate name>" in result.friction_highlights

    def test_recovery_hint_is_the_park_guidance(self) -> None:
        result = self._result()
        assert result.blocker is not None
        hint = result.blocker.recovery_hint
        assert hint == GATE_NOT_RUN_PARK_GUIDANCE
        assert hint.index("pgrep -a -g <pgid>") < hint.index("cw dev-queue requeue")

    def test_section_and_hint_avoid_forbidden_words(self) -> None:
        result = self._result()
        assert result.blocker is not None
        for text in (_not_run_section(), result.blocker.recovery_hint):
            assert "aggregate" not in text
            assert "ship anyway" not in text.lower()

    def test_reuse_template_stays_first(self) -> None:
        reuse = AutoDevResult.model_validate_json(_template_for(_not_run_section()))
        assert reuse.stage_reached == "stage5_post_create"
        assert reuse.blocker is not None
        assert reuse.blocker.reason == GATE_NOT_RUN_BLOCKER_REASON
        assert reuse.blocker.recovery_hint == GATE_NOT_RUN_PARK_GUIDANCE

    def test_section_names_the_4c1b_and_4c5_sources(self) -> None:
        section = _not_run_section()
        for token in (
            "**From Step 4c.1b.**",
            "`Step 4c.1b push not run`",
            "**From Step 4c.5.**",
            "`git reset --hard <PRE_MERGE_SHA>`",
            "**Do not add `gate_not_run` to `FINALIZE_REGRESS_BLOCKER_REASONS`**",
        ):
            assert token in section, token


class TestPrepPrSentence:
    def test_sentence_names_the_promotion(self) -> None:
        prep_pr = _cmd("prep-pr.md")
        assert "reason: gate_not_run" in prep_pr
        assert "reason: gate_timeout" not in prep_pr
        assert "still collapses to `agent_block`" not in prep_pr
        for token in (
            "Create-path gate-not-run classifier",
            "when the gate not being run is what stopped the run",
        ):
            assert token in prep_pr, token


class TestCreatePathRouting:
    """A stored create-path `gate_timeout` row still parks without regressing."""

    def _task(self, attempts: int) -> TicketTask:
        return _make_ticket_task(
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
            regress_attempts=attempts,
        )

    @pytest.mark.parametrize(
        "attempts", [0, FINALIZE_REGRESS_CAP - 1, FINALIZE_REGRESS_CAP]
    )
    def test_parks_at_finalize_without_pr_regress_or_charge(
        self, attempts: int
    ) -> None:
        last = _create_template()
        blocker = last["blocker"]
        assert isinstance(blocker, dict)
        blocker["reason"] = GATE_TIMEOUT_BLOCKER_REASON
        assert "pr_info" not in last
        task = self._task(attempts)
        unproductive_before = task.unproductive_attempts

        _route_blocked(task, last)

        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == GATE_TIMEOUT_DISPOSITION
        assert task.blocked_reason == GATE_TIMEOUT_BLOCKER_REASON
        assert task.pr_url is None
        assert task.regress_attempts == attempts
        assert task.unproductive_attempts == unproductive_before

    def test_dirty_tree_fallback_agent_block_still_regresses(self) -> None:
        last = _create_template()
        blocker = last["blocker"]
        assert isinstance(blocker, dict)
        blocker["reason"] = "agent_block"
        task = _route_blocked(self._task(FINALIZE_REGRESS_CAP - 1), last)
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == FINALIZE_REGRESS_CAP


class TestGateNotRunRouting:
    """A `gate_not_run` park routes like `gate_timeout`: it parks at FINALIZE,
    never regresses to impl, never charges an attempt, and stamps `pr_url` from
    `pr_info` on the reuse path. The stored `gate_timeout` routing above stays.
    """

    def _task(self, attempts: int) -> TicketTask:
        return _make_ticket_task(
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
            regress_attempts=attempts,
        )

    def _not_run_payload(self, *, with_pr: bool) -> dict[str, object]:
        last = _create_template()
        blocker = last["blocker"]
        assert isinstance(blocker, dict)
        blocker["reason"] = GATE_NOT_RUN_BLOCKER_REASON
        blocker["details"] = "Step 4c.6 gate job not run: gate mypy lost=3"
        if with_pr:
            last["pr_info"] = {
                "number": 77,
                "url": _REUSE_PR_URL,
                "auto_merge": False,
                "base": "main",
            }
        return last

    @pytest.mark.parametrize(
        "attempts", [0, FINALIZE_REGRESS_CAP - 1, FINALIZE_REGRESS_CAP]
    )
    def test_create_path_parks_at_finalize_without_regress_or_charge(
        self, attempts: int
    ) -> None:
        last = self._not_run_payload(with_pr=False)
        # The evidence alone would charge: the reason is what exempts it.
        assert is_unproductive(extract_claim_evidence(last)) is True
        assert "pr_info" not in last
        task = self._task(attempts)
        unproductive_before = task.unproductive_attempts

        _route_blocked(task, last)

        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == GATE_NOT_RUN_DISPOSITION
        assert task.blocked_reason == GATE_NOT_RUN_BLOCKER_REASON
        assert task.pr_url is None
        assert task.regress_attempts == attempts
        assert task.unproductive_attempts == unproductive_before

    @pytest.mark.parametrize(
        "attempts", [0, FINALIZE_REGRESS_CAP - 1, FINALIZE_REGRESS_CAP]
    )
    def test_reuse_path_stamps_pr_url_without_regress_or_charge(
        self, attempts: int
    ) -> None:
        last = self._not_run_payload(with_pr=True)
        # The evidence alone would charge: the reason is what exempts it.
        assert is_unproductive(extract_claim_evidence(last)) is True
        task = self._task(attempts)
        unproductive_before = task.unproductive_attempts

        _route_blocked(task, last)

        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == GATE_NOT_RUN_DISPOSITION
        assert task.blocked_reason == GATE_NOT_RUN_BLOCKER_REASON
        assert task.pr_url == _REUSE_PR_URL
        assert task.regress_attempts == attempts
        assert task.unproductive_attempts == unproductive_before


class TestSpawnPromptAsksForTheFacts:
    """The create-path spawn prompt asks the child for facts, not a marker shape."""

    _TOKENS = (
        "name the gate",
        "say whether any gate ran to completion and failed",
        "say whether it was not run or ran and failed",
        "say whether a later run of the not-run gate completed and passed",
        "say whether you ran `gh pr create`",
        "Report only what your own calls did",
    )

    def test_spawn_prompt_asks_for_the_facts(self) -> None:
        from tests._shared.workflow_text import _norm, _step4c2_section

        raw = _step4c2_section()
        start = raw.index("- Instruction: when a pre-PR gate command")
        bullet = _norm(raw[start : raw.index("\n- ", start)])
        section = _norm(raw)
        for token in self._TOKENS:
            assert token in bullet, token
            assert section.count(token) == 1, token


class TestUnavailabilityExcludesGateOutput:
    """R11: a signature quoted only from a gate's output is not a match (#4049)."""

    def test_gate_output_quote_is_not_a_match(self) -> None:
        raw = _finalize_raw()
        start = raw.index("<!-- el: finalize.unavailability-classifier -->")
        block = raw[start : raw.index(_UNAVAILABILITY_END)]
        for token in (
            "appears only in text quoted from a gate's output",
            "decides nothing and is not a match",
            "The exclusion covers nothing else",
            "the run made itself outside any gate still matches",
            "quotes that output verbatim",
        ):
            assert token in block, token

    def test_appendix_trigger_carries_the_exclusion(self) -> None:
        section = _section_between(
            _appendix("finalize"), "## Unavailability classifier: signature table"
        )
        assert "text quoted from a gate's output is not a match" in section
        assert "If any signature is present" not in section
